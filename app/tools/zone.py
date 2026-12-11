"""check_service_area: is this postal code served?"""

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from app.deps import RulesDep
from app.rules import normalize_postal_code
from app.tools.common import ToolError, ToolInput

router = APIRouter()


class CheckServiceAreaInput(ToolInput):
    postal_code: str


class CheckServiceAreaResult(BaseModel):
    ok: Literal[True] = True
    postal_code: str
    in_service_area: bool
    message: str


@router.post("/check_service_area")
def check_service_area(payload: CheckServiceAreaInput, rules: RulesDep) -> CheckServiceAreaResult:
    postal_code = normalize_postal_code(payload.postal_code)
    if postal_code is None:
        raise ToolError(
            "invalid_postal_code",
            "Le code postal doit comporter 5 chiffres. Redemandez-le à l'appelant.",
        )
    served = rules.is_in_service_area(postal_code)
    return CheckServiceAreaResult(
        postal_code=postal_code,
        in_service_area=served,
        message=(
            "Adresse dans la zone d'intervention."
            if served
            else "Adresse hors zone : aucun rendez-vous possible. Proposez de laisser un message."
        ),
    )
