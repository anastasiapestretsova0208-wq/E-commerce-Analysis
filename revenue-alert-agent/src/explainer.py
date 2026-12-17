"""AI-пояснення причин падіння (англійською, для Slack).

explainer: claude_cli  Claude Code у неінтерактивному режимі (claude -p), вхід через обліковий запис Claude
explainer: api         Anthropic API, ключ ANTHROPIC_API_KEY з .env
Будь-який збій означає лише алерт без пояснення: explain() ніколи не кидає винятків.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

import duckdb

from src.alerts import Driver, WeeklyCheck
from src.config import PROJECT_ROOT, Config, get_secret
from src.messages import BASELINE_NAMES
from src.select_only import TOOL, safe_select

PROMPT = PROJECT_ROOT / "prompts" / "explain_alert.txt"
SERVER = "revenue_db"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # у Планувальнику вікно консолі не спливає


class ExplainerError(RuntimeError):
    pass


def explain(cfg: Config, check: WeeklyCheck, drivers: list[Driver], as_of: date) -> str | None:
    """cfg.database має вказувати на копію бази, не відкриту на запис: її читатиме окремий процес."""
    print(f"Готую пояснення ({cfg.explainer}, до {cfg.explainer_timeout_seconds} с)…", flush=True)
    try:
        ask = {"claude_cli": _ask_cli, "api": _ask_api}[cfg.explainer]
        return _clean(ask(cfg, build_prompt(cfg, check, drivers, as_of)), cfg.explainer_max_words)
    except Exception as exc:  # noqa: BLE001 - алерт важливіший за пояснення
        print(f"Пояснення немає, алерт піде без нього: {type(exc).__name__}: {str(exc)[:300]}")
        return None


def build_prompt(cfg: Config, check: WeeklyCheck, drivers: list[Driver], as_of: date) -> str:
    with duckdb.connect(str(cfg.database), read_only=True) as con:
        schema = con.execute(
            "SELECT table_name || '(' || string_agg(column_name || ' ' || data_type, ', ' ORDER BY column_index) || ')' "
            "FROM duckdb_columns() WHERE schema_name = 'main' AND NOT internal GROUP BY table_name ORDER BY table_name"
        ).fetchall()
    return PROMPT.read_text(encoding="utf-8").format(
        row_limit=cfg.explainer_row_limit,
        max_words=cfg.explainer_max_words,
        minutes=round(cfg.explainer_timeout_seconds / 60, 1),
        metric=check.metric,
        week_start=check.week_start,
        week_end=check.week_end,
        revenue_usd=check.revenue_usd,
        baseline_usd=check.baseline_usd,
        change_pct=check.change_pct,
        baseline_name=BASELINE_NAMES[cfg.baseline],
        episode_week=check.episode_week,
        episode_start=check.episode_start,
        as_of=as_of,
        drivers="\n".join(f"- {d.dimension} {d.label}: {d.change_usd} USD" for d in drivers) or "- none",
        schema="\n".join(row[0] for row in schema),
    )


def _clean(text: str, max_words: int) -> str:
    text = " ".join(text.split())
    if not text:
        raise ExplainerError("порожня відповідь")
    if re.search("[а-яіїєґ]", text, re.IGNORECASE):
        raise ExplainerError("відповідь не англійською")
    if len(text.split()) <= max_words:
        return text
    kept = ""
    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text):
        if len(f"{kept} {sentence}".split()) > max_words:
            break
        kept = f"{kept} {sentence}".strip()
    return kept or " ".join(text.split()[:max_words]) + "…"


# --- claude -p ---------------------------------------------------------------------------


def _ask_cli(cfg: Config, prompt: str) -> str:
    command = shutil.which(cfg.claude_path)
    if command is None:
        raise ExplainerError(f"claude не знайдено: {cfg.claude_path}")
    # Порожня робоча папка: Claude не бачить ні файлів проєкту, ні .env, ні CLAUDE.md.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        mcp_config = Path(folder) / "mcp.json"
        server = {
            "command": sys.executable,
            "args": [str(PROJECT_ROOT / "src" / "select_only.py"), str(cfg.database), str(cfg.explainer_row_limit)],
        }
        mcp_config.write_text(json.dumps({"mcpServers": {SERVER: server}}), encoding="utf-8")
        args = [
            command,
            "--print",
            "--output-format", "json",
            "--tools", "",  # жодних вбудованих інструментів: ні команд, ні файлів, ні мережі
            "--restricted",  # не читати налаштувань користувача та проєкту
            "--strict-mcp-config",
            "--mcp-config", str(mcp_config),
            "--allowedTools", f"mcp__{SERVER}__{TOOL['name']}",
            "--permission-mode", "dontAsk",
            "--no-session-persistence",
        ]  # fmt: skip
        output = _run_with_timeout(args, prompt, folder, cfg.explainer_timeout_seconds)
    try:
        answer = json.loads(output)
    except json.JSONDecodeError:
        raise ExplainerError(f"claude повернув не JSON: {output[:200]!r}") from None
    if not isinstance(answer, dict) or answer.get("is_error") or answer.get("subtype") != "success":
        detail = answer.get("result") or answer.get("subtype") if isinstance(answer, dict) else output[:200]
        raise ExplainerError(f"claude: {detail}")
    return answer.get("result") or ""


def _run_with_timeout(args: list[str], prompt: str, folder: str, timeout: float) -> str:
    # Секрети проєкту дочірньому процесу не потрібні. Без ключа claude працює через обліковий запис.
    env = {k: v for k, v in os.environ.items() if k not in ("SLACK_WEBHOOK_URL", "ANTHROPIC_API_KEY")}
    process = subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=folder,
        env=env,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW,
    )
    try:
        output, _ = process.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(process)
        raise ExplainerError(f"не вклався у {timeout} с") from None
    if process.returncode != 0 and not output.strip():
        raise ExplainerError(f"claude завершився з кодом {process.returncode}")
    return output


def _kill_tree(process: subprocess.Popen) -> None:
    """На Windows kill() зупиняє лише сам claude, а його дочірні процеси тримали б базу відкритою."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False, creationflags=NO_WINDOW)
    process.kill()
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        pass


# --- Anthropic API -----------------------------------------------------------------------


def _ask_api(cfg: Config, prompt: str) -> str:
    import anthropic  # лише для цього режиму

    deadline = time.monotonic() + cfg.explainer_timeout_seconds
    client = anthropic.Anthropic(api_key=get_secret("ANTHROPIC_API_KEY"), max_retries=0)  # повтори не вклалися б у ліміт часу
    tool = {"name": TOOL["name"], "description": TOOL["description"], "input_schema": TOOL["schema"], "strict": True}
    messages = [{"role": "user", "content": prompt}]
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ExplainerError(f"не вклався у {cfg.explainer_timeout_seconds} с")
        response = client.with_options(timeout=remaining).beta.messages.create(
            model=cfg.explainer_api_model,
            max_tokens=16000,
            output_config={"effort": "medium"},
            cache_control={"type": "ephemeral"},
            # Якщо модель помилково відмовить, сервер сам повторить запит на запасній моделі.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            tools=[tool],
            messages=messages,
        )
        if response.stop_reason == "end_turn":
            return "".join(block.text for block in response.content if block.type == "text")
        if response.stop_reason != "tool_use":
            raise ExplainerError(f"API зупинився: {response.stop_reason}")
        results = []
        for block in response.content:
            if block.type == "tool_use":
                sql = block.input.get("sql") if isinstance(block.input, dict) else None
                text, is_error = safe_select(str(cfg.database), sql, cfg.explainer_row_limit)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": text, "is_error": is_error})
        messages += [{"role": "assistant", "content": response.content}, {"role": "user", "content": results}]
