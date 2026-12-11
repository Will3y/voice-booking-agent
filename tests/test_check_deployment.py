"""The smoke test, run against the real application in memory.

TestClient is an httpx.Client: `run_checks` cannot tell it from a deployed
service, so these tests exercise the same code path as a production check.
"""

from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import get_engine
from app.deps import get_calendar, get_rules
from app.main import app
from app.rules import load_rules
from scripts.check_deployment import Check, Status, format_checks, main, run_checks

CACHED = (get_settings, get_engine, get_rules, get_calendar)
SECRET = "smoke-secret"
RULES = load_rules(Path("config/rules.yaml"))

# A factory fixture: each test starts the app with the environment it wants.
StartApp = Callable[..., TestClient]


@pytest.fixture
def start_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[StartApp]:
    clients: list[TestClient] = []

    def start(**env: str) -> TestClient:
        settings = {
            "TOOL_SHARED_SECRET": SECRET,
            "ELEVENLABS_AGENT_ID": "agent_smoke",
            "ELEVENLABS_WEBHOOK_SECRET": "",
            "CALENDAR_BACKEND": "memory",
            "RULES_FILE": "config/rules.yaml",
            "DATABASE_URL": f"sqlite:///{(tmp_path / 'calls.db').as_posix()}",
            **env,
        }
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
        for cached in CACHED:
            cached.cache_clear()
        client = TestClient(app)
        client.__enter__()  # runs the startup code, as a real server would
        clients.append(client)
        return client

    yield start
    for client in clients:
        client.__exit__(None, None, None)
    get_engine().dispose()  # release the SQLite file before tmp_path is removed
    for cached in CACHED:
        cached.cache_clear()


def statuses(checks: list[Check]) -> dict[str, Status]:
    return {check.name: check.status for check in checks}


def test_a_correct_deployment_passes_every_check(start_app: StartApp) -> None:
    checks = run_checks(start_app(ELEVENLABS_WEBHOOK_SECRET="whsec"), RULES, SECRET)
    assert [check.status for check in checks] == [Status.PASS] * 7


def test_webhook_without_secret_is_reported_off_not_failed(start_app: StartApp) -> None:
    client = start_app()
    result = statuses(run_checks(client, RULES, SECRET))
    assert result["post-call webhook refuses unsigned requests"] is Status.OFF
    assert Status.FAIL not in result.values()

    strict = statuses(run_checks(client, RULES, SECRET, require_webhook=True))
    assert strict["post-call webhook refuses unsigned requests"] is Status.FAIL


def test_service_without_tool_secret_fails(start_app: StartApp) -> None:
    checks = run_checks(start_app(TOOL_SHARED_SECRET=""), RULES, "")
    result = statuses(checks)
    assert result["tools refuse a call without the secret"] is Status.FAIL
    assert result["tools accept the secret"] is Status.SKIP
    assert "TOOL_SHARED_SECRET is not set on the service" in format_checks(checks)


def test_secret_that_differs_from_the_service_fails(start_app: StartApp) -> None:
    result = statuses(run_checks(start_app(), RULES, "another-secret"))
    assert result["tools refuse a call without the secret"] is Status.PASS
    assert result["tools accept the secret"] is Status.FAIL


def test_page_without_agent_fails(start_app: StartApp) -> None:
    result = statuses(run_checks(start_app(ELEVENLABS_AGENT_ID=""), RULES, SECRET))
    assert result["demo page has the agent widget"] is Status.FAIL


def test_open_tool_routes_and_unreachable_host_fail() -> None:
    def open_backend(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/":
            return httpx.Response(200, text="<elevenlabs-convai></elevenlabs-convai>")
        return httpx.Response(200, json={"ok": True, "in_service_area": True, "slots": []})

    with httpx.Client(base_url="https://x", transport=httpx.MockTransport(open_backend)) as http:
        result = statuses(run_checks(http, RULES, SECRET))
    assert result["tools refuse a call without the secret"] is Status.FAIL
    assert result["tools refuse a wrong secret"] is Status.FAIL
    assert result["post-call webhook refuses unsigned requests"] is Status.FAIL

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    with httpx.Client(base_url="https://x", transport=httpx.MockTransport(unreachable)) as http:
        checks = run_checks(http, RULES, SECRET)
    assert {check.status for check in checks} == {Status.FAIL}
    assert "ConnectError" in checks[0].detail


def test_calendar_failure_is_reported_with_its_reason() -> None:
    def backend(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tools/get_available_slots":
            return httpx.Response(200, json={"ok": False, "reason": "calendar_unavailable"})
        return httpx.Response(200, json={"ok": True, "in_service_area": True})

    with httpx.Client(base_url="https://x", transport=httpx.MockTransport(backend)) as http:
        checks = run_checks(http, RULES, SECRET)
    calendar = next(c for c in checks if c.name == "calendar is readable from the service")
    assert calendar.status is Status.FAIL
    assert "calendar_unavailable" in calendar.detail


def test_report_never_prints_the_secret(start_app: StartApp) -> None:
    report = format_checks(run_checks(start_app(), RULES, SECRET))
    assert SECRET not in report
    assert report.endswith("No check failed")


def test_cli_needs_an_address(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BACKEND_URL", "")
    get_settings.cache_clear()
    try:
        assert main([]) == 1
    finally:
        get_settings.cache_clear()
    assert "address of the backend" in capsys.readouterr().out
