"""Call history: what is kept about each call, and for how long."""

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import CursorResult, delete
from sqlmodel import Session, col, select

from app.models import BookingEvent, CallRecord, Message

OUTCOMES = ("booked", "rescheduled", "cancelled", "message", "abandoned")
_OUTCOME_OF_ACTION = {"created": "booked", "rescheduled": "rescheduled", "cancelled": "cancelled"}


def resolve_outcome(session: Session, conversation_id: str, reported: str | None) -> str:
    """How the call ended, from facts first and from the LLM's opinion last.

    What the tools actually did during the call is recorded with the
    conversation id, so it is the reliable source. The outcome reported by the
    post-call analysis is an LLM reading of the transcript: it is only used
    when nothing was recorded (for instance after the service restarted).
    """
    last_event = session.exec(
        select(BookingEvent)
        .where(BookingEvent.conversation_id == conversation_id)
        .order_by(col(BookingEvent.id).desc())
    ).first()
    if last_event is not None and last_event.action in _OUTCOME_OF_ACTION:
        return _OUTCOME_OF_ACTION[last_event.action]

    left_message = session.exec(
        select(Message).where(Message.conversation_id == conversation_id)
    ).first()
    if left_message is not None:
        return "message"

    return reported if reported in OUTCOMES else "abandoned"


def record_call(
    session: Session,
    *,
    conversation_id: str,
    started_at: datetime | None,
    duration_secs: int | None,
    reported_outcome: str | None,
    summary: str | None,
    transcript: list[dict[str, str]],
    tools_used: list[str],
) -> bool:
    """Store one finished call. Returns False if it was already stored.

    ElevenLabs retries a delivery it believes failed, so the same event can
    arrive twice: the handler must be idempotent.
    """
    already = session.exec(
        select(CallRecord).where(CallRecord.conversation_id == conversation_id)
    ).first()
    if already is not None:
        return False
    session.add(
        CallRecord(
            conversation_id=conversation_id,
            started_at=started_at,
            duration_secs=duration_secs,
            outcome=resolve_outcome(session, conversation_id, reported_outcome),
            summary=summary,
            transcript=json.dumps(transcript, ensure_ascii=False),
            tools_used=json.dumps(tools_used),
        )
    )
    session.commit()
    return True


def purge_old_records(session: Session, now: datetime, retention_days: int) -> int:
    """Delete everything older than the retention period. Returns the number of rows.

    Transcripts, messages and audit lines all contain or point to personal
    data; none of it is needed once the appointment is long past.
    """
    cutoff = now.astimezone(UTC) - timedelta(days=retention_days)
    deleted = 0
    for table in (CallRecord, Message, BookingEvent):
        result = session.execute(delete(table).where(col(table.created_at) < cutoff))
        if isinstance(result, CursorResult):
            deleted += result.rowcount
    session.commit()
    return deleted
