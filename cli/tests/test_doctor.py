"""Tests for `morphy doctor` diagnostics (P2-05)."""

import json
import sys
from unittest.mock import MagicMock, patch

from morphy_cli.auth import AuthManager
from morphy_cli.client import MorphyClient
from morphy_cli.doctor import collect_diagnostics, format_doctor_report
from morphy_cli.main import main
from morphy_cli.shell import ShellContext, _handle_command


class TestDoctor:
    def test_collect_and_format_with_mocked_tools(self):
        engine_resp = MagicMock(is_error=False, status_code=200)
        engine_resp.json.return_value = {
            "status": "ready",
            "service": "sample",
            "version": "0.3.0",
            "capabilities": {"sql": True, "nl": False},
        }
        ollama_resp = MagicMock(is_error=False, status_code=200)
        ollama_resp.json.return_value = {
            "models": [{"name": "llama3.2:3b"}, {"name": "qwen2.5-coder:7b"}]
        }

        mock_http = MagicMock()
        mock_http.__enter__.return_value = mock_http
        mock_http.get.side_effect = [engine_resp, ollama_resp]

        docker_proc = MagicMock(returncode=0, stdout="27.3.1\n")

        with patch("morphy_cli.doctor.httpx.Client", return_value=mock_http), \
             patch("morphy_cli.doctor.shutil.which", side_effect=lambda name: name if name == "docker" else None), \
             patch("morphy_cli.doctor.subprocess.run", return_value=docker_proc), \
             patch("morphy_cli.doctor._system_memory_gb", return_value=16.0):
            report = collect_diagnostics(engine_url="http://127.0.0.1:8000")

        assert report["engine"]["healthy"] is True
        assert report["ollama"]["reachable"] is True
        assert report["ollama"]["pinned_installed"] is True
        assert report["docker"]["running"] is True
        assert report["system"]["memory_gb"] == 16.0

        text = format_doctor_report(report)
        assert "MORPHY Doctor" in text
        assert "16.0 GiB" in text
        assert "qwen2.5-coder:7b" in text
        assert "running (server 27.3.1)" in text
        assert "Model action" not in text

    def test_format_missing_pinned_model_and_offline_services(self):
        report = {
            "cli": {"version": "0.5.0", "python": "3.12.6", "platform": "Windows 11"},
            "system": {"cpu_count": 8, "memory_gb": None, "gpus": None},
            "engine": {"url": "http://127.0.0.1:8000", "reachable": False, "healthy": False, "error": "ConnectError"},
            "ollama": {
                "url": "http://127.0.0.1:11434",
                "reachable": True,
                "installed_models": ["llama3.2:3b"],
                "pinned_model": "qwen2.5-coder:7b",
                "pinned_installed": False,
            },
            "docker": {"installed": True, "running": False},
        }
        text = format_doctor_report(report)
        assert "not reachable at http://127.0.0.1:8000" in text
        assert "ollama pull qwen2.5-coder:7b" in text
        assert "daemon not running" in text

    def test_main_doctor_json_and_repl_command(self, capsys):
        fake_report = {
            "cli": {"version": "0.5.0", "python": "3.12.6", "platform": "Windows 11"},
            "system": {"cpu_count": 8, "memory_gb": 16.0, "gpus": None},
            "engine": {"url": "http://127.0.0.1:8000", "reachable": False, "healthy": False, "error": "ConnectError"},
            "ollama": {"url": "http://127.0.0.1:11434", "reachable": False, "pinned_model": "qwen2.5-coder:7b", "pinned_installed": False},
            "docker": {"installed": False, "running": False},
        }
        with patch("sys.argv", ["morphy", "doctor", "--json"]), \
             patch("morphy_cli.main.collect_diagnostics", return_value=fake_report):
            main()
        out = json.loads(capsys.readouterr().out)
        assert out["cli"]["version"] == "0.5.0"

        ctx = ShellContext(
            MorphyClient("http://127.0.0.1:8000"),
            AuthManager("http://127.0.0.1:54321", "anon"),
        )
        with patch("morphy_cli.doctor.collect_diagnostics", return_value=fake_report):
            repl_out = _handle_command(ctx, "/doctor")
        assert "MORPHY Doctor" in repl_out
