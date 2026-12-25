# Purti

**[purti.tech](https://purti.tech)**: a voice-first AI agent that helps Indian senior citizens get everyday tasks done, just by talking.

Built for the Sarvam Year-End Hackathon 2026, "Stop Procrastinating" track.

Official notices, clinic calls and travel checks get put off because apps and English forms are exhausting. Purti is being built to take a spoken request in Kannada, Hindi, Indian English or a mix of them, and then explain the notice, look up the answer or make the phone call.

> **Status:** in development. You can hold a spoken conversation in the browser or by phone. Web search, outbound calls, memory and document help come next.

## How it is built

| Folder | What it is |
|---|---|
| `backend/` | `api` service: FastAPI endpoints and webhooks |
| `voice_worker/` | `voice-worker` service: the voice agent, orchestrated by Pipecat |
| `frontend/` | `frontend` service: a static site with no build step |
| `packages/shared/` | Settings, models and database access used by both Python services |
| `db/` | `schema.sql` is the full current schema. `migrations/` updates existing databases |
| `deployment/` | Railway setup and the variables each service needs |

**Sarvam AI:**

| Product | Used for |
|---|---|
| Saaras (`saaras:v4`) | Recognising speech live, and detecting its language |
| Sarvam 105B (`sarvam-105b`, through LiteLLM) | Deciding what to say |
| Bulbul (`bulbul:v4-flash`) | Speaking, with a separate voice for each language |
| Sarvam Translate (`sarvam-translate:v1`) | Translating official notices (coming next) |

Browser and phone calls run through the same pipeline: caller → Saaras → Sarvam 105B → Bulbul → caller. Purti follows the caller between Kannada, Hindi and English during a call, waits through pauses, and stops when interrupted.

**If the database goes down,** calls carry on. Recent data is read from memory, and writes are queued and replayed once it is back.

## Run it locally

You need Python 3.12 and [Poetry](https://python-poetry.org).

```bash
poetry install
cp .env.example .env    # then fill in the values you have
```

Start each service in its own terminal:

```bash
poetry run uvicorn app.main:app --reload --port 8000        # api
poetry run uvicorn worker.main:app --reload --port 8001     # voice worker
PUBLIC_API_URL=http://localhost:8000 python3 frontend/server.py    # website
```

Open http://localhost:8080 and choose **Call the agent**. Calls need `SARVAM_API_KEY`. Everything else starts without any keys, and `/health` on the api then reports `"db": "error"`.

Two scripts test the real thing, using your Sarvam credits:

```bash
poetry run python scripts/smoke_sarvam.py      # every Sarvam model works with your key
poetry run python scripts/simulate_call.py     # a scripted call; add --phone or --barge-in
```

## Set up the database

Create a Supabase project, then set up the whole schema in one go:

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/schema.sql
```

You can also paste `db/schema.sql` into the Supabase SQL editor. To update an existing database, run `scripts/migrate.sh`, which needs `DATABASE_URL` to be set.

Row-level security is on for every table with no public policies, so only the server-side key can read data.

## Set up phone calls

Buy a Twilio number with voice, set `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` and `INTERNAL_API_TOKEN`, then point the number at your deployed api (both with HTTP POST):

- **A call comes in:** `https://<your api>/telephony/inbound`
- **Call status changes:** `https://<your api>/telephony/status`

`PUBLIC_API_URL` must match that address exactly, because Twilio's signature covers it.

## Test

```bash
poetry run pytest
poetry run ruff check . && poetry run ruff format --check .
scripts/check_schema.sh    # schema.sql matches the migrations; needs Docker
```

## Deploy

Each service has a `Dockerfile` and a `railway.toml`. See [deployment/README.md](deployment/README.md).
