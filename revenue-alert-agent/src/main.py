"""Точка входу: python -m src.main [--as-of YYYY-MM-DD] [--dry-run]

Коди виходу: 0 успіх, 1 помилка завантаження, 2 якість даних FAIL/STALE, 3 повідомлення не доставлено,
4 інший запуск ще триває.
"""

import argparse
import shutil
import sys
import tempfile
from dataclasses import replace
from datetime import date
from pathlib import Path

from src.alerts import check_weeks, find_drivers, find_missing_days, find_zero_order_days, format_check
from src.config import DEFAULT_CONFIG, Config, load_config
from src.db import connect, read_sql, resolve_as_of, run
from src.explainer import explain
from src.ingest import FileResult, ingest_inbox
from src.lock import LockedError, run_lock
from src.marts import refresh_marts
from src.messages import data_message, ingest_notices, revenue_message
from src.quality import check_quality, format_quality
from src.slack import deliver, deliver_missing_days, deliver_notices


def describe(result: FileResult) -> str:
    if result.status == "loaded":
        existing = result.rows_in_file - result.rows_inserted
        return (
            f"[завантажено] {result.file} -> {result.table}: "
            f"рядків {result.rows_in_file}, нових {result.rows_inserted}, уже відомих {existing}"
            + (f", з них конфліктів {result.conflicts}" if result.conflicts else "")
            + (f"\n  УВАГА: нові колонки не завантажено: {', '.join(result.new_columns)}" if result.new_columns else "")
        )
    if result.status == "duplicate":
        return f"[повтор] {result.file}: цей вміст уже завантажено, лише архівовано"
    return f"[помилка] {result.file}: {result.error}"


def format_report(rows: list[tuple]) -> str:
    lines = [f"{'таблиця':<20}{'файлів':>7}{'за журналом':>13}{'у таблиці':>11}  {'перший запис':<21}останній запис"]
    for table, files, logged, actual, first, last in rows:
        lines.append(f"{table:<20}{files:>7}{logged:>13}{actual:>11}  {str(first or '-'):<21}{last or '-'}")
    return "\n".join(lines)


def sandbox(cfg: Config, folder: Path) -> Config:
    """Копія бази та inbox для --dry-run: запуск проходить повністю, але справжні файли лише читаються."""
    copy = replace(
        cfg,
        database=folder / cfg.database.name,
        inbox=folder / "inbox",
        archive=folder / "archive",
        failed=folder / "failed",
    )
    for path in (cfg.database, Path(f"{cfg.database}.wal")):
        if path.exists():
            shutil.copy(path, folder)
    shutil.copytree(cfg.inbox, copy.inbox)
    return copy


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="revenue-alert-agent")
    parser.add_argument(
        "--as-of",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="дата «сьогодні»; за замовчуванням max(orders.created_at) у базі",
    )
    parser.add_argument("--dry-run", action="store_true", help="показати повідомлення й нічого не змінити: ні Slack, ні бази, ні inbox")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if not args.dry_run:
        try:
            with run_lock(cfg):
                return run_agent(cfg, args.as_of, dry_run=False)
        except LockedError as exc:
            print(f"Пропущено: {exc}")
            return 4
    print("dry-run: працюю з тимчасовою копією, справжні база та inbox не змінюються")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        return run_agent(sandbox(cfg, Path(folder)), args.as_of, dry_run=True)


def run_agent(cfg: Config, as_of_override: date | None, dry_run: bool) -> int:
    undelivered = False
    con = connect(cfg)
    try:
        results = ingest_inbox(con, cfg)
        for result in results:
            print(describe(result))
        if not results:
            print("Нових файлів у inbox немає")
        print(format_report(run(con, read_sql(cfg, "ingest_report.sql"))))
        print(f"Конфлікти даних за цей запуск: {sum(r.conflicts for r in results)} рядків")
        undelivered |= not deliver_notices(con, cfg, ingest_notices(results), dry_run)
        try:
            as_of = resolve_as_of(con, cfg, as_of_override)
        except RuntimeError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"as-of: {as_of.isoformat()}")
        quality = check_quality(con, cfg, as_of)
        print(format_quality(quality))
        if quality.blocks_metrics:
            print(f"Перевірку виручки не запущено: якість даних {quality.status}")
            params = {"as_of": as_of, "alert_type": quality.status}
            week_start, already_sent = run(con, read_sql(cfg, "data_alert_status.sql"), params)[0]
            if already_sent:
                print("Попередження за цей тиждень уже надіслано")
            else:
                deliver(con, cfg, data_message(quality, as_of, week_start), dry_run)
            return 2
        # Після перевірки якості: коли даних немає довго, про це вже каже STALE, а не повідомлення за кожен день.
        undelivered |= not deliver_missing_days(con, cfg, find_missing_days(con, cfg, as_of), dry_run)
        print(f"Вітрини: перераховано днів {refresh_marts(con, cfg, as_of)}")
        alerts = []
        for check in check_weeks(con, cfg, as_of):
            print(format_check(check, cfg.baseline))
            if check.delivery == "already_sent":
                print("  Про цей тиждень уже повідомлено")
            elif check.delivery:
                alerts.append((check, find_drivers(con, cfg, check)))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            snapshot = None
            if any(check.delivery == "full" for check, _ in alerts):
                # Claude читає копію: відкриту на запис базу інший процес прочитати не може.
                con.close()
                try:
                    snapshot = replace(cfg, database=Path(shutil.copy(cfg.database, folder)))
                except OSError as exc:
                    print(f"Пояснення не буде, не вдалося скопіювати базу: {exc}")
                con = connect(cfg)
            for check, drivers in alerts:
                needed = snapshot is not None and check.delivery == "full"
                explanation = explain(snapshot, check, drivers, as_of) if needed else None
                zero_days = find_zero_order_days(con, cfg, check)
                message = revenue_message(check, drivers, cfg.baseline, explanation, zero_days)
                undelivered |= not deliver(con, cfg, message, dry_run)
    finally:
        con.close()
    if undelivered:
        return 3
    return 1 if any(r.status == "failed" for r in results) else 0


if __name__ == "__main__":
    # Щоб кирилиця не ламала вивід, коли він іде у файл чи планувальник.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
