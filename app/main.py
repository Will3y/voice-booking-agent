"""FastAPI application: tool routes called by the ElevenLabs agent."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import Depends, FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlmodel import Session

from app import web, webhooks
from app.calendar.base import CalendarError
from app.config import get_settings
from app.db import get_engine, init_db
from app.history import purge_old_records
from app.security import require_tool_secret
from app.tools import availability, booking, messages, zone
from app.tools.common import ToolError, ToolFailure

logger = logging.getLogger(__name__)

TOOLS_PREFIX = "/tools"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Runs once at startup (before `yield`) and once at shutdown (after)."""
    engine = get_engine()
    init_db(engine)
    # Also purge here, so data expires even on a day without any call.
    with Session(engine) as session:
        purge_old_records(session, datetime.now(UTC), get_settings().retention_days)
    yield


app = FastAPI(
    title="Voice booking agent",
    description="Backend tools for a French voice agent that books appointments.",
    version="0.1.0",
    lifespan=lifespan,
)

# Every tool route requires the shared secret; declaring it once here means a
# new tool cannot be added without it by mistake.
for module in (zone, availability, booking, messages):
    app.include_router(
        module.router,
        prefix=TOOLS_PREFIX,
        tags=["tools"],
        dependencies=[Depends(require_tool_secret)],
    )


app.include_router(web.router)
app.include_router(webhooks.router, tags=["webhooks"])


@app.get("/health")
def health() -> dict[str, str]:
    """Liveness probe, used by the CI smoke test.

    Not named /healthz: Cloud Run reserves that path and answers 404 itself,
    before the request ever reaches the container.
    """
    return {"status": "ok"}


# --- Errors -------------------------------------------------------------------
# Tools answer 200 with {"ok": false, ...} so the LLM can read why and react.
# Details stay in the server logs; no stack trace ever reaches the agent.


def _failure(reason: str, message: str) -> JSONResponse:
    return JSONResponse(ToolFailure(reason=reason, message=message).model_dump())


def _is_tool_call(request: Request) -> bool:
    return request.url.path.startswith(TOOLS_PREFIX + "/")


@app.exception_handler(ToolError)
async def handle_tool_error(request: Request, exc: ToolError) -> JSONResponse:
    return _failure(exc.reason, exc.message)


@app.exception_handler(CalendarError)
async def handle_calendar_error(request: Request, exc: CalendarError) -> JSONResponse:
    logger.error("calendar error on %s: %s", request.url.path, exc)
    return _failure(
        "calendar_unavailable",
        "L'agenda est momentanément inaccessible. Proposez de laisser un message.",
    )


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    if not _is_tool_call(request):
        return await request_validation_exception_handler(request, exc)
    # Name the offending parameters so the LLM can correct its call.
    fields = sorted({str(error["loc"][-1]) for error in exc.errors() if error.get("loc")})
    return _failure(
        "invalid_input",
        f"Paramètres manquants ou invalides : {', '.join(fields) or 'corps de la requête'}.",
    )


@app.exception_handler(Exception)
async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("unexpected error on %s", request.url.path, exc_info=exc)
    if not _is_tool_call(request):
        return JSONResponse({"detail": "Internal Server Error"}, status_code=500)
    return _failure(
        "internal_error",
        "Erreur technique. Excusez-vous et proposez de laisser un message.",
    )
