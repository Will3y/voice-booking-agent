"""FastAPI application: tool routes called by the ElevenLabs agent."""

from fastapi import FastAPI

app = FastAPI(
    title="Voice booking agent",
    description="Backend tools for a French voice agent that books appointments.",
    version="0.1.0",
)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness probe used by Cloud Run and by the CI smoke test."""
    return {"status": "ok"}
