# Voice booking agent

A French voice agent that answers callers, checks the service area, offers free slots
and books the appointment in Google Calendar. Built with ElevenLabs Agents, FastAPI
and the Google Calendar API.

> Work in progress. The full README (demo, architecture, evaluation results) is
> written at the end of the project.

## Development

```bash
uv sync               # install dependencies into .venv (Python 3.12)
uv run pytest         # tests
uv run ruff check .   # lint
uv run mypy           # strict type check of the app package
uv run uvicorn app.main:app --reload   # demo page on http://localhost:8000

uv run python -m scripts.check_calendar        # read-only check of the Google Calendar access
uv run python -m agent.setup_agent --dry-run   # show what would be sent to ElevenLabs
uv run python -m agent.setup_agent             # create or update the agent and its tools
uv run python -m agent.setup_webhook           # create the post-call webhook, print its secret

uv run python -m evaluation.evaluate --dry-run # show the tests built from tests/scenarios/
uv run python -m evaluation.evaluate           # play the scenarios against the agent (mocked tools)
```

Deployment on Cloud Run, from an empty project to a checked service: [docs/deployment.md](docs/deployment.md).

```bash
uv run python -m scripts.check_deployment https://<service>.run.app   # read-only smoke test
```

Evaluation reports: [first run](docs/evaluation-baseline.md), before the prompt fixes it led to,
and [current state](docs/evaluation.md).
