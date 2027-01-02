# Render Free synthetic API preview

Purpose: final-year demo only. Use a single Free web service named `morphy-engine-preview`, no paid features, no card, no persistent disk or background worker. This deploy targets the separate `app.render_preview:app` ASGI surface, not the full `app.main:app` private engine.

- Source branch: `ops/render-free-preview`; root directory `backend`.
- Build: `python -m pip install -r requirements-parquet.txt -r requirements-mcp.txt pytest && python -m pytest tests/test_render_preview.py -q`.
- Start: `python -m uvicorn app.render_preview:app --host 0.0.0.0 --port $PORT --no-access-log`.
- Health: `/api/health/live`. Health intentionally identifies synthetic demo only.
- Set `MORPHY_INFERENCE_ENABLED=0`, `MORPHY_HOSTED_BENCHMARK_ENABLED=0`, `MORPHY_ALLOW_PAID_INFERENCE=0`, `MORPHY_EMBEDDINGS=off`. No API keys, control-plane DSNs, Supabase credentials, persistent files or live jobs.
- Free Render sleeps and shares workspace limits; do not use keepalive pings or paid upgrades.
- Verify sample schema, curated query, APAC policy, mutation rejection and private-route 404 before connecting any frontend preview. Never use this as production/live engine. Actual hosted authenticated data workflows and durable workers remain future staging work.
