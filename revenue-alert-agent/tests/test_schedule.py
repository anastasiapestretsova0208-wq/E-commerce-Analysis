import os
import re
import shutil
import time
from dataclasses import replace
from datetime import date, datetime, timedelta

import duckdb
import pytest

from conftest import FakeResponse
from src import schedule as sch
from src.config import PROJECT_ROOT, load_schedule
from src.lock import run_lock
from src.main import main as agent_main
from test_slack import cfg, week  # noqa: F401

HEADERS = {
    "products": "product_id,created_at,product_name",
    "orders": "order_id,created_at,website_session_id,user_id,primary_product_id,items_purchased,price_usd,cogs_usd",
    "order_items": "order_item_id,created_at,order_id,product_id,is_primary_item,price_usd,cogs_usd",
    "order_item_refunds": "order_item_refund_id,created_at,order_item_id,order_id,refund_amount_usd",
    "website_sessions": "website_session_id,created_at,user_id,is_repeat_session,utm_source,utm_campaign,utm_content,device_type,http_referer",
    "website_pageviews": "website_pageview_id,created_at,website_session_id,pageview_url",
}


@pytest.fixture
def config(tmp_path, cfg):  # noqa: F811
    """Історія: 6 тижнів по замовленню на день, у 5-му тижні виручка падає вдвічі. Демо стартує з його кінця."""
    rows = {name: [header] for name, header in HEADERS.items()}
    rows["products"].append("1,2024-01-01 08:00:00,Bear")
    for n in range(42):
        ts, usd = f"{week(0) + timedelta(days=n)} 12:00:00", 250 if n // 7 == 4 else 500
        rows["orders"].append(f"{n + 1},{ts},{n + 1},1,1,1,{usd},1")
        rows["order_items"].append(f"{n + 1},{ts},{n + 1},1,1,{usd},1")
        rows["website_sessions"].append(f"{n + 1},{ts},1,0,,,,mobile,")
        rows["website_pageviews"].append(f"{n + 1},{ts},{n + 1},/home")
    # Куплено 1-го дня, повернуто в день старту демо.
    rows["order_item_refunds"].append(f"1,{week(5)} 10:00:00,1,1,20")
    source = tmp_path / "history"
    source.mkdir()
    for name, lines in rows.items():
        (source / f"{name}.csv").write_text("\n".join(lines) + "\n")
    path = tmp_path / "config.yaml"
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^  source:.*$", lambda _: f"  source: '{source}'", text)
    text = re.sub(r"(?m)^  start_date:.*$", f"  start_date: {week(5)}", text)
    path.write_text(text, encoding="utf-8")
    sch.set_mode(path, "demo")
    return path


def agent(config, *args):
    return sch.main(["--config", str(config), *args])


def rows(database, sql):
    with duckdb.connect(str(database), read_only=True) as con:
        return con.execute(sql).fetchall()


def files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_demo_advances_day_by_day_on_its_own_database(config, slack, cfg):  # noqa: F811
    demo = load_schedule(config)
    history = files(demo.source)
    assert agent(config, "run", "--mode", "demo") == 0
    assert rows(demo.database, "SELECT max(created_at)::date, count(*) FROM orders") == [(week(5), 36)]
    assert rows(demo.database, "SELECT count(*) FROM order_item_refunds") == [(1,)]
    assert len(slack) == 1 and slack[0].startswith("[DEMO] 🔻 *GROSS revenue dropped 50.0%*")
    assert agent(config, "run") == 0
    assert rows(demo.database, "SELECT max(created_at)::date, count(*) FROM orders") == [(week(5) + timedelta(days=1), 37)]
    assert len(slack) == 1 and rows(demo.database, "SELECT count(*) FROM alerts_sent") == [(1,)]
    assert not cfg.database.exists() and not list(cfg.inbox.iterdir()) and not cfg.archive.exists()
    assert files(demo.source) == history
    assert len(list(demo.logs.glob("*.log"))) == 2


def test_demo_dry_run_advances_but_changes_nothing(config, slack, capsys):
    before = files(config.parent)
    assert agent(config, "run", "--dry-run", "--runs", "3") == 0
    out = capsys.readouterr().out
    assert [f"день {week(5) + timedelta(days=n)}" in out for n in range(4)] == [True, True, True, False]
    assert out.count("GROSS revenue dropped") == 1 and "[DEMO] 🔻" in out
    assert files(config.parent) == before and slack.calls == []


def deleted(schtasks):
    return [args for args in schtasks if args[0] == "/Delete"]


def test_demo_finishes_once_and_disables_task(config, slack, schtasks):
    for _ in range(6):
        assert agent(config, "run") == 0
    assert not deleted(schtasks) and not [text for text in slack if "finished" in text]
    assert agent(config, "run") == 0  # останній день історії
    sent = len(slack) - 1
    assert sent >= 1 and slack[-1] == f"[DEMO] Demo finished: {sent} alerts sent"
    assert deleted(schtasks) == [("/Delete", "/TN", "revenue-alert-agent", "/F")]
    assert agent(config, "run") == 0  # зайвий запуск удруге не пише
    assert len(slack) == sent + 1
    assert agent(config, "demo") == 1
    assert agent(config, "reset") == 0 and agent(config, "demo") == 0


def test_undelivered_finish_is_retried_before_disabling(config, slack, schtasks):
    for _ in range(6):
        agent(config, "run")
    slack.responses = [FakeResponse(404)]
    assert agent(config, "run") == 3
    assert not deleted(schtasks)
    assert agent(config, "run") == 0
    assert slack[-1].startswith("[DEMO] Demo finished:") and len(deleted(schtasks)) == 1


def test_demo_dry_run_to_the_end_keeps_task(config, slack, schtasks, capsys):
    before = files(config.parent)
    assert agent(config, "run", "--dry-run", "--runs", "20") == 0
    out = capsys.readouterr().out
    assert out.count("[DEMO] Demo finished: 1 alerts sent") == 1 and "dry-run 7 з 20" in out and "dry-run 8" not in out
    assert files(config.parent) == before and slack.calls == [] and schtasks == []


def test_failed_day_is_repeated_and_leaves_inbox_clean(config, slack, cfg):  # noqa: F811
    demo = load_schedule(config)
    good = (demo.source / "website_sessions.csv").read_text()
    (demo.source / "website_sessions.csv").write_text(good.replace(",mobile,", ",mobile,").replace("36,", "oops,", 1))
    assert agent(config, "run") == 1
    assert not demo.state.exists() and not list(cfg.inbox.iterdir()) and not cfg.failed.exists()
    assert [p.name for p in (demo.archive.parent / "failed").iterdir()] == [f"website_sessions_demo_{week(5)}.csv"]
    assert any(text.startswith("[DEMO] File not loaded: website_sessions_demo_") for text in slack)
    assert agent(config, "run") == 1 and not demo.state.exists()  # повторна помилка теж не зараховує день
    (demo.source / "website_sessions.csv").write_text(good)
    assert agent(config, "run") == 0
    assert rows(demo.database, "SELECT count(*) FROM website_sessions") == [(36,)]


def test_demo_refuses_real_files_in_inbox(config, slack, cfg):  # noqa: F811
    real = cfg.inbox / "orders_new.csv"
    real.write_text("x")
    assert agent(config, "run") == 1
    assert real.read_text() == "x" and not load_schedule(config).database.exists()


def test_lock_blocks_second_run(config, slack, cfg, capsys):  # noqa: F811
    with run_lock(cfg):
        assert agent(config, "run") == 4
        assert agent(config, "reset") == 4
        assert agent_main(["--config", str(config)]) == 4
    assert "інший запуск ще триває" in capsys.readouterr().out
    assert agent(config, "run") == 0


def test_reset_starts_over_and_keeps_main_database(config, slack, cfg):  # noqa: F811
    cfg.database.write_bytes(b"main")
    demo = load_schedule(config)
    agent(config, "run")
    assert agent(config, "reset") == 0
    assert not demo.database.exists() and not demo.state.exists() and not demo.archive.exists()
    assert cfg.database.read_bytes() == b"main"
    agent(config, "run")
    assert len(slack) == 2


def test_old_logs_are_deleted_and_crash_is_logged(config, slack, monkeypatch):
    logs = load_schedule(config).logs
    logs.mkdir()
    old, recent = logs / "old.log", logs / "recent.log"
    for path, days in ((old, 31), (recent, 29)):
        path.write_text("x")
        os.utime(path, (time.time() - days * 86400,) * 2)

    def crash(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(sch, "demo_step", crash)
    assert agent(config, "run") == 1
    assert not old.exists() and recent.exists()
    log = next(p for p in logs.glob("*_demo.log"))
    assert "RuntimeError: boom" in log.read_text(encoding="utf-8")


def test_production_uses_today_and_main_database(config, slack, monkeypatch, cfg):  # noqa: F811
    sch.set_mode(config, "production")
    calls = []
    monkeypatch.setattr(sch, "run_agent", lambda cfg, as_of, dry_run: calls.append((cfg, as_of, dry_run)) or 0)
    assert agent(config, "run", "--mode", "production") == 0
    (used, as_of, dry), = calls
    assert used.database == cfg.database and used.message_prefix == "" and as_of == date.today() and dry is False


def test_task_of_another_mode_does_not_run(config, slack, capsys):
    assert agent(config, "run", "--mode", "production") == 1
    assert "Не запущено" in capsys.readouterr().out and not load_schedule(config).database.exists()


def test_set_mode_changes_one_line(tmp_path):
    path = shutil.copy(PROJECT_ROOT / "config.example.yaml", tmp_path / "config.yaml")
    path = tmp_path / "config.yaml"
    before = path.read_bytes().decode("utf-8").splitlines()
    sch.set_mode(path, "production")
    after = path.read_bytes().decode("utf-8").splitlines()
    assert sum(a != b for a, b in zip(before, after, strict=True)) <= 1
    assert load_schedule(path).mode == "production"


def test_task_xml(config):
    now = datetime(2026, 1, 2, 10, 0)
    demo = sch.task_xml(replace(load_schedule(config), interval_minutes=15), now)
    assert "<Interval>PT15M</Interval>" in demo and "2026-01-02T10:01:00" in demo and "--mode demo" in demo
    sch.set_mode(config, "production")
    production = sch.task_xml(load_schedule(config), now)
    assert "2026-01-03T09:00:00" in production and "<DaysInterval>1<" in production
    for xml in (demo, production):
        assert "<StartWhenAvailable>true<" in xml and str(PROJECT_ROOT / ".venv") in xml
