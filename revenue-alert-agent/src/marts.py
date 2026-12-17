"""Інкрементальне оновлення вітрин. Які дні перераховувати і як, визначають файли в sql/."""

from datetime import date

import duckdb

from src.config import Config
from src.db import read_sql, run


def mark_affected_days(con: duckdb.DuckDBPyConnection, cfg: Config, table: str) -> None:
    """Запам'ятовує дні замовлень, які зачіпає файл (рядки в incoming). Для решти таблиць нічого не робить."""
    name = f"affected_days/{table}.sql"
    if (cfg.sql / name).exists():
        run(con, read_sql(cfg, name))


def refresh_marts(con: duckdb.DuckDBPyConnection, cfg: Config, as_of: date) -> int:
    """Перераховує останні дні та дні з нових файлів. Повертає кількість перерахованих днів."""
    con.begin()
    try:
        run(con, read_sql(cfg, "mart_days_to_refresh.sql"), {"as_of": as_of, "refresh_days": cfg.refresh_days})
        days = run(con, "SELECT count(DISTINCT day) FROM mart_dirty_days")[0][0]
        run(con, read_sql(cfg, "mart_refresh.sql"))
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return days
