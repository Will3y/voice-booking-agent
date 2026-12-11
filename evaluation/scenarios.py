"""Call scenarios: who calls, what the tools answer, what a good call looks like.

A scenario is a YAML file in tests/scenarios/. It becomes an ElevenLabs
"simulation" test: an LLM plays the caller against the real agent (same
prompt, same model, same tool definitions), then another LLM judges the
transcript against the scenario's success criteria.

The tools are mocked during a simulation, so an evaluation never writes to
the calendar. What each tool answers is part of the scenario: that is what
makes a case like "no slot available" reproducible.
"""

import json
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from string import Template
from typing import Any, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.calendar.slots import find_slots
from app.rules import BusinessRules
from app.speech import spoken_date, spoken_datetime

SCENARIO_DIR = Path(__file__).parent.parent / "tests" / "scenarios"
DEFAULTS_FILE = "_defaults.yaml"
# Tests are found again by name on the next run, and nothing else in the
# ElevenLabs workspace starts with this.
TEST_NAME_PREFIX = "voice-booking-agent / "
SLOT_COUNT = 6

_STRICT = ConfigDict(frozen=True, extra="forbid")


class Condition(BaseModel):
    """How one parameter of a tool call is matched: exactly, or by a regex."""

    model_config = _STRICT

    exact: str | None = None
    regex: str | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.exact is None) == (self.regex is None):
            raise ValueError("give either `exact` or `regex`")
        return self

    def to_api(self) -> dict[str, str]:
        if self.exact is not None:
            return {"type": "exact", "expected_value": self.exact}
        return {"type": "regex", "pattern": self.regex or ""}


class MockRule(BaseModel):
    """One possible answer of a tool. Without `when`, it always applies."""

    model_config = _STRICT

    when: dict[str, Condition] = Field(default_factory=dict)
    result: dict[str, Any]

    def to_api(self) -> dict[str, Any]:
        return {
            # The real tools answer JSON: the LLM must see the same thing.
            "mock_result": json.dumps(self.result, ensure_ascii=False),
            "parameter_conditions": [
                {"path": path, "eval": condition.to_api()} for path, condition in self.when.items()
            ],
            "is_error": False,
        }


type Mocks = dict[str, list[MockRule]]


class Scenario(BaseModel):
    """Content of one scenario file."""

    model_config = _STRICT

    id: str = Field(pattern=r"^[a-z0-9_]+$")
    title: str
    # One sentence for the report: what this call is meant to prove.
    checks: str
    service_type: str = "depannage"
    # Who the simulated caller is and how they behave.
    caller: str
    max_turns: int = Field(default=25, ge=1, le=50)
    # Judged one by one on the transcript; all must hold.
    success: list[str] = Field(min_length=1)
    # Tool answers that differ from _defaults.yaml.
    mocks: Mocks = Field(default_factory=dict)

    @property
    def test_name(self) -> str:
        return TEST_NAME_PREFIX + self.id


class Defaults(BaseModel):
    """Content of _defaults.yaml."""

    model_config = _STRICT

    caller_preamble: str
    mocks: Mocks


class LoadedScenario(BaseModel):
    """A scenario with its placeholders filled and the default answers merged in."""

    model_config = _STRICT

    scenario: Scenario
    caller_prompt: str
    mocks: Mocks


def placeholders(rules: BusinessRules, now: datetime, service_type: str) -> dict[str, str]:
    """Values for the ${PLACEHOLDERS} of the scenario files.

    The slots come from the real slot search on an empty calendar, so they
    obey the business rules and are worded exactly as the backend words them.
    """
    service = rules.service_types[service_type]
    today = now.astimezone(rules.tz).date()
    # Start two days ahead: the 24 h notice then never cuts into the first day,
    # which keeps the slots at round hours whatever the time of the run.
    first_day = today + timedelta(days=2)
    slots = find_slots(rules, service.duration, [], now, earliest_day=first_day)
    while len(slots) < SLOT_COUNT:
        next_day = slots[-1].start.astimezone(rules.tz).date() + timedelta(days=1)
        more = find_slots(rules, service.duration, [], now, earliest_day=next_day)
        if not more:
            raise ValueError(f"the business rules leave fewer than {SLOT_COUNT} bookable slots")
        slots += more

    values = {
        "TODAY": spoken_date(today),
        "SERVICE_LABEL": service.label,
        "SERVICE_MINUTES": str(service.duration_minutes),
    }
    for number, slot in enumerate(slots[:SLOT_COUNT], start=1):
        start = slot.start.astimezone(rules.tz)
        values[f"SLOT_{number}_START"] = start.isoformat()
        values[f"SLOT_{number}_LABEL"] = spoken_datetime(start)
        # Minutes are enough to identify a slot, and it tolerates an agent that
        # drops the seconds or the offset. Digits, "-", "T" and ":" need no
        # escaping in a regex.
        values[f"SLOT_{number}_MATCH"] = "^" + start.strftime("%Y-%m-%dT%H:%M")
    return values


def load_scenarios(
    rules: BusinessRules, now: datetime, directory: Path = SCENARIO_DIR
) -> list[LoadedScenario]:
    """Read every scenario of the directory, in file-name order."""
    defaults_text = (directory / DEFAULTS_FILE).read_text(encoding="utf-8")
    loaded = []
    for path in sorted(directory.glob("*.yaml")):
        if path.name.startswith("_"):
            continue
        text = path.read_text(encoding="utf-8")
        values = placeholders(rules, now, _service_type(text, path, rules))
        scenario = Scenario.model_validate(_render(text, values, path))
        defaults = Defaults.model_validate(
            _render(defaults_text, values, directory / DEFAULTS_FILE)
        )
        loaded.append(
            LoadedScenario(
                scenario=scenario,
                caller_prompt=f"{defaults.caller_preamble.strip()}\n\n{scenario.caller.strip()}",
                # A scenario replaces the whole list of answers of a tool.
                mocks={**defaults.mocks, **scenario.mocks},
            )
        )
    _check_unique_ids(loaded)
    return loaded


def build_test_payload(loaded: LoadedScenario, tool_ids: Mapping[str, str]) -> dict[str, Any]:
    """Body of the ElevenLabs "create test" request for one scenario."""
    unknown = sorted(set(loaded.mocks) - set(tool_ids))
    if unknown:
        raise ValueError(f"{loaded.scenario.id}: mocks for unknown tools {unknown}")
    return {
        "type": "simulation",
        "name": loaded.scenario.test_name,
        "simulation_scenario": loaded.caller_prompt,
        "simulation_max_turns": loaded.scenario.max_turns,
        "success_conditions": loaded.scenario.success,
        "tool_mock_config": {
            # Every tool is mocked, and a call no rule matches is an error
            # rather than a call to the real backend: an evaluation must never
            # touch the calendar.
            "mocking_strategy": "all",
            "fallback_strategy": "raise_error",
        },
        "tool_mock_overrides": {
            tool_ids[tool]: [rule.to_api() for rule in rules]
            for tool, rules in loaded.mocks.items()
        },
    }


def _service_type(text: str, path: Path, rules: BusinessRules) -> str:
    # Read before the YAML is parsed: the placeholders depend on it.
    match = re.search(r"^service_type:\s*(\w+)\s*$", text, flags=re.MULTILINE)
    service_type = match.group(1) if match else "depannage"
    if service_type not in rules.service_types:
        raise ValueError(f"{path.name}: unknown service_type {service_type!r}")
    return service_type


def _render(text: str, values: Mapping[str, str], path: Path) -> Any:
    try:
        # string.Template is the standard library's ${NAME} substitution. It
        # raises on an unknown placeholder instead of leaving it in the text.
        return yaml.safe_load(Template(text).substitute(values))
    except (KeyError, ValueError) as exc:
        raise ValueError(f"{path.name}: bad placeholder ({exc})") from exc
    except yaml.YAMLError as exc:
        raise ValueError(f"{path.name}: invalid YAML ({exc})") from exc


def _check_unique_ids(loaded: list[LoadedScenario]) -> None:
    ids = [item.scenario.id for item in loaded]
    duplicates = sorted({scenario_id for scenario_id in ids if ids.count(scenario_id) > 1})
    if duplicates:
        raise ValueError(f"duplicate scenario ids: {duplicates}")
