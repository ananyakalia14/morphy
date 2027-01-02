# MORPHY Zero-Cost Local Docker Demonstration Environment

This guide runs MORPHY completely locally on Docker with **synthetic data only** — zero paid APIs, zero paid hosting, zero custom domains, and zero production credentials.

## Prerequisites
- Docker Desktop (or Docker Engine + Compose v2)
- Python 3.11+ (used once to generate disposable local keys into gitignored `.local/demo.env`)

## Quick Start (Windows PowerShell)

```powershell
# Core demo stack (Postgres 17 + migrations 001–034 + synthetic seed, Redis Stack, API, Worker, Retention, Studio UI)
./scripts/demo-env.ps1 -Action up

# Optional: include MySQL 8.4, MariaDB 11.4, ClickHouse 24.8, and MongoDB 8.0 synthetic fixtures
./scripts/demo-env.ps1 -Action up -IncludeExtraDbs

# Optional: include local loopback Ollama container
./scripts/demo-env.ps1 -Action up -IncludeOllama

# Check status / tear down cleanly (leaves unrelated Docker containers untouched)
./scripts/demo-env.ps1 -Action status
./scripts/demo-env.ps1 -Action down
```

## Quick Start (Linux / macOS)

```bash
chmod +x scripts/demo-env.sh
./scripts/demo-env.sh up              # core stack
./scripts/demo-env.sh up --extra-dbs  # adds MySQL, MariaDB, ClickHouse, MongoDB
./scripts/demo-env.sh down
```

## Local Endpoints (Loopback-Only)
- **Studio Frontend:** `http://127.0.0.1:5173` (Nginx non-root container proxying `/api` to `api:8000`)
- **Engine Liveness:** `http://127.0.0.1:8000/api/health/live`
- **Engine Readiness:** `http://127.0.0.1:8000/api/health/ready`
- **PostgreSQL 17:** `127.0.0.1:55432` (database `morphy_demo`, synthetic `demo_data.orders` & `demo_data.customers`)
- **Redis Stack 7.4:** `127.0.0.1:56379`
- **Optional `extra-dbs`:** MySQL `127.0.0.1:55336`, MariaDB `127.0.0.1:55337`, ClickHouse `127.0.0.1:58123`, MongoDB `127.0.0.1:57017`

## Safety Defaults
- `MORPHY_ALLOW_PAID_INFERENCE=0` (paid model calls hard-blocked)
- `MORPHY_MCP_REMOTE_ENABLED=0`, `MORPHY_MCP_APPROVALS_STAGING=0`
- `MORPHY_MONGODB_STAGING=0`, `MORPHY_MONGODB_REMOTE_TLS=0`, `MORPHY_CLICKHOUSE_STAGING=0`
- API, Worker, and Retention containers run non-root (`10001`), read-only rootfs, `cap_drop: [ALL]`, `no-new-privileges:true`.
- Synthetic `mongo_schema_snapshots` entry in `scripts/seed-demo.sql` carries the exact canonical `MongoSchemaSnapshot.digest()` (`238f7e4383aab8ff32b6b68fc82b825760c34023344db63f93a5674ddb149523`).
