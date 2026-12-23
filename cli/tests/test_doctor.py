"""Tests for `morphy doctor` diagnostics (P2-05)."""

import json
from unittest.mock import MagicMock, patch

import pytest

from morphy_cli.auth import AuthManager
from morphy_cli.client import MorphyClient
from morphy_cli.doctor import collect_diagnostics, format_doctor_report, validate_endpoint_url
from morphy_cli.main import main
from morphy_cli.shell import ShellContext


class TestDoctor:
    def test_validate_endpoint_url_rejects_userinfo_and_remote_http(self):
        with pytest.raises(ValueError, match="userinfo"):
            validate_endpoint_url("https://user:secret@example.com:8000")
        with pytest.raises(ValueError, match="HTTPS"):
            validate_endpoint_url("http://remote.example.com:8000")
        assert validate_endpoint_url("https://morphy-engine.vercel.app/foo?token=x#y") == "https://morphy-engine.vercel.app"
        assert validate_endpoint_url("http://[::1]:8000") == "http://[::1]:8000"

    def test_collect_and_format_sample_vs_live_readiness(self):
        health_resp = MagicMock(is_error=False, status_code=200)
        health_resp.json.return_value = {"status": "ready", "service": "sample", "version": "0.3.0"}

        schema_resp = MagicMock(is_error=False, status_code=200)
        schema_resp.json.return_value = {"freeform_available": False}

        live_resp = MagicMock(is_error=True, status_code=503)

        ollama_resp = MagicMock(is_error=False, status_code=200)
        ollama_resp.json.return_value = {
            "models": [{"name": "llama3.2:3b"}, {"name": "qwen2.5-coder:7b"}]
        }

        engine_http = MagicMock()
        engine_http.__enter__.return_value = engine_http
        engine_http.get.side_effect = [health_resp, schema_resp, live_resp]

        ollama_http = MagicMock()
        ollama_http.__enter__.return_value = ollama_http
        ollama_http.get.return_value = ollama_resp

        docker_proc = MagicMock(returncode=0, stdout="27.3.1\n")

        with patch("morphy_cli.doctor.httpx.Client", side_effect=[engine_http, ollama_http]), \
             patch("morphy_cli.doctor.shutil.which", side_effect=lambda name: name if name == "docker" else None), \
             patch("morphy_cli.doctor.subprocess.run", return_value=docker_proc), \
             patch("morphy_cli.doctor._system_memory_gb", return_value=16.0):
            report = collect_diagnostics(engine_url="http://127.0.0.1:8000")

        assert report["engine"]["sample_ready"] is True
        assert report["engine"]["live_database_ready"] is False
        assert report["engine"]["freeform_available"] is False
        assert report["ollama"]["reachable"] is True
        assert report["ollama"]["pinned_installed"] is True
        assert report["docker"]["running"] is True

        text = format_doctor_report(report)
        assert "Sample engine:  ready" in text
        assert "Live database:  not ready (HTTP 503; sample mode only)" in text
        assert "Sample NL gen:  disabled on engine" in text
        assert "16.0 GiB" in text
        assert "running (server 27.3.1)" in text

    def test_malformed_health_and_alternate_ollama_env(self):
        bad_health = MagicMock(is_error=False, status_code=200)
        bad_health.json.side_effect = ValueError("not json")

        ollama_resp = MagicMock(is_error=False, status_code=200)
        ollama_resp.json.return_value = {"models": [{"name": "llama3.1:8b"}]}

        engine_http = MagicMock()
        engine_http.__enter__.return_value = engine_http
        engine_http.get.return_value = bad_health

        ollama_http = MagicMock()
        ollama_http.__enter__.return_value = ollama_http
        ollama_http.get.return_value = ollama_resp

        with patch.dict("os.environ", {"MORPHY_OLLAMA_MODEL": "llama3.1:8b"}), \
             patch("morphy_cli.doctor.httpx.Client", side_effect=[engine_http, ollama_http]), \
             patch("morphy_cli.doctor.shutil.which", return_value=None):
            report = collect_diagnostics(engine_url="http://127.0.0.1:8000")

        assert report["engine"]["sample_ready"] is False
        assert report["engine"]["error"] == "InvalidJSON"
        assert report["ollama"]["pinned_model"] == "llama3.1:8b"
        assert report["ollama"]["pinned_installed"] is True

        text = format_doctor_report(report)
        assert "unhealthy at http://127.0.0.1:8000 (InvalidJSON)" in text

    def test_rejects_3xx_wrong_service_and_non_bool_freeform(self):
        # 3xx redirect on /api/health must not be treated as ready
        redirect_resp = MagicMock(status_code=302)
        engine_http = MagicMock()
        engine_http.__enter__.return_value = engine_http
        engine_http.get.return_value = redirect_resp
        ollama_http = MagicMock()
        ollama_http.__enter__.return_value = ollama_http
        ollama_http.get.side_effect = RuntimeError("offline")

        with patch("morphy_cli.doctor.httpx.Client", side_effect=[engine_http, ollama_http]), \
             patch("morphy_cli.doctor.shutil.which", return_value=None):
            r_redirect = collect_diagnostics(engine_url="http://127.0.0.1:8000")
        assert r_redirect["engine"]["sample_ready"] is False
        assert r_redirect["engine"]["status_code"] == 302

        # Wrong service on /api/health & /api/engine/health, and non-bool freeform_available
        wrong_sample = MagicMock(status_code=200)
        wrong_sample.json.return_value = {"status": "ready", "service": "other", "version": "1.0"}
        non_bool_schema = MagicMock(status_code=200)
        non_bool_schema.json.return_value = {"freeform_available": "false"}
        wrong_live = MagicMock(status_code=200)
        wrong_live.json.return_value = {"status": "ready", "service": "wrong"}

        engine_http2 = MagicMock()
        engine_http2.__enter__.return_value = engine_http2
        engine_http2.get.side_effect = [wrong_sample, non_bool_schema, wrong_live]
        ollama_http2 = MagicMock()
        ollama_http2.__enter__.return_value = ollama_http2
        ollama_http2.get.side_effect = RuntimeError("offline")

        with patch("morphy_cli.doctor.httpx.Client", side_effect=[engine_http2, ollama_http2]), \
             patch("morphy_cli.doctor.shutil.which", return_value=None):
            r_wrong = collect_diagnostics(engine_url="http://127.0.0.1:8000")
        assert r_wrong["engine"]["sample_ready"] is False
        assert r_wrong["engine"]["live_database_ready"] is False
        assert r_wrong["engine"]["freeform_available"] is None

    def test_main_doctor_json_and_repl_command(self, capsys):
        fake_report = {
            "cli": {"version": "0.5.0", "python": "3.12.6", "platform": "Windows 11"},
            "system": {"cpu_count": 8, "memory_gb": 16.0, "gpus": None},
            "engine": {"url": "http://127.0.0.1:8000", "reachable": False, "sample_ready": False, "live_database_ready": False, "error": "ConnectError"},
            "ollama": {"url": "http://127.0.0.1:11434", "reachable": False, "pinned_model": "qwen2.5-coder:7b", "pinned_installed": False},
            "docker": {"installed": False, "running": False},
        }
        with patch("sys.argv", ["morphy", "doctor", "--json"]), \
             patch("morphy_cli.main.collect_diagnostics", return_value=fake_report):
            main()
        out = json.loads(capsys.readouterr().out)
        assert out["cli"]["version"] == "0.5.0"

        from morphy_cli.shell import _handle_command
        ctx = ShellContext(
            MorphyClient("http://127.0.0.1:8000"),
            AuthManager("http://127.0.0.1:54321", "anon"),
        )
        with patch("morphy_cli.doctor.collect_diagnostics", return_value=fake_report):
            repl_out = _handle_command(ctx, "/doctor")
        assert "MORPHY Doctor" in repl_out
