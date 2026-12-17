import shutil
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest
import yaml

from src.alerts import check_weeks, find_drivers, find_missing_days, format_check
from src.backtest import backtest, format_backtest
from src.config import PROJECT_ROOT, load_config
from src.db import connect, run
from src.ingest import ingest_inbox
from src.marts import refresh_marts

MONDAY = date(2024, 1, 1)
ORDERS = "order_id,created_at,website_session_id,user_id,primary_product_id,items_purchased,price_usd,cogs_usd\n"
ITEMS = "order_item_id,created_at,order_id,product_id,is_primary_item,price_usd,cogs_usd\n"
REFUNDS = "order_item_refund_id,created_at,order_item_id,order_id,refund_amount_usd\n"


def week(n):
    return MONDAY + timedelta(weeks=n)


@pytest.fixture
def cfg(tmp_path):
    shutil.copy(PROJECT_ROOT / "config.example.yaml", tmp_path / "config.yaml")
    shutil.copytree(PROJECT_ROOT / "sql", tmp_path / "sql")
    (tmp_path / "data" / "inbox").mkdir(parents=True)
    return load_config(tmp_path / "config.yaml")


@pytest.fixture
def con(cfg):
    """Продукти 1 і 2, сесія 1 = google/brand/desktop, сесія 2 = без utm, mobile."""
    connection = connect(cfg)
    run(connection, "INSERT INTO products VALUES (1, '2024-01-01', 'Bear'), (2, '2024-01-01', 'Panda')")
    run(
        connection,
        "INSERT INTO website_sessions VALUES (1, '2024-01-01', 1, false, 'google', 'brand', 'a', 'desktop', NULL), "
        "(2, '2024-01-01', 2, false, NULL, NULL, NULL, 'mobile', NULL)",
    )
    # Сесія щодня: день без замовлень не пропущений.
    run(
        connection,
        "INSERT INTO website_sessions SELECT 1000 + n, DATE '2024-01-01' + CAST(n AS INTEGER), 3, false, "
        "NULL, NULL, NULL, 'mobile', NULL FROM range(120) t(n)",
    )
    yield connection
    connection.close()


def sell(con, day, usd, product=1, session=1):
    """Одне замовлення з однією позицією; order_id = order_item_id."""
    order_id = run(con, "SELECT coalesce(max(order_id), 0) + 1 FROM orders")[0][0]
    ts = f"{day} 12:00:00"
    run(con, "INSERT INTO orders VALUES (?, ?, ?, 1, ?, 1, ?, 1)", [order_id, ts, session, product, usd])
    run(con, "INSERT INTO order_items VALUES (?, ?, ?, ?, true, ?, 1)", [order_id, ts, order_id, product, usd])
    return order_id


def refund(con, item_id, day, usd):
    run(
        con,
        "INSERT INTO order_item_refunds SELECT coalesce(max(order_item_refund_id), 0) + 1, CAST(? AS TIMESTAMP), ?, ?, ? "
        "FROM order_item_refunds",
        [f"{day} 12:00:00", item_id, item_id, usd],
    )


def checks(con, cfg, as_of):
    refresh_marts(con, cfg, as_of)
    return {c.metric: c for c in check_weeks(con, cfg, as_of)}


def weeks_of_sales(con, *amounts):
    ids = [sell(con, week(n), usd) for n, usd in enumerate(amounts)]
    sell(con, week(len(amounts)), 1)  # початок наступного тижня: попередній завантажено повністю
    return ids


def test_config_holds_business_parameters(cfg):
    assert (cfg.grain, cfg.threshold_pct, cfg.baseline) == ("week", 10, "rolling_avg_4")
    assert (cfg.min_baseline_revenue, cfg.refund_maturity_days, cfg.refresh_days) == (1000, 16, 21)


def test_local_config_has_the_same_keys_as_the_example():
    local = PROJECT_ROOT / "config.yaml"
    if not local.exists():
        pytest.skip("config.yaml ще не створено")
    ours, example = (yaml.safe_load(p.read_text(encoding="utf-8")) for p in (local, PROJECT_ROOT / "config.example.yaml"))
    assert {k: set(v) for k, v in ours.items() if isinstance(v, dict)} == {
        k: set(v) for k, v in example.items() if isinstance(v, dict)
    }
    assert load_config(local).threshold_pct == load_config(PROJECT_ROOT / "config.example.yaml").threshold_pct


@pytest.mark.parametrize(("key", "bad"), [("grain: week", "grain: day"), ("baseline: rolling_avg_4", "baseline: median")])
def test_unknown_config_values_are_rejected(cfg, key, bad):
    path = cfg.database.parent / "config.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace(key, bad), encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(path)


@pytest.mark.parametrize(("usd", "status"), [(1000, "ok"), (900.01, "ok"), (900, "alert"), (500, "alert")])
def test_gross_threshold_against_rolling_average(cfg, con, usd, status):
    weeks_of_sales(con, 800, 1200, 900, 1100, usd)  # середнє 1000
    gross = checks(con, cfg, week(5))["GROSS"]
    assert (gross.week_start, gross.status, gross.baseline_usd) == (week(4), status, Decimal("1000.00"))


def test_only_full_weeks_are_checked(cfg, con):
    weeks_of_sales(con, 1000, 1000, 1000, 1000, 1000, 10)
    assert checks(con, cfg, week(6) - timedelta(days=1))["GROSS"].week_start == week(4)
    assert checks(con, cfg, week(6))["GROSS"].week_start == week(5)


def test_prev_period_baseline(cfg, con):
    weeks_of_sales(con, 1000, 1000, 1000, 2000, 1500)
    assert checks(con, cfg, week(5))["GROSS"].status == "ok"
    gross = checks(con, replace(cfg, baseline="prev_period"), week(5))["GROSS"]
    assert (gross.status, gross.baseline_usd) == ("alert", Decimal("2000.00"))


def test_week_without_orders_counts_as_zero(cfg, con):
    for n in (0, 1, 2, 3, 5):
        sell(con, week(n), 2000)
    gross = checks(con, cfg, week(5))["GROSS"]
    assert (gross.week_start, gross.status, gross.revenue_usd) == (week(4), "alert", 0)
    sell(con, week(6), 1)
    assert checks(con, cfg, week(6))["GROSS"].baseline_usd == Decimal("1500.00")


@pytest.mark.parametrize(
    ("amounts", "status"),
    [((999, 999, 999, 999, 1), "baseline_too_small"), ((5000, 5000, 5000, 1), "not_enough_history")],
)
def test_no_verdict_statuses(cfg, con, amounts, status):
    weeks_of_sales(con, *amounts)
    check = checks(con, cfg, week(len(amounts)))["GROSS"]
    assert check.status == status
    assert "немає висновку" in format_check(check, cfg.baseline)


def test_unfinished_data_gives_no_verdict(cfg, con):
    for n in range(5):
        sell(con, week(n), 1000 if n < 4 else 10)
    assert checks(con, cfg, week(5))["GROSS"].status == "incomplete_data"


def without_sessions(con, *days):
    """Тестова база: робить дні без замовлень пропущеними."""
    for day in days:
        run(con, "UPDATE website_sessions SET created_at = DATE '2024-01-01' WHERE CAST(created_at AS DATE) = ?", [day])


def test_week_with_missing_day_is_not_evaluated_nor_used_in_baseline(cfg, con):
    weeks_of_sales(con, 4000, 2000, 2000, 2000, 2000, 10, 1900)
    without_sessions(con, week(5) + timedelta(days=3))
    assert checks(con, cfg, week(6))["GROSS"].status == "missing_data"
    gross = checks(con, cfg, week(7))["GROSS"]  # baseline: тижні 1–4, тиждень 5 пропущено
    assert (gross.week_start, gross.status, gross.baseline_usd) == (week(6), "ok", Decimal("2000.00"))
    assert [d.baseline_usd for d in find_drivers(con, cfg, gross)] == [Decimal("2000.00")] * 2
    statuses = {row[0]: row[1] for row in backtest(con, cfg, week(7), "rolling_avg_4")}
    assert statuses[week(5)] == "missing_data"


def test_missing_days_need_neither_orders_nor_sessions(cfg, con):
    weeks_of_sales(con, 1000, 1000)
    tuesday, wednesday = week(1) + timedelta(days=1), week(1) + timedelta(days=2)
    without_sessions(con, week(1), wednesday)  # у понеділок є замовлення, у вівторок є сесія
    assert [m.day for m in find_missing_days(con, cfg, week(2))] == [wednesday]
    assert find_missing_days(con, cfg, wednesday) == []  # день as-of ще триває
    assert tuesday not in [m.day for m in find_missing_days(con, cfg, week(2))]
    assert find_missing_days(con, replace(cfg, zero_days_lookback=3), week(2)) == []


def test_net_waits_for_refund_maturity_and_uses_order_date(cfg, con):
    ids = weeks_of_sales(con, 1000, 1000, 1000, 1000, 1000, 1000, 1000, 1000)
    refund(con, ids[4], week(6), 200)  # прийшло через 2 тижні, але зменшує тиждень замовлення
    refund(con, ids[0], week(7), 0)
    matured = week(5) + timedelta(days=16)
    assert checks(con, cfg, matured - timedelta(days=1))["NET"].week_start == week(3)
    found = checks(con, cfg, matured)
    assert (found["NET"].week_start, found["NET"].status, found["NET"].revenue_usd) == (week(4), "alert", 800)
    assert found["GROSS"].status == "ok"


def test_net_without_refund_export_gives_no_verdict(cfg, con):
    weeks_of_sales(con, *[1000] * 8)
    assert checks(con, cfg, week(8))["NET"].status == "incomplete_data"


def test_drivers_rank_by_dollar_drop(cfg, con):
    for n in range(4):
        sell(con, week(n), 1000, product=1, session=1)
        sell(con, week(n), 600, product=2, session=2)
    sell(con, week(4), 300, product=1, session=1)
    sell(con, week(4), 700, product=2, session=2)  # зріс, у список не потрапляє
    sell(con, week(5), 1)
    gross = checks(con, cfg, week(5))["GROSS"]
    drivers = find_drivers(con, cfg, gross)
    assert [(d.dimension, d.label, d.change_usd) for d in drivers] == [
        ("product", "Bear", Decimal("-700.00")),
        ("channel", "google / brand / desktop", Decimal("-700.00")),
    ]
    assert len(find_drivers(con, replace(cfg, top_n=0), gross)) == 0


def test_marts_refresh_only_recent_and_touched_days(cfg, con):
    """Вітрина після часткових файлів = повний перерахунок, але чіпаються лише потрібні дні."""
    ids = weeks_of_sales(con, *[1000] * 10)
    as_of = week(10)
    assert refresh_marts(con, cfg, as_of) == 11  # перша побудова: усі дні із замовленнями
    assert refresh_marts(con, cfg, as_of) == 3  # далі лише останні 21 день (тижні 8, 9, 10)

    # Повернення за старе замовлення і нове замовлення заднім числом.
    late = week(2) + timedelta(days=1)
    (cfg.inbox / "order_item_refunds_1.csv").write_text(REFUNDS + f"1,{week(10)},{ids[0]},{ids[0]},300\n", encoding="utf-8")
    (cfg.inbox / "orders_1.csv").write_text(ORDERS + f"900,{late},1,1,1,1,1000,1\n", encoding="utf-8")
    (cfg.inbox / "order_items_1.csv").write_text(ITEMS + f"900,{late},900,1,1,1000,1\n", encoding="utf-8")
    assert [r.status for r in ingest_inbox(con, cfg)] == ["loaded"] * 3
    assert refresh_marts(con, cfg, as_of) == 5  # 3 останні + день повернення + день нового замовлення

    snapshot = "SELECT * FROM mart_daily_revenue ORDER BY ALL"
    incremental = run(con, snapshot)
    by_day = {row[0]: row[-1] for row in incremental}
    assert by_day[week(0)] == 300 and late in by_day
    run(con, "DELETE FROM mart_daily_revenue")
    refresh_marts(con, cfg, as_of)
    assert run(con, snapshot) == incremental


def test_session_file_moves_revenue_to_its_channel(cfg, con):
    weeks_of_sales(con, *[1000] * 6)
    sell(con, week(0), 50, session=77)  # сесію ще не завантажено
    refresh_marts(con, cfg, week(6))
    channel = "SELECT utm_source, device_type FROM mart_daily_revenue WHERE gross_usd = 50"
    assert run(con, channel) == [("(none)", "(unknown)")]
    (cfg.inbox / "website_sessions_1.csv").write_text(
        "website_session_id,created_at,user_id,is_repeat_session,utm_source,utm_campaign,utm_content,device_type,http_referer\n"
        "77,2024-01-01,1,0,bing,brand,x,mobile,\n",
        encoding="utf-8",
    )
    ingest_inbox(con, cfg)
    refresh_marts(con, cfg, week(6))
    assert run(con, channel) == [("bing", "mobile")]


def test_backtest_outcomes(cfg, con):
    ids = weeks_of_sales(con, 2000, 2000, 2000, 2000, 1780, 2000, 2000, 2000, 2000, 1500)
    for n in range(4):
        refund(con, ids[n], week(2), 400)  # NET-baseline нижчий, тому падіння тижня 4 у NET зникає
    refund(con, ids[6], week(8), 1500)
    refund(con, ids[5], week(9), 0)
    rows = {row[0]: row for row in backtest(con, *_ready(con, cfg, week(10)), "rolling_avg_4")}
    assert {w: r[8] for w, r in rows.items() if r[8]} == {
        week(4): "not_confirmed",
        week(6): "net_only",
        week(9): "pending",
    }
    text = format_backtest(list(rows.values()), "rolling_avg_4", cfg)
    assert "підтверджено 0, не підтверджено 1, ще не дозріли 1; лише NET: 1" in text


def _ready(con, cfg, as_of):
    refresh_marts(con, cfg, as_of)
    return cfg, as_of
