# Purti

**[purti.tech](https://purti.tech)**: a voice-first AI agent that helps Indian senior citizens get everyday tasks done, just by talking.

Built for the Sarvam Year-End Hackathon 2026, "Stop Procrastinating" track.

Official notices, clinic calls and travel checks get put off because apps and English forms are exhausting. Purti is being built to take a spoken request in Kannada, Hindi, Indian English or a mix of them, and then explain the notice, look up the answer or make the phone call.

> **Status:** in development. The services, database and deployment setup are in place. The voice agent comes next.

## How it is built

| Folder | What it is |
|---|---|
| `backend/` | `api` service: FastAPI endpoints and webhooks |
| `voice_worker/` | `voice-worker` service: the voice agent, orchestrated by Pipecat |
| `frontend/` | `frontend` service: a static site with no build step |
| `packages/shared/` | Settings, models and database access used by both Python services |
| `db/` | `schema.sql` is the full current schema. `migrations/` updates existing databases |
| `deployment/` | Railway setup and the variables each service needs |

**Sarvam AI:** the voice pipeline uses Saaras (`saaras:v4`) for speech recognition and Bulbul (`bulbul:v4-flash`) for speech. Sarvam 105B and Sarvam Translate will be added with the agent.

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
PUBLIC_API_URL=http://localhost:8000 python3 frontend/server.py    # site on port 8080
```

Everything starts without any keys. `/health` on the api then reports `"db": "error"`.

## Set up the database

Create a Supabase project, then set up the whole schema in one go:

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/schema.sql
```

You can also paste `db/schema.sql` into the Supabase SQL editor. To update an existing database, run `scripts/migrate.sh`, which needs `DATABASE_URL` to be set.

Row-level security is on for every table with no public policies, so only the server-side key can read data.

## Test

```bash
poetry run pytest
poetry run ruff check . && poetry run ruff format --check .
scripts/check_schema.sh    # schema.sql matches the migrations; needs Docker
```

## Deploy

Each service has a `Dockerfile` and a `railway.toml`. See [deployment/README.md](deployment/README.md).
