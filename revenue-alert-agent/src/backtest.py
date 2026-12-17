"""Бектест по всій історії: python -m src.backtest [--as-of YYYY-MM-DD] [--baseline ...] [--messages-from YYYY-MM-DD]

Нічого не надсилає і не завантажує файлів з inbox. Працює з тими самими SQL, що й щоденний запуск.
"""

import argparse
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import duckdb

from src.alerts import check_params, check_weeks, find_drivers, find_zero_order_days
from src.config import BASELINES, DEFAULT_CONFIG, Config, load_config
from src.db import connect, read_sql, resolve_as_of, run
from src.marts import refresh_marts
from src.messages import revenue_message
from src.quality import check_quality, format_quality
from src.slack import record_sent

OUTCOMES = {
    "confirmed": "підтверджено у NET",
    "not_confirmed": "НЕ підтверджено у NET",
    "pending": "NET ще не дозрів",
    "net_only": "лише NET",
}


def backtest(con: duckdb.DuckDBPyConnection, cfg: Config, as_of: date, baseline: str) -> list[tuple]:
    return run(con, read_sql(cfg, "backtest.sql"), check_params(cfg, as_of, baseline))


def format_backtest(rows: list[tuple], baseline: str, cfg: Config) -> str:
    evaluated = ("ok", "alert")
    outcomes = Counter(row[8] for row in rows)
    gross = sum(row[1] == "alert" for row in rows)
    net = sum(row[5] == "alert" for row in rows)
    lines = [
        f"=== baseline: {baseline}, поріг {cfg.threshold_pct}% ===",
        f"GROSS: алертів {gross} з {sum(row[1] in evaluated for row in rows)} перевірених тижнів",
        f"NET:   алертів {net} з {sum(row[5] in evaluated for row in rows)} перевірених тижнів",
        f"GROSS-алерти: підтверджено {outcomes['confirmed']}, не підтверджено {outcomes['not_confirmed']}, "
        f"ще не дозріли {outcomes['pending']}; лише NET: {outcomes['net_only']}",
        f"{'тиждень з':<12}{'GROSS $':>12}{'baseline $':>12}{'GROSS %':>9}{'NET %':>8}  результат",
    ]
    for week, _, usd, base, pct, _, _, net_pct, outcome in rows:
        if outcome:
            net_text = "-" if net_pct is None else f"{net_pct:+.1f}"
            lines.append(f"{week!s:<12}{usd:>12,.2f}{base:>12,.2f}{pct:>+9.1f}{net_text:>8}  {OUTCOMES[outcome]}")
    return "\n".join(lines)


def replay_messages(con: duckdb.DuckDBPyConnection, cfg: Config, start: date, end: date) -> None:
    """Друкує повідомлення, які агент надіслав би за щоденних запусків від start до end, почавши з порожнього журналу."""
    # Тимчасова таблиця перекриває справжній alerts_sent до закриття з'єднання, тож журнал не змінюється.
    run(con, "CREATE TEMP TABLE alerts_sent AS FROM main.alerts_sent LIMIT 0")
    day = start
    while day <= end:
        for check in check_weeks(con, cfg, day):
            if check.delivery in ("full", "continuation"):
                zero_days = find_zero_order_days(con, cfg, check)
                message = revenue_message(check, find_drivers(con, cfg, check), cfg.baseline, zero_days=zero_days)
                print(f"\n----- запуск {day}, не надіслано: {message.alert_type} -----\n{message.text}")
                record_sent(con, message)
        day += timedelta(days=1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="revenue-alert-agent backtest")
    parser.add_argument("--as-of", type=date.fromisoformat, metavar="YYYY-MM-DD")
    parser.add_argument("--baseline", nargs="+", choices=BASELINES, default=list(BASELINES))
    parser.add_argument(
        "--messages-from",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="замість зведення показати повідомлення, які пішли б за щоденних запусків від цієї дати до as-of",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    con = connect(cfg)
    try:
        as_of = resolve_as_of(con, cfg, args.as_of)
        quality = check_quality(con, cfg, as_of)
        if quality.blocks_metrics:
            print(format_quality(quality))
            return 2
        days = refresh_marts(con, cfg, as_of)
        print(f"as-of: {as_of}; якість даних: {quality.status}; перераховано днів у вітрині: {days}; нічого не надсилається")
        if args.messages_from:
            replay_messages(con, cfg, args.messages_from, as_of)
            return 0
        for baseline in args.baseline:
            print()
            print(format_backtest(backtest(con, cfg, as_of, baseline), baseline, cfg))
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
