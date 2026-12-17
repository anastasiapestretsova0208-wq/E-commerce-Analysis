import shutil
from datetime import date, timedelta

import duckdb
import pytest
import requests

from conftest import FakeResponse
from src.backtest import main as backtest_main
from src.config import PROJECT_ROOT, load_config
from src.db import connect, run
from src.main import main
from src.messages import _week
from src.slack import SlackError, post

MONDAY = date(2024, 1, 1)


def week(n):
    return MONDAY + timedelta(weeks=n)


@pytest.fixture
def cfg(tmp_path):
    shutil.copy(PROJECT_ROOT / "config.example.yaml", tmp_path / "config.yaml")
    shutil.copytree(PROJECT_ROOT / "sql", tmp_path / "sql")
    (tmp_path / "data" / "inbox").mkdir(parents=True)
    return load_config(tmp_path / "config.yaml")


def fill(cfg, *weekly, skip=()):
    """Одне замовлення на тиждень (понеділок) + по замовленню на кожен день, крім skip, щоб дані були свіжі."""
    con = connect(cfg)
    run(con, "INSERT INTO products VALUES (1, '2024-01-01', 'Bear <&> Co')")
    rows = [(week(n), usd) for n, usd in enumerate(weekly)]
    rows += [(week(0) + timedelta(days=d), 0) for d in range(7 * len(weekly) + 1)]
    rows = [(day, usd) for day, usd in rows if day not in skip]
    for order_id, (day, usd) in enumerate(rows, start=1):
        ts = f"{day} 12:00:00"
        run(con, "INSERT INTO orders VALUES (?, ?, 1, 1, 1, 1, ?, 1)", [order_id, ts, usd])
        run(con, "INSERT INTO order_items VALUES (?, ?, ?, 1, true, ?, 1)", [order_id, ts, order_id, usd])
    con.close()


def agent(cfg, as_of, *extra):
    return main(["--config", str(cfg.database.parent / "config.yaml"), "--as-of", str(as_of), *extra])


def log(cfg):
    with duckdb.connect(str(cfg.database)) as con:
        return con.execute("SELECT alert_type, week_start, kind FROM alerts_sent ORDER BY week_start, alert_type").fetchall()


def test_episode_full_then_short_then_new_full(cfg, slack):
    fill(cfg, 2000, 2000, 2000, 2000, 1000, 1000, 2000, 1000)
    for n in range(4, 9):
        assert agent(cfg, week(n)) == 0
    assert log(cfg) == [
        ("GROSS", week(4), "full"),
        ("GROSS", week(5), "continuation"),
        ("GROSS", week(7), "full"),
    ]
    first, second, third = slack
    assert first.startswith("🔻 *GROSS revenue dropped 50.0%* — preliminary, refunds may arrive until Feb 20\nWeek: Jan 29 – Feb 4, 2024")
    assert "*Difference:* -$1,000 (-50.0%)" in first and "Bear &lt;&amp;&gt; Co" in first and "Explanation" not in first
    assert "Drop continues (week 2)* — Feb 5 – Feb 11, 2024: -42.9%" in second and "\n" not in second
    assert "GROSS revenue dropped" in third


def test_same_week_is_sent_once(cfg, slack):
    fill(cfg, 2000, 2000, 2000, 2000, 1000)
    agent(cfg, week(5))
    agent(cfg, week(5))
    assert len(slack) == 1


def test_episode_first_seen_midway_gets_full_message(cfg, slack):
    fill(cfg, 2000, 2000, 2000, 2000, 1000, 1000)
    agent(cfg, week(6))
    assert "GROSS revenue dropped" in slack[0] and "week 2 in a row (since Jan 29, 2024)" in slack[0]


def test_net_message_is_confirmed(cfg, slack):
    fill(cfg, 2000, 2000, 2000, 2000, 1000, 2000, 2000, 2000)
    with duckdb.connect(str(cfg.database)) as con:
        con.execute("INSERT INTO order_item_refunds VALUES (1, ?, 1, 1, 0)", [week(7)]).fetchall()
    agent(cfg, week(5) + timedelta(days=16))
    assert [t for t in slack if t.startswith("🔻 *NET revenue dropped 50.0%* — confirmed")]


def test_dry_run_prints_and_keeps_log_empty(cfg, slack, capsys):
    fill(cfg, 2000, 2000, 2000, 2000, 1000)
    assert agent(cfg, week(5), "--dry-run") == 0
    assert slack.calls == [] and log(cfg) == []
    assert "GROSS revenue dropped 50.0%" in capsys.readouterr().out
    agent(cfg, week(5))  # dry-run не заважає справжній відправці
    assert len(slack) == 1


def test_dry_run_changes_nothing_but_previews_new_files(cfg, slack, capsys):
    fill(cfg, 2000, 2000, 2000, 2000, 1000)
    (cfg.inbox / "products.csv").write_text("product_id,created_at,product_name\n2,2024-01-01 00:00:00,New\n")
    root = cfg.database.parent

    def state():
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    before = state()
    assert agent(cfg, week(5), "--dry-run") == 0
    out = capsys.readouterr().out
    assert "[завантажено] products.csv" in out and "GROSS revenue dropped 50.0%" in out
    assert state() == before and slack.calls == []


def test_failed_delivery_is_not_logged_and_is_retried_next_run(cfg, slack):
    fill(cfg, 2000, 2000, 2000, 2000, 1000)
    slack.responses = [FakeResponse(500)] * 4
    assert agent(cfg, week(5)) == 3
    assert log(cfg) == []
    assert agent(cfg, week(5)) == 0
    assert len(slack) == 1 and len(log(cfg)) == 1


ORDERS = "order_id,created_at,website_session_id,user_id,primary_product_id,items_purchased,price_usd,cogs_usd"


def drop(cfg, name, text):
    (cfg.inbox / name).write_text(text, encoding="utf-8")


def test_ingest_problems_are_reported_in_short_messages(cfg, slack, capsys):
    fill(cfg, 2000)
    drop(cfg, "orders_bad.csv", "order_id,created_at\n1,2024-01-01\n")
    drop(cfg, "customers.csv", "x\n1\n")
    drop(cfg, "orders_new.csv", f"{ORDERS},coupon\n1,2024-01-01 12:00:00,1,1,1,1,5,1,X\n2,2024-01-01 12:00:00,1,1,1,1,5,1,X\n")
    assert agent(cfg, week(1)) == 1
    missing = "website_session_id, user_id, primary_product_id, items_purchased, price_usd, cogs_usd"
    assert slack == [
        "File not loaded: customers.csv — file name does not match any table",
        f"File not loaded: orders_bad.csv — missing columns: {missing}",
        "New columns in orders: coupon — not loaded",
        "Data conflicts: 2 rows",
    ]
    out = capsys.readouterr().out
    assert "Конфлікти даних за цей запуск: 2 рядків" in out and "нові колонки не завантажено: coupon" in out
    assert sorted(p.name for p in cfg.failed.iterdir()) == ["customers.csv", "orders_bad.csv"]
    assert agent(cfg, week(1)) == 0 and len(slack) == 4

    # Та сама нова колонка в наступному файлі: у лог щоразу, у Slack лише один раз.
    drop(cfg, "orders_next.csv", f"{ORDERS},coupon\n1,2024-01-01 12:00:00,1,1,1,1,2000,1,X\n")
    assert agent(cfg, week(1)) == 0 and len(slack) == 4
    assert "нові колонки не завантажено: coupon" in capsys.readouterr().out
    assert log(cfg) == []  # службові повідомлення не потрапляють у журнал алертів


GAP = week(4) + timedelta(days=2)
MISSING = "Missing data: 31 Jan 2024 — week 29 Jan – 04 Feb not evaluated"
ITEMS = "order_item_id,created_at,order_id,product_id,is_primary_item,price_usd,cogs_usd"


def test_missing_day_replaces_false_alert_until_data_arrives(cfg, slack):
    fill(cfg, 2000, 2000, 2000, 2000, 1000, 2000, 2000, skip=[GAP])
    assert agent(cfg, week(5)) == 0 and slack == [MISSING]
    assert agent(cfg, week(5)) == 0 and agent(cfg, week(6)) == 0
    assert slack == [MISSING] and log(cfg) == []

    # День надійшов через два тижні: перевіряється саме його тиждень, хоча останній уже інший.
    drop(cfg, "orders_late.csv", f"{ORDERS}\n900,{GAP} 12:00:00,1,1,1,1,100,1\n")
    drop(cfg, "order_items_late.csv", f"{ITEMS}\n900,{GAP} 12:00:00,900,1,1,100,1\n")
    assert agent(cfg, week(7)) == 0
    assert len(slack) == 2 and slack[1].startswith("🔻 *GROSS revenue dropped 45.0%*") and "Week: Jan 29 – Feb 4, 2024" in slack[1]
    assert agent(cfg, week(7)) == 0 and len(slack) == 2
    assert log(cfg) == [("GROSS", week(4), "full")]


def test_late_day_can_prove_the_week_was_normal(cfg, slack):
    fill(cfg, 2000, 2000, 2000, 2000, 1000, 2000, skip=[GAP])
    agent(cfg, week(5))
    drop(cfg, "orders_late.csv", f"{ORDERS}\n900,{GAP} 12:00:00,1,1,1,1,1000,1\n")
    drop(cfg, "order_items_late.csv", f"{ITEMS}\n900,{GAP} 12:00:00,900,1,1,1000,1\n")
    assert agent(cfg, week(6)) == 0 and slack == [MISSING]


def test_yesterday_without_data_is_reported_at_once_and_retried(cfg, slack):
    fill(cfg, 2000)
    slack.responses = [FakeResponse(404)]
    assert agent(cfg, week(1) + timedelta(days=2)) == 3 and slack == []
    assert agent(cfg, week(1) + timedelta(days=2)) == 0
    assert slack == ["Missing data: 09 Jan 2024 — week 08 Jan – 14 Jan not evaluated"]


def test_zero_orders_with_sessions_is_evaluated_with_a_note(cfg, slack):
    second = GAP + timedelta(days=7)
    fill(cfg, 2000, 2000, 2000, 2000, 1000, 1000, skip=[GAP, second])
    with duckdb.connect(str(cfg.database)) as con:
        sql = "INSERT INTO website_sessions SELECT n + ?, ?, 1, false, NULL, NULL, NULL, 'mobile', NULL FROM range(1200) t(n)"
        con.execute(sql, [0, GAP]).fetchall()
        con.execute(sql, [5000, second]).fetchall()
    assert agent(cfg, week(5)) == 0 and agent(cfg, week(6)) == 0
    assert len(slack) == 2
    assert "\nNote: 0 orders on Jan 31, 2024 with 1,200 sessions\n" in slack[0] and slack[0].count("Note:") == 1
    assert "Drop continues" in slack[1] and slack[1].endswith("\nNote: 0 orders on Feb 7, 2024 with 1,200 sessions")


def test_undelivered_notice_is_retried_next_run(cfg, slack):
    fill(cfg, 2000)
    drop(cfg, "customers.csv", "x\n1\n")
    slack.responses = [FakeResponse(404)]
    assert agent(cfg, week(1)) == 3 and slack == []
    assert agent(cfg, week(1)) == 0 and len(slack) == 1


def test_stale_data_warning_once_per_week(cfg, slack):
    fill(cfg, 2000)
    stale = week(1) + timedelta(days=3)
    assert agent(cfg, stale) == 2
    assert agent(cfg, stale + timedelta(days=1)) == 2
    assert len(slack) == 1 and slack[0].startswith("⚠️ *Data is stale*")
    assert agent(cfg, week(2)) == 2
    assert [row[0] for row in log(cfg)] == ["STALE", "STALE"]


def test_fail_warning_lists_problem(cfg, slack):
    fill(cfg, 2000)
    with duckdb.connect(str(cfg.database)) as con:
        con.execute("UPDATE orders SET price_usd = -5 WHERE order_id = 1").fetchall()
    assert agent(cfg, week(1)) == 2
    assert "⚠️ *Data is incomplete or inconsistent*" in slack[0] and "Negative amounts: 1" in slack[0]
    assert "Jan 1, 2024 (orders $-5.00, items $2,000.00)" in slack[0]


def test_retries_then_success(cfg, slack):
    slack.responses = [requests.Timeout("x"), FakeResponse(503), FakeResponse(429, {"Retry-After": "7"})]
    post("hi", cfg)
    assert slack == ["hi"]
    assert len(slack.calls) == 4 and {timeout for _, timeout in slack.calls} == {10}
    assert slack.sleeps == [1, 2, 7]


@pytest.mark.parametrize(
    ("responses", "calls"),
    [([requests.ConnectionError("https://hooks.slack.test/services/SECRET")] * 4, 4), ([FakeResponse(404)], 1)],
)
def test_errors_do_not_leak_webhook(cfg, slack, responses, calls):
    slack.responses = list(responses)
    with pytest.raises(SlackError) as caught:
        post("hi", cfg)
    assert len(slack.calls) == calls
    assert "SECRET" not in str(caught.value)


def test_missing_webhook_is_reported(cfg, slack, monkeypatch, capsys):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "")
    fill(cfg, 2000, 2000, 2000, 2000, 1000)
    assert agent(cfg, week(5)) == 3
    assert "SLACK_WEBHOOK_URL" in capsys.readouterr().out and log(cfg) == []


def test_replay_shows_episode_without_touching_real_log(cfg, slack, capsys):
    fill(cfg, 2000, 2000, 2000, 2000, 1000, 1000)
    agent(cfg, week(5))
    sent = log(cfg)
    config = str(cfg.database.parent / "config.yaml")
    assert backtest_main(["--config", config, "--as-of", str(week(6)), "--messages-from", str(week(4))]) == 0
    out = capsys.readouterr().out
    assert out.count("GROSS revenue dropped") == 1 and out.count("Drop continues (week 2)") == 1
    assert log(cfg) == sent and len(slack) == 1


def test_week_range_shows_both_years_when_they_differ():
    assert _week(date(2015, 2, 23), date(2015, 3, 1)) == "Feb 23 – Mar 1, 2015"
    assert _week(date(2014, 12, 29), date(2015, 1, 4)) == "Dec 29, 2014 – Jan 4, 2015"
