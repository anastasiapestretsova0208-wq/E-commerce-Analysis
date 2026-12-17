"""Повний шлях CSV -> ingest -> вітрини: порції з дублікатами дають те саме, що одне завантаження з нуля."""

import random
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from src.db import connect, run
from src.ingest import ingest_inbox
from src.marts import refresh_marts
from test_schedule import HEADERS
from test_slack import cfg  # noqa: F401

START = datetime(2024, 1, 1)
DAYS = 70
LATE = {"website_sessions": 30, "orders": 5, "order_items": 5}  # стільки рядків прийде аж наприкінці
TAIL = 42  # щоб дочекатися найпізніших повернень


def history(rng):
    """Рядки всіх таблиць із датою створення, як у справжніх CSV: [(дата, рядок)]."""
    data = {name: [] for name in HEADERS}
    data["products"] = [(START, f"{n},{START},Toy {n}") for n in (1, 2, 3)]
    item_id = refund_id = 0
    for n in range(1, 601):
        ts = START + timedelta(minutes=rng.randrange(DAYS * 24 * 60))
        channel = rng.choice(["gsearch,nonbrand,g_ad_1,desktop", "bsearch,brand,b_ad_1,mobile", ",,,desktop"])
        data["website_sessions"].append((ts, f"{n},{ts},{n},0,{channel},"))
        data["website_pageviews"].append((ts, f"{n},{ts},{n},/home"))
        if n % 2:
            continue
        items = rng.sample([(1, "49.99"), (2, "59.99"), (3, "45.99")], rng.choice([1, 1, 2]))
        total = sum(float(price) for _, price in items)
        data["orders"].append((ts, f"{n},{ts},{n},{n},{items[0][0]},{len(items)},{total:.2f},10"))
        for position, (product, price) in enumerate(items):
            item_id += 1
            data["order_items"].append((ts, f"{item_id},{ts},{n},{product},{int(position == 0)},{price},10"))
            if rng.random() < 0.15:
                refund_id += 1
                back = ts + timedelta(days=rng.choice([2, 9, 16, 40]))  # 40 днів: поза вікном refresh_days
                data["order_item_refunds"].append((back, f"{refund_id},{back},{item_id},{n},{price}"))
    return data


def project(base, name):
    folder = base.database.parent / name
    (folder / "inbox").mkdir(parents=True)
    return replace(
        base,
        database=folder / "db.duckdb",
        inbox=folder / "inbox",
        archive=folder / "archive",
        failed=folder / "failed",
    )


def write(target, table, tag, rows):
    text = "\n".join([HEADERS[table], *(line for _, line in rows)]) + "\n"
    (target.inbox / f"{table}_{tag}.csv").write_text(text, encoding="utf-8")


def load(target, con, as_of):
    results = ingest_inbox(con, target)
    assert {r.status for r in results} <= {"loaded", "duplicate"}, results
    assert sum(r.conflicts for r in results) == 0
    refresh_marts(con, target, as_of.date())
    return {r.status for r in results}


def contents(con, target):
    tables = (*target.tables, "mart_daily_revenue")
    return {table: run(con, f"SELECT * FROM {table} ORDER BY ALL") for table in tables}


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_sliced_files_with_duplicates_equal_one_full_load(cfg, seed):  # noqa: F811
    rng = random.Random(seed)
    data = history(rng)
    end = START + timedelta(days=DAYS + TAIL)

    full = project(cfg, "full")
    con = connect(full)
    for table, rows in data.items():
        write(full, table, "all", rows)
    load(full, con, end)
    expected = contents(con, full)
    con.close()
    assert len(expected["orders"]) == 300 and expected["order_item_refunds"] and expected["mart_daily_revenue"]

    sliced = project(cfg, "sliced")
    late = {table: rng.sample(data[table], count) for table, count in LATE.items()}
    statuses = set()
    con = connect(sliced)
    step = 6
    for first in range(0, DAYS + TAIL, step):
        day = START + timedelta(days=first + step)
        for table, rows in data.items():
            # Вікно захоплює 4 попередні дні, тож сусідні файли перекриваються; частина рядків повторена у самому файлі.
            part = [row for row in rows if START + timedelta(days=first - 4) <= row[0] < day]
            part = [row for row in part if row not in late.get(table, ())]
            part += rng.sample(part, len(part) // 5)
            rng.shuffle(part)
            if part:
                write(sliced, table, f"{first:03}", part)
                write(sliced, table, f"{first:03}_copy", part)  # той самий файл під іншою назвою
        statuses |= load(sliced, con, day)
    # Запізнілі рядки лежать далеко за вікном refresh_days: оновити їхні дні може лише sql/affected_days.
    for table, rows in late.items():
        write(sliced, table, "late", rows)
    load(sliced, con, end)
    actual = contents(con, sliced)
    con.close()

    assert statuses == {"loaded", "duplicate"}
    for table, rows in expected.items():
        assert actual[table] == rows, table
