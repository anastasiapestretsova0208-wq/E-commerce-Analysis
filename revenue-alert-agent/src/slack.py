"""Доставка в Slack через Incoming Webhook та журнал alerts_sent."""

import time
from dataclasses import replace

import duckdb
import requests

from src.alerts import MissingDay
from src.config import Config, get_secret
from src.db import run
from src.messages import Message, missing_data_notice

MAX_WAIT_SECONDS = 30


class SlackError(RuntimeError):
    """Текст помилки ніколи не містить URL вебхука: це секрет."""


def post(text: str, cfg: Config) -> None:
    """Перша спроба + max_retries повторів. Повторюємо збої мережі, 429 та 5xx; решта 4xx не виправиться сама."""
    url = get_secret("SLACK_WEBHOOK_URL")
    error = ""
    for attempt in range(cfg.max_retries + 1):
        wait = cfg.retry_delay_seconds * 2**attempt
        try:
            response = requests.post(url, json={"text": text}, timeout=cfg.timeout_seconds)
        except (requests.ConnectionError, requests.Timeout) as exc:
            error = type(exc).__name__
        except requests.RequestException as exc:
            # Наприклад, хибний URL. from None: у тексті винятку requests є сам URL.
            raise SlackError(f"Slack: {type(exc).__name__}, перевірте SLACK_WEBHOOK_URL") from None
        else:
            if response.status_code == 200:
                return
            error = f"HTTP {response.status_code}"
            if response.status_code != 429 and response.status_code < 500:
                raise SlackError(f"Slack відхилив повідомлення: {error}, перевірте SLACK_WEBHOOK_URL")
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.isdigit():
                wait = int(retry_after)
        if attempt < cfg.max_retries:
            time.sleep(min(wait, MAX_WAIT_SECONDS))
    raise SlackError(f"Slack недоступний після {cfg.max_retries + 1} спроб: {error}")


def record_sent(con: duckdb.DuckDBPyConnection, message: Message) -> None:
    run(
        con,
        "INSERT INTO alerts_sent (alert_type, week_start, kind, message) VALUES (?, ?, ?, ?)",
        [message.alert_type, message.week_start, message.kind, message.text],
    )


def deliver_notices(con: duckdb.DuckDBPyConnection, cfg: Config, notices: list[str], dry_run: bool) -> bool:
    """Ставить повідомлення про завантаження в чергу ingest_notices і надсилає чергу."""
    for text in notices:
        run(
            con,
            "INSERT INTO ingest_notices (message) SELECT $text WHERE NOT ($text LIKE 'New columns in %' "
            "AND EXISTS (SELECT 1 FROM ingest_notices WHERE message = $text))",
            {"text": text},
        )
    return _send_pending(con, cfg, dry_run)


def deliver_missing_days(con: duckdb.DuckDBPyConnection, cfg: Config, days: list[MissingDay], dry_run: bool) -> bool:
    """Одне повідомлення на дату. Запис лишається назавжди: за ним тиждень перевіряється знову, коли дані надійдуть."""
    for missing in days:
        params = [missing_data_notice(missing), missing.day]
        run(con, "INSERT INTO ingest_notices (message, missing_day) VALUES (?, ?)", params)
    return not days or _send_pending(con, cfg, dry_run)


def _send_pending(con: duckdb.DuckDBPyConnection, cfg: Config, dry_run: bool) -> bool:
    """Надсилає все недоставлене, зокрема з попередніх запусків."""
    pending = run(con, "SELECT rowid, message FROM ingest_notices WHERE sent_at IS NULL ORDER BY created_at, rowid")
    for row, message in pending:
        text = cfg.message_prefix + message
        if dry_run:
            print(f"----- dry-run, не надіслано -----\n{text}\n-----")
        else:
            try:
                post(text, cfg)
            except RuntimeError as exc:
                print(f"НЕ надіслано ({message}): {exc}")
                return False
            print(f"Надіслано в Slack: {message}")
        run(con, "UPDATE ingest_notices SET sent_at = current_timestamp WHERE rowid = ?", [row])
    return True


def deliver(con: duckdb.DuckDBPyConnection, cfg: Config, message: Message, dry_run: bool) -> bool:
    """Надсилає і лише після успіху пише в журнал. Недоставлене спробує надіслати наступний запуск.

    dry_run завжди працює з тимчасовою копією бази, тож запис у її журнал лише не дає повторити алерт у цьому ж прогоні.
    """
    message = replace(message, text=cfg.message_prefix + message.text)
    if dry_run:
        print(f"----- dry-run, не надіслано: {message.alert_type} -----\n{message.text}\n-----")
        record_sent(con, message)
        return True
    try:
        post(message.text, cfg)
    except RuntimeError as exc:
        print(f"НЕ надіслано ({message.alert_type}, тиждень з {message.week_start}): {exc}")
        return False
    record_sent(con, message)
    print(f"Надіслано в Slack: {message.alert_type}, тиждень з {message.week_start}")
    return True
