import re
import shutil
from datetime import date, timedelta

import pytest

from src.config import PROJECT_ROOT, load_config
from src.db import connect, run
from src.main import main
from src.quality import check_quality

AS_OF = date(2024, 1, 3)


@pytest.fixture
def cfg(tmp_path):
    """Копія без обмежень у схемі: інакше база сама не пустила б дублікати й NULL, і перевіряти було б нічого."""
    shutil.copy(PROJECT_ROOT / "config.example.yaml", tmp_path / "config.yaml")
    shutil.copytree(PROJECT_ROOT / "sql", tmp_path / "sql")
    (tmp_path / "data" / "inbox").mkdir(parents=True)
    schema = tmp_path / "sql" / "schema.sql"
    schema.write_text(re.sub(r" PRIMARY KEY(?=,)| NOT NULL", "", schema.read_text(encoding="utf-8")), encoding="utf-8")
    return load_config(tmp_path / "config.yaml")


@pytest.fixture
def con(cfg):
    """Чисті дані: по одному замовленню з позицією на 1, 2 та 3 січня."""
    connection = connect(cfg)
    for day in (1, 2, 3):
        add_order(connection, day, f"2024-01-0{day} 10:00:00")
    yield connection
    connection.close()


def add_order(con, order_id, ts, price=50, items_price=None):
    run(con, "INSERT INTO orders VALUES (?, ?, 1, 1, 1, 1, ?, 10)", [order_id, ts, price])
    items_price = price if items_price is None else items_price
    run(con, "INSERT INTO order_items VALUES (?, ?, ?, 1, true, ?, 10)", [order_id, ts, order_id, items_price])


def result(con, cfg, name, as_of=AS_OF):
    report = check_quality(con, cfg, as_of)
    status, value = next((s, v) for n, s, v, _ in report.checks if n == name)
    return report.status, status, value


def test_clean_data_is_ok(cfg, con):
    report = check_quality(con, cfg, AS_OF)
    assert report.status == "OK"
    assert not report.blocks_metrics
    assert [c[1] for c in report.checks] == ["OK"] * 8


@pytest.mark.parametrize(
    ("sql", "check"),
    [
        ("INSERT INTO products VALUES (1, '2024-01-01', 'a'), (1, '2024-01-01', 'b')", "pk_unique"),
        ("INSERT INTO website_sessions (website_session_id, created_at) VALUES (1, '2024-01-01')", "null_keys"),
        ("INSERT INTO products VALUES (NULL, '2024-01-01', 'a')", "null_keys"),
        ("INSERT INTO order_item_refunds VALUES (1, '2024-01-02', 1, 1, -5)", "negative_amounts"),
        ("INSERT INTO order_items VALUES (9, '2024-01-02', 99, 1, true, 0, 0)", "items_without_order"),
        ("UPDATE order_items SET price_usd = 49.99 WHERE order_id = 2", "daily_totals_match"),
    ],
)
def test_broken_data_fails(cfg, con, sql, check):
    run(con, sql)
    overall, status, value = result(con, cfg, check)
    assert (overall, status) == ("FAIL", "FAIL")
    assert value >= 1


def test_totals_are_compared_per_day_not_overall(cfg, con):
    add_order(con, 4, "2024-01-01 12:00:00", price=50, items_price=40)
    add_order(con, 5, "2024-01-02 12:00:00", price=50, items_price=60)
    assert result(con, cfg, "daily_totals_match") == ("FAIL", "FAIL", 2)


@pytest.mark.parametrize(
    ("as_of", "status"),
    # Останнє замовлення 3 січня о 10:00; відлік до початку дня as-of: 14 год і 38 год.
    [(date(2024, 1, 4), "OK"), (date(2024, 1, 5), "STALE"), (date(2024, 1, 2), "OK")],
)
def test_freshness_by_as_of(cfg, con, as_of, status):
    assert result(con, cfg, "freshness", as_of)[:2] == (status, status)


def test_sessions_without_orders_make_default_run_stale(cfg, con):
    run(con, "INSERT INTO website_sessions (website_session_id, created_at, user_id) VALUES (1, '2024-01-04 21:00:00', 1)")
    assert result(con, cfg, "freshness") == ("OK", "OK", 35)
    run(con, "INSERT INTO website_sessions (website_session_id, created_at, user_id) VALUES (2, '2024-01-04 23:00:00', 1)")
    assert result(con, cfg, "freshness") == ("STALE", "STALE", 37)


def test_no_orders_is_stale(cfg, con):
    run(con, "UPDATE orders SET created_at = NULL")
    assert result(con, cfg, "freshness")[1] == "STALE"


def test_zero_order_day_is_warning(cfg, con):
    add_order(con, 6, "2024-01-06 10:00:00")
    assert result(con, cfg, "zero_order_days", date(2024, 1, 6)) == ("WARN", "WARN", 2)


@pytest.mark.parametrize(("as_of", "value"), [(date(2024, 3, 4), 1), (date(2024, 3, 5), 0)])
def test_old_zero_order_days_are_ignored(cfg, con, as_of, value):
    """Єдина прогалина 4 січня: 60 днів до 4 березня ще у вікні, на день пізніше вже ні."""
    start = date(2024, 1, 5)
    for n in range((as_of - start).days + 1):
        add_order(con, 100 + n, f"{start + timedelta(days=n)} 10:00:00")
    assert result(con, cfg, "zero_order_days", as_of) == ("WARN" if value else "OK", "WARN" if value else "OK", value)


def test_orphan_refund_is_only_counted(cfg, con):
    run(con, "INSERT INTO order_item_refunds VALUES (1, '2024-01-02', 777, 777, 5)")
    assert result(con, cfg, "orphan_refunds") == ("OK", "OK", 1)


def test_fail_outranks_stale_and_warn(cfg, con):
    add_order(con, 6, "2024-01-06 10:00:00", price=50, items_price=1)
    report = check_quality(con, cfg, date(2024, 1, 20))
    assert {c[1] for c in report.checks} == {"OK", "WARN", "STALE", "FAIL"}
    assert report.status == "FAIL"


@pytest.mark.parametrize(
    ("as_of", "break_sql", "code"),
    [
        ("2024-01-03", None, 0),
        ("2024-01-09", None, 2),
        ("2024-01-03", "UPDATE orders SET price_usd = -1 WHERE order_id = 1", 2),
    ],
    ids=["ok", "stale", "fail"],
)
def test_revenue_check_runs_only_on_good_data(cfg, con, capsys, monkeypatch, as_of, break_sql, code):
    if break_sql:
        run(con, break_sql)
    con.close()
    calls = []
    monkeypatch.setattr("src.main.check_weeks", lambda *a: calls.append(a) or [])
    assert main(["--config", str(cfg.database.parent / "config.yaml"), "--as-of", as_of]) == code
    assert len(calls) == (1 if code == 0 else 0)
    assert ("не запущено" in capsys.readouterr().out) == (code == 2)
