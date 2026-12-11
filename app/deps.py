"""Shared FastAPI dependencies.

Routes never build their collaborators; they declare them as parameters and
FastAPI injects them. Tests replace any of them through
`app.dependency_overrides` (a fixed clock, an in-memory calendar...), with no
monkey-patching.
"""

from datetime import datetime
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from sqlmodel import Session

from app.calendar.base import CalendarClient
from app.calendar.factory import build_calendar
from app.config import get_settings
from app.db import get_session
from app.rules import BusinessRules, load_rules


@lru_cache
def get_rules() -> BusinessRules:
    return load_rules(get_settings().rules_file)


@lru_cache
def get_calendar() -> CalendarClient:
    return build_calendar(get_settings(), get_rules())


def get_now() -> datetime:
    return datetime.now(get_rules().tz)


# Type aliases used in route signatures: `rules: RulesDep`.
RulesDep = Annotated[BusinessRules, Depends(get_rules)]
CalendarDep = Annotated[CalendarClient, Depends(get_calendar)]
NowDep = Annotated[datetime, Depends(get_now)]
SessionDep = Annotated[Session, Depends(get_session)]
