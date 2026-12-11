"""Phone numbers: one canonical form for storage and search, one for reading aloud."""

import re

_FRENCH = re.compile(r"\+33[1-9]\d{8}")
_INTERNATIONAL = re.compile(r"\+\d{8,15}")


def normalize_phone(raw: str) -> str | None:
    """Return the number in E.164 form ("+33612345678"), or None if it is not usable.

    Callers give their number in many shapes ("06 12 34 56 78", "+33 6 12...",
    "0033612..."); bookings are searched by phone, so all of them must map to
    the same string.
    """
    digits = re.sub(r"\D", "", raw)
    stripped = raw.strip()
    if stripped.startswith("+"):
        candidate = "+" + digits
    elif digits.startswith("00"):
        candidate = "+" + digits[2:]
    elif digits.startswith("0") and len(digits) == 10:
        candidate = "+33" + digits[1:]
    elif digits.startswith("33") and len(digits) == 11:
        candidate = "+" + digits
    else:
        return None

    if candidate.startswith("+33"):
        return candidate if _FRENCH.fullmatch(candidate) else None
    return candidate if _INTERNATIONAL.fullmatch(candidate) else None


def spoken_phone(e164: str) -> str:
    """Format a number the way it is read aloud in France: "06 12 34 56 78"."""
    if _FRENCH.fullmatch(e164):
        national = "0" + e164[3:]
        return " ".join(national[i : i + 2] for i in range(0, 10, 2))
    return e164
