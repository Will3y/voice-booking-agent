# Voice booking agent

A French voice agent that answers callers for a home-installation business,
checks the service area, reads real availability in Google Calendar, and books,
moves or cancels the appointment itself. When it cannot help, it takes a
message instead of making something up.

Built with **ElevenLabs Agents** (voice and LLM), a **FastAPI** backend in
Python 3.12 that the agent calls as tools, the **Google Calendar API**, and
deployed on **Cloud Run**. The agent is evaluated by replaying 11 call scenarios
against it: 32 of 33 simulated calls pass, up from 6 of 10 before the prompt
fixes that the evaluation itself pointed to.

> [Version française plus bas.](#en-français)

## The problem

A self-employed installer works at customers' homes all day and cannot pick up
the phone. Every missed call is a booking that may go elsewhere. The calendar
already knows when he is free; the missing piece is someone to answer, apply
the rules of the business and write the appointment down:

- only inside the service area (a list of postal codes);
- Monday to Saturday, 9:00 to 18:00, never less than 24 hours ahead;
- each type of job has a duration (1 or 2 hours);
- 30 minutes of travel time around every other commitment.

## Demo

![The demo page, with the ElevenLabs call widget](docs/demo-page.png)

The backend serves a small page with the ElevenLabs widget, so the agent can be
tried from a browser without a phone number. A recorded walkthrough follows
[docs/demo-script.md](docs/demo-script.md) (video: to be added).

A call looks like this. It is taken from the evaluation transcripts; the
indented lines are the agent calling the backend:

```text
Agent   Bonjour, je suis l'assistant vocal de Nicolas. […] Que puis-je faire pour vous ?
Caller  Bonjour, j'aurais besoin d'un dépannage, ma box internet ne fonctionne plus.
Agent   […] pourriez-vous me donner le code postal de l'adresse d'intervention ?
Caller  C'est le 77240.
          -> check_service_area("77240")            in_service_area: true
Agent   […] Avez-vous une préférence pour le jour ou le moment de la journée ?
Caller  Non, le premier créneau disponible.
          -> get_available_slots("depannage")       3 slots
Agent   Je peux vous proposer le lundi quatorze décembre à neuf heures, […]
        (name, address, then the phone number, read back in pairs of digits)
Agent   Je récapitule : […] Est-ce que je confirme ce rendez-vous ?
Caller  Oui, c'est bon, confirmez.
          -> create_booking(…, start="2026-12-14T09:00:00+01:00")   ok
Agent   Votre rendez-vous est bien confirmé pour le lundi quatorze décembre à neuf heures.
```

## What the agent can do

| Tool | What it does |
|---|---|
| `check_service_area` | Is this postal code served? |
| `get_available_slots` | Up to three free slots for a type of job, optionally on a preferred day or half-day. |
| `create_booking` | Creates the calendar event, after checking again that the slot is still free. |
| `find_booking` | Finds upcoming appointments from the caller's phone number. |
| `reschedule_booking` | Moves an appointment to another free slot. |
| `cancel_booking` | Cancels an appointment. |
| `leave_message` | Takes a message and passes it on as a note in the owner's calendar. |

## Architecture

```mermaid
flowchart TB
    caller(["Caller: browser widget, or phone"])
    subgraph EL["ElevenLabs Agents"]
        agent["Voice agent: speech-to-text, LLM, text-to-speech"]
        sim["Simulation tests"]
    end
    subgraph CR["Cloud Run: FastAPI backend"]
        tools["7 tool routes"]
        hook["Post-call webhook"]
        rules["Business rules and slot search (pure functions)"]
        db[("SQLite: call history")]
    end
    gcal[("Google Calendar: source of truth")]
    repo["This repository: prompt, tool definitions, call scenarios"]

    caller <-- "voice" --> agent
    agent -- "tool call + shared secret" --> tools
    agent -. "end of call, HMAC signed" .-> hook
    tools --> rules
    tools -- "read busy times, write events" --> gcal
    tools --> db
    hook --> db
    repo -- "setup_agent" --> agent
    repo -- "evaluate" --> sim
    sim -- "simulated caller, mocked tools" --> agent
```

One booking, end to end:

```mermaid
sequenceDiagram
    participant C as Caller
    participant A as ElevenLabs agent
    participant B as Backend
    participant G as Google Calendar
    C->>A: asks for a repair, gives the postal code
    A->>B: check_service_area
    B-->>A: in the service area
    A->>B: get_available_slots
    B->>G: busy times of the next 14 days
    B-->>A: 3 slots, each with a start and a spoken label
    A->>C: offers the slots, then reads everything back
    C->>A: "Oui, confirmez"
    A->>B: create_booking with the chosen start
    B->>G: is the slot still free?
    B->>G: create the event
    B-->>A: ok
    A->>C: confirms the day and time
```

## Design choices

**The calendar is the only source of truth.** An appointment *is* a calendar
event; its id is the booking id, and the caller's phone number is stored in the
event's private properties, which is how `find_booking` works. There is no
bookings table to keep in sync. SQLite only holds history (calls, messages),
and losing it loses no appointment.

**The LLM never does date arithmetic.** Language models are unreliable at
"which weekday is the 14th". The backend returns each slot twice: a `start`
timestamp the agent must pass back unchanged, and a `label` already written
the way it is said aloud in French ("lundi 14 décembre à 9 h"). A `start` that
is not on the slot grid is refused.

**Tool errors are instructions, not exceptions.** A tool always answers HTTP
200 with either a result or `{"ok": false, "reason": "...", "message": "..."}`,
where `message` tells the agent what to do next ("Proposez de laisser un
message"). No stack trace can reach the caller, including on unexpected errors.

**Slot search is a pure function.** `find_slots(rules, duration, busy, now)`
takes the busy periods as data and returns slots. No network, no clock, so the
rules (travel buffer, 24-hour notice, closing time, Sundays) are covered by
fast unit tests. The calendar sits behind a `Protocol`, with an in-memory
implementation for tests and local runs.

**Two bookings cannot take the same slot.** `create_booking` re-reads the
calendar right before writing, inside a lock. A repeated call for the same
phone number and slot returns the existing booking instead of creating a
second one, because a voice agent may retry a tool call.

**Calls from ElevenLabs are authenticated, and unset secrets fail closed.**
Tool calls carry a shared secret, stored at ElevenLabs as a workspace secret
so it never appears in the tool definitions. The post-call webhook is verified
by its HMAC signature over the raw body. A route whose secret is not configured
answers 503 rather than letting everyone in.

**A service account, not OAuth.** The calendar is shared with a service
account, which needs no consent screen, no refresh token to store, and can be
limited to one calendar. Other calendars are only read through the free/busy
endpoint, so the agent never sees what the owner's other commitments are. In
production there is no key file at all: Cloud Run provides the identity.

**The agent is code.** Prompt, tool definitions and settings live in `agent/`
and are applied by an idempotent script. The list of job types in the prompt is
generated from the same rules file the backend uses, so they cannot drift.

**Personal data is kept to a minimum.** Name, phone, address, nothing else.
Call transcripts are purged after `RETENTION_DAYS`, audio recording is off by
default, and the greeting announces it when it is turned on.

## Evaluation

Unit tests say the backend is right. They say nothing about whether the agent
*uses* it correctly: does it read the phone number back, does it wait for a
yes, does it invent a slot when the calendar is full?

`tests/scenarios/` holds 11 call scenarios in YAML: who is calling, what the
tools answer, and what a good call looks like. `evaluation.evaluate` turns each
one into an ElevenLabs simulation test. An LLM plays the caller against the real
agent (same prompt, same model, same tool definitions), and a second LLM judges
the transcript against the criteria. Tools are mocked, so a run never writes to
the calendar, and a contract test checks that every mocked answer has exactly
the shape of a real answer from the backend.

| Run | Scenarios passing | Calls passing |
|---|---|---|
| [First run](docs/evaluation-baseline.md), 1 call per scenario | 6 of 10 | 6 of 10 |
| [After the fixes](docs/evaluation.md), 3 calls per scenario | 10 of 11 | 32 of 33 |

The first run found three real defects, all in the prompt:

1. To move or cancel an appointment, the agent looked it up without reading the
   phone number back first.
2. After a "Merci, au revoir" instead of a yes, it booked anyway. This became
   an eleventh scenario.
3. It checked the service area with the example postal code from the tool's
   description, before the caller had given one. The example was removed.

The fourth failure was a badly written scenario, not the agent. The one call
that still fails is a caller asking how the two installation types differ: the
agent has no description of them, so it takes a message, as its rules say.

Scenarios covered: simple booking, address out of the area, no slot available,
reschedule, cancel, confused caller, off-topic request, interruption and change
of mind, corrected phone number, slot taken in the meantime, caller who leaves
without saying yes.

## Run it locally

Requires [uv](https://docs.astral.sh/uv/); it installs Python 3.12 by itself.

```bash
uv sync                                  # install dependencies into .venv
cp .env.example .env                     # the defaults need no account at all
uv run uvicorn app.main:app --reload     # http://localhost:8000
```

With the defaults, the calendar is an in-memory one. Set `TOOL_SHARED_SECRET`
in `.env`, then call the tools by hand from <http://localhost:8000/docs>.

```bash
uv run pytest         # 334 tests, no network
uv run ruff check .   # lint
uv run mypy           # strict type checking
```

To use a real calendar, set `CALENDAR_BACKEND=google` and the calendar id in
`.env` (see the comments in `.env.example`), then check the access without
writing anything:

```bash
uv run python -m scripts.check_calendar
```

Talking to the agent needs the backend to be reachable from the internet, since
ElevenLabs calls it: deploy it, or expose the local server through a tunnel.

```bash
uv run python -m agent.setup_agent --dry-run     # show what would be sent to ElevenLabs
uv run python -m agent.setup_agent               # create or update the agent and its tools
uv run python -m evaluation.evaluate --dry-run   # show the tests built from the scenarios
uv run python -m evaluation.evaluate --repeat 3  # play them (uses ElevenLabs credits)
```

## Deploy

[docs/deployment.md](docs/deployment.md) goes from an empty Google Cloud project
to a checked service: dedicated identity without a key file, secrets that are
never displayed, the reason for each deploy flag, and a read-only smoke test:

```bash
uv run python -m scripts.check_deployment https://<service>.run.app
```

CI (GitHub Actions) runs lint, format check, strict typing and the tests, then
builds the Docker image and checks that the container starts and answers.

## Project layout

```text
app/
  main.py            FastAPI app, error handling: tools never return a stack trace
  rules.py           business rules, loaded from config/rules.yaml
  calendar/          slot search, calendar interface, Google and in-memory clients
  tools/             one module per group of tools
  security.py        shared secret and webhook signature
  webhooks.py        post-call webhook
  history.py         call history and purge
agent/               system prompt, tool definitions, settings, setup scripts
evaluation/          scenario loader, ElevenLabs testing client, report
tests/               unit tests, and scenarios/ with the 11 call scenarios
scripts/             read-only checks of the calendar and of a deployment
docs/                deployment guide, evaluation reports, demo script
config/rules.yaml    hours, job types, postal codes: edit to fit another business
```

## Limits and next steps

- **No phone number yet.** The agent is reached through the web widget.
  ElevenLabs can attach a Twilio number to the same agent without any change to
  the backend; it was left out because Twilio asks for supporting documents
  before it assigns a French number.
- **The post-call webhook has not received a real delivery.** It is implemented
  and tested (the signature check is compared with the official SDK), but
  creating a webhook needs an admin seat on the ElevenLabs workspace, which the
  demo account does not have.
- **Evaluation is text only.** Speech recognition, real interruptions and
  latency are not exercised. The judge is an LLM and the simulated caller has
  its own misses (it sometimes hung up before saying yes), which is why each
  scenario is played three times.
- **Static mocks.** In the "slot taken" scenario the mocked calendar keeps
  offering the slot that was just refused; a stateful mock would be closer to
  reality.
- **Call history is lost when the container restarts**, because SQLite writes to
  the container's disk. Bookings are safe in the calendar. A real deployment
  would use a managed database.
- **Cold start.** The first request after a quiet period took 5 seconds on
  Cloud Run. Fine behind the demo page, too long on a phone line without a
  minimum instance.
- **The agent cannot describe its own services**, as the remaining failed call
  shows. A one-line description per job type in the rules file would fix it.
- **Model reported by the platform.** The agent is configured with
  `gemini-2.5-flash`; ElevenLabs reports `gemini-3.5-flash` for the turns of the
  test runs. The reports show both; the cause is not established.

## En français

Un agent vocal en français qui répond aux appels d'un artisan : il vérifie la
zone d'intervention, lit les disponibilités réelles dans Google Agenda, propose
jusqu'à trois créneaux, puis réserve, déplace ou annule le rendez-vous. Quand il
ne sait pas répondre, il prend un message au lieu d'inventer.

- **Technique** : ElevenLabs Agents pour la voix, un backend FastAPI en
  Python 3.12 que l'agent appelle sous forme d'outils, l'API Google Agenda,
  un déploiement sur Cloud Run.
- **Règles métier** : du lundi au samedi de 9 h à 18 h, pas de rendez-vous à
  moins de 24 heures, une durée par type d'intervention, 30 minutes de trajet
  autour de chaque engagement. Tout se règle dans `config/rules.yaml`.
- **Évaluation** : 11 scénarios d'appel sont rejoués contre l'agent, avec un
  appelant simulé et des outils simulés. 32 appels sur 33 réussissent, contre
  6 sur 10 avant les corrections du prompt que l'évaluation a permis de trouver.
- **Limites** : pas encore de numéro de téléphone (l'agent se teste depuis une
  page web), webhook de fin d'appel non activé en ligne, évaluation en texte
  uniquement.

Pour lancer le projet : voir [Run it locally](#run-it-locally). Pour le
déployer : [docs/deployment.md](docs/deployment.md).
