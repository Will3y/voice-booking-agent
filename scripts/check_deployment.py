"""Smoke test of a running backend, local or deployed. It changes nothing.

    uv run python -m scripts.check_deployment https://<service>.run.app

Checks what a deployment can get wrong without any error at deploy time: the
container answers, the demo page knows the agent, the tool routes refuse
callers that do not have the secret, and the post-call webhook refuses unsigned
requests. When TOOL_SHARED_SECRET is available (environment or .env), it also
calls the two read-only tools, which proves that the service can read the
Google calendar with its own identity.

Exit code: 0 when nothing failed, 1 otherwise.
"""

import argparse
import io
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

import httpx

from app.config import get_settings
from app.deps import get_rules
from app.rules import BusinessRules
from app.security import TOOL_SECRET_HEADER

WEBHOOK_PATH = "/webhooks/elevenlabs/post-call"


class Status(StrEnum):
    """Python note: a StrEnum member *is* a string, so `f"{Status.PASS}"` prints
    "PASS" directly. It is the closest thing to a TS union of string literals
    that still gives one place to list the allowed values."""

    PASS = "PASS"  # noqa: S105 - a status label, not a password
    FAIL = "FAIL"
    SKIP = "SKIP"
    OFF = "OFF"


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str
    seconds: float = 0.0


def run_checks(
    http: httpx.Client, rules: BusinessRules, secret: str, *, require_webhook: bool = False
) -> list[Check]:
    """Run every check against the backend `http` points to.

    Takes an httpx.Client instead of a URL on purpose: FastAPI's TestClient is
    an httpx.Client too, so the tests run this exact function against the real
    application, in memory, without any network.
    """
    checks = [
        _timed("container answers", lambda: _health(http)),
        _timed("demo page has the agent widget", lambda: _demo_page(http)),
        _timed("tools refuse a call without the secret", lambda: _tool_refused(http, None)),
        _timed("tools refuse a wrong secret", lambda: _tool_refused(http, "not-the-secret")),
        _timed("post-call webhook refuses unsigned requests", lambda: _webhook(http)),
    ]
    if not secret:
        skipped = "TOOL_SHARED_SECRET is not set here: authenticated checks not run"
        checks.append(Check("tools accept the secret", Status.SKIP, skipped))
        checks.append(Check("calendar is readable from the service", Status.SKIP, skipped))
    else:
        headers = {TOOL_SECRET_HEADER: secret}
        postal_code = sorted(rules.postal_codes)[0]
        service_type = next(iter(rules.service_types))
        checks.append(
            _timed("tools accept the secret", lambda: _service_area(http, headers, postal_code))
        )
        checks.append(
            _timed(
                "calendar is readable from the service",
                lambda: _slots(http, headers, service_type),
            )
        )
    if require_webhook:
        # OFF is a valid state while the webhook is not set up; with
        # --require-webhook it becomes a failure.
        checks = [
            Check(c.name, Status.FAIL, c.detail, c.seconds) if c.status is Status.OFF else c
            for c in checks
        ]
    return checks


def _timed(name: str, check: Callable[[], tuple[Status, str]]) -> Check:
    started = time.perf_counter()
    try:
        status, detail = check()
    except httpx.HTTPError as exc:
        # Network-level failure (DNS, TLS, timeout): report it, keep going.
        status, detail = Status.FAIL, f"{type(exc).__name__}: {exc}"
    return Check(name, status, detail, time.perf_counter() - started)


def _health(http: httpx.Client) -> tuple[Status, str]:
    response = http.get("/health")
    if response.status_code == 200 and _json(response) == {"status": "ok"}:
        return Status.PASS, "GET /health -> 200"
    return Status.FAIL, f"GET /health -> {response.status_code}"


def _demo_page(http: httpx.Client) -> tuple[Status, str]:
    response = http.get("/")
    if response.status_code != 200:
        return Status.FAIL, f"GET / -> {response.status_code}"
    if "<elevenlabs-convai" not in response.text:
        return Status.FAIL, "page served without the widget: ELEVENLABS_AGENT_ID is not set"
    return Status.PASS, "GET / -> 200, widget present"


def _tool_refused(http: httpx.Client, secret: str | None) -> tuple[Status, str]:
    headers = {} if secret is None else {TOOL_SECRET_HEADER: secret}
    response = http.post(
        "/tools/check_service_area", json={"postal_code": "75001"}, headers=headers
    )
    if response.status_code == 401:
        return Status.PASS, "-> 401"
    if response.status_code == 503:
        return Status.FAIL, "-> 503: TOOL_SHARED_SECRET is not set on the service"
    if response.status_code == 200:
        return Status.FAIL, "-> 200: the tool routes are open to anyone"
    return Status.FAIL, f"-> {response.status_code}"


def _webhook(http: httpx.Client) -> tuple[Status, str]:
    response = http.post(WEBHOOK_PATH, json={})
    if response.status_code == 401:
        return Status.PASS, "-> 401, signature required"
    if response.status_code == 503:
        return Status.OFF, "-> 503: no webhook secret on the service, call history is not recorded"
    return Status.FAIL, f"-> {response.status_code}"


def _service_area(
    http: httpx.Client, headers: dict[str, str], postal_code: str
) -> tuple[Status, str]:
    response = http.post(
        "/tools/check_service_area", json={"postal_code": postal_code}, headers=headers
    )
    body = _json(response)
    if response.status_code == 200 and body.get("in_service_area") is True:
        return Status.PASS, f"{postal_code} is in the service area"
    if response.status_code == 401:
        return Status.FAIL, "-> 401: the secret here is not the one the service uses"
    return Status.FAIL, f"-> {response.status_code} {body.get('reason', '')}".rstrip()


def _slots(http: httpx.Client, headers: dict[str, str], service_type: str) -> tuple[Status, str]:
    response = http.post(
        "/tools/get_available_slots", json={"service_type": service_type}, headers=headers
    )
    body = _json(response)
    if response.status_code == 200 and body.get("ok") is True:
        slots = body.get("slots")
        count = len(slots) if isinstance(slots, list) else 0
        return Status.PASS, f"{count} slot(s) offered for {service_type}"
    if response.status_code == 200:
        # The backend answered {"ok": false, "reason": ...}: say which reason.
        return Status.FAIL, f"tool answered reason={body.get('reason')}"
    return Status.FAIL, f"-> {response.status_code}"


def _json(response: httpx.Response) -> dict[str, object]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def format_checks(checks: list[Check]) -> str:
    lines = [
        f"{check.status:<4}  {check.name:<45}  {check.seconds:5.2f}s  {check.detail}"
        for check in checks
    ]
    failed = sum(check.status is Status.FAIL for check in checks)
    lines.append(f"{failed} check(s) failed" if failed else "No check failed")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to a legacy encoding that garbles accents.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Smoke test of a running backend (read-only).")
    parser.add_argument(
        "url", nargs="?", help="address of the backend; defaults to BACKEND_URL from the settings"
    )
    parser.add_argument(
        "--require-webhook",
        action="store_true",
        help="fail when the post-call webhook is not configured on the service",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    url = args.url or settings.backend_url
    if not url.startswith(("http://", "https://")):
        print("Give the address of the backend, or set BACKEND_URL.")
        return 1

    # 30 s: the first request after a quiet period waits for a new container.
    with httpx.Client(base_url=url.rstrip("/"), timeout=30.0) as http:
        checks = run_checks(
            http,
            get_rules(),
            settings.tool_shared_secret.get_secret_value(),
            require_webhook=args.require_webhook,
        )
    print(url)
    print(format_checks(checks))
    return 1 if any(check.status is Status.FAIL for check in checks) else 0


if __name__ == "__main__":
    sys.exit(main())
