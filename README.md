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
uv run uvicorn app.main:app --reload
```
