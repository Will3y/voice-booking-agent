"""Create or update the ElevenLabs agent from the files in this folder.

    uv run python -m agent.setup_agent --dry-run   # print what would be sent
    uv run python -m agent.setup_agent             # apply it

The agent is configuration as code: the prompt (system_prompt.md), the tools
(tools.json) and the settings (agent.yaml) are versioned here, and this script
pushes them to ElevenLabs. Running it twice changes nothing the second time:
each resource is looked up by name and updated if it already exists.

Three kinds of resources are involved, in this order:
1. a workspace secret holding TOOL_SHARED_SECRET, so the value itself never
   appears in a tool definition;
2. one webhook tool per entry of tools.json, each sending that secret in the
   X-Tool-Secret header;
3. the agent, which references the tools by id.
"""

import argparse
import io
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field

from app.config import get_settings
from app.rules import BusinessRules, load_rules

AGENT_DIR = Path(__file__).parent
API_BASE_URL = "https://api.elevenlabs.io"
TOOL_SECRET_NAME = "voice_booking_tool_secret"  # noqa: S105 - a name, not a value
WEBHOOK_NAME = "voice-booking-agent post-call"
WEBHOOK_PATH = "/webhooks/elevenlabs/post-call"

# What the post-call analysis must tell us about each call (used by the
# post-call webhook to file the call as booked / message / abandoned).
OUTCOMES = ("booked", "rescheduled", "cancelled", "message", "abandoned")


class AgentConfig(BaseModel):
    """Content of agent.yaml."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    owner_name: str
    business: str
    greeting: str
    recording_notice: str
    opening_question: str
    language: str = "fr"
    llm: str
    temperature: float = Field(default=0.2, ge=0, le=1)
    tts_model: str
    voice_id: str = ""
    enable_end_call: bool = True
    max_call_seconds: int = Field(default=600, gt=0)
    record_calls: bool = False
    retention_days: int = Field(default=30, ge=1)
    daily_call_limit: int = Field(default=50, ge=1)

    @property
    def first_message(self) -> str:
        parts = [self.greeting, self.opening_question]
        if self.record_calls:
            parts.insert(1, self.recording_notice)
        return " ".join(parts)


def load_agent_config(path: Path = AGENT_DIR / "agent.yaml") -> AgentConfig:
    return AgentConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


# --- Building the payloads (pure functions, covered by tests) -----------------


def render_prompt(template: str, config: AgentConfig, rules: BusinessRules) -> str:
    """Fill the <<PLACEHOLDERS>> of system_prompt.md.

    The list of services comes from the business rules, so the prompt cannot
    drift from what the backend accepts. `{{double_braces}}` are left alone:
    those are ElevenLabs variables, resolved at call time.
    """
    services = "\n".join(
        f"- `{key}` : {service.label}, durée {_spoken_duration(service.duration_minutes)}"
        for key, service in rules.service_types.items()
    )
    recording = (
        "L'appel est enregistré, et c'est annoncé dans le message d'accueil. "
        "Si l'appelant s'y oppose, propose-lui de rappeler plus tard."
        if config.record_calls
        else "L'appel n'est pas enregistré. Si on te le demande, dis-le."
    )
    replacements = {
        "<<OWNER_NAME>>": config.owner_name,
        "<<BUSINESS>>": config.business,
        "<<SERVICES>>": services,
        "<<RECORDING_NOTE>>": recording,
    }
    prompt = template
    for placeholder, value in replacements.items():
        prompt = prompt.replace(placeholder, value)
    if "<<" in prompt:
        raise ValueError("system_prompt.md contains an unknown <<PLACEHOLDER>>")
    return prompt


def load_tool_configs(path: Path, backend_url: str, secret_id: str) -> list[dict[str, Any]]:
    """Read tools.json and fill ${BACKEND_URL} and ${TOOL_SECRET_ID}."""
    values = {"${BACKEND_URL}": backend_url.rstrip("/"), "${TOOL_SECRET_ID}": secret_id}
    tools: list[dict[str, Any]] = _substitute(json.loads(path.read_text(encoding="utf-8")), values)
    return tools


def build_agent_payload(
    config: AgentConfig,
    rules: BusinessRules,
    prompt: str,
    tool_ids: list[str],
    webhook_id: str | None = None,
) -> dict[str, Any]:
    prompt_config: dict[str, Any] = {
        "prompt": prompt,
        "llm": config.llm,
        "temperature": config.temperature,
        "tool_ids": tool_ids,
        # Makes {{system__time}} in the prompt local time instead of UTC.
        "timezone": rules.timezone,
    }
    if config.enable_end_call:
        prompt_config["built_in_tools"] = {
            "end_call": {
                "type": "system",
                "name": "end_call",
                "description": "",
                "params": {"system_tool_type": "end_call"},
            }
        }

    tts: dict[str, Any] = {"model_id": config.tts_model}
    if config.voice_id:
        tts["voice_id"] = config.voice_id

    platform_settings = _platform_settings(config)
    if webhook_id:
        # Per-agent override: only this agent's calls are sent to our backend,
        # whatever else lives in the workspace.
        platform_settings["workspace_overrides"] = {
            "webhooks": {"post_call_webhook_id": webhook_id, "events": ["transcript"]}
        }

    return {
        "name": config.name,
        "conversation_config": {
            "agent": {
                "first_message": config.first_message,
                "language": config.language,
                "prompt": prompt_config,
            },
            "tts": tts,
            "conversation": {"max_duration_seconds": config.max_call_seconds},
        },
        "platform_settings": platform_settings,
    }


def _platform_settings(config: AgentConfig) -> dict[str, Any]:
    return {
        # The web widget only works with a public agent.
        "auth": {"enable_auth": False},
        "privacy": {
            "record_voice": config.record_calls,
            "retention_days": config.retention_days,
        },
        "call_limits": {"daily_limit": config.daily_call_limit},
        "data_collection": {
            "outcome": {
                "type": "string",
                "description": (
                    "Résultat de l'appel. booked : un rendez-vous a été créé. "
                    "rescheduled : un rendez-vous a été déplacé. cancelled : un rendez-vous "
                    "a été annulé. message : un message a été laissé. abandoned : rien de "
                    "tout cela."
                ),
                "enum": list(OUTCOMES),
            }
        },
    }


def _spoken_duration(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return f"{hours} h {rest:02d}"
    return f"{hours} h" if hours else f"{rest} min"


def _substitute(node: Any, values: dict[str, str]) -> Any:
    """Replace placeholders in every string of a JSON structure, recursively."""
    if isinstance(node, str):
        for placeholder, value in values.items():
            node = node.replace(placeholder, value)
        return node
    if isinstance(node, list):
        return [_substitute(item, values) for item in node]
    if isinstance(node, dict):
        return {key: _substitute(value, values) for key, value in node.items()}
    return node


# --- Talking to the ElevenLabs API --------------------------------------------


class ElevenLabsClient:
    """The few endpoints needed here. Each `ensure`/`upsert` is create-or-update."""

    def __init__(self, http: httpx.Client) -> None:
        self._http = http

    def ensure_secret(self, name: str, value: str) -> str:
        for secret in self._list("/v1/convai/secrets", "secrets", name):
            if secret["name"] == name:
                secret_id = str(secret["secret_id"])
                body = {"type": "update", "name": name, "value": value}
                self._send("PATCH", f"/v1/convai/secrets/{secret_id}", body)
                return secret_id
        created = self._send(
            "POST", "/v1/convai/secrets", {"type": "new", "name": name, "value": value}
        )
        return str(created["secret_id"])

    def upsert_tool(self, tool_config: dict[str, Any]) -> str:
        name = tool_config["name"]
        for tool in self._list("/v1/convai/tools", "tools", name):
            if tool["tool_config"]["name"] == name:
                tool_id = str(tool["id"])
                self._send("PATCH", f"/v1/convai/tools/{tool_id}", {"tool_config": tool_config})
                return tool_id
        return str(self._send("POST", "/v1/convai/tools", {"tool_config": tool_config})["id"])

    def find_agent(self, name: str) -> str | None:
        for agent in self._list("/v1/convai/agents", "agents", name):
            if agent["name"] == name:
                return str(agent["agent_id"])
        return None

    def upsert_agent(self, agent_id: str | None, payload: dict[str, Any]) -> str:
        if agent_id:
            self._send("PATCH", f"/v1/convai/agents/{agent_id}", payload)
            return agent_id
        return str(self._send("POST", "/v1/convai/agents/create", payload)["agent_id"])

    def find_webhook(self, name: str) -> str | None:
        response = self._http.get("/v1/workspace/webhooks")
        response.raise_for_status()
        for webhook in response.json().get("webhooks", []):
            if webhook["name"] == name and not webhook.get("is_disabled"):
                return str(webhook["webhook_id"])
        return None

    def create_webhook(self, name: str, url: str) -> tuple[str, str]:
        """Create an HMAC-signed webhook. Returns (id, signing secret).

        The secret is only given at creation: it must be stored right away.
        """
        settings = {"auth_type": "hmac", "name": name, "webhook_url": url}
        created = self._send("POST", "/v1/workspace/webhooks", {"settings": settings})
        return str(created["webhook_id"]), str(created["webhook_secret"])

    def delete_webhook(self, webhook_id: str) -> None:
        self._http.delete(f"/v1/workspace/webhooks/{webhook_id}").raise_for_status()

    def _list(self, path: str, key: str, search: str) -> list[dict[str, Any]]:
        """All items whose name starts with `search`, following pagination."""
        items: list[dict[str, Any]] = []
        params = {"search": search, "page_size": "100"}
        while True:
            response = self._http.get(path, params=params)
            response.raise_for_status()
            page = response.json()
            items += page.get(key, [])
            cursor = page.get("next_cursor")
            if not cursor:
                return items
            params["cursor"] = cursor

    def _send(self, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        response = self._http.request(method, path, json=body)
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result


# --- Command line ---------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the payloads, call nothing")
    args = parser.parse_args(argv)

    # Windows consoles default to a legacy encoding that cannot print every character.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")

    settings = get_settings()
    rules = load_rules(settings.rules_file)
    config = load_agent_config()
    prompt = render_prompt(
        (AGENT_DIR / "system_prompt.md").read_text(encoding="utf-8"), config, rules
    )
    tools_file = AGENT_DIR / "tools.json"

    if args.dry_run:
        tools = load_tool_configs(
            tools_file, settings.backend_url or "https://BACKEND_URL", "<tool secret id>"
        )
        tool_ids = [f"<id of {tool['name']}>" for tool in tools]
        payload = build_agent_payload(config, rules, prompt, tool_ids)
        print(json.dumps({"tools": tools, "agent": payload}, ensure_ascii=False, indent=2))
        return 0

    api_key = settings.elevenlabs_api_key.get_secret_value()
    tool_secret = settings.tool_shared_secret.get_secret_value()
    missing = [
        name
        for name, value in (
            ("ELEVENLABS_API_KEY", api_key),
            ("TOOL_SHARED_SECRET", tool_secret),
            ("BACKEND_URL", settings.backend_url),
        )
        if not value
    ]
    if missing:
        print(f"Missing in .env: {', '.join(missing)}")
        return 1
    if not settings.backend_url.startswith("https://"):
        print(
            "BACKEND_URL must be a public https:// address: ElevenLabs calls it from the internet."
        )
        return 1

    http = httpx.Client(base_url=API_BASE_URL, headers={"xi-api-key": api_key}, timeout=30.0)
    try:
        with http:
            client = ElevenLabsClient(http)
            secret_id = client.ensure_secret(TOOL_SECRET_NAME, tool_secret)
            print(f"secret  {TOOL_SECRET_NAME}")
            tool_ids = []
            for tool in load_tool_configs(tools_file, settings.backend_url, secret_id):
                tool_ids.append(client.upsert_tool(tool))
                print(f"tool    {tool['name']}")
            agent_id = settings.elevenlabs_agent_id or client.find_agent(config.name)
            # Created separately by agent.setup_webhook; attached when it exists.
            webhook_id = client.find_webhook(WEBHOOK_NAME)
            print(
                f"webhook {WEBHOOK_NAME if webhook_id else '(none yet: run agent.setup_webhook)'}"
            )
            agent_id = client.upsert_agent(
                agent_id, build_agent_payload(config, rules, prompt, tool_ids, webhook_id)
            )
    except httpx.HTTPStatusError as exc:
        # The response body explains which field ElevenLabs rejected. The
        # request (which carries the API key) is not printed.
        print(
            f"ElevenLabs refused {exc.request.method} {exc.request.url.path}: "
            f"HTTP {exc.response.status_code}"
        )
        print(exc.response.text[:2000])
        return 1
    except httpx.HTTPError as exc:
        print(f"Could not reach ElevenLabs: {type(exc).__name__}")
        return 1

    print(f"agent   {config.name}")
    print(f"\nDone. Set this in .env, then restart the backend:\nELEVENLABS_AGENT_ID={agent_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
