"""Authentication of the calls coming from ElevenLabs.

ElevenLabs does not sign tool calls. Each tool is configured to send a secret
header, stored on their side as a workspace secret; this module checks it.
(The post-call webhook is different: it carries an HMAC signature.)
"""

import hashlib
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


WEBHOOK_SIGNATURE_HEADER = "ElevenLabs-Signature"
# Same window as the official SDK: a captured request cannot be replayed later.
WEBHOOK_TOLERANCE_SECS = 30 * 60
# Small allowance for clocks that disagree; a far-future timestamp is refused.
WEBHOOK_FUTURE_SKEW_SECS = 5 * 60


class WebhookSignatureError(Exception):
    """The post-call webhook request is not provably from ElevenLabs."""


def verify_webhook_signature(raw_body: bytes, header: str | None, secret: str, now: float) -> None:
    """Check the `ElevenLabs-Signature` header; raise WebhookSignatureError if invalid.

    The header looks like `t=1700000000,v0=<hex>`, where the hex part is
    HMAC-SHA256(secret, "<t>.<raw body>"). It proves two things: the sender
    knows the secret, and the body was not modified on the way.

    The signature covers the exact bytes received, which is why the route
    reads the raw body instead of letting FastAPI parse the JSON first:
    re-serialising a parsed object would not give the same bytes back.
    """
    if not secret:
        raise WebhookSignatureError("webhook secret is not configured")
    if not header:
        raise WebhookSignatureError("missing signature header")

    timestamp: str | None = None
    signature: str | None = None
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamp = value
        elif key == "v0":
            signature = value
    if not timestamp or not signature or not timestamp.isdigit():
        raise WebhookSignatureError("malformed signature header")

    age = now - int(timestamp)
    if age > WEBHOOK_TOLERANCE_SECS or age < -WEBHOOK_FUTURE_SKEW_SECS:
        raise WebhookSignatureError("timestamp outside the tolerance window")

    expected = hmac.new(
        secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise WebhookSignatureError("signature does not match")
