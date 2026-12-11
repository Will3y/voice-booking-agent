"""Play the call scenarios against the agent and write a Markdown report.

    uv run python -m evaluation.evaluate --dry-run          # print the tests, call nothing
    uv run python -m evaluation.evaluate                    # run every scenario once
    uv run python -m evaluation.evaluate --only cancel --repeat 5
    uv run python -m evaluation.evaluate --invocation ID    # rebuild a past run's report

Each scenario of tests/scenarios/ becomes an ElevenLabs simulation test (see
evaluation/scenarios.py). The tests are created or updated by name, run
against the agent, and their verdicts and transcripts go to the report.

The tools are mocked: a run never writes to the calendar. It does spend
ElevenLabs credits (the LLM calls of the agent, the simulated caller and the
judge); the report gives the total.

Exit code: 0 when every scenario passed, 1 otherwise, 2 when nothing could run.
"""

import argparse
import io
import json
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import httpx

from agent.setup_agent import API_BASE_URL, load_agent_config
from app.config import get_settings
from app.rules import load_rules
from evaluation.client import EvaluationTimeoutError, TestingClient
from evaluation.report import ReportContext, render_report
from evaluation.results import RunResult, parse_invocation
from evaluation.scenarios import LoadedScenario, build_test_payload, load_scenarios

DEFAULT_REPORT = Path("reports/evaluation.md")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the tests, call nothing")
    parser.add_argument("--only", nargs="+", metavar="ID", help="run only these scenario ids")
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="calls per scenario (an LLM does not answer the same way twice)",
    )
    parser.add_argument(
        "--invocation",
        metavar="ID",
        help="rebuild the report of a previous run instead of running the scenarios",
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_REPORT, help="report file")
    parser.add_argument("--timeout", type=float, default=900.0, help="seconds to wait for results")
    args = parser.parse_args(argv)

    # Windows consoles default to a legacy encoding that cannot print every character.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")

    settings = get_settings()
    rules = load_rules(settings.rules_file)
    now = datetime.now(rules.tz)
    try:
        scenarios = _select(load_scenarios(rules, now), args.only)
    except ValueError as exc:
        print(f"Scenarios: {exc}")
        return 2
    if not 1 <= args.repeat <= 20:
        print("--repeat must be between 1 and 20")
        return 2
    tool_names = sorted({tool for loaded in scenarios for tool in loaded.mocks})

    if args.dry_run:
        placeholder_ids = {name: f"<id of {name}>" for name in tool_names}
        payloads = [build_test_payload(loaded, placeholder_ids) for loaded in scenarios]
        print(json.dumps(payloads, ensure_ascii=False, indent=2))
        return 0

    api_key = settings.elevenlabs_api_key.get_secret_value()
    if not api_key:
        print("Missing in .env: ELEVENLABS_API_KEY")
        return 2
    config = load_agent_config()

    http = httpx.Client(base_url=API_BASE_URL, headers={"xi-api-key": api_key}, timeout=60.0)
    try:
        with http:
            client = TestingClient(http)
            invocation_id = args.invocation
            if not invocation_id:
                agent_id = settings.elevenlabs_agent_id or client.find_agent(config.name)
                if not agent_id:
                    print(f"Agent {config.name!r} not found: run agent.setup_agent first.")
                    return 2
                tool_ids = client.tool_ids(tool_names)
                test_ids = []
                for loaded in scenarios:
                    test_ids.append(client.upsert_test(build_test_payload(loaded, tool_ids)))
                    print(f"test    {loaded.scenario.id}")
                invocation_id = client.run_tests(agent_id, test_ids, args.repeat)
                print(f"running {len(test_ids)} scenario(s) x {args.repeat} call(s)...")
            print(f"invocation {invocation_id}")
            invocation = client.wait_for_invocation(
                invocation_id, timeout_seconds=args.timeout, on_progress=_Progress()
            )
    except httpx.HTTPStatusError as exc:
        # The request (which carries the API key) is not printed.
        print(
            f"ElevenLabs refused {exc.request.method} {exc.request.url.path}: "
            f"HTTP {exc.response.status_code}"
        )
        print(exc.response.text[:2000])
        return 2
    except httpx.HTTPError as exc:
        print(f"Could not reach ElevenLabs: {type(exc).__name__}")
        return 2
    except (LookupError, EvaluationTimeoutError) as exc:
        print(exc)
        return 2

    runs = parse_invocation(invocation)
    runs_by_scenario = {
        loaded.scenario.id: [run for run in runs if run.test_name == loaded.scenario.test_name]
        for loaded in scenarios
    }
    started = invocation.get("created_at")
    report = render_report(
        ReportContext(
            # For a rebuilt report, the date of the run and not of the rebuild.
            generated_at=datetime.fromtimestamp(started, rules.tz) if started else now,
            agent_name=config.name,
            configured_llm=config.llm,
            repeat_count=max((len(found) for found in runs_by_scenario.values()), default=1),
        ),
        [loaded.scenario for loaded in scenarios],
        runs_by_scenario,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # newline="\n": keep Unix line endings on Windows too.
    args.output.write_text(report, encoding="utf-8", newline="\n")

    failed = [scenario_id for scenario_id, found in runs_by_scenario.items() if not _ok(found)]
    for scenario_id, found in runs_by_scenario.items():
        passed = sum(1 for run in found if run.passed)
        print(f"{'ok  ' if _ok(found) else 'FAIL'}    {scenario_id} ({passed}/{len(found)})")
    print(f"\nReport written to {args.output}")
    return 1 if failed else 0


def _select(scenarios: list[LoadedScenario], only: Sequence[str] | None) -> list[LoadedScenario]:
    if not only:
        return scenarios
    known = {loaded.scenario.id for loaded in scenarios}
    unknown = sorted(set(only) - known)
    if unknown:
        raise ValueError(f"unknown scenario ids {unknown}; known: {sorted(known)}")
    return [loaded for loaded in scenarios if loaded.scenario.id in only]


def _ok(runs: Sequence[RunResult]) -> bool:
    return bool(runs) and all(run.passed for run in runs)


class _Progress:
    """Prints a line each time more calls have finished."""

    def __init__(self) -> None:
        self._last = -1

    def __call__(self, done: int, total: int) -> None:
        if done != self._last:
            self._last = done
            print(f"        {done}/{total} calls finished")


if __name__ == "__main__":
    sys.exit(main())
