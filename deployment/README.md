# Deploying to Railway

One Railway project with three services, all connected to this repository. Leave each service's root directory as `/`, because the Dockerfiles copy shared code.

| Service | Config file path (Settings → Config-as-code) | Domain |
|---|---|---|
| `api` | `/backend/railway.toml` | `api.purti.tech` |
| `voice-worker` | `/voice_worker/railway.toml` | `voice.purti.tech` |
| `frontend` | `/frontend/railway.toml` | `purti.tech`, `www.purti.tech` |

Each config file sets the Dockerfile, a `/health` check, and keeps the service awake (`sleepApplication = false`).

The variables each service needs are listed in [env.manifest.md](env.manifest.md).
