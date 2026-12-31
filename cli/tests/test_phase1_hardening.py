"""Regression tests for Phase 1 CLI hardening."""

import base64
import json
import time
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from morphy_cli.auth import AuthManager
from morphy_cli.client import MorphyClient
from morphy_cli.control import ControlClient, ControlPlaneError
from morphy_cli.doctor import _probe_hf_cache, collect_diagnostics, format_doctor_report


def _make_jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{header}.{body}.sig"


def test_update_profile_and_withdraw_invitation_do_not_fallback_to_revoked_writes():
    auth = AuthManager(supabase_url="http://127.0.0.1:54321", supabase_key="anon")
    ctrl = ControlClient(auth)

    with patch.object(ctrl, "_request", side_effect=ControlPlaneError("RPC denied")) as mock_req:
        with pytest.raises(ControlPlaneError, match="RPC denied"):
            ctrl.update_profile("New Name")
        assert mock_req.call_count == 1
        assert mock_req.call_args[0][1] == "/rest/v1/rpc/update_profile"

    with patch.object(ctrl, "_request", side_effect=ControlPlaneError("Invite denied")) as mock_req:
        with pytest.raises(ControlPlaneError, match="Invite denied"):
            ctrl.withdraw_invitation("inv-123")
        assert mock_req.call_count == 1
        assert mock_req.call_args[0][1] == "/rest/v1/rpc/revoke_invitation"


def test_saved_query_and_dashboard_optimistic_revision_checks():
    auth = AuthManager(supabase_url="http://127.0.0.1:54321", supabase_key="anon")
    ctrl = ControlClient(auth)

    with patch.object(ctrl, "_request", return_value=[]) as mock_req:
        with pytest.raises(ControlPlaneError, match="changed"):
            ctrl.delete_saved_query("q-1", revision=3)
        assert "revision=eq.3" in mock_req.call_args[0][1]

    with patch.object(ctrl, "_request", return_value=[]) as mock_req:
        with pytest.raises(ControlPlaneError, match="changed"):
            ctrl.delete_dashboard("d-1", revision=5)
        assert "revision=eq.5" in mock_req.call_args[0][1]

    with patch.object(ctrl, "_request", return_value=[{"id": "q-1", "revision": 4}]) as mock_req:
        updated = ctrl.update_saved_query("q-1", revision=3, title="Updated", shared=True)
        assert updated["revision"] == 4
        assert "revision=eq.3" in mock_req.call_args[0][1]
        assert mock_req.call_args[1]["json_body"] == {"title": "Updated", "shared": True}


def test_client_set_database_rejects_invalid_uuid():
    client = MorphyClient("http://127.0.0.1:8000")
    try:
        with pytest.raises(ValueError):
            client.set_database("not-a-valid-uuid")
        assert client.database is None
        valid = uuid4()
        client.set_database(str(valid))
        assert client.database == valid
    finally:
        client.close()


def test_client_uses_endpoint_appropriate_timeouts():
    client = MorphyClient("http://127.0.0.1:8000", token="tok")
    fake_resp = MagicMock(is_error=False)
    fake_resp.json.return_value = {"status": "ready"}
    try:
        with patch.object(client._http, "get", return_value=fake_resp) as mock_get:
            client.health()
            assert mock_get.call_args[1]["timeout"] == 30.0
        with patch.object(client._http, "post", return_value=fake_resp) as mock_post:
            client.generate("Count records")
            assert mock_post.call_args[1]["timeout"] == 195.0
        client.set_database(uuid4())
        with patch.object(client._http, "post", return_value=fake_resp) as mock_post:
            client.query("SELECT 1")
            assert mock_post.call_args[1]["timeout"] == 75.0
    finally:
        client.close()


def test_auth_reads_env_jwt_exp_claim(monkeypatch):
    future_exp = int(time.time()) + 120
    token = _make_jwt({"sub": "user-1", "exp": future_exp})
    monkeypatch.setenv("MORPHY_ACCESS_TOKEN", token)
    auth = AuthManager(supabase_url="http://127.0.0.1:54321", supabase_key="anon")
    session = auth.restore_session()
    assert session is not None
    assert session.expires_at == float(future_exp)

    expired_token = _make_jwt({"sub": "user-1", "exp": int(time.time()) - 10})
    monkeypatch.setenv("MORPHY_ACCESS_TOKEN", expired_token)
    auth2 = AuthManager(supabase_url="http://127.0.0.1:54321", supabase_key="anon")
    session2 = auth2.restore_session()
    assert session2 is not None
    assert session2.is_expired is True


def test_doctor_hf_cache_probe_and_format(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    snap = tmp_path / "models--cross-encoder--ms-marco-MiniLM-L6-v2" / "snapshots" / "abc123def456"
    snap.mkdir(parents=True)
    cache_info = _probe_hf_cache()
    assert cache_info["sentence-transformers/all-MiniLM-L6-v2"]["cached"] is False
    rr = cache_info["cross-encoder/ms-marco-MiniLM-L6-v2"]
    assert rr["cached"] is True
    assert rr["has_ref_main"] is False
    assert rr["offline_repo_lookup_ready"] is False

    report = {
        "cli": {"version": "0.5.0", "python": "3.12.6", "platform": "Windows 11"},
        "system": {"cpu_count": 8, "memory_gb": 16.0, "gpus": None},
        "engine": {"url": "http://127.0.0.1:8000", "reachable": False, "error": "ConnectError"},
        "ollama": {"url": "http://127.0.0.1:11434", "reachable": False, "pinned_model": "qwen2.5-coder:7b", "pinned_installed": False},
        "hf_cache": cache_info,
        "local_services": {"postgres": {"port": 55422, "reachable": True}},
        "docker": {"installed": True, "running": True, "server_version": "29.6.1"},
    }
    text = format_doctor_report(report)
    assert "missing refs/main" in text
    assert "postgres:55422=up" in text
