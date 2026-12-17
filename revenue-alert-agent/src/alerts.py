"""Тижневі перевірки виручки та текст результату. Усі розрахунки в sql/marts.sql та sql/alert_drivers.sql."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import duckdb

from src.config import Config
from src.db import read_sql, run

BASELINE_LABELS = {"rolling_avg_4": "середнє за 4 попередні тижні", "prev_period": "попередній тиждень"}
NO_VERDICT = {
    "incomplete_data": "дані в базі не доходять до кінця тижня",
    "missing_data": "за частину днів тижня дані не надійшли",
    "not_enough_history": "замало попередніх повних тижнів",
    "baseline_too_small": "baseline менший за min_baseline_revenue",
}


@dataclass(frozen=True)
class WeeklyCheck:
    """Поля в тому самому порядку, що й колонки sql/revenue_checks.sql."""

    metric: str  # GROSS | NET
    week_start: date
    week_end: date
    status: str  # ok | alert | incomplete_data | missing_data | not_enough_history | baseline_too_small
    revenue_usd: Decimal
    baseline_usd: Decimal | None
    change_pct: float | None
    episode_start: date | None
    episode_week: int | None
    refunds_until: date
    delivery: str | None  # full | continuation | already_sent | None


@dataclass(frozen=True)
class Driver:
    dimension: str  # product | channel
    label: str
    revenue_usd: Decimal
    baseline_usd: Decimal
    change_usd: Decimal


@dataclass(frozen=True)
class MissingDay:
    """День, за який немає ні замовлень, ні сесій, та його тиждень."""

    day: date
    week_start: date
    week_end: date


@dataclass(frozen=True)
class ZeroOrderDay:
    day: date
    sessions: int


def check_params(cfg: Config, as_of: date, baseline: str | None = None) -> dict:
    return {
        "as_of": as_of,
        "baseline": baseline or cfg.baseline,
        "threshold_pct": cfg.threshold_pct,
        "min_baseline_revenue": cfg.min_baseline_revenue,
        "refund_maturity_days": cfg.refund_maturity_days,
    }


def check_weeks(con: duckdb.DuckDBPyConnection, cfg: Config, as_of: date) -> list[WeeklyCheck]:
    """Останній повний тиждень для GROSS, останній дозрілий для NET і тижні, де пропущений день нарешті надійшов."""
    return [WeeklyCheck(*row) for row in run(con, read_sql(cfg, "revenue_checks.sql"), check_params(cfg, as_of))]


def find_drivers(con: duckdb.DuckDBPyConnection, cfg: Config, check: WeeklyCheck) -> list[Driver]:
    params = {
        "metric": check.metric,
        "week_start": check.week_start,
        "baseline": cfg.baseline,
        "top_n": cfg.top_n,
    }
    return [Driver(*row) for row in run(con, read_sql(cfg, "alert_drivers.sql"), params)]


def find_missing_days(con: duckdb.DuckDBPyConnection, cfg: Config, as_of: date) -> list[MissingDay]:
    """Лише ті, про які ще не повідомляли."""
    params = {"as_of": as_of, "zero_days_lookback": cfg.zero_days_lookback}
    return [MissingDay(*row) for row in run(con, read_sql(cfg, "missing_days.sql"), params)]


def find_zero_order_days(con: duckdb.DuckDBPyConnection, cfg: Config, check: WeeklyCheck) -> list[ZeroOrderDay]:
    return [ZeroOrderDay(*row) for row in run(con, read_sql(cfg, "zero_order_days.sql"), {"week_start": check.week_start})]


def format_check(check: WeeklyCheck, baseline: str) -> str:
    """Рядок для консолі. Повний текст алерту формує src/messages.py."""
    head = f"{check.metric} {check.week_start} – {check.week_end}: ${check.revenue_usd:,.2f}"
    if check.status in NO_VERDICT:
        return f"[немає висновку] {head}; {NO_VERDICT[check.status]}"
    label = "ПАДІННЯ ВИРУЧКИ" if check.status == "alert" else "норма"
    return f"[{label}] {head}, {check.change_pct:+.1f}% до ${check.baseline_usd:,.2f} ({BASELINE_LABELS[baseline]})"
