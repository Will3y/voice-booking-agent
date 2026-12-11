"""The evaluation harness, tested without calling ElevenLabs.

The important tests are the contract ones: during an evaluation the tools are
mocked, so a mock that does not look like a real answer of the backend would
make the evaluation judge the agent on a world that does not exist.
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from agent.setup_agent import AGENT_DIR, load_tool_configs
from app.calendar.slots import validate_slot
from app.rules import SlotRejection, load_rules
from app.tools.availability import GetAvailableSlotsResult
from app.tools.booking import (
    BookingOut,
    CancelBookingResult,
    CreateBookingResult,
    FindBookingResult,
    RescheduleBookingResult,
)
from app.tools.common import SlotOut, ToolFailure
from app.tools.messages import LeaveMessageResult
from app.tools.zone import CheckServiceAreaResult
from evaluation.client import EvaluationTimeoutError, TestingClient
from evaluation.evaluate import main
from evaluation.report import ReportContext, render_report
from evaluation.results import parse_invocation
from evaluation.scenarios import (
    SCENARIO_DIR,
    SLOT_COUNT,
    TEST_NAME_PREFIX,
    LoadedScenario,
    build_test_payload,
    load_scenarios,
    placeholders,
)

RULES = load_rules(Path("config/rules.yaml"))
NOW = datetime(2026, 1, 5, 10, 0, tzinfo=RULES.tz)  # a Monday morning
SCENARIOS = load_scenarios(RULES, NOW)
TOOLS = {
    tool["name"]: tool
    for tool in load_tool_configs(AGENT_DIR / "tools.json", "https://backend.test", "secret-id")
}
TOOL_IDS = {name: f"tool_{name}" for name in TOOLS}

# What each tool answers on success, as declared by the backend itself.
RESULT_MODELS: dict[str, type[BaseModel]] = {
    "check_service_area": CheckServiceAreaResult,
    "get_available_slots": GetAvailableSlotsResult,
    "create_booking": CreateBookingResult,
    "find_booking": FindBookingResult,
    "reschedule_booking": RescheduleBookingResult,
    "cancel_booking": CancelBookingResult,
    "leave_message": LeaveMessageResult,
}
NESTED_MODELS: dict[str, type[BaseModel]] = {"booking": BookingOut}
NESTED_LIST_MODELS: dict[str, type[BaseModel]] = {"slots": SlotOut, "bookings": BookingOut}
# Refusal codes the backend can really produce.
FAILURE_REASONS = {rejection.value for rejection in SlotRejection} | {
    "invalid_postal_code",
    "invalid_phone",
    "outside_service_area",
    "unknown_service_type",
    "no_booking_found",
    "booking_not_found",
    "booking_in_the_past",
    "message_not_saved",
}


def by_id(scenario_id: str) -> LoadedScenario:
    return next(loaded for loaded in SCENARIOS if loaded.scenario.id == scenario_id)


# --- Scenario files ------------------------------------------------------------


def test_the_scenarios_cover_the_expected_situations() -> None:
    ids = {loaded.scenario.id for loaded in SCENARIOS}
    assert 8 <= len(SCENARIOS) <= 12
    assert {
        "simple_booking",
        "out_of_zone",
        "no_slot_available",
        "reschedule",
        "cancel",
        "confused_caller",
        "off_topic",
        "interruption",
        "misheard_number",
    } <= ids


def test_no_placeholder_is_left_in_a_scenario() -> None:
    for loaded in SCENARIOS:
        assert "${" not in loaded.model_dump_json(), loaded.scenario.id


def test_caller_prompt_starts_with_the_shared_instructions() -> None:
    loaded = by_id("simple_booking")
    assert loaded.caller_prompt.startswith("Vous jouez une personne qui téléphone")
    assert "Claire Martin" in loaded.caller_prompt


@pytest.mark.parametrize("service_type", list(RULES.service_types))
def test_placeholder_slots_obey_the_business_rules(service_type: str) -> None:
    values = placeholders(RULES, NOW, service_type)
    duration = RULES.service_types[service_type].duration
    starts = [datetime.fromisoformat(values[f"SLOT_{n}_START"]) for n in range(1, SLOT_COUNT + 1)]

    assert starts == sorted(set(starts))  # distinct and chronological
    for start in starts:
        assert validate_slot(RULES, start, duration, [], NOW) is None


def test_unknown_placeholder_is_reported_with_the_file_name(tmp_path: Path) -> None:
    (tmp_path / "_defaults.yaml").write_text("caller_preamble: x\nmocks: {}\n", encoding="utf-8")
    (tmp_path / "01_bad.yaml").write_text(
        "id: bad\ntitle: t\nchecks: c\ncaller: c\nsuccess: ['${NOT_A_PLACEHOLDER}']\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r"01_bad\.yaml.*NOT_A_PLACEHOLDER"):
        load_scenarios(RULES, NOW, tmp_path)


def test_unknown_service_type_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "_defaults.yaml").write_text("caller_preamble: x\nmocks: {}\n", encoding="utf-8")
    (tmp_path / "01_bad.yaml").write_text(
        "id: bad\ntitle: t\nchecks: c\nservice_type: plumbing\ncaller: c\nsuccess: [s]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unknown service_type 'plumbing'"):
        load_scenarios(RULES, NOW, tmp_path)


# --- Contract between the mocks and the real backend -----------------------------


def all_mock_rules() -> list[tuple[str, str, int, dict[str, Any], list[str]]]:
    """(scenario id, tool, rule index, mocked answer, `when` parameters) for every rule."""
    return [
        (loaded.scenario.id, tool, index, rule.result, list(rule.when))
        for loaded in SCENARIOS
        for tool, rules in loaded.mocks.items()
        for index, rule in enumerate(rules)
    ]


def test_every_tool_is_mocked_in_every_scenario() -> None:
    # Otherwise a call to a forgotten tool would be an error in the simulation.
    for loaded in SCENARIOS:
        assert set(loaded.mocks) == set(TOOLS), loaded.scenario.id


def test_every_tool_has_an_answer_for_any_call() -> None:
    for loaded in SCENARIOS:
        for tool, rules in loaded.mocks.items():
            assert rules, f"{loaded.scenario.id}: {tool} has no rule"
            assert not rules[-1].when, (
                f"{loaded.scenario.id}: {tool} needs a last rule without when"
            )


@pytest.mark.parametrize(
    ("scenario_id", "tool", "index", "result", "when"),
    all_mock_rules(),
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_mocked_answer_has_the_shape_of_a_real_one(
    scenario_id: str, tool: str, index: int, result: dict[str, Any], when: list[str]
) -> None:
    if result.get("ok") is True:
        model = RESULT_MODELS[tool]
        model.model_validate(result)
        _assert_no_unknown_field(result, model)
        for key, nested in NESTED_MODELS.items():
            if key in result:
                _assert_no_unknown_field(result[key], nested)
        for key, nested in NESTED_LIST_MODELS.items():
            for item in result.get(key, []):
                _assert_no_unknown_field(item, nested)
    else:
        failure = ToolFailure.model_validate(result)
        assert set(result) == {"ok", "reason", "message"}
        assert failure.reason in FAILURE_REASONS

    # A condition must be on a parameter the LLM can actually send.
    parameters = TOOLS[tool]["api_schema"]["request_body_schema"]["properties"]
    assert set(when) <= set(parameters)


def _assert_no_unknown_field(data: dict[str, Any], model: type[BaseModel]) -> None:
    # The models ignore unknown fields, so validation alone would let a typo through.
    assert set(data) <= set(model.model_fields), f"unknown fields for {model.__name__}"


# --- Building the ElevenLabs test ------------------------------------------------


def test_payload_is_a_simulation_with_every_tool_mocked() -> None:
    loaded = by_id("slot_taken")
    payload = build_test_payload(loaded, TOOL_IDS)

    assert payload["type"] == "simulation"
    assert payload["name"] == TEST_NAME_PREFIX + "slot_taken"
    assert payload["simulation_scenario"] == loaded.caller_prompt
    assert payload["success_conditions"] == loaded.scenario.success
    # Never fall back to the real backend: an evaluation must not touch the calendar.
    assert payload["tool_mock_config"] == {
        "mocking_strategy": "all",
        "fallback_strategy": "raise_error",
    }
    assert set(payload["tool_mock_overrides"]) == set(TOOL_IDS.values())

    first, *_, last = payload["tool_mock_overrides"]["tool_create_booking"]
    slot_1 = placeholders(RULES, NOW, "depannage")["SLOT_1_START"]
    assert first["parameter_conditions"] == [
        {"path": "start", "eval": {"type": "regex", "pattern": "^" + slot_1[:16]}}
    ]
    assert json.loads(first["mock_result"])["reason"] == "conflict"
    assert last["parameter_conditions"] == []


def test_payload_refuses_a_mock_for_an_unknown_tool() -> None:
    with pytest.raises(ValueError, match="unknown tools"):
        build_test_payload(by_id("cancel"), {"check_service_area": "tool_1"})


# --- Client ----------------------------------------------------------------------


class FakeElevenLabs:
    """Just enough of the test API, with tests kept in memory."""

    def __init__(self, pending_polls: int = 0) -> None:
        self.tests: dict[str, dict[str, Any]] = {}
        self.run_bodies: list[dict[str, Any]] = []
        self.pending_polls = pending_polls

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if path == "/v1/convai/tools":
            search = request.url.params["search"]
            return httpx.Response(
                200, json={"tools": [{"id": f"tool_{search}", "tool_config": {"name": search}}]}
            )
        if path == "/v1/convai/agent-testing" and method == "GET":
            tests = [{"id": test_id, "name": test["name"]} for test_id, test in self.tests.items()]
            return httpx.Response(200, json={"tests": tests})
        if path == "/v1/convai/agent-testing/create":
            test_id = f"test_{len(self.tests) + 1}"
            self.tests[test_id] = json.loads(request.content)
            return httpx.Response(200, json={"id": test_id})
        if path.startswith("/v1/convai/agent-testing/") and method == "PUT":
            self.tests[path.rsplit("/", 1)[1]] = json.loads(request.content)
            return httpx.Response(200, json={})
        if path == "/v1/convai/agents/agent_1/run-tests":
            self.run_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"id": "suite_1", "test_runs": []})
        if path == "/v1/convai/test-invocations/suite_1":
            status = "pending" if self.pending_polls > 0 else "passed"
            self.pending_polls -= 1
            return httpx.Response(
                200, json={"id": "suite_1", "test_runs": [{"test_id": "test_1", "status": status}]}
            )
        return httpx.Response(404, json={"detail": f"unexpected {method} {path}"})


def client_for(fake: FakeElevenLabs) -> TestingClient:
    return TestingClient(
        httpx.Client(base_url="https://api.test", transport=httpx.MockTransport(fake))
    )


def test_upsert_creates_then_updates_the_test_of_the_same_name() -> None:
    fake = FakeElevenLabs()
    client = client_for(fake)
    payload = build_test_payload(by_id("cancel"), TOOL_IDS)

    first = client.upsert_test(payload)
    second = client.upsert_test({**payload, "simulation_max_turns": 7})

    assert first == second == "test_1"
    assert len(fake.tests) == 1
    assert fake.tests["test_1"]["simulation_max_turns"] == 7


def test_tool_ids_are_looked_up_by_exact_name() -> None:
    client = client_for(FakeElevenLabs())
    assert client.tool_ids(["cancel_booking"]) == {"cancel_booking": "tool_cancel_booking"}


def test_run_tests_sends_the_repeat_count_only_when_asked() -> None:
    fake = FakeElevenLabs()
    client = client_for(fake)

    assert client.run_tests("agent_1", ["test_1", "test_2"]) == "suite_1"
    client.run_tests("agent_1", ["test_1"], repeat_count=5)

    assert fake.run_bodies == [
        {"tests": [{"test_id": "test_1"}, {"test_id": "test_2"}]},
        {"tests": [{"test_id": "test_1"}], "repeat_count": 5},
    ]


def test_wait_polls_until_no_run_is_pending() -> None:
    client = client_for(FakeElevenLabs(pending_polls=2))
    naps: list[float] = []
    progress: list[tuple[int, int]] = []

    invocation = client.wait_for_invocation(
        "suite_1",
        poll_seconds=3,
        sleep=naps.append,
        on_progress=lambda done, total: progress.append((done, total)),
    )

    assert invocation["test_runs"][0]["status"] == "passed"
    assert naps == [3, 3]
    assert progress == [(0, 1), (0, 1), (1, 1)]


def test_wait_gives_up_after_the_timeout() -> None:
    client = client_for(FakeElevenLabs(pending_polls=100))
    ticks = iter(range(0, 1000, 10))  # a clock that advances 10 s per reading

    with pytest.raises(EvaluationTimeoutError, match="1 of 1 runs still pending"):
        client.wait_for_invocation(
            "suite_1", timeout_seconds=25, sleep=lambda _: None, clock=lambda: next(ticks)
        )


# --- Results and report ----------------------------------------------------------


def turn(role: str, message: str = "", **extra: Any) -> dict[str, Any]:
    return {"role": role, "message": message, **extra}


def call(name: str, request_id: str, **params: Any) -> dict[str, Any]:
    return {
        "tool_name": name,
        "request_id": request_id,
        "params_as_json": json.dumps(params, ensure_ascii=False),
    }


# Same shape as a real answer of GET /v1/convai/test-invocations/{id}, reduced
# to the fields the code reads plus the account details it must not leak.
INVOCATION: dict[str, Any] = {
    "id": "suite_1",
    "test_runs": [
        {
            "test_name": "voice-booking-agent / cancel",
            "status": "passed",
            "credits_used": 900,
            "metadata": {
                "workspace_id": "workspace-123",
                "ran_by_user_email": "someone@example.com",
            },
            "condition_result": {
                "result": "success",
                "rationale": {
                    "messages": ["Criterion 1 passed: le numéro a été répété."],
                    "summary": "Evaluation succeeded",
                },
            },
            "agent_responses": [
                turn("agent", "Bonjour, que puis-je faire pour vous ?"),
                turn("user", "Je veux annuler mon rendez-vous."),
                turn(
                    "agent",
                    producing_llm="some-llm",
                    tool_calls=[call("find_booking", "req_1", phone="0612345678")],
                ),
                turn(
                    "agent",
                    tool_results=[
                        {
                            "tool_name": "find_booking",
                            "request_id": "req_1",
                            "result_value": '{"ok": true, "bookings": []}',
                        }
                    ],
                ),
                turn("agent", "C'est annulé.", producing_llm="some-llm"),
                turn(
                    "agent",
                    tool_calls=[call("end_call", "req_2", system__message_to_speak="Au revoir !")],
                ),
                turn("agent", tool_results=[{"tool_name": "end_call", "request_id": "req_2"}]),
            ],
        },
        {
            "test_name": "voice-booking-agent / off_topic",
            "status": "failed",
            "credits_used": 700,
            "condition_result": {
                "result": "failure",
                "rationale": {"messages": ["Criterion 1 failed: un prix a été donné."]},
            },
            "agent_responses": [turn("agent", "Environ 100 euros.")],
        },
    ],
}


def test_parse_invocation_rebuilds_the_conversation() -> None:
    cancel, off_topic = parse_invocation(INVOCATION)

    assert cancel.passed
    assert cancel.credits == 900
    assert cancel.agent_llms == {"some-llm"}
    assert cancel.reasons == ("Criterion 1 passed: le numéro a été répété.",)
    assert [(line.speaker, line.text) for line in cancel.lines] == [
        ("agent", "Bonjour, que puis-je faire pour vous ?"),
        ("caller", "Je veux annuler mon rendez-vous."),
        ("tool", 'find_booking({"phone": "0612345678"}) -> {"ok": true, "bookings": []}'),
        ("agent", "C'est annulé."),
        ("agent", "Au revoir !"),
        ("tool", "end_call (the agent hangs up)"),
    ]
    assert not off_topic.passed
    assert off_topic.status == "failed"


def test_report_gives_verdicts_and_leaks_no_account_detail() -> None:
    cancel_run, off_topic_run = parse_invocation(INVOCATION)
    scenarios = [
        by_id("cancel").scenario,
        by_id("off_topic").scenario,
        by_id("reschedule").scenario,
    ]

    report = render_report(
        ReportContext(
            generated_at=NOW, agent_name="Agent de test", configured_llm="llm-x", repeat_count=1
        ),
        scenarios,
        {"cancel": [cancel_run], "off_topic": [off_topic_run]},
    )

    assert "**1 of 3 scenarios passed.**" in report
    assert "Run on 2026-01-05 at 10:00" in report
    assert "`some-llm`" in report
    assert "1600 ElevenLabs credits for 2 simulated calls" in report
    assert "| ✅ passed |" in report
    assert "| ❌ failed |" in report
    assert "| not run |" in report
    assert "- Criterion 1 failed: un prix a été donné." in report
    assert "- **Caller:** Je veux annuler mon rendez-vous." in report
    assert "- *tool* `find_booking(" in report
    assert "someone@example.com" not in report
    assert "workspace-123" not in report


def test_report_shows_the_failing_call_when_a_scenario_is_repeated() -> None:
    passed, failed = parse_invocation(INVOCATION)

    report = render_report(
        ReportContext(generated_at=NOW, agent_name="A", configured_llm="llm-x", repeat_count=2),
        [by_id("cancel").scenario],
        {"cancel": [passed, failed]},
    )

    assert "❌ 1/2 calls passed" in report
    assert "Environ 100 euros." in report
    assert "C'est annulé." not in report


# --- Command line ----------------------------------------------------------------


def test_dry_run_prints_one_test_per_scenario(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--dry-run"]) == 0

    payloads = json.loads(capsys.readouterr().out)
    assert [payload["name"] for payload in payloads] == [
        loaded.scenario.test_name for loaded in SCENARIOS
    ]


def test_dry_run_can_select_scenarios(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--dry-run", "--only", "cancel"]) == 0
    assert [p["name"] for p in json.loads(capsys.readouterr().out)] == [TEST_NAME_PREFIX + "cancel"]


def test_unknown_scenario_id_stops_before_any_call(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--only", "does_not_exist"]) == 2
    assert "unknown scenario ids" in capsys.readouterr().out


def test_scenario_directory_is_the_one_in_tests() -> None:
    assert Path("tests/scenarios").resolve() == SCENARIO_DIR


def test_goodbye_already_reported_as_a_message_is_not_repeated() -> None:
    invocation = {
        "test_runs": [
            {
                "test_name": "any",
                "status": "passed",
                "agent_responses": [
                    turn("agent", "Au revoir !"),
                    turn(
                        "agent",
                        tool_calls=[
                            call("end_call", "req_1", system__message_to_speak="Au revoir !")
                        ],
                    ),
                ],
            }
        ]
    }

    (run,) = parse_invocation(invocation)

    assert [line.text for line in run.lines] == ["Au revoir !", "end_call (the agent hangs up)"]
