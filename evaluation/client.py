"""The ElevenLabs agent-testing endpoints used by the evaluation."""

import time
from collections.abc import Callable, Iterable
from typing import Any

from agent.setup_agent import ElevenLabsClient

TESTS_PATH = "/v1/convai/agent-testing"


class EvaluationTimeoutError(Exception):
    """The test runs did not finish in time."""


class TestingClient(ElevenLabsClient):
    """Adds tests to the client that already manages the agent and its tools."""

    # Not a pytest test class, despite the name.
    __test__ = False

    def tool_ids(self, names: Iterable[str]) -> dict[str, str]:
        """Ids of the project's tools, which is how mocks refer to them."""
        ids = {}
        for name in names:
            for tool in self._list("/v1/convai/tools", "tools", name):
                if tool["tool_config"]["name"] == name:
                    ids[name] = str(tool["id"])
                    break
            else:
                # Python's for/else: runs when the loop ended without `break`.
                raise LookupError(f"tool {name!r} not found: run agent.setup_agent first")
        return ids

    def upsert_test(self, payload: dict[str, Any]) -> str:
        """Create the test, or replace the one that has the same name."""
        name = payload["name"]
        for test in self._list(TESTS_PATH, "tests", name):
            if test["name"] == name:
                test_id = str(test["id"])
                self._send("PUT", f"{TESTS_PATH}/{test_id}", payload)
                return test_id
        return str(self._send("POST", f"{TESTS_PATH}/create", payload)["id"])

    def run_tests(self, agent_id: str, test_ids: list[str], repeat_count: int = 1) -> str:
        """Start the tests against the agent. Returns the invocation id to poll."""
        body: dict[str, Any] = {"tests": [{"test_id": test_id} for test_id in test_ids]}
        if repeat_count > 1:
            body["repeat_count"] = repeat_count
        return str(self._send("POST", f"/v1/convai/agents/{agent_id}/run-tests", body)["id"])

    def get_invocation(self, invocation_id: str) -> dict[str, Any]:
        response = self._http.get(f"/v1/convai/test-invocations/{invocation_id}")
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    def wait_for_invocation(
        self,
        invocation_id: str,
        *,
        timeout_seconds: float = 900.0,
        poll_seconds: float = 5.0,
        on_progress: Callable[[int, int], None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> dict[str, Any]:
        """Poll until no run is pending. `sleep` and `clock` are replaced in tests."""
        deadline = clock() + timeout_seconds
        while True:
            invocation = self.get_invocation(invocation_id)
            runs = invocation.get("test_runs", [])
            done = sum(1 for run in runs if run.get("status") != "pending")
            if on_progress:
                on_progress(done, len(runs))
            if runs and done == len(runs):
                return invocation
            if clock() >= deadline:
                raise EvaluationTimeoutError(
                    f"{len(runs) - done} of {len(runs)} runs still pending "
                    f"after {timeout_seconds:.0f} s"
                )
            sleep(poll_seconds)
