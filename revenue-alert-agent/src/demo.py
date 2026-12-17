"""Демо-режим: кожен запуск програє наступний день історії на окремій базі revenue_demo.duckdb."""

import json
import os
import shutil
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import duckdb

from src.config import Config, Schedule
from src.db import read_sql, run
from src.main import run_agent
from src.slack import post

MARK = "_demo_"
PREFIX = "[DEMO] "


def demo_config(cfg: Config, schedule: Schedule) -> Config:
    """Ті самі правила, але своя база (отже, і свій журнал alerts_sent) та свої archive і failed."""
    if schedule.database.resolve() == cfg.database.resolve():
        raise ValueError("demo.database збігається з основною базою")
    return replace(
        cfg,
        database=schedule.database,
        archive=schedule.archive,
        failed=schedule.archive.parent / "failed",
        message_prefix=PREFIX,
    )


def _state(schedule: Schedule) -> dict:
    return json.loads(schedule.state.read_text(encoding="utf-8")) if schedule.state.exists() else {}


def next_day(schedule: Schedule) -> date:
    return date.fromisoformat(_state(schedule).get("next_day", schedule.start_date.isoformat()))


def is_announced(schedule: Schedule) -> bool:
    """Чи надіслано вже підсумкове повідомлення цього демо."""
    return _state(schedule).get("announced", False)


def _save_state(schedule: Schedule, day: date, announced: bool = False) -> None:
    schedule.state.parent.mkdir(parents=True, exist_ok=True)
    draft = schedule.state.with_suffix(".tmp")
    draft.write_text(json.dumps({"next_day": day.isoformat(), "announced": announced}), encoding="utf-8")
    os.replace(draft, schedule.state)


def last_day(cfg: Config, schedule: Schedule) -> date:
    with duckdb.connect() as con:
        return run(con, read_sql(cfg, "demo_last_day.sql"), {"source": str(schedule.source / "orders.csv")})[0][0]


def announce_finish(cfg: Config, schedule: Schedule, dry_run: bool) -> bool:
    """Підсумок у Slack, один раз за демо. False = не доставлено, наступний запуск спробує ще раз."""
    if is_announced(schedule):
        print("Демо вже завершено. Почати спочатку: .\\agent reset, потім .\\agent demo")
        return True
    with duckdb.connect(str(cfg.database), read_only=True) as con:
        sent = run(con, "SELECT count(*) FROM alerts_sent")[0][0]
    text = f"{cfg.message_prefix}Demo finished: {sent} alerts sent"
    if dry_run:
        print(f"----- dry-run, не надіслано -----\n{text}\n-----")
    else:
        try:
            post(text, cfg)
        except RuntimeError as exc:
            print(f"Підсумок демо НЕ надіслано: {exc}")
            return False
        print(f"Надіслано в Slack: {text}")
    _save_state(schedule, next_day(schedule), announced=True)
    return True


def demo_step(cfg: Config, schedule: Schedule, dry_run: bool) -> int:
    """Один день. cfg має бути з demo_config. День зараховано, лише якщо завантажилися всі його файли."""
    foreign = [p.name for p in cfg.inbox.glob("*.csv") if MARK not in p.name]
    if foreign:
        print(f"Демо не запущено: у {cfg.inbox} є не демонстраційні файли, вони потрапили б у демо-базу: {foreign}")
        return 1
    day = next_day(schedule)
    with duckdb.connect() as con:
        # Порожній базі потрібна вся історія до цього дня: без неї не буде baseline.
        first = not (schedule.state.exists() and cfg.database.exists())
        since = date.min if first else day
        print(f"Демо, день {day}" + (" (перший запуск: разом з усією попередньою історією)" if first else ""))
        _clean_inbox(cfg)
        shutil.rmtree(cfg.failed, ignore_errors=True)  # демо-файли відтворюються з історії
        try:
            for table in cfg.tables:
                params = {"source": str(schedule.source / f"{table}.csv"), "since": since, "until": day}
                rows = con.execute(read_sql(cfg, "demo_slice.sql"), params).df()
                if len(rows):
                    rows.to_csv(cfg.inbox / f"{table}{MARK}{day}.csv", index=False, encoding="utf-8")
            code = run_agent(cfg, day, dry_run)
        finally:
            # Незавантажене не лишаємо: інакше його підхопив би основний запуск. Наступний запуск створить знову.
            leftovers = _clean_inbox(cfg)
    leftovers += [path.name for path in cfg.failed.glob("*.csv")]
    if leftovers:
        print(f"День {day} не зараховано, наступний запуск повторить його: не завантажено {leftovers}")
        return 1
    if code == 3 and day >= last_day(cfg, schedule):
        print("Останній день повториться: спершу треба доставити його алерт")
        return code
    _save_state(schedule, day + timedelta(days=1))
    return code


def _clean_inbox(cfg: Config) -> list[str]:
    files = sorted(cfg.inbox.glob(f"*{MARK}*.csv"))
    for path in files:
        path.unlink()
    return [path.name for path in files]


def reset_demo(cfg: Config, schedule: Schedule) -> None:
    """Видаляє лише похідні демо-файли. Основна база, її архів та історичні CSV не зачіпаються."""
    demo = demo_config(cfg, schedule)
    _clean_inbox(demo)
    for path in (schedule.state, demo.database, Path(f"{demo.database}.wal")):
        path.unlink(missing_ok=True)
    if demo.archive.resolve() == cfg.archive.resolve() or demo.failed.resolve() == cfg.failed.resolve():
        raise ValueError("demo.archive збігається з основним архівом")
    shutil.rmtree(demo.archive, ignore_errors=True)
    shutil.rmtree(demo.failed, ignore_errors=True)
