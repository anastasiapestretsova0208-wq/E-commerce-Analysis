import re
import subprocess

import pytest


class FakeResponse:
    def __init__(self, status_code=200, headers=None):
        self.status_code = status_code
        self.headers = headers or {}


@pytest.fixture(autouse=True)
def slack(monkeypatch):
    """Жоден тест не звертається до справжнього Slack, навіть якщо .env заповнено.

    Повертає надіслані тексти. У slack.responses можна покласти відповіді або винятки по черзі.
    """

    class Outbox(list):
        responses = []
        calls = []
        sleeps = []

    outbox = Outbox()
    outbox.responses, outbox.calls, outbox.sleeps = [], [], []

    def fake_post(url, json, timeout):
        outbox.calls.append((url, timeout))
        assert not re.search("[а-яіїєґ]", json["text"], re.IGNORECASE), "у Slack лише англійська"
        response = outbox.responses.pop(0) if outbox.responses else FakeResponse()
        if isinstance(response, Exception):
            raise response
        if response.status_code == 200:
            outbox.append(json["text"])
        return response

    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.test/services/SECRET")
    monkeypatch.setattr("src.slack.requests.post", fake_post)
    monkeypatch.setattr("src.slack.time.sleep", outbox.sleeps.append)
    return outbox


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    """Жоден тест не запускає справжній claude і не звертається до Anthropic API."""
    monkeypatch.setattr("src.explainer.shutil.which", lambda command: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")


@pytest.fixture(autouse=True)
def schtasks(monkeypatch):
    """Жоден тест не чіпає справжнього завдання в Планувальнику. Повертає список викликів."""
    calls = []

    def fake(*args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr("src.schedule._schtasks", fake)
    return calls
