"""Запуск перевірок якості та текст результату. Усі правила і статуси в sql/quality_checks.sql."""

from dataclasses import dataclass
from datetime import date

import duckdb

from src.config import Config
from src.db import read_sql, run

BLOCKING = ("FAIL", "STALE")


@dataclass(frozen=True)
class QualityReport:
    status: str  # OK | WARN | FAIL | STALE
    checks: list[tuple[str, str, int | None, str | None]]  # назва, статус, значення, подробиці

    @property
    def blocks_metrics(self) -> bool:
        return self.status in BLOCKING


def check_quality(con: duckdb.DuckDBPyConnection, cfg: Config, as_of: date) -> QualityReport:
    params = {
        "as_of": as_of,
        "freshness_hours": cfg.freshness_hours,
        "zero_days_lookback": cfg.zero_days_lookback,
    }
    rows = run(con, read_sql(cfg, "quality_checks.sql"), params)
    return QualityReport(status=rows[0][-1], checks=[row[:-1] for row in rows])


def format_quality(report: QualityReport) -> str:
    lines = [f"Якість даних: {report.status}"]
    for name, status, value, details in report.checks:
        # Подробиці мають сенс, лише коли є що показати.
        suffix = f"  {details}" if details and (value or status != "OK") else ""
        lines.append(f"  {status:<6}{name:<21}{'-' if value is None else value:>6}{suffix}")
    return "\n".join(lines)
