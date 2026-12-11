"""French wording of dates and times, ready to be spoken by the agent.

The labels are built here rather than by the LLM: language models are
unreliable at working out which weekday a date falls on, and a wrong "mardi"
is exactly the kind of error a caller would not notice until the appointment.
Written by hand instead of using `locale`, which depends on what is installed
on the machine (and is process-global, so not safe with threads).
"""

from datetime import date, datetime

_DAYS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
_MONTHS = (
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
)


def spoken_date(day: date) -> str:
    """ "mardi 5 janvier", "vendredi 1er mai"."""
    number = "1er" if day.day == 1 else str(day.day)
    return f"{_DAYS[day.weekday()]} {number} {_MONTHS[day.month - 1]}"


def spoken_time(moment: datetime) -> str:
    """ "10 h 30", "9 h"."""
    return f"{moment.hour} h {moment.minute:02d}" if moment.minute else f"{moment.hour} h"


def spoken_datetime(moment: datetime) -> str:
    """ "mardi 5 janvier à 10 h 30". Expects a datetime already in local time."""
    return f"{spoken_date(moment.date())} à {spoken_time(moment)}"
