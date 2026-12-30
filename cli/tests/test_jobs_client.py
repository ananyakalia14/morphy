"""Unit tests for v2 async jobs & private result export CLI support (P4-06)."""

from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from morphy_cli.auth import AuthManager
from morphy_cli.client import EngineError, MorphyClient
from morphy_cli.completer import SlashCompleter
from morphy_cli.shell import ShellContext, _handle_command


def test_v2_client_methods_match_pr47_pr49_contracts():
    org_id, db_id, job_id, exp_id = uuid4(), uuid4(), uuid4(), uuid4()
    # Auth must be enforced on /api/v2/* even when no live database is selected.
    client = MorphyClient("http://127.0.0.1:8000", token="tok-123")
    ok_resp = MagicMock(is_error=False, content=b"col\n1\n")
    ok_resp.json.return_value = {"id": str(job_id), "state": "QUEUED"}

    try:
        with pytest.raises(ValueError):
            client.submit_job(org_id, db_id, "SELECT 1", idempotency_key="bad key")
        with pytest.raises(ValueError):
            client.submit_job(org_id, db_id, "SELECT 1", idempotency_key="short")

        with patch.object(client._http, "post", return_value=ok_resp) as mock_post:
            res = client.submit_job(org_id, db_id, "SELECT 1", idempotency_key="cli-idem-12345")
            assert res["id"] == str(job_id)
            assert mock_post.call_args[0][0] == "/api/v2/jobs"
            assert mock_post.call_args[1]["headers"]["Authorization"] == "Bearer tok-123"
            assert mock_post.call_args[1]["headers"]["Idempotency-Key"] == "cli-idem-12345"
            assert mock_post.call_args[1]["json"] == {
                "org_id": str(org_id),
                "database_id": str(db_id),
                "sql": "SELECT 1",
            }

        with patch.object(client._http, "get", return_value=ok_resp) as mock_get:
            client.list_jobs(org_id, limit=25, offset=5)
            assert mock_get.call_args[0][0] == "/api/v2/jobs"
            assert mock_get.call_args[1]["params"] == {
                "org_id": str(org_id),
                "limit": 25,
                "offset": 5,
            }
            client.get_job(job_id, org_id)
            assert mock_get.call_args[0][0] == f"/api/v2/jobs/{job_id}"
            client.get_job_results(job_id, org_id)
            assert mock_get.call_args[0][0] == f"/api/v2/jobs/{job_id}/results"

        with patch.object(client._http, "post", return_value=ok_resp) as mock_post:
            client.cancel_job(job_id, org_id)
            assert mock_post.call_args[0][0] == f"/api/v2/jobs/{job_id}/cancel"
            client.create_export(org_id, job_id, "CSV")
            assert mock_post.call_args[0][0] == "/api/v2/exports"
            assert mock_post.call_args[1]["json"]["format"] == "csv"

        with pytest.raises(ValueError):
            client.create_export(org_id, job_id, "xlsx")

        with patch.object(client._http, "get", return_value=ok_resp) as mock_get:
            data = client.download_export(exp_id, org_id)
            assert data == b"col\n1\n"
            assert mock_get.call_args[0][0] == f"/api/v2/exports/{exp_id}/download"

        # Oversized binary export rejected client-side.
        big_resp = MagicMock(is_error=False, content=b"x" * (10 * 1024 * 1024 + 1))
        with patch.object(client._http, "get", return_value=big_resp):
            with pytest.raises(EngineError) as exc:
                client.download_export(exp_id, org_id)
            assert exc.value.status_code == 413
    finally:
        client.close()


def test_poll_job_stops_at_terminal_state():
    org_id, job_id = uuid4(), uuid4()
    client = MorphyClient("http://127.0.0.1:8000", token="tok")
    try:
        states = [
            {"id": str(job_id), "state": "QUEUED"},
            {"id": str(job_id), "state": "RUNNING"},
            {"id": str(job_id), "state": "SUCCEEDED"},
        ]
        with patch.object(client, "get_job", side_effect=states) as mock_get:
            final = client.poll_job(job_id, org_id, interval_s=0.0, max_wait_s=5.0)
            assert final["state"] == "SUCCEEDED"
            assert mock_get.call_count == 3
    finally:
        client.close()


def test_repl_job_commands_and_completer(tmp_path):
    org_id, db_id, job_id, exp_id = str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
    auth = AuthManager(supabase_url="http://127.0.0.1:54321", supabase_key="anon")
    client = MorphyClient("http://127.0.0.1:8000", token="tok")
    ctx = ShellContext(client, auth)
    try:
        assert "Select an organization" in _handle_command(ctx, "/jobs")
        ctx.active_org_id = org_id
        ctx.active_db_id = db_id

        with patch.object(client, "list_jobs", return_value={"jobs": [{"id": job_id, "state": "QUEUED", "attempt": 0, "max_attempts": 3}]}):
            assert job_id in _handle_command(ctx, "/jobs")

        with patch.object(client, "submit_job", return_value={"id": job_id, "state": "QUEUED"}):
            out = _handle_command(ctx, "/job-submit SELECT 1")
            assert f"Job submitted: {job_id} [QUEUED]" == out

        with patch.object(client, "get_job", return_value={"id": job_id, "state": "RUNNING"}):
            assert "RUNNING" in _handle_command(ctx, f"/job {job_id}")

        with patch.object(client, "cancel_job", return_value={"id": job_id, "state": "CANCELLED"}):
            assert "CANCELLED" in _handle_command(ctx, f"/job-cancel {job_id}")

        with patch.object(
            client,
            "get_job_results",
            return_value={"columns": ["n"], "rows": [[42]], "row_count": 1, "elapsed_ms": 2.0},
        ):
            out = _handle_command(ctx, f"/job-result {job_id}")
            assert "42" in out
            assert ctx.last_result["row_count"] == 1

        dest = tmp_path / "out.csv"
        with patch.object(client, "create_export", return_value={"id": exp_id}), patch.object(
            client, "download_export", return_value=b"n\n42\n"
        ):
            out = _handle_command(ctx, f"/job-export {job_id} {dest}")
            assert "Saved 5 bytes (csv)" in out
            assert dest.read_bytes() == b"n\n42\n"

        assert "must end with .csv or .parquet" in _handle_command(
            ctx, f"/job-export {job_id} {tmp_path / 'out.txt'}"
        )

        # Verify completer registers all /job* commands.
        names = {name for name, _ in SlashCompleter()._commands}
        assert {"/jobs", "/job", "/job-submit", "/job-cancel", "/job-result", "/job-export"} <= names
    finally:
        client.close()
