"""SQLite tables: a history of what the agent did, not the bookings themselves.

Bookings live in the calendar. These tables are an audit trail and a copy of
the messages left by callers; rows are purged after `RETENTION_DAYS`.

SQLModel classes are Pydantic models and SQLAlchemy tables at once, roughly
what a Prisma model gives you in TypeScript.
"""

from datetime import UTC, datetime

from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class BookingEvent(SQLModel, table=True):
    """One line per booking created, rescheduled or cancelled.

    No name, phone or address here: they stay in the calendar event only.
    """

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=_utcnow, index=True)
    action: str  # "created" | "rescheduled" | "cancelled"
    booking_id: str = Field(index=True)
    service_type: str
    start: datetime
    conversation_id: str | None = Field(default=None, index=True)


class Message(SQLModel, table=True):
    """A message left by a caller when the agent could not help."""

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=_utcnow, index=True)
    name: str
    phone: str
    message: str
    forwarded: bool = False  # True once it has been written to the calendar
    conversation_id: str | None = Field(default=None, index=True)
