# Deployment on Cloud Run

How to put the backend online from an empty Google Cloud project, connect the
ElevenLabs agent to it, and check that the result is safe to leave running.

Commands are written for bash (Git Bash on Windows works). They assume `gcloud`
is installed and points at the right project and account:

```bash
gcloud config set project YOUR_PROJECT_ID
gcloud config set run/region europe-west1
```

## What gets deployed

```mermaid
flowchart LR
    caller([Caller]) -- voice --> el[ElevenLabs agent]
    el -- "POST /tools/* + X-Tool-Secret" --> run[Cloud Run service]
    el -. "POST post-call webhook, HMAC signed" .-> run
    browser([Browser]) -- "GET / (demo page)" --> run
    run -- "own identity, no key file" --> cal[(Google Calendar)]
    sm[Secret Manager] -- "secrets as env vars" --> run
```

| Piece | Why it exists |
|---|---|
| Cloud Run service `voice-booking-agent` | Runs the container built from the `Dockerfile`. |
| Service account `voice-booking-agent@…` | The identity of the service. It has **no role on the project**: its only rights are reading two secrets and the calendar that is shared with it. |
| Secret `tool-shared-secret` | Proves that a tool call comes from the agent. |
| Secret `elevenlabs-webhook-secret` (optional) | Verifies the signature of the post-call webhook. |

No service-account key is created for production. Locally the app reads a key
file; on Cloud Run, `google-auth` asks the platform for a short-lived token of
the service's own identity, so there is no long-lived credential to leak.

## 1. Enable the APIs

```bash
gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com secretmanager.googleapis.com \
  calendar-json.googleapis.com
```

## 2. Create the identity and give it the calendar

```bash
gcloud iam service-accounts create voice-booking-agent \
  --display-name "Voice booking agent"
SA="voice-booking-agent@$(gcloud config get-value project).iam.gserviceaccount.com"
echo "$SA"
```

In Google Calendar, open the settings of the calendar that receives the
bookings, and under *Share with specific people* add that address with the
right **Make changes to events**. Copy the *Calendar ID* shown further down the
same page:

```bash
CALENDAR_ID="...@group.calendar.google.com"
```

Use a dedicated calendar, not a personal one: the agent only ever needs this
calendar, and a test calendar keeps development bookings out of a real agenda.

## 3. Create the tool secret

The value goes straight from the generator into Secret Manager. It is never
printed, never written to a file, and never passes through the shell history.

```bash
uv run python -c "import secrets; print(secrets.token_urlsafe(32), end='')" \
  | gcloud secrets create tool-shared-secret --data-file=-

gcloud secrets add-iam-policy-binding tool-shared-secret \
  --member "serviceAccount:$SA" --role roles/secretmanager.secretAccessor
```

The binding is on this one secret, not on the project.

## 4. Deploy

```bash
gcloud run deploy voice-booking-agent \
  --source . \
  --service-account "$SA" \
  --allow-unauthenticated \
  --max-instances 1 \
  --memory 512Mi \
  --timeout 60 \
  --set-env-vars "APP_ENV=prod,CALENDAR_BACKEND=google,GOOGLE_BOOKING_CALENDAR_ID=$CALENDAR_ID" \
  --set-secrets "TOOL_SHARED_SECRET=tool-shared-secret:latest"

URL="$(gcloud run services describe voice-booking-agent --format 'value(status.url)')"
```

`--source .` sends the repository to Cloud Build, which builds the `Dockerfile`
and stores the image in Artifact Registry. No local Docker is needed.
`.gcloudignore` lists what must not be uploaded (`.env`, key files, local data).

Why these flags:

- **`--allow-unauthenticated`**: ElevenLabs calls the service from the internet
  and cannot present a Google identity. Access control is done by the
  application instead: shared secret on `/tools/*`, HMAC signature on the
  webhook. Both fail closed, a route with no secret configured answers 503.
- **`--max-instances 1`**: two bookings for the same slot are serialised by a
  lock inside the process, on top of the re-check of the calendar right before
  the event is created. One instance makes that lock sufficient, and also caps
  the bill.
- **`--timeout 60`**: a tool call that takes longer is useless to a caller who
  is waiting on the phone; the agent itself gives up after 20 seconds.

To also read busy times from other calendars, add `GOOGLE_BUSY_CALENDAR_IDS`.
Its value contains commas, so tell gcloud to split on another character:
`--set-env-vars "^;^APP_ENV=prod;GOOGLE_BUSY_CALENDAR_IDS=a@x,b@y;…"`.

## 5. Connect the agent

`agent.setup_agent` creates (or updates) the agent and its seven tools at
ElevenLabs, pointing them at the service. It needs `ELEVENLABS_API_KEY` in
`.env`, with read and write access to ElevenLabs Agents.

```bash
BACKEND_URL="$URL" \
TOOL_SHARED_SECRET="$(gcloud secrets versions access latest --secret tool-shared-secret)" \
  uv run python -m agent.setup_agent
```

The secret is read from Secret Manager for the duration of that one command.
ElevenLabs stores it as a workspace secret, and each tool refers to it by id,
so the value does not appear in the tool definitions either.

The script prints the agent id. Give it to the service so the demo page can
show the widget (the id is public by design, the browser needs it):

```bash
gcloud run services update voice-booking-agent \
  --update-env-vars ELEVENLABS_AGENT_ID=agent_...
```

## 6. Post-call webhook (optional)

Without it the agent works fully: bookings live in the calendar. The webhook
only adds the call history (transcript, outcome, duration) in the database.

ElevenLabs returns the signing secret once, when the webhook is created.
`agent.setup_webhook` writes it to standard output and nothing else, so it can
go into Secret Manager without being displayed. The `&&` matters: if the
creation is refused, nothing is stored, instead of an empty secret.

```bash
WEBHOOK_SECRET="$(BACKEND_URL="$URL" uv run python -m agent.setup_webhook)" \
  && printf %s "$WEBHOOK_SECRET" \
     | gcloud secrets create elevenlabs-webhook-secret --data-file=-
unset WEBHOOK_SECRET

gcloud secrets add-iam-policy-binding elevenlabs-webhook-secret \
  --member "serviceAccount:$SA" --role roles/secretmanager.secretAccessor

gcloud run services update voice-booking-agent \
  --update-secrets ELEVENLABS_WEBHOOK_SECRET=elevenlabs-webhook-secret:latest
```

Then run the `agent.setup_agent` command of step 5 again: it attaches the
webhook to this agent only, leaving the other agents of the workspace alone.

Creating a webhook requires a **workspace admin** seat at ElevenLabs. With a
member seat the API answers 403 (`missing_group_permissions: webhooks_manage`),
whatever the permissions of the API key.

## 7. Check the result

```bash
TOOL_SHARED_SECRET="$(gcloud secrets versions access latest --secret tool-shared-secret)" \
  uv run python -m scripts.check_deployment "$URL"
```

The script only reads. Output on the live demo service, first request after
two hours without traffic:

```text
PASS  container answers                               5.00s  GET /health -> 200
PASS  demo page has the agent widget                  0.08s  GET / -> 200, widget present
PASS  tools refuse a call without the secret          0.03s  -> 401
PASS  tools refuse a wrong secret                     0.03s  -> 401
OFF   post-call webhook refuses unsigned requests     0.03s  -> 503: no webhook secret on the service, call history is not recorded
PASS  tools accept the secret                         0.04s  77000 is in the service area
PASS  calendar is readable from the service           1.58s  3 slot(s) offered for installation_simple
No check failed
```

`OFF` means the webhook is not configured; add `--require-webhook` to turn that
into a failure once step 6 is done. The last line is the one that matters most:
it proves the deployed identity can read the real calendar.

Finally, open `$URL` in a browser and talk to the agent.

## Day to day

| Change | What to run |
|---|---|
| Application code | `gcloud run deploy voice-booking-agent --source .` Environment variables and secrets of the service are kept. |
| Prompt, voice, tool descriptions (`agent/`) | `agent.setup_agent` only. Nothing to redeploy: these live at ElevenLabs. |
| Business rules (`config/rules.yaml`) | Both: the file is part of the image, and the list of services is written into the prompt. |
| Read the logs | `gcloud run services logs read voice-booking-agent --limit 50` |
| Go back to the previous version | `gcloud run revisions list --service voice-booking-agent`, then `gcloud run services update-traffic voice-booking-agent --to-revisions REVISION=100` |
| Replace the tool secret | `gcloud secrets versions add tool-shared-secret --data-file=-`, then `gcloud run services update voice-booking-agent --update-secrets TOOL_SHARED_SECRET=tool-shared-secret:latest`, then `agent.setup_agent`. Between the last two commands tool calls are refused: do it when no call is in progress. |

After a change to the prompt or the rules, replay the call scenarios before
trusting it: `uv run python -m evaluation.evaluate` (see
[evaluation.md](evaluation.md)).

## Known limits of this setup

- **Cold start.** The service scales to zero. The first request after a quiet
  period waited 5.0 s for a new container (measured above; 0.08 s once warm).
  That is inside the agent's 20 s tool timeout, but it is a long silence on a
  call. On the demo page the problem does not show: loading the page wakes the
  container before anyone speaks. For phone calls, `--min-instances 1` removes
  it, at the price of an instance billed around the clock.
- **Call history does not survive a restart.** SQLite writes to the container's
  own file system, which is lost whenever Cloud Run replaces the instance.
  Bookings are not affected, the calendar is the source of truth. A real
  deployment would move the history to a managed database (Cloud SQL,
  Firestore); the code goes through SQLModel, so only `DATABASE_URL` and the
  driver change.
- **One instance.** Enough for one craftsman's phone line, and required by the
  in-process booking lock. Scaling out would need a lock shared between
  instances.
- **Anyone who has the page can start a call**, since the widget needs a public
  agent. `daily_call_limit` in `agent/agent.yaml` caps what that can cost.
- **No continuous deployment.** Deploying is a manual command. CI builds the
  Docker image and starts it on every push, but does not publish it.

## What has been run, and what has not

The live demo runs with the configuration of steps 1 to 5 (compared with the
output of `gcloud run services describe` and the IAM policies), four revisions
were deployed from source, and step 7 shows the real output of the check.

Step 6 could not be completed there: the ElevenLabs seat used for the demo is
not a workspace admin. The webhook is implemented and covered by tests
(signature checked against the official SDK), but has not received a real
delivery. Secret replacement and rollback use standard gcloud commands and were
not rehearsed on this service.

## Remove everything

```bash
gcloud run services delete voice-booking-agent
gcloud secrets delete tool-shared-secret
gcloud secrets delete elevenlabs-webhook-secret   # if created
gcloud iam service-accounts delete "$SA"
```

Then remove the service account from the calendar's sharing settings, and
delete the agent, its tools and the secret `voice_booking_tool_secret` in the
ElevenLabs dashboard.
