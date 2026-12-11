"""The Markdown report of an evaluation run."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from evaluation.results import Line, RunResult
from evaluation.scenarios import Scenario

_SPEAKERS = {"agent": "Agent", "caller": "Caller"}


@dataclass(frozen=True)
class ReportContext:
    """What the report says about the run itself."""

    generated_at: datetime
    agent_name: str
    configured_llm: str
    repeat_count: int


def render_report(
    context: ReportContext,
    scenarios: Sequence[Scenario],
    runs_by_scenario: Mapping[str, Sequence[RunResult]],
) -> str:
    """Build the report. `runs_by_scenario` maps a scenario id to its runs."""
    all_runs = [run for scenario in scenarios for run in runs_by_scenario.get(scenario.id, [])]
    passed_scenarios = sum(
        1 for scenario in scenarios if _all_passed(runs_by_scenario.get(scenario.id, []))
    )
    llms = sorted({llm for run in all_runs for llm in run.agent_llms})
    credits = sum(run.credits or 0 for run in all_runs)

    parts = [
        "# Evaluation report",
        "",
        f"**{passed_scenarios} of {len(scenarios)} scenarios passed.**",
        "",
        f"- Run on {context.generated_at:%Y-%m-%d at %H:%M} (Europe/Paris)",
        f"- Agent: {context.agent_name}",
        f"- LLM in the agent's configuration: `{context.configured_llm}`",
        f"- LLM that produced the agent's turns, as reported by ElevenLabs: {_code_list(llms)}",
        f"- Calls per scenario: {context.repeat_count}",
        f"- Cost: {credits} ElevenLabs credits for {len(all_runs)} simulated calls",
        "",
        "## How to read this",
        "",
        "Each scenario in `tests/scenarios/` is played as an ElevenLabs simulation test:",
        "an LLM plays the caller against the real agent (same prompt, same model, same",
        "tool definitions), in text. A second LLM then judges the transcript against",
        "the scenario's success criteria; a scenario passes when every criterion holds.",
        "",
        "The agent's tools are mocked, so a run never writes to the calendar, and the",
        "answer of each tool is part of the scenario. The backend behind the tools is",
        "covered separately by the unit tests. Voice itself (speech recognition,",
        "barge-in, latency) is not exercised here. The calls are in French.",
        "",
        "## Summary",
        "",
        "| # | Scenario | What it checks | Result |",
        "|---|----------|----------------|--------|",
    ]
    for number, scenario in enumerate(scenarios, start=1):
        runs = runs_by_scenario.get(scenario.id, [])
        parts.append(
            f"| {number} | [{scenario.title}](#{number}-{scenario.id}) "
            f"| {_cell(scenario.checks)} | {_verdict(runs)} |"
        )

    for number, scenario in enumerate(scenarios, start=1):
        parts += _scenario_section(number, scenario, runs_by_scenario.get(scenario.id, []))
    return "\n".join(parts) + "\n"


def _scenario_section(number: int, scenario: Scenario, runs: Sequence[RunResult]) -> list[str]:
    parts = [
        "",
        f'<a id="{number}-{scenario.id}"></a>',
        "",
        f"## {number}. {scenario.title}",
        "",
        f"{scenario.checks}",
        "",
        f"Result: {_verdict(runs)}",
        "",
        "Success criteria:",
        "",
        *[f"{index}. {criterion}" for index, criterion in enumerate(scenario.success, start=1)],
    ]
    if not runs:
        return [*parts, "", "This scenario was not run."]
    # Show the call that explains the verdict: the first failure if there is one.
    shown = next((run for run in runs if not run.passed), runs[0])
    if shown.reasons:
        parts += ["", "Judge's explanation:", "", *[f"- {reason}" for reason in shown.reasons]]
    parts += [
        "",
        "<details>",
        f"<summary>Transcript ({len(shown.lines)} lines)</summary>",
        "",
        *[_transcript_line(line) for line in shown.lines],
        "",
        "</details>",
    ]
    return parts


def _transcript_line(line: Line) -> str:
    if line.speaker == "tool":
        # Backticks would end the code span early.
        return f"- *tool* `{line.text.replace('`', "'")}`"
    return f"- **{_SPEAKERS[line.speaker]}:** {' '.join(line.text.split())}"


def _all_passed(runs: Sequence[RunResult]) -> bool:
    return bool(runs) and all(run.passed for run in runs)


def _verdict(runs: Sequence[RunResult]) -> str:
    if not runs:
        return "not run"
    passed = sum(1 for run in runs if run.passed)
    if len(runs) == 1:
        return "✅ passed" if passed else f"❌ {runs[0].status}"
    mark = "✅" if passed == len(runs) else "❌"
    return f"{mark} {passed}/{len(runs)} calls passed"


def _code_list(values: Sequence[str]) -> str:
    return ", ".join(f"`{value}`" for value in values) if values else "not reported"


def _cell(text: str) -> str:
    return text.replace("|", "\\|")
