"""Підключення до DuckDB та виконання .sql-файлів."""

from datetime import date

import duckdb

from src.config import Config


def read_sql(cfg: Config, name: str) -> str:
    return (cfg.sql / name).read_text(encoding="utf-8")


def run(con: duckdb.DuckDBPyConnection, sql: str, params: list | dict | None = None) -> list[tuple]:
    """Виконує запит і вичитує результат повністю: DuckDB 2.x не починає новий запит, доки попередній не завершено."""
    return con.execute(sql, params).fetchall()


def connect(cfg: Config) -> duckdb.DuckDBPyConnection:
    """Відкриває постійну базу і створює відсутні таблиці та представлення."""
    con = duckdb.connect(str(cfg.database))
    run(con, read_sql(cfg, "schema.sql"))
    run(con, read_sql(cfg, "marts.sql"))
    return con


def resolve_as_of(con: duckdb.DuckDBPyConnection, cfg: Config, override: date | None = None) -> date:
    """«Сьогодні»: явний --as-of або дата останнього замовлення. Системна дата не використовується."""
    if override is not None:
        return override
    as_of = run(con, read_sql(cfg, "as_of.sql"))[0][0]
    if as_of is None:
        raise RuntimeError("У базі немає замовлень: покладіть orders_*.csv у inbox або задайте --as-of")
    return as_of
