from datetime import date, datetime

import pytest

from app.phone import normalize_phone, spoken_phone
from app.speech import spoken_date, spoken_datetime


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0612345678", "+33612345678"),
        ("06 12 34 56 78", "+33612345678"),
        ("06.12.34.56.78", "+33612345678"),
        ("+33 6 12 34 56 78", "+33612345678"),
        ("0033612345678", "+33612345678"),
        ("33612345678", "+33612345678"),
        ("01 60 63 00 00", "+33160630000"),
        ("+44 20 7946 0958", "+442079460958"),
        ("06 12 34 56", None),  # a pair of digits was lost
        ("06 12 34 56 78 9", None),
        ("+33 0 12 34 56 78", None),
        ("612345678", None),  # ambiguous without the leading 0
        ("mon numéro", None),
        ("", None),
    ],
)
def test_normalize_phone(raw: str, expected: str | None) -> None:
    assert normalize_phone(raw) == expected


def test_spoken_phone() -> None:
    assert spoken_phone("+33612345678") == "06 12 34 56 78"
    assert spoken_phone("+442079460958") == "+442079460958"


def test_spoken_dates() -> None:
    assert spoken_date(date(2027, 1, 5)) == "mardi 5 janvier"
    assert spoken_date(date(2027, 5, 1)) == "samedi 1er mai"
    assert spoken_datetime(datetime(2027, 8, 16, 9, 0)) == "lundi 16 août à 9 h"  # noqa: DTZ001
    assert spoken_datetime(datetime(2027, 12, 31, 14, 30)) == "vendredi 31 décembre à 14 h 30"  # noqa: DTZ001
