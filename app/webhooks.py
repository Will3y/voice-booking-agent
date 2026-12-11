"""Post-call webhook: ElevenLabs calls it once a conversation is over."""

import logging
import time
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, ValidationError

from app.config import Settings, get_settings
from app.deps import SessionDep
from app.history import purge_old_records, record_call
from app.security import WebhookSignatureError, verify_webhook_signature

logger = logging.getLogger(__name__)
router = APIRouter()

TRANSCRIPTION_EVENT = "post_call_transcription"


# --- Shape of the payload (only the fields we use; the rest is ignored) -------


class _Turn(BaseModel):
    role: str
    message: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


class _Metadata(BaseModel):
    start_time_unix_secs: int | None = None
    call_duration_secs: int | None = None


class _Analysis(BaseModel):
    transcript_summary: str | None = None
    data_collection_results: dict[str, Any] = {}


class _Data(BaseModel):
    agent_id: str
    conversation_id: str
    transcript: list[_Turn] = []
    metadata: _Metadata = _Metadata()
    analysis: _Analysis | None = None


class PostCallEvent(BaseModel):
    type: str
    data: _Data


async def _raw_body(request: Request) -> bytes:
    """The request body exactly as received: the signature is computed on these bytes."""
    return await request.body()


@router.post("/webhooks/elevenlabs/post-call")
def post_call(
    raw: Annotated[bytes, Depends(_raw_body)],
    settings: Annotated[Settings, Depends(get_settings)],
    session: SessionDep,
    signature: Annotated[str | None, Header(alias="ElevenLabs-Signature")] = None,
) -> dict[str, str]:
    secret = settings.elevenlabs_webhook_secret.get_secret_value()
    if not secret:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "webhook secret is not configured")
    try:
        verify_webhook_signature(raw, signature, secret, time.time())
    except WebhookSignatureError as exc:
        logger.warning("post-call webhook rejected: %s", exc)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature") from exc

    try:
        event = PostCallEvent.model_validate_json(raw)
    except ValidationError as exc:
        # Signed by ElevenLabs but not a shape we know: a 4xx is not retried.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "unexpected payload") from exc

    # Answer 200 to events we do not store, or ElevenLabs would keep retrying
    # and eventually disable the webhook.
    if event.type != TRANSCRIPTION_EVENT:
        return {"status": "ignored"}
    if settings.elevenlabs_agent_id and event.data.agent_id != settings.elevenlabs_agent_id:
        # The workspace may host other agents: never store their transcripts.
        return {"status": "ignored"}

    data = event.data
    stored = record_call(
        session,
        conversation_id=data.conversation_id,
        started_at=_from_unix(data.metadata.start_time_unix_secs),
        duration_secs=data.metadata.call_duration_secs,
        reported_outcome=_collected(data.analysis, "outcome"),
        summary=data.analysis.transcript_summary if data.analysis else None,
        transcript=[
            {"role": turn.role, "message": turn.message} for turn in data.transcript if turn.message
        ],
        tools_used=[
            str(call["tool_name"])
            for turn in data.transcript
            for call in turn.tool_calls or []
            if call.get("tool_name")
        ],
    )
    purge_old_records(session, datetime.now(UTC), settings.retention_days)
    return {"status": "stored" if stored else "duplicate"}


def _from_unix(seconds: int | None) -> datetime | None:
    return datetime.fromtimestamp(seconds, UTC) if seconds is not None else None


def _collected(analysis: _Analysis | None, key: str) -> str | None:
    """Value of a data-collection item, whether it comes bare or wrapped in an object."""
    if analysis is None:
        return None
    item = analysis.data_collection_results.get(key)
    if isinstance(item, dict):
        item = item.get("value")
    return item if isinstance(item, str) else None
