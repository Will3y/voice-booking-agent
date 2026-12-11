"""Create the ElevenLabs post-call webhook and output its signing secret.

    uv run python -m agent.setup_webhook | <command that stores a secret>

Standard output carries the signing secret and nothing else, so it can be
piped straight into a secret store without ever being displayed, for example:

    uv run python -m agent.setup_webhook \\
        | gcloud secrets create elevenlabs-webhook-secret --data-file=-

Everything meant for a human goes to standard error. Run agent.setup_agent
afterwards: it attaches the webhook to the agent.

ElevenLabs only gives the secret when the webhook is created. If it is lost,
use --recreate to delete the webhook and make a new one.
"""

import argparse
import sys

import httpx

from agent.setup_agent import API_BASE_URL, WEBHOOK_NAME, WEBHOOK_PATH, ElevenLabsClient
from app.config import get_settings


def _say(message: str) -> None:
    print(message, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--recreate", action="store_true", help="delete the existing webhook and create a new one"
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    api_key = settings.elevenlabs_api_key.get_secret_value()
    if not api_key or not settings.backend_url.startswith("https://"):
        _say("ELEVENLABS_API_KEY and a public https BACKEND_URL are required.")
        return 1
    url = settings.backend_url.rstrip("/") + WEBHOOK_PATH

    http = httpx.Client(base_url=API_BASE_URL, headers={"xi-api-key": api_key}, timeout=30.0)
    try:
        with http:
            client = ElevenLabsClient(http)
            existing = client.find_webhook(WEBHOOK_NAME)
            if existing and not args.recreate:
                _say(f"Webhook '{WEBHOOK_NAME}' already exists ({existing}).")
                _say("Its secret cannot be read again. Use --recreate if you no longer have it.")
                return 2
            if existing:
                client.delete_webhook(existing)
                _say(f"deleted  {existing}")
            webhook_id, secret = client.create_webhook(WEBHOOK_NAME, url)
    except httpx.HTTPStatusError as exc:
        _say(
            f"ElevenLabs refused {exc.request.method} {exc.request.url.path}: "
            f"HTTP {exc.response.status_code}"
        )
        _say(exc.response.text[:2000])
        return 1
    except httpx.HTTPError as exc:
        _say(f"Could not reach ElevenLabs: {type(exc).__name__}")
        return 1

    _say(f"created  {WEBHOOK_NAME} ({webhook_id}) -> {url}")
    _say("The signing secret was written to standard output.")
    sys.stdout.write(secret)
    return 0


if __name__ == "__main__":
    sys.exit(main())
