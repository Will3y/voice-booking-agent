"""Demo page: lets anyone talk to the agent from a browser, without a phone number."""

import html
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse

from app.config import Settings, get_settings

router = APIRouter()

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

# Official ElevenLabs embed snippet. The agent id is not a secret: it is public
# by design, since the browser needs it to start a conversation.
_WIDGET = (
    '<elevenlabs-convai agent-id="{agent_id}"></elevenlabs-convai>\n'
    '    <script src="https://unpkg.com/@elevenlabs/convai-widget-embed" async '
    'type="text/javascript"></script>'
)
_SETUP_NOTICE = (
    "<p>L'agent vocal n'est pas encore relié à cette page : renseignez "
    "<code>ELEVENLABS_AGENT_ID</code> puis redémarrez le serveur.</p>"
)


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def demo_page(settings: Annotated[Settings, Depends(get_settings)]) -> HTMLResponse:
    page = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    agent_id = settings.elevenlabs_agent_id
    if agent_id:
        # Escaped because it is written into an HTML attribute.
        widget = _WIDGET.format(agent_id=html.escape(agent_id, quote=True))
        page = page.replace("<!--WIDGET-->", widget)
    else:
        page = page.replace("<!--SETUP_NOTICE-->", _SETUP_NOTICE)
    return HTMLResponse(page)
