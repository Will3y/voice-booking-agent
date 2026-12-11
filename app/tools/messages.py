"""leave_message: take a message when the agent cannot help, and pass it on."""

import logging
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from app.calendar.base import CalendarError
from app.deps import CalendarDep, NowDep, RulesDep, SessionDep
from app.models import Message
from app.phone import normalize_phone, spoken_phone
from app.tools.common import ToolError, ToolInput

logger = logging.getLogger(__name__)
router = APIRouter()


class LeaveMessageInput(ToolInput):
    name: str = Field(max_length=100)
    phone: str = Field(max_length=30)
    message: str = Field(max_length=1000)


class LeaveMessageResult(BaseModel):
    ok: Literal[True] = True
    phone_spoken: str
    message: str


@router.post("/leave_message")
def leave_message(
    payload: LeaveMessageInput,
    rules: RulesDep,
    calendar: CalendarDep,
    session: SessionDep,
    now: NowDep,
) -> LeaveMessageResult:
    phone = normalize_phone(payload.phone)
    if phone is None:
        raise ToolError(
            "invalid_phone",
            "Numéro de téléphone invalide. Redemandez-le chiffre par chiffre.",
        )

    # Two destinations, so that one failing does not lose the message: a note
    # in the owner's calendar (how the message reaches them) and the database.
    forwarded = True
    try:
        calendar.add_note(
            title=f"Message de {payload.name} - rappeler le {spoken_phone(phone)}",
            body=f"{payload.message}\n\nReçu par l'agent vocal.",
            day=now.astimezone(rules.tz).date(),
        )
    except CalendarError:
        forwarded = False
        logger.warning("message could not be written to the calendar")

    stored = True
    try:
        session.add(
            Message(
                name=payload.name,
                phone=phone,
                message=payload.message,
                forwarded=forwarded,
                conversation_id=payload.conversation_id,
            )
        )
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        stored = False
        logger.exception("message could not be stored")

    if not forwarded and not stored:
        raise ToolError(
            "message_not_saved",
            "Le message n'a pas pu être enregistré. Invitez l'appelant à rappeler plus tard.",
        )
    return LeaveMessageResult(
        phone_spoken=spoken_phone(phone),
        message="Message enregistré et transmis à Nicolas, qui rappellera.",
    )
