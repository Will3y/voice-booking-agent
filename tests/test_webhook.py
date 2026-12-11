"""Post-call webhook: signature, storage, outcome, idempotence and purge."""

import hashlib
import hmac
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from elevenlabs.errors import BadRequestError
from elevenlabs.webhooks_custom import WebhooksClient
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from agent.setup_agent import (
    WEBHOOK_NAME,
    ElevenLabsClient,
    build_agent_payload,
    load_agent_config,
)
from agent.setup_webhook import main as setup_webhook_main
from app.calendar.memory import InMemoryCalendar
from app.config import Settings, get_settings
from app.db import get_session
from app.deps import get_calendar, get_now, get_rules
from app.history import purge_old_records
from app.main import app
from app.models import BookingEvent, CallRecord, Message
from app.rules import load_rules
from app.security import WebhookSignatureError, verify_webhook_signature

WEBHOOK_SECRET = "wsec_test"
TOOL_SECRET = "tool-secret"
AGENT_ID = "agent_test"
PARIS = ZoneInfo("Europe/Paris")
NOW = datetime(2027, 1, 4, 10, 17, tzinfo=PARIS)
RULES = load_rules(Path("config/rules.yaml"))
URL = "/webhooks/elevenlabs/post-call"


def sign(body: bytes, secret: str = WEBHOOK_SECRET, timestamp: int | None = None) -> str:
    """Build the header the way ElevenLabs does."""
    stamp = str(int(time.time()) if timestamp is None else timestamp)
    digest = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={stamp},v0={digest}"


def event(conversation_id: str = "conv_1", **overrides: Any) -> bytes:
    payload: dict[str, Any] = {
        "type": "post_call_transcription",
        "event_timestamp": 1_800_000_000,
        "data": {
            "agent_id": AGENT_ID,
            "conversation_id": conversation_id,
            "status": "done",
            "transcript": [
                {"role": "agent", "message": "Bonjour, je suis l'assistant vocal de Nicolas."},
                {"role": "user", "message": "Je voudrais un rendez-vous."},
                {
                    "role": "agent",
                    "message": None,
                    "tool_calls": [{"tool_name": "check_service_area", "params_as_json": "{}"}],
                },
                {"role": "agent", "message": "C'est noté."},
            ],
            "metadata": {"start_time_unix_secs": 1_800_000_000, "call_duration_secs": 95},
            "analysis": {
                "call_successful": "success",
                "transcript_summary": "L'appelant a pris un rendez-vous.",
                "data_collection_results": {},
            },
        },
    }
    payload["data"].update(overrides)
    return json.dumps(payload, ensure_ascii=False).encode()


# --- Signature ---------------------------------------------------------------------


def test_valid_signature_is_accepted() -> None:
    body = event()
    verify_webhook_signature(body, sign(body), WEBHOOK_SECRET, time.time())


@pytest.mark.parametrize(
    ("header", "reason"),
    [
        (None, "missing"),
        ("", "missing"),
        ("v0=abc", "malformed"),
        ("t=notanumber,v0=abc", "malformed"),
        ("t=1700000000", "malformed"),
    ],
)
def test_unusable_headers_are_rejected(header: str | None, reason: str) -> None:
    with pytest.raises(WebhookSignatureError, match=reason):
        verify_webhook_signature(event(), header, WEBHOOK_SECRET, time.time())


def test_wrong_secret_tampered_body_and_replay_are_rejected() -> None:
    body = event()
    now = time.time()

    with pytest.raises(WebhookSignatureError, match="does not match"):
        verify_webhook_signature(body, sign(body, secret="other"), WEBHOOK_SECRET, now)

    with pytest.raises(WebhookSignatureError, match="does not match"):
        verify_webhook_signature(body + b" ", sign(body), WEBHOOK_SECRET, now)

    an_hour_ago = int(now) - 3600
    with pytest.raises(WebhookSignatureError, match="tolerance"):
        verify_webhook_signature(body, sign(body, timestamp=an_hour_ago), WEBHOOK_SECRET, now)

    far_future = int(now) + 3600
    with pytest.raises(WebhookSignatureError, match="tolerance"):
        verify_webhook_signature(body, sign(body, timestamp=far_future), WEBHOOK_SECRET, now)


def test_unset_secret_never_validates_anything() -> None:
    body = event()
    with pytest.raises(WebhookSignatureError, match="not configured"):
        verify_webhook_signature(body, sign(body, secret=""), "", time.time())


def test_our_verification_agrees_with_the_official_sdk() -> None:
    """The algorithm is not in the docs, only in the SDK: check both ways against it."""
    body = event()
    header = sign(body)
    # `self` is unused by the SDK method, so it can be called without a client.
    parsed = WebhooksClient.construct_event(
        None,  # type: ignore[arg-type]
        rawBody=body.decode(),
        sig_header=header,
        secret=WEBHOOK_SECRET,
    )
    assert parsed["data"]["conversation_id"] == "conv_1"

    with pytest.raises(BadRequestError):
        WebhooksClient.construct_event(
            None,  # type: ignore[arg-type]
            rawBody=body.decode(),
            sig_header=sign(body, secret="other"),
            secret=WEBHOOK_SECRET,
        )


# --- Route ---------------------------------------------------------------------------


@pytest.fixture
def engine() -> Engine:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    return engine


@pytest.fixture
def client(engine: Engine) -> Iterator[TestClient]:
    def session_override() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    calendar = InMemoryCalendar()
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None,
        tool_shared_secret=TOOL_SECRET,
        elevenlabs_webhook_secret=WEBHOOK_SECRET,
        elevenlabs_agent_id=AGENT_ID,
        retention_days=30,
    )
    app.dependency_overrides[get_rules] = lambda: RULES
    app.dependency_overrides[get_calendar] = lambda: calendar
    app.dependency_overrides[get_now] = lambda: NOW
    app.dependency_overrides[get_session] = session_override
    yield TestClient(app)
    app.dependency_overrides.clear()


def deliver(client: TestClient, body: bytes, header: str | None = None) -> httpx.Response:
    headers = {"ElevenLabs-Signature": sign(body) if header is None else header}
    return client.post(URL, content=body, headers={**headers, "Content-Type": "application/json"})


def stored_calls(engine: Engine) -> list[CallRecord]:
    with Session(engine) as session:
        return list(session.exec(select(CallRecord)))


def test_call_is_stored_with_transcript_duration_and_tools(
    client: TestClient, engine: Engine
) -> None:
    response = deliver(client, event())

    assert response.status_code == 200
    assert response.json() == {"status": "stored"}
    (call,) = stored_calls(engine)
    assert call.conversation_id == "conv_1"
    assert call.duration_secs == 95
    assert call.summary == "L'appelant a pris un rendez-vous."
    assert json.loads(call.tools_used) == ["check_service_area"]
    transcript = json.loads(call.transcript)
    assert transcript[1] == {"role": "user", "message": "Je voudrais un rendez-vous."}
    assert len(transcript) == 3  # the turn that only carried a tool call has no text


def test_outcome_comes_from_what_the_tools_really_did(client: TestClient, engine: Engine) -> None:
    booked = client.post(
        "/tools/create_booking",
        headers={"X-Tool-Secret": TOOL_SECRET},
        json={
            "name": "Jean Dupont",
            "phone": "0612345678",
            "address": "12 rue de la Paix",
            "postal_code": "77240",
            "service_type": "installation_simple",
            "start": "2027-01-05T10:30:00+01:00",
            "conversation_id": "conv_booked",
        },
    ).json()
    assert booked["ok"] is True
    client.post(
        "/tools/leave_message",
        headers={"X-Tool-Secret": TOOL_SECRET},
        json={"name": "A", "phone": "0612345678", "message": "m", "conversation_id": "conv_msg"},
    )

    # The LLM analysis claims "abandoned" for both: the recorded facts win.
    wrong = {"analysis": {"data_collection_results": {"outcome": {"value": "abandoned"}}}}
    deliver(client, event("conv_booked", **wrong))
    deliver(client, event("conv_msg", **wrong))

    outcomes = {call.conversation_id: call.outcome for call in stored_calls(engine)}
    assert outcomes == {"conv_booked": "booked", "conv_msg": "message"}


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ({"outcome": {"data_collection_id": "outcome", "value": "cancelled"}}, "cancelled"),
        ({"outcome": "message"}, "message"),  # bare value instead of an object
        ({"outcome": {"value": "something else"}}, "abandoned"),
        ({}, "abandoned"),
    ],
)
def test_outcome_falls_back_to_the_analysis_then_to_abandoned(
    client: TestClient, engine: Engine, results: dict[str, Any], expected: str
) -> None:
    deliver(client, event(analysis={"data_collection_results": results}))
    assert stored_calls(engine)[0].outcome == expected


def test_same_event_delivered_twice_is_stored_once(client: TestClient, engine: Engine) -> None:
    assert deliver(client, event()).json() == {"status": "stored"}
    assert deliver(client, event()).json() == {"status": "duplicate"}
    assert len(stored_calls(engine)) == 1


def test_other_agents_and_other_events_are_acknowledged_but_not_stored(
    client: TestClient, engine: Engine
) -> None:
    other_agent = deliver(client, event(agent_id="agent_of_someone_else"))
    assert (other_agent.status_code, other_agent.json()) == (200, {"status": "ignored"})

    audio = json.dumps(
        {"type": "post_call_audio", "data": {"agent_id": AGENT_ID, "conversation_id": "c"}}
    ).encode()
    assert deliver(client, audio).json() == {"status": "ignored"}
    assert stored_calls(engine) == []


@pytest.mark.parametrize("header", ["", "t=1,v0=00", "t=9999999999,v0=00"])
def test_unsigned_or_badly_signed_requests_are_rejected(
    client: TestClient, engine: Engine, header: str
) -> None:
    assert deliver(client, event(), header=header).status_code == 401
    assert stored_calls(engine) == []


def test_signed_but_unexpected_payload_is_a_400(client: TestClient) -> None:
    assert deliver(client, b'{"hello": "world"}').status_code == 400


def test_webhook_is_closed_when_no_secret_is_configured(client: TestClient) -> None:
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None)
    assert deliver(client, event()).status_code == 503


# --- Purge ------------------------------------------------------------------------------


def test_purge_deletes_only_what_is_older_than_the_retention(engine: Engine) -> None:
    now = datetime(2027, 3, 1, 12, 0, tzinfo=UTC)
    old, recent = now - timedelta(days=31), now - timedelta(days=29)
    with Session(engine) as session:
        for stamp, tag in ((old, "old"), (recent, "recent")):
            session.add(CallRecord(conversation_id=tag, outcome="booked", created_at=stamp))
            session.add(Message(name=tag, phone="+33612345678", message="m", created_at=stamp))
            session.add(
                BookingEvent(
                    action="created",
                    booking_id=tag,
                    service_type="depannage",
                    start=stamp,
                    created_at=stamp,
                )
            )
        session.commit()

        assert purge_old_records(session, now, retention_days=30) == 3

        assert [call.conversation_id for call in session.exec(select(CallRecord))] == ["recent"]
        assert [message.name for message in session.exec(select(Message))] == ["recent"]
        assert [e.booking_id for e in session.exec(select(BookingEvent))] == ["recent"]


def test_each_delivery_also_purges_old_calls(client: TestClient, engine: Engine) -> None:
    with Session(engine) as session:
        long_ago = datetime.now(UTC) - timedelta(days=400)
        session.add(CallRecord(conversation_id="ancient", outcome="booked", created_at=long_ago))
        session.commit()

    deliver(client, event("fresh"))

    assert [call.conversation_id for call in stored_calls(engine)] == ["fresh"]


# --- Configuration scripts -----------------------------------------------------------------


def test_agent_payload_attaches_the_webhook_only_when_there_is_one() -> None:
    config = load_agent_config()
    without = build_agent_payload(config, RULES, "PROMPT", [])
    attached = build_agent_payload(config, RULES, "PROMPT", [], webhook_id="wh_1")
    assert "workspace_overrides" not in without["platform_settings"]
    assert attached["platform_settings"]["workspace_overrides"] == {
        "webhooks": {"post_call_webhook_id": "wh_1", "events": ["transcript"]}
    }


def test_find_webhook_ignores_disabled_and_other_webhooks() -> None:
    listing = {
        "webhooks": [
            {"webhook_id": "wh_other", "name": "something else", "is_disabled": False},
            {"webhook_id": "wh_off", "name": WEBHOOK_NAME, "is_disabled": True},
            {"webhook_id": "wh_ok", "name": WEBHOOK_NAME, "is_disabled": False},
        ]
    }
    http = httpx.Client(
        base_url="https://api.example.test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=listing)),
    )
    assert ElevenLabsClient(http).find_webhook(WEBHOOK_NAME) == "wh_ok"


def test_setup_webhook_refuses_to_run_without_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ELEVENLABS_API_KEY", "")
    monkeypatch.setenv("BACKEND_URL", "")
    get_settings.cache_clear()
    assert setup_webhook_main([]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""  # standard output is reserved for the secret
    assert "required" in captured.err
    get_settings.cache_clear()
