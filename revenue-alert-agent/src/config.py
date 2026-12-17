"""Налаштування з config.yaml та секрети з .env."""

import os
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = PROJECT_ROOT / "config.yaml"
BASELINES = ("rolling_avg_4", "prev_period")
EXPLAINERS = ("claude_cli", "api")
MODES = ("demo", "production")


@dataclass(frozen=True)
class Config:
    database: Path
    inbox: Path
    archive: Path
    failed: Path
    sql: Path
    tables: tuple[str, ...]
    freshness_hours: float
    zero_days_lookback: int
    refresh_days: int
    grain: str
    threshold_pct: float
    baseline: str
    min_baseline_revenue: float
    refund_maturity_days: int
    top_n: int
    explainer: str
    explainer_timeout_seconds: float
    explainer_max_words: int
    explainer_row_limit: int
    claude_path: str
    explainer_api_model: str
    timeout_seconds: float
    max_retries: int
    retry_delay_seconds: float
    message_prefix: str = ""  # не з config.yaml: задає демо-режим


@dataclass(frozen=True)
class Schedule:
    mode: str
    production_time: str
    logs: Path
    log_retention_days: int
    source: Path
    database: Path
    state: Path
    archive: Path
    start_date: date
    interval_minutes: int


def load_config(path: Path = DEFAULT_CONFIG) -> Config:
    path = Path(path).resolve()
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    paths = {key: path.parent / value for key, value in raw["paths"].items()}
    names = ("quality", "marts", "alerts", "explanation", "slack")
    sections = {key: value for name in names for key, value in raw[name].items()}
    cfg = Config(tables=tuple(raw["tables"]), **sections, **paths)
    if cfg.grain != "week":
        raise ValueError(f"grain: {cfg.grain!r} не підтримується, лише 'week'")
    if cfg.baseline not in BASELINES:
        raise ValueError(f"baseline: {cfg.baseline!r} не підтримується, лише {BASELINES}")
    if cfg.explainer not in EXPLAINERS:
        raise ValueError(f"explainer: {cfg.explainer!r} не підтримується, лише {EXPLAINERS}")
    return cfg


def load_schedule(path: Path = DEFAULT_CONFIG) -> Schedule:
    path = Path(path).resolve()
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    values = {**raw["schedule"], **raw["demo"]}
    values |= {key: path.parent / values[key] for key in ("logs", "source", "database", "state", "archive")}
    schedule = Schedule(mode=raw["mode"], **values)
    if schedule.mode not in MODES:
        raise ValueError(f"mode: {schedule.mode!r} не підтримується, лише {MODES}")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(schedule.production_time)):
        raise ValueError('production_time: потрібен час у лапках, напр. "09:00"')
    if not isinstance(schedule.interval_minutes, int) or schedule.interval_minutes < 1:
        raise ValueError("interval_minutes: потрібне ціле число хвилин, щонайменше 1")
    return schedule


def get_secret(name: str) -> str:
    """Повертає секрет із .env; у повідомленні про помилку лише назва, без значення."""
    load_dotenv(PROJECT_ROOT / ".env")
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Не задано {name}: додайте його у файл .env (зразок у .env.example)")
    return value
