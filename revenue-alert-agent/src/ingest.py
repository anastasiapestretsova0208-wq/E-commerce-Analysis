"""Інкрементальне ідемпотентне завантаження: inbox -> DuckDB -> archive (або failed, якщо файл хибний).

Причини помилок англійською: вони йдуть і в Slack.
"""

import contextlib
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

import duckdb
import pandas as pd

from src.config import Config
from src.db import run
from src.marts import mark_affected_days


@dataclass(frozen=True)
class FileResult:
    file: str
    status: str  # loaded | duplicate | failed
    table: str | None = None
    rows_in_file: int = 0
    rows_inserted: int = 0
    conflicts: int = 0
    new_columns: tuple[str, ...] = ()
    error: str | None = None


def match_table(file_name: str, tables: tuple[str, ...]) -> str | None:
    """orders.csv або orders_2024.csv -> orders. Найдовший префікс має пріоритет."""
    stem = Path(file_name).stem.lower()
    matches = [t for t in tables if stem == t or stem.startswith(f"{t}_")]
    return max(matches, key=len, default=None)


def ingest_inbox(con: duckdb.DuckDBPyConnection, cfg: Config) -> list[FileResult]:
    """Обробляє всі CSV з inbox за алфавітом. Помилка в одному файлі не зупиняє решту."""
    cfg.archive.mkdir(parents=True, exist_ok=True)
    cfg.failed.mkdir(parents=True, exist_ok=True)
    files = sorted(p for p in cfg.inbox.iterdir() if p.is_file() and p.suffix.lower() == ".csv")
    return [_process_file(con, cfg, path) for path in files]


def _process_file(con: duckdb.DuckDBPyConnection, cfg: Config, path: Path) -> FileResult:
    table = match_table(path.name, cfg.tables)
    sha256 = ""
    try:
        sha256 = _file_hash(path)
        if table is None:
            raise ValueError("file name does not match any table")
        known = run(con, "SELECT 1 FROM ingest_log WHERE file_sha256 = ?", [sha256])
        if known:
            result = FileResult(path.name, "duplicate", table)
        else:
            result = _load_file(con, cfg, path, table, sha256)
    except (OSError, duckdb.OperationalError) as exc:
        # Файл ще копіюється, зайнятий, бракує місця на диску: сам файл не винен, тож лишається в inbox.
        error = f"file or database is not accessible ({type(exc).__name__}), will retry on the next run"
        return FileResult(path.name, "failed", table, error=error)
    except (duckdb.Error, ValueError) as exc:
        result = FileResult(path.name, "failed", table, error=_reason(exc))
    # Переносимо лише після COMMIT або ROLLBACK. Якщо перенесення зірветься, файл лишиться в inbox:
    # завантажений наступний запуск упізнає за хешем і просто заархівує.
    with contextlib.suppress(OSError):
        _move(path, cfg.failed if result.status == "failed" else cfg.archive, sha256)
    return result


def _reason(exc: Exception) -> str:
    lines = str(exc).strip().splitlines()
    return lines[0][:200] if lines else type(exc).__name__


def _file_hash(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _load_file(con: duckdb.DuckDBPyConnection, cfg: Config, path: Path, table: str, sha256: str) -> FileResult:
    columns = run(
        con,
        "SELECT column_name, data_type FROM duckdb_columns() "
        "WHERE table_name = ? AND schema_name = 'main' ORDER BY column_index",
        [table],
    )
    key = run(
        con,
        "SELECT constraint_column_names[1] FROM duckdb_constraints() "
        "WHERE table_name = ? AND constraint_type = 'PRIMARY KEY'",
        [table],
    )[0][0]

    # Усе читаємо як текст; типи приводить DuckDB, тож некоректне значення дає явну помилку.
    df = pd.read_csv(path, dtype=str, encoding="utf-8-sig", keep_default_na=False, na_values=["", "NULL"])
    if not isinstance(df.index, pd.RangeIndex):
        raise ValueError("rows have more fields than the header")
    df.columns = [str(c).strip().lower() for c in df.columns]
    missing = [name for name, _ in columns if name not in df.columns]
    if missing:
        raise ValueError(f"missing columns: {', '.join(missing)}")
    names = [name for name, _ in columns]
    new_columns = tuple(name for name in df.columns if name not in names)
    df = df[names].assign(_row=range(len(df)))

    typed = f"(SELECT {', '.join(f'CAST({name} AS {dtype}) AS {name}' for name, dtype in columns)}, _row FROM incoming)"
    # Перше значення ключа лишається назавжди, і в базі, і всередині одного файла.
    insert_sql = f"""
        INSERT INTO {table} ({', '.join(names)})
        SELECT {', '.join(names)}
        FROM {typed}
        QUALIFY row_number() OVER (PARTITION BY {key} ORDER BY _row) = 1
        ON CONFLICT ({key}) DO NOTHING
    """
    values = [name for name in names if name != key]
    pairs = ", ".join(
        f"{{'name': '{name}', 'old': CAST(t.{name} AS VARCHAR), 'new': CAST(i.{name} AS VARCHAR)}}" for name in values
    )
    conflicts_sql = f"""
        INSERT INTO ingest_conflicts
            (file_sha256, file_name, table_name, file_row, row_key, column_name, old_value, new_value)
        SELECT ?, ?, ?, _row + 1, row_key, d.name, d.old, d.new
        FROM (
            SELECT i._row, i.{key} AS row_key, unnest([{pairs}]) AS d
            FROM {typed} i
            JOIN {table} t ON t.{key} = i.{key}
            WHERE {' OR '.join(f't.{name} IS DISTINCT FROM i.{name}' for name in values)}
        )
        WHERE d.old IS DISTINCT FROM d.new
    """
    con.register("incoming", df)
    con.begin()
    try:
        before = _count(con, table)
        run(con, insert_sql)
        mark_affected_days(con, cfg, table)
        inserted = _count(con, table) - before
        run(con, conflicts_sql, [sha256, path.name, table])
        conflicts = run(con, "SELECT count(DISTINCT file_row) FROM ingest_conflicts WHERE file_sha256 = ?", [sha256])[0][0]
        run(
            con,
            "INSERT INTO ingest_log (file_sha256, file_name, table_name, rows_in_file, rows_inserted) "
            "VALUES (?, ?, ?, ?, ?)",
            [sha256, path.name, table, len(df), inserted],
        )
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.unregister("incoming")
    return FileResult(path.name, "loaded", table, len(df), inserted, conflicts, new_columns)


def _count(con: duckdb.DuckDBPyConnection, table: str) -> int:
    return run(con, f"SELECT count(*) FROM {table}")[0][0]


def _move(path: Path, folder: Path, sha256: str) -> None:
    """Переносить файл; інший вміст з такою ж назвою в папці не перезаписується."""
    target = folder / path.name
    if target.exists():
        target = folder / f"{path.stem}__{sha256[:12]}{path.suffix}"
    os.replace(path, target)
