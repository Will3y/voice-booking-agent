"""Authentication of the calls coming from ElevenLabs.

ElevenLabs does not sign tool calls. Each tool is configured to send a secret
header, stored on their side as a workspace secret; this module checks it.
(The post-call webhook is different: it carries an HMAC signature.)
"""

import hmac
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status

from app.config import Settings, get_settings

TOOL_SECRET_HEADER = "X-Tool-Secret"  # noqa: S105 - a header name, not a secret


def require_tool_secret(
    settings: Annotated[Settings, Depends(get_settings)],
    x_tool_secret: Annotated[str | None, Header()] = None,
) -> None:
    """FastAPI dependency: reject the request unless it carries the shared secret.

    `Annotated[T, something]` is how FastAPI is told where a parameter comes
    from: the type stays `T` for mypy, and the second part says "inject the
    result of get_settings" or "read this from the HTTP headers".
    """
    expected = settings.tool_shared_secret.get_secret_value()
    if not expected:
        # Fail closed: an unset secret must never mean "open to everyone".
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "tool secret is not configured")
    # compare_digest takes the same time whether the first or the last byte
    # differs, so response timing does not reveal how much of a guess is right.
    if x_tool_secret is None or not hmac.compare_digest(x_tool_secret.encode(), expected.encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid tool secret")
