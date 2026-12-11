"""Turn the raw answer of the ElevenLabs test API into what the report needs.

The API answer is large and loosely typed, and it carries account details
(workspace id, the e-mail of who ran the tests). Only the fields read here
ever reach the report.
"""

import json
from dataclasses import dataclass
from typing import Any, Literal

PASSED = "passed"
MAX_TOOL_TEXT = 400


@dataclass(frozen=True)
class Line:
    """One line of a transcript: something said, or a tool call with its answer."""

    speaker: Literal["agent", "caller", "tool"]
    text: str


@dataclass(frozen=True)
class RunResult:
    """One simulated call."""

    # Name of the ElevenLabs test, which is how a run is tied to its scenario.
    test_name: str
    status: str  # passed, failed, cancelled or pending
    # The judge's explanation, one entry per success criterion.
    reasons: tuple[str, ...]
    lines: tuple[Line, ...]
    credits: int | None
    # Which LLM actually produced the agent's turns, as reported by ElevenLabs.
    agent_llms: frozenset[str]

    @property
    def passed(self) -> bool:
        return self.status == PASSED


def parse_invocation(invocation: dict[str, Any]) -> list[RunResult]:
    return [_parse_run(run) for run in invocation.get("test_runs", [])]


def _parse_run(run: dict[str, Any]) -> RunResult:
    rationale = (run.get("condition_result") or {}).get("rationale") or {}
    turns = run.get("agent_responses") or []
    return RunResult(
        test_name=str(run.get("test_name", "")),
        status=str(run.get("status", "unknown")),
        reasons=tuple(str(message) for message in rationale.get("messages") or []),
        lines=tuple(_lines(turns)),
        credits=run.get("credits_used"),
        agent_llms=frozenset(
            str(turn["producing_llm"])
            for turn in turns
            if turn.get("role") == "agent" and turn.get("producing_llm")
        ),
    )


def _lines(turns: list[dict[str, Any]]) -> list[Line]:
    lines: list[Line] = []
    # A tool call and its answer arrive in two separate turns, linked by id.
    calls: dict[str, tuple[str, str]] = {}
    for turn in turns:
        message = (turn.get("message") or "").strip()
        if message:
            speaker: Literal["agent", "caller"] = (
                "agent" if turn.get("role") == "agent" else "caller"
            )
            lines.append(Line(speaker, message))
        for call in turn.get("tool_calls") or []:
            name = str(call.get("tool_name", "?"))
            arguments = str(call.get("params_as_json") or "{}")
            if name == "end_call":
                lines += _end_call(arguments, lines)
            else:
                calls[str(call.get("request_id"))] = (name, arguments)
        for result in turn.get("tool_results") or []:
            request_id = str(result.get("request_id"))
            if request_id not in calls:
                continue  # the answer of end_call, or of a call we did not see
            name, arguments = calls.pop(request_id)
            answer = _shorten(str(result.get("result_value", "")))
            lines.append(Line("tool", f"{name}({arguments}) -> {answer}"))
    # Calls that never got an answer (the run stopped there).
    lines += [
        Line("tool", f"{name}({arguments}) -> (no answer)") for name, arguments in calls.values()
    ]
    return lines


def _end_call(arguments: str, so_far: list[Line]) -> list[Line]:
    """The agent's goodbye is a parameter of its hang-up tool.

    ElevenLabs usually reports it as a message too: it is added here only when
    the transcript does not already end with it.
    """
    try:
        goodbye = str(json.loads(arguments).get("system__message_to_speak") or "").strip()
    except (json.JSONDecodeError, AttributeError):
        goodbye = ""
    already_said = bool(so_far) and so_far[-1] == Line("agent", goodbye)
    lines = [Line("agent", goodbye)] if goodbye and not already_said else []
    return [*lines, Line("tool", "end_call (the agent hangs up)")]


def _shorten(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_TOOL_TEXT else text[: MAX_TOOL_TEXT - 1] + "…"
