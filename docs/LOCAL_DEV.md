# Local Development & Integration Testing Guide

This guide covers running MORPHY's reproducible local test stack, offline AI models, and diagnostics without touching production Supabase or unrelated Docker containers.

## Prerequisites
- **Node.js 22** (website checks)
- **Python 3.12** (engine & CLI)
- **Docker Desktop** (Linux engine)
- **Ollama** (optional, local-only NL-to-SQL development)

## 1. Local Multi-Database Test Stack

If using PR #38 (`docker-compose.test.yml` + `scripts/test-env.ps1`), all test services bind exclusively to `127.0.0.1`:

| Service | Image | Default Port | Env Override |
| --- | --- | --- | --- |
| PostgreSQL 17 | `postgres:17` | `55422` | `MORPHY_PG_PORT` |
| MySQL 8.4 | `mysql:8.4` | `55336` | `MORPHY_MYSQL_PORT` |
| MariaDB 11.4 | `mariadb:11.4` | `55337` | `MORPHY_MARIADB_PORT` |
| Redis 7 | `redis:7-alpine` | `56380` | `MORPHY_REDIS_PORT` |
| Redis Stack | `redis/redis-stack-server:7.4.0-v8` | `56379` | `MORPHY_REDIS_STACK_PORT` |

```powershell
# If local Supabase already occupies port 55422:
$env:MORPHY_PG_PORT = "55432"

./scripts/test-env.ps1 -Action up
./scripts/test-env.ps1 -Action migrate
./scripts/test-env.ps1 -Action test -Python ".\.venv\Scripts\python.exe"
# Add -IncludeOllama to exercise live qwen2.5-coder:7b generation tests.

# Safe teardown (stops only the morphy-test compose project; keeps unrelated containers/volumes):
./scripts/test-env.ps1 -Action down
```

## 2. Local Model Runtime (Offline-First)

Models are never downloaded during API requests or committed to git:

- **SQL generator (Ollama, local loopback only):** `ollama pull qwen2.5-coder:7b` (never expose port `11434` publicly).
- **Schema embeddings:** `sentence-transformers/all-MiniLM-L6-v2` (384-dim, CPU/CUDA, loaded with `local_files_only=True`).
- **Reranker (experimental, off by default):** `cross-encoder/ms-marco-MiniLM-L6-v2`. If your HuggingFace cache lacks `refs/main`, load from the pinned snapshot path under `~/.cache/huggingface/hub/models--cross-encoder--ms-marco-MiniLM-L6-v2/snapshots/<revision>`.

## 3. Environment Diagnostics

Run `morphy doctor` (or `/doctor` inside the REPL) to inspect CLI/Python/hardware versions, engine readiness, Ollama models, HuggingFace cache status, Docker daemon state, and loopback database port availability without printing credentials or DSNs.

```powershell
morphy doctor
morphy doctor --json
```

## 4. Container Build (Engine)

```powershell
docker build -t morphy-engine:local ./backend
```

The image runs as a non-root `morphy` user with `MORPHY_INFERENCE_ENABLED=0` and excludes `.env*` files, tests, databases, and model weights via `backend/.dockerignore`. Pass all runtime secrets via environment variables at run time.
