import re
import shutil
from datetime import date

import duckdb
import pytest

from src.config import PROJECT_ROOT, load_config
from src.db import connect, resolve_as_of, run
from src.ingest import ingest_inbox, match_table
from src.main import main

HEADER = "order_id,created_at,website_session_id,user_id,primary_product_id,items_purchased,price_usd,cogs_usd\n"


def order(order_id, created_at="2024-01-01 10:00:00", price="49.99"):
    return f"{order_id},{created_at},20,52,1,1,{price},19.49\n"


@pytest.fixture
def cfg(tmp_path):
    """Ізольована копія проєкту: робоча база не зачіпається."""
    shutil.copy(PROJECT_ROOT / "config.example.yaml", tmp_path / "config.yaml")
    shutil.copytree(PROJECT_ROOT / "sql", tmp_path / "sql")
    (tmp_path / "data" / "inbox").mkdir(parents=True)
    return load_config(tmp_path / "config.yaml")


@pytest.fixture
def con(cfg):
    connection = connect(cfg)
    yield connection
    connection.close()


def drop(cfg, name, text):
    (cfg.inbox / name).write_text(text, encoding="utf-8")


def orders(con):
    return con.execute("SELECT order_id, price_usd::VARCHAR FROM orders ORDER BY 1").fetchall()


def conflicts(con):
    return run(
        con,
        "SELECT file_name, table_name, file_row, row_key, column_name, old_value, new_value "
        "FROM ingest_conflicts ORDER BY ALL",
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("orders_2024.csv", "orders"),
        ("orders.csv", "orders"),
        ("order_items.csv", "order_items"),
        ("order_item_refunds.csv", "order_item_refunds"),
        ("order_items_full.csv", "order_items"),
        ("order_item_refunds_1.csv", "order_item_refunds"),
        ("website_sessions_x.csv", "website_sessions"),
        ("website_pageviews_x.csv", "website_pageviews"),
        ("products_x.csv", "products"),
        ("customers_x.csv", None),
        ("ordersfoo.csv", None),
    ],
)
def test_match_table(cfg, name, expected):
    assert match_table(name, cfg.tables) == expected


def test_all_tables_load(cfg, con):
    ts = "2024-01-01 10:00:00"
    drop(cfg, "products_a.csv", f"product_id,created_at,product_name\n1,{ts},Bear\n")
    drop(
        cfg,
        "website_sessions_a.csv",
        "website_session_id,created_at,user_id,is_repeat_session,utm_source,utm_campaign,"
        f"utm_content,device_type,http_referer\n1,{ts},1,0,NULL,,g_ad_1,mobile,\n",
    )
    drop(
        cfg,
        "website_pageviews_a.csv",
        f"website_pageview_id,created_at,website_session_id,pageview_url\n1,{ts},1,/home\n",
    )
    drop(cfg, "orders_a.csv", HEADER + order(1))
    drop(
        cfg,
        "order_items_a.csv",
        f"order_item_id,created_at,order_id,product_id,is_primary_item,price_usd,cogs_usd\n1,{ts},1,1,1,49.99,19.49\n",
    )
    drop(
        cfg,
        "order_item_refunds_a.csv",
        f"order_item_refund_id,created_at,order_item_id,order_id,refund_amount_usd\n1,{ts},1,1,49.99\n",
    )
    results = ingest_inbox(con, cfg)
    assert [r.error for r in results] == [None] * 6
    for table in cfg.tables:
        assert run(con, f"SELECT count(*) FROM {table}") == [(1,)]
    assert run(con, "SELECT utm_source, utm_campaign FROM website_sessions") == [(None, None)]


def test_overlapping_exports_append_and_log_conflicts(cfg, con):
    drop(cfg, "orders_1.csv", HEADER + order(1) + order(2))
    ingest_inbox(con, cfg)
    drop(cfg, "orders_2.csv", HEADER + order(2, price="10.00") + order(3))
    (result,) = ingest_inbox(con, cfg)
    assert (result.rows_in_file, result.rows_inserted, result.conflicts) == (2, 1, 1)
    assert orders(con) == [(1, "49.99"), (2, "49.99"), (3, "49.99")]
    assert conflicts(con) == [("orders_2.csv", "orders", 1, 2, "price_usd", "49.99", "10.00")]


def test_identical_and_reformatted_rows_are_not_conflicts(cfg, con):
    drop(cfg, "orders_1.csv", HEADER + order(1, price="50.00"))
    drop(cfg, "orders_2.csv", HEADER + order(1, price="50") + order(1, price="50.0"))
    assert [r.conflicts for r in ingest_inbox(con, cfg)] == [0, 0]
    assert conflicts(con) == []


def test_conflict_with_null_and_several_columns_is_one_row(cfg, con):
    drop(cfg, "orders_1.csv", HEADER + "1,2024-01-01 10:00:00,,52,1,1,49.99,19.49\n")
    drop(cfg, "orders_2.csv", HEADER + "1,2024-01-02 10:00:00,20,52,1,1,49.99,19.49\n")
    assert [r.conflicts for r in ingest_inbox(con, cfg)] == [0, 1]
    assert [row[4:] for row in conflicts(con)] == [
        ("created_at", "2024-01-01 10:00:00", "2024-01-02 10:00:00"),
        ("website_session_id", None, "20"),
    ]


def test_rerun_with_same_files_changes_nothing(cfg, con):
    old = HEADER + order(1, price="49.99")
    drop(cfg, "orders_1.csv", old)
    ingest_inbox(con, cfg)
    drop(cfg, "orders_2.csv", HEADER + order(1, price="10.00"))
    ingest_inbox(con, cfg)

    drop(cfg, "orders_3_copy.csv", old)
    (result,) = ingest_inbox(con, cfg)
    assert result.status == "duplicate"
    assert orders(con) == [(1, "49.99")] and len(conflicts(con)) == 1
    assert run(con, "SELECT count(*) FROM ingest_log") == [(2,)]
    assert list(cfg.inbox.iterdir()) == []


def test_duplicate_key_inside_file_first_row_wins(cfg, con):
    drop(cfg, "orders_1.csv", HEADER + order(1, price="1.00") + order(1, price="2.00"))
    (result,) = ingest_inbox(con, cfg)
    assert orders(con) == [(1, "1.00")] and result.conflicts == 1


def test_archive_keeps_both_files_with_same_name(cfg, con):
    for price in ("1.00", "2.00"):
        drop(cfg, "orders_daily.csv", HEADER + order(1, price=price))
        ingest_inbox(con, cfg)
    assert len(list(cfg.archive.glob("orders_daily*.csv"))) == 2


@pytest.mark.parametrize(
    "bad",
    [
        HEADER + order(2) + order(3, price="abc"),
        "order_id,created_at\n2,2024-01-01\n",
        "",
    ],
    ids=["bad-value", "missing-columns", "empty-file"],
)
def test_bad_file_is_rolled_back_and_moved_to_failed(cfg, con, bad):
    drop(cfg, "orders_a_bad.csv", bad)
    drop(cfg, "orders_b_good.csv", HEADER + order(1))
    statuses = [r.status for r in ingest_inbox(con, cfg)]
    assert statuses == ["failed", "loaded"]
    assert orders(con) == [(1, "49.99")]
    assert list(cfg.inbox.iterdir()) == []
    assert [p.name for p in cfg.failed.iterdir()] == ["orders_a_bad.csv"]
    assert [p.name for p in cfg.archive.iterdir()] == ["orders_b_good.csv"]


def test_busy_file_stays_in_inbox_for_retry(cfg, con, monkeypatch):
    drop(cfg, "orders_1.csv", HEADER + order(1))

    def busy(path):
        raise PermissionError("Доступ заборонено")

    with monkeypatch.context() as patch:
        patch.setattr("src.ingest._file_hash", busy)
        (result,) = ingest_inbox(con, cfg)
    assert result.status == "failed" and "will retry" in result.error and "Доступ" not in result.error
    assert [r.status for r in ingest_inbox(con, cfg)] == ["loaded"]


def test_new_column_is_reported_and_ignored(cfg, con):
    lines = (HEADER + order(1)).splitlines()
    drop(cfg, "orders_1.csv", f"{lines[0]},Coupon\n{lines[1]},X\n")
    (result,) = ingest_inbox(con, cfg)
    assert (result.status, result.new_columns, orders(con)) == ("loaded", ("coupon",), [(1, "49.99")])


def test_as_of_defaults_to_last_order(cfg, con):
    with pytest.raises(RuntimeError):
        resolve_as_of(con, cfg)
    drop(cfg, "orders_1.csv", HEADER + order(1, "2015-03-19 05:38:31") + order(2, "2014-01-01 00:00:00"))
    ingest_inbox(con, cfg)
    assert resolve_as_of(con, cfg) == date(2015, 3, 19)
    assert resolve_as_of(con, cfg, date(2014, 6, 1)) == date(2014, 6, 1)


def test_cli_database_survives_between_runs(cfg, capsys):
    config = ["--config", str(cfg.database.parent / "config.yaml")]
    drop(cfg, "orders_1.csv", HEADER + order(1))
    drop(
        cfg,
        "order_items_1.csv",
        "order_item_id,created_at,order_id,product_id,is_primary_item,price_usd,cogs_usd\n"
        "1,2024-01-01 10:00:00,1,1,1,49.99,19.49\n",
    )
    assert main(config) == 0
    assert main(config) == 0
    out = capsys.readouterr().out
    assert "as-of: 2024-01-01" in out
    assert "orders                    1            1          1  2024-01-01 10:00:00" in out
    with duckdb.connect(str(cfg.database)) as con:
        assert len(orders(con)) == 1


def test_no_destructive_sql_or_system_date():
    """Правила CLAUDE.md: сирі таблиці не видаляються, системна дата не використовується."""
    forbidden = re.compile(
        r"\bDROP\s+TABLE\b|\bTRUNCATE\b|\bDELETE\s+FROM\s+(?!mart_)|\bCREATE\s+OR\s+REPLACE\s+TABLE\b"
        r"|\bcurrent_date\b|\bnow\(\)|\btoday\(\)",
        re.IGNORECASE,
    )
    files = [*(PROJECT_ROOT / "sql").rglob("*.sql"), *(PROJECT_ROOT / "src").rglob("*.py")]
    assert files
    for path in files:
        text = path.read_text(encoding="utf-8")
        if path.name == "schedule.py":
            # Виняток власника: у production --as-of = сьогодні. Решта дат тут лише для назв логів і розкладу.
            assert text.count("date.today()") == 2
            text = text.replace("date.today()", "").replace("datetime.now()", "")
        assert not forbidden.search(text), path.name
