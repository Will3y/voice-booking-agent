"""The agent definition (prompt, tools.json, agent.yaml) and the script that applies it.

The important tests here are the contract ones: tools.json is what the LLM is
told it can send, the Pydantic models are what the backend accepts. If the two
drift apart, calls fail in production while every other test stays green.
"""

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from agent.setup_agent import (
    AGENT_DIR,
    ElevenLabsClient,
    build_agent_payload,
    load_agent_config,
    load_tool_configs,
    main,
    render_prompt,
)
from app.config import get_settings
from app.main import app
from app.rules import Period, load_rules
from app.tools.availability import GetAvailableSlotsInput
from app.tools.booking import (
    CancelBookingInput,
    CreateBookingInput,
    FindBookingInput,
    RescheduleBookingInput,
)
from app.tools.messages import LeaveMessageInput
from app.tools.zone import CheckServiceAreaInput

RULES = load_rules(Path("config/rules.yaml"))
CONFIG = load_agent_config()
TOOLS = load_tool_configs(AGENT_DIR / "tools.json", "https://api.example.test/", "sec_123")
TEMPLATE = (AGENT_DIR / "system_prompt.md").read_text(encoding="utf-8")

INPUT_MODELS: dict[str, type[BaseModel]] = {
    "check_service_area": CheckServiceAreaInput,
    "get_available_slots": GetAvailableSlotsInput,
    "create_booking": CreateBookingInput,
    "find_booking": FindBookingInput,
    "reschedule_booking": RescheduleBookingInput,
    "cancel_booking": CancelBookingInput,
    "leave_message": LeaveMessageInput,
}


def body_schema(tool: dict[str, Any]) -> dict[str, Any]:
    schema: dict[str, Any] = tool["api_schema"]["request_body_schema"]
    return schema


# --- Contract between tools.json and the backend --------------------------------


def test_every_backend_tool_is_declared_once() -> None:
    assert sorted(tool["name"] for tool in TOOLS) == sorted(INPUT_MODELS)


@pytest.mark.parametrize("tool", TOOLS, ids=lambda tool: tool["name"])
def test_tool_matches_its_route_and_input_model(tool: dict[str, Any]) -> None:
    name = tool["name"]
    api = tool["api_schema"]

    assert api["url"] == f"https://api.example.test/tools/{name}"
    assert api["method"] == "POST"
    assert f"/tools/{name}" in app.openapi()["paths"]

    model_schema = INPUT_MODELS[name].model_json_schema()
    declared = body_schema(tool)
    assert set(declared["properties"]) == set(model_schema["properties"])
    # conversation_id is optional for the backend but always sent by ElevenLabs.
    assert set(declared["required"]) == set(model_schema["required"]) | {"conversation_id"}


@pytest.mark.parametrize("tool", TOOLS, ids=lambda tool: tool["name"])
def test_tool_sends_the_secret_and_the_conversation_id(tool: dict[str, Any]) -> None:
    assert tool["api_schema"]["request_headers"] == {"X-Tool-Secret": {"secret_id": "sec_123"}}
    conversation_id = body_schema(tool)["properties"]["conversation_id"]
    assert conversation_id == {"type": "string", "dynamic_variable": "system__conversation_id"}


@pytest.mark.parametrize("tool", TOOLS, ids=lambda tool: tool["name"])
def test_every_llm_parameter_is_described(tool: dict[str, Any]) -> None:
    assert len(tool["description"]) > 40
    for name, prop in body_schema(tool)["properties"].items():
        if name != "conversation_id":
            # ElevenLabs allows a description or a variable binding, never both.
            assert prop.get("description"), f"{tool['name']}.{name} has no description"
            assert "dynamic_variable" not in prop


def test_enums_match_the_business_rules() -> None:
    by_name = {tool["name"]: body_schema(tool)["properties"] for tool in TOOLS}
    services = list(RULES.service_types)
    assert by_name["get_available_slots"]["service_type"]["enum"] == services
    assert by_name["create_booking"]["service_type"]["enum"] == services
    assert by_name["get_available_slots"]["preferred_period"]["enum"] == [p.value for p in Period]


def test_no_placeholder_is_left_in_the_tools() -> None:
    assert "${" not in json.dumps(TOOLS)


# --- Prompt ------------------------------------------------------------------------


def test_prompt_is_fully_rendered() -> None:
    prompt = render_prompt(TEMPLATE, CONFIG, RULES)
    assert "<<" not in prompt
    assert "{{system__time}}" in prompt  # left for ElevenLabs to resolve
    for key, service in RULES.service_types.items():
        assert f"`{key}` : {service.label}" in prompt
    assert "installation complète, durée 2 h" in prompt


def test_prompt_only_mentions_tools_that_exist() -> None:
    prompt = render_prompt(TEMPLATE, CONFIG, RULES)
    mentioned = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", prompt)) - set(RULES.service_types)
    assert mentioned == set(INPUT_MODELS)


def test_recording_is_announced_only_when_enabled() -> None:
    recorded = CONFIG.model_copy(update={"record_calls": True})
    assert CONFIG.recording_notice not in CONFIG.first_message
    assert CONFIG.recording_notice in recorded.first_message
    assert "n'est pas enregistré" in render_prompt(TEMPLATE, CONFIG, RULES)
    assert "L'appel est enregistré" in render_prompt(TEMPLATE, recorded, RULES)


def test_unknown_placeholder_is_an_error() -> None:
    with pytest.raises(ValueError, match="PLACEHOLDER"):
        render_prompt("Bonjour <<TYPO>>", CONFIG, RULES)


# --- Agent payload -----------------------------------------------------------------


def test_agent_payload() -> None:
    payload = build_agent_payload(CONFIG, RULES, "PROMPT", ["tool_a", "tool_b"])
    agent = payload["conversation_config"]["agent"]
    assert agent["language"] == "fr"
    assert agent["first_message"].startswith("Bonjour")
    assert agent["prompt"]["prompt"] == "PROMPT"
    assert agent["prompt"]["tool_ids"] == ["tool_a", "tool_b"]
    assert agent["prompt"]["timezone"] == "Europe/Paris"
    assert "voice_id" not in payload["conversation_config"]["tts"]  # empty in agent.yaml
    settings = payload["platform_settings"]
    assert settings["auth"] == {"enable_auth": False}
    assert settings["privacy"] == {"record_voice": False, "retention_days": 30}
    assert "booked" in settings["data_collection"]["outcome"]["enum"]


# --- ElevenLabs client: create or update --------------------------------------------


class FakeElevenLabs:
    """Records calls and answers like the API, with a configurable existing state."""

    def __init__(self, existing: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.existing = existing or {}
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
        if request.method == "GET":
            key = path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={key: self.existing.get(key, [])})
        return httpx.Response(
            200, json={"id": "new_tool", "secret_id": "new_secret", "agent_id": "new_agent"}
        )

    def writes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.calls if method != "GET"]


def make_client(fake: FakeElevenLabs) -> ElevenLabsClient:
    http = httpx.Client(base_url="https://api.example.test", transport=httpx.MockTransport(fake))
    return ElevenLabsClient(http)


def test_first_run_creates_everything() -> None:
    fake = FakeElevenLabs()
    client = make_client(fake)

    assert client.ensure_secret("s", "value") == "new_secret"
    assert client.upsert_tool(TOOLS[0]) == "new_tool"
    assert client.find_agent("agent") is None
    assert client.upsert_agent(None, {"name": "agent"}) == "new_agent"

    assert fake.writes() == [
        ("POST", "/v1/convai/secrets"),
        ("POST", "/v1/convai/tools"),
        ("POST", "/v1/convai/agents/create"),
    ]
    assert fake.calls[1][2] == {"type": "new", "name": "s", "value": "value"}
    assert fake.calls[3][2] == {"tool_config": TOOLS[0]}


def test_second_run_updates_in_place() -> None:
    fake = FakeElevenLabs(
        {
            "secrets": [{"secret_id": "sec_1", "name": "s"}],
            # A tool whose name merely starts the same must not be matched.
            "tools": [
                {"id": "other", "tool_config": {"name": "check_service_area_v2"}},
                {"id": "tool_1", "tool_config": {"name": "check_service_area"}},
            ],
            "agents": [{"agent_id": "agent_1", "name": "agent"}],
        }
    )
    client = make_client(fake)

    assert client.ensure_secret("s", "rotated") == "sec_1"
    assert client.upsert_tool(TOOLS[0]) == "tool_1"
    agent_id = client.find_agent("agent")
    assert client.upsert_agent(agent_id, {"name": "agent"}) == "agent_1"

    assert fake.writes() == [
        ("PATCH", "/v1/convai/secrets/sec_1"),
        ("PATCH", "/v1/convai/tools/tool_1"),
        ("PATCH", "/v1/convai/agents/agent_1"),
    ]


def test_listing_follows_pagination() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "cursor" not in request.url.params:
            return httpx.Response(200, json={"agents": [], "next_cursor": "c2", "has_more": True})
        return httpx.Response(200, json={"agents": [{"agent_id": "agent_9", "name": "agent"}]})

    http = httpx.Client(base_url="https://api.example.test", transport=httpx.MockTransport(handler))
    assert ElevenLabsClient(http).find_agent("agent") == "agent_9"


# --- Command line --------------------------------------------------------------------


@pytest.fixture
def clean_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Run from the repo root but ignore the developer's own .env values.
    for name in ("ELEVENLABS_API_KEY", "TOOL_SHARED_SECRET", "BACKEND_URL", "ELEVENLABS_AGENT_ID"):
        monkeypatch.setenv(name, "")
    get_settings.cache_clear()


def test_dry_run_prints_the_payloads_without_any_secret(
    clean_settings: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TOOL_SHARED_SECRET", "do-not-print-me")
    get_settings.cache_clear()

    assert main(["--dry-run"]) == 0

    printed = capsys.readouterr().out
    payload = json.loads(printed)
    assert len(payload["tools"]) == 7
    assert payload["agent"]["conversation_config"]["agent"]["language"] == "fr"
    assert "do-not-print-me" not in printed
    get_settings.cache_clear()


def test_real_run_stops_when_settings_are_missing(
    clean_settings: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([]) == 1
    assert "ELEVENLABS_API_KEY" in capsys.readouterr().out
    get_settings.cache_clear()


def test_real_run_refuses_a_non_public_backend_url(
    clean_settings: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ELEVENLABS_API_KEY", "key")
    monkeypatch.setenv("TOOL_SHARED_SECRET", "secret")
    monkeypatch.setenv("BACKEND_URL", "http://localhost:8000")
    get_settings.cache_clear()
    assert main([]) == 1
    assert "https://" in capsys.readouterr().out
    get_settings.cache_clear()
