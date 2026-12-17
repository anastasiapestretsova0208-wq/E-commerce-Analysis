import json
import subprocess
import sys
import time
from dataclasses import replace
from types import SimpleNamespace

import duckdb
import pytest

from src import explainer, select_only
from src.main import main
from test_slack import cfg, fill, log, week  # noqa: F401

# Підроблений claude: справді запускає MCP-сервер із переданої конфігурації і повертає результат запиту.
FAKE = """
import json, os, subprocess, sys, time
prompt = sys.stdin.buffer.read().decode("utf-8")
mode = os.environ["FAKE_CLAUDE"]
if mode == "crash":
    sys.exit(1)
if mode == "sleep":
    subprocess.run([sys.executable, "-c", "import time; time.sleep(60)"])
if mode == "logged_out":
    print(json.dumps({"subtype": "success", "is_error": True, "result": "Not logged in"})); sys.exit(1)
if mode == "garbage":
    print("oops"); sys.exit(0)
assert "ANTHROPIC_API_KEY" not in os.environ and "SLACK_WEBHOOK_URL" not in os.environ
assert "Metric: GROSS revenue" in prompt and "order_items(" in prompt
server = json.load(open(sys.argv[sys.argv.index("--mcp-config") + 1], encoding="utf-8"))["mcpServers"]["revenue_db"]
calls = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
     "params": {"name": "query", "arguments": {"sql": "SELECT count(*) AS n FROM orders"}}},
]
out = subprocess.run([server["command"], *server["args"]], input="\\n".join(map(json.dumps, calls)),
                     capture_output=True, encoding="utf-8").stdout.splitlines()
text = json.loads(out[-1])["result"]["content"][0]["text"].split()[-1]
print(json.dumps({"subtype": "success", "is_error": False, "result": f"AOV fell & <{text}> orders\\nwere checked."}))
"""


@pytest.fixture
def claude(tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "fake.py").write_text(FAKE, encoding="utf-8")
    if sys.platform == "win32":
        command = folder / "claude.cmd"
        command.write_text(f'@"{sys.executable}" "%~dp0fake.py" %*\n')
    else:
        command = folder / "claude"
        command.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{folder}/fake.py" "$@"\n')
        command.chmod(0o755)
    monkeypatch.setattr("src.explainer.shutil.which", lambda name: str(command))
    return lambda mode: monkeypatch.setenv("FAKE_CLAUDE", mode)


def agent(cfg, as_of, *extra):  # noqa: F811
    return main(["--config", str(cfg.database.parent / "config.yaml"), "--as-of", str(as_of), *extra])


def test_explanation_reaches_slack_escaped(cfg, slack, claude):  # noqa: F811
    claude("ok")
    fill(cfg, 2000, 2000, 2000, 2000, 1000)
    assert agent(cfg, week(5)) == 0
    assert slack[0].endswith("\n\n💬 *Explanation (AI):* AOV fell &amp; &lt;41&gt; orders were checked.")


@pytest.mark.parametrize("mode", ["crash", "logged_out", "garbage"])
def test_alert_goes_without_explanation_when_claude_fails(cfg, slack, claude, mode):  # noqa: F811
    claude(mode)
    fill(cfg, 2000, 2000, 2000, 2000, 1000)
    assert agent(cfg, week(5)) == 0
    assert "GROSS revenue dropped" in slack[0] and "Explanation" not in slack[0]
    assert len(log(cfg)) == 1


def test_timeout_kills_claude_with_children(tmp_path, claude):
    claude("sleep")
    command = explainer.shutil.which("claude")
    started = time.monotonic()
    with pytest.raises(explainer.ExplainerError, match="не вклався"):
        explainer._run_with_timeout([command], "x", str(tmp_path), 2)
    assert time.monotonic() - started < 15


def test_continuation_does_not_call_claude(cfg, slack, monkeypatch):  # noqa: F811
    calls = []
    monkeypatch.setattr("src.main.explain", lambda *args: calls.append(args))
    fill(cfg, 2000, 2000, 2000, 2000, 1000, 1000)
    agent(cfg, week(5))
    agent(cfg, week(6))
    assert len(slack) == 2 and len(calls) == 1


# --- обгортка ---


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / "t.duckdb")
    with duckdb.connect(path) as con:
        con.execute("CREATE TABLE t AS SELECT range AS n FROM range(500)").fetchall()
    return path


def test_wrapper_selects_and_limits_rows(database):
    assert select_only.run_select(database, "WITH x AS (FROM t) SELECT max(n) AS m FROM x", 200) == "m\n499"
    lines = select_only.run_select(database, "SELECT n FROM t", 200).splitlines()
    assert len(lines) == 202 and lines[-1].startswith("... truncated")


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM t",
        "DROP TABLE t",
        "INSERT INTO t VALUES (1)",
        "CREATE TABLE x AS SELECT 1",
        "WITH a AS (SELECT 1) DELETE FROM t",
        "SELECT 1; DROP TABLE t",
        "SELECT 1; SELECT 2",
        "",
        "PRAGMA database_list",
        "SET enable_external_access = true",
        "ATTACH 'other.duckdb'",
        "INSTALL httpfs",
        "COPY t TO 'out.csv'",
        "EXPLAIN ANALYZE SELECT 1",
        "SELECT * FROM read_text('{secret}')",
        "SELECT * FROM read_csv('{secret}')",
        "SELECT * FROM '{secret}'",
        "SELECT * FROM glob('*')",
        "SELECT * FROM query('DROP TABLE t')",
        None,
    ],
)
def test_wrapper_rejects_everything_else(database, tmp_path, sql):
    secret = tmp_path / "secret.csv"
    secret.write_text("TOPSECRET")
    text, is_error = select_only.safe_select(database, sql and sql.replace("{secret}", secret.as_posix()), 200)
    assert is_error and "TOPSECRET" not in text
    with duckdb.connect(database) as con:
        assert con.execute("SELECT count(*) FROM t").fetchall() == [(500,)]


def test_wrapper_interrupts_long_query(database, monkeypatch):
    monkeypatch.setattr(select_only, "QUERY_TIMEOUT_SECONDS", 0.5)
    text, is_error = select_only.safe_select(database, "SELECT sum(a.n * b.n * c.n * d.n) FROM t a, t b, t c, t d", 200)
    assert is_error and "nterrupt" in text


# --- режим api ---


def test_api_mode_runs_query_and_returns_text(database, cfg, monkeypatch):  # noqa: F811
    requests = []
    tool_use = SimpleNamespace(type="tool_use", id="1", input={"sql": "SELECT count(*) AS n FROM t"})
    replies = [
        SimpleNamespace(stop_reason="tool_use", content=[tool_use]),
        SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="Done.")]),
    ]

    class Client:
        def __init__(self, **kwargs):
            self.beta = SimpleNamespace(messages=self)

        def with_options(self, **kwargs):
            return self

        def create(self, **kwargs):
            requests.append(json.loads(json.dumps(kwargs["messages"], default=str)))
            return replies.pop(0)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr("anthropic.Anthropic", Client)
    api = replace(cfg, explainer="api", database=database)
    assert explainer._ask_api(api, "why?") == "Done."
    assert requests[1][-1]["content"][0]["content"] == "n\n500"


def test_non_english_or_empty_answer_is_rejected():
    for text in ("", "Виручка впала"):
        with pytest.raises(explainer.ExplainerError):
            explainer._clean(text, 80)


def test_long_answer_is_cut_at_sentence_boundary():
    assert explainer._clean("Sales fell 13.9% vs. last week. It was seasonal. Nothing else changed.", 9) == (
        "Sales fell 13.9% vs. last week. It was seasonal."
    )
    assert explainer._clean("one two three four", 3) == "one two three…"
