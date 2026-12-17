"""Обгортка, через яку Claude читає базу: лише один SELECT за раз і не більше row_limit рядків.

Запуск як MCP-сервер (stdio) для claude -p:  python select_only.py <шлях до бази> <ліміт рядків>
Захист у три шари: база відкрита лише для читання; доступ до файлів і мережі з SQL вимкнено
(інакше read_text('.env') теж був би SELECT); приймається рівно одна інструкція типу SELECT.
Файл запускається окремо від пакета, тому не імпортує нічого з src.
"""

import json
import sys
import threading

import duckdb

QUERY_TIMEOUT_SECONDS = 30
MAX_CHARS = 20_000

TOOL = {
    "name": "query",
    "description": (
        "Run ONE read-only DuckDB SELECT statement against the revenue database and get the result as "
        "pipe-separated text. Results are cut off after the row limit, so aggregate in SQL."
    ),
    "schema": {
        "type": "object",
        "properties": {"sql": {"type": "string", "description": "A single DuckDB SELECT statement"}},
        "required": ["sql"],
        "additionalProperties": False,
    },
}


def run_select(database: str, sql: str, row_limit: int) -> str:
    """Виконує SELECT. ValueError або duckdb.Error, якщо запит заборонений чи хибний."""
    con = duckdb.connect(database, read_only=True)
    try:
        con.execute("SET enable_external_access = false").fetchall()
        con.execute("SET lock_configuration = true").fetchall()
        statements = con.extract_statements(sql)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            raise ValueError("Only a single SELECT statement is allowed")
        timer = threading.Timer(QUERY_TIMEOUT_SECONDS, con.interrupt)
        timer.start()
        try:
            cursor = con.execute(statements[0])
            header = [column[0] for column in cursor.description]
            rows = cursor.fetchmany(row_limit + 1)
        finally:
            timer.cancel()
    finally:
        con.close()
    lines = [" | ".join(header)]
    lines += [" | ".join("NULL" if value is None else str(value) for value in row) for row in rows[:row_limit]]
    if len(rows) > row_limit:
        lines.append(f"... truncated: only the first {row_limit} rows are shown")
    text = "\n".join(lines)
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS] + "\n... truncated: output too long"


def safe_select(database: str, sql: object, row_limit: int) -> tuple[str, bool]:
    """Те саме для моделі: повертає (текст, чи це помилка) замість винятку."""
    if not isinstance(sql, str):
        return "Argument 'sql' must be a string", True
    try:
        return run_select(database, sql, row_limit), False
    except (ValueError, duckdb.Error) as exc:
        return str(exc), True


def handle(request: dict, database: str, row_limit: int) -> dict | None:
    """Мінімум протоколу MCP: рукостискання, перелік інструментів, виклик."""
    if "id" not in request:
        return None  # сповіщення відповіді не потребують
    method, params = request.get("method"), request.get("params") or {}
    reply = {"jsonrpc": "2.0", "id": request["id"]}
    if method == "initialize":
        reply["result"] = {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "revenue_db", "version": "1.0"},
        }
    elif method == "tools/list":
        reply["result"] = {
            "tools": [{"name": TOOL["name"], "description": TOOL["description"], "inputSchema": TOOL["schema"]}]
        }
    elif method == "tools/call" and params.get("name") == TOOL["name"]:
        text, is_error = safe_select(database, (params.get("arguments") or {}).get("sql"), row_limit)
        reply["result"] = {"content": [{"type": "text", "text": text}], "isError": is_error}
    elif method == "ping":
        reply["result"] = {}
    else:
        reply["error"] = {"code": -32601, "message": f"Unsupported: {method}"}
    return reply


def serve(database: str, row_limit: int) -> None:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    for line in sys.stdin:
        if line.strip():
            reply = handle(json.loads(line), database, row_limit)
            if reply is not None:
                print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    serve(sys.argv[1], int(sys.argv[2]))
