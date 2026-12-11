"""Read-only check of the Google Calendar connection.

    uv run python -m scripts.check_calendar

Reads the busy periods of the next days and prints the slots the agent would
offer. Nothing is written to the calendar.
"""

import io
import sys
from datetime import datetime, timedelta

import google.auth.exceptions

from app.calendar.base import CalendarError
from app.calendar.factory import build_calendar
from app.calendar.slots import Interval, find_slots
from app.config import get_settings
from app.deps import get_rules
from app.speech import spoken_datetime


def main() -> int:
    # Windows consoles default to a legacy encoding that garbles accents.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    settings = get_settings()
    rules = get_rules()
    if settings.calendar_backend != "google":
        print("CALENDAR_BACKEND is not 'google': set it in .env to test the real calendar.")
        return 1

    now = datetime.now(rules.tz)
    window = Interval(now, now + timedelta(days=rules.search_horizon_days + 1))
    try:
        calendar = build_calendar(settings, rules)
        busy = calendar.busy_intervals(window)
    except (google.auth.exceptions.DefaultCredentialsError, OSError):
        print("Google credentials not found: check GOOGLE_APPLICATION_CREDENTIALS in .env.")
        return 1
    except (CalendarError, ValueError) as exc:
        print(f"FAILED: {exc}")
        print("Check the calendar ids and that each calendar is shared with the service account.")
        return 1

    print(f"OK - {len(busy)} busy period(s) in the next {rules.search_horizon_days} days:")
    for period in busy:
        start = period.start.astimezone(rules.tz)
        end = period.end.astimezone(rules.tz)
        print(f"  {spoken_datetime(start)} -> {end:%H:%M}")

    for key, service in rules.service_types.items():
        slots = find_slots(rules, service.duration, busy, now)
        labels = ", ".join(spoken_datetime(slot.start) for slot in slots) or "none"
        print(f"Next slots for {key}: {labels}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
