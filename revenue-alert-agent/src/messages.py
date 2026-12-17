"""Тексти повідомлень для Slack (mrkdwn). Лише форматування: числа й рішення приходять із SQL.

Усе, що йде в Slack, англійською: дати "Feb 23 – Mar 1, 2015", суми "$27,636", відсотки "-13.9%".
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from src.alerts import Driver, MissingDay, WeeklyCheck, ZeroOrderDay
from src.ingest import FileResult
from src.quality import BLOCKING, QualityReport

BASELINE_NAMES = {"rolling_avg_4": "average of the previous 4 full weeks", "prev_period": "previous week"}

CHECK_LABELS = {
    "pk_unique": "Duplicate primary keys",
    "null_keys": "Missing keys",
    "negative_amounts": "Negative amounts",
    "items_without_order": "Order items without an order",
    "daily_totals_match": "Days where orders and order_items totals differ",
    "freshness": "Hours without new orders",
}

# Власний список, бо strftime("%b") залежить від мовних налаштувань системи.
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass(frozen=True)
class Message:
    alert_type: str  # GROSS | NET | STALE | FAIL
    week_start: date
    kind: str  # full | continuation | data
    text: str


def _money(value: Decimal) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.0f}"


def _day(value: date) -> str:
    return f"{MONTHS[value.month - 1]} {value.day}"


def _week(start: date, end: date) -> str:
    """Feb 23 – Mar 1, 2015; рік біля першої дати лише тоді, коли роки різні."""
    first = _day(start) if start.year == end.year else f"{_day(start)}, {start.year}"
    return f"{first} – {_day(end)}, {end.year}"


def _escape(text: str) -> str:
    """Slack вимагає екранувати лише ці три символи."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def revenue_message(
    check: WeeklyCheck,
    drivers: list[Driver],
    baseline: str,
    explanation: str | None = None,
    zero_days: list[ZeroOrderDay] | None = None,
) -> Message:
    kind = check.delivery
    notes = [f"Note: 0 orders on {_day(d.day)}, {d.day.year} with {d.sessions:,} sessions" for d in zero_days or []]
    if kind == "continuation":
        text = "\n".join([_continuation(check), *notes])
    else:
        text = _full(check, drivers, baseline, explanation, notes)
    return Message(check.metric, check.week_start, kind, text)


def _numbers(check: WeeklyCheck) -> str:
    return f"{_money(check.revenue_usd)} vs {_money(check.baseline_usd)}"


def _continuation(check: WeeklyCheck) -> str:
    return (
        f"🔻 *{check.metric} revenue: Drop continues (week {check.episode_week})* — "
        f"{_week(check.week_start, check.week_end)}: {check.change_pct:.1f}%, "
        f"{_numbers(check)} ({_money(check.revenue_usd - check.baseline_usd)})"
    )


def _full(
    check: WeeklyCheck, drivers: list[Driver], baseline: str, explanation: str | None, notes: list[str]
) -> str:
    certainty = (
        f"preliminary, refunds may arrive until {_day(check.refunds_until)}" if check.metric == "GROSS" else "confirmed"
    )
    lines = [
        f"🔻 *{check.metric} revenue dropped {abs(check.change_pct):.1f}%* — {certainty}",
        f"Week: {_week(check.week_start, check.week_end)}",
    ]
    if check.episode_week > 1:
        start = check.episode_start
        lines.append(f"Drop continues: week {check.episode_week} in a row (since {_day(start)}, {start.year})")
    lines += [
        "",
        f"*Current:* {_money(check.revenue_usd)}",
        f"*Baseline:* {_money(check.baseline_usd)} ({BASELINE_NAMES[baseline]})",
        f"*Difference:* {_money(check.revenue_usd - check.baseline_usd)} ({check.change_pct:.1f}%)",
    ]
    if notes:
        lines += ["", *notes]
    for dimension, title in (("product", "Top product declines"), ("channel", "Top channel declines")):
        rows = [d for d in drivers if d.dimension == dimension]
        if rows:
            lines += ["", f"*{title}:*"]
            lines += [
                f"• {_escape(d.label)}: {_money(d.change_usd)} ({_money(d.revenue_usd)} vs {_money(d.baseline_usd)})"
                for d in rows
            ]
    if explanation:
        lines += ["", f"💬 *Explanation (AI):* {_escape(explanation)}"]
    return "\n".join(lines)


def ingest_notices(results: list[FileResult]) -> list[str]:
    """Службові повідомлення про завантаження: хибні файли, нові колонки, конфлікти (одне число на запуск)."""
    notices = [f"File not loaded: {_escape(r.file)} — {_escape(r.error)}" for r in results if r.status == "failed"]
    # Без назви файла: текст однаковий щодня, тож про ту саму нову колонку Slack дізнається один раз.
    notices += [f"New columns in {r.table}: {_escape(', '.join(r.new_columns))} — not loaded" for r in results if r.new_columns]
    conflicts = sum(r.conflicts for r in results)
    if conflicts:
        notices.append(f"Data conflicts: {conflicts} rows")
    return notices


def missing_data_notice(missing: MissingDay) -> str:
    day, start, end = (f"{d.day:02d} {MONTHS[d.month - 1]}" for d in (missing.day, missing.week_start, missing.week_end))
    return f"Missing data: {day} {missing.day.year} — week {start} – {end} not evaluated"


def data_message(report: QualityReport, as_of: date, week_start: date) -> Message:
    title = "Data is stale" if report.status == "STALE" else "Data is incomplete or inconsistent"
    lines = [f"⚠️ *{title}* — revenue was not checked as of {_day(as_of)}, {as_of.year}", ""]
    for name, status, value, details in report.checks:
        if status in BLOCKING:
            shown = "" if value is None else f": {value}"
            lines.append(f"• {CHECK_LABELS.get(name, name)}{shown}" + (f" ({_escape(details)})" if details else ""))
    return Message(report.status, week_start, "data", "\n".join(lines))
