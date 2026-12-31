"""Environment, engine, and local model diagnostics for `morphy doctor`."""

from importlib.metadata import PackageNotFoundError, version as pkg_version
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
from typing import Any, Optional
from urllib.parse import urlsplit
import httpx

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_PINNED_MODEL = "qwen2.5-coder:7b"
_HF_MODELS = (
    "sentence-transformers/all-MiniLM-L6-v2",
    "cross-encoder/ms-marco-MiniLM-L6-v2",
)
_LOCAL_SERVICE_PORTS = (
    ("postgres", 55422),
    ("mysql", 55336),
    ("mariadb", 55337),
    ("redis", 56380),
    ("redis_stack", 56379),
)
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def validate_endpoint_url(url: str, *, label: str = "Engine URL") -> str:
    """Validate http(s) URL, reject embedded userinfo, and disallow remote HTTP."""
    endpoint = urlsplit(url.strip())
    if endpoint.username is not None or endpoint.password is not None:
        raise ValueError(f"{label} must not include embedded credentials (userinfo).")
    if endpoint.scheme not in {"http", "https"} or not endpoint.hostname:
        raise ValueError(f"{label} must be a valid http(s) URL.")
    if endpoint.scheme != "https" and endpoint.hostname.lower() not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"Use HTTPS or a loopback address (localhost/127.0.0.1) for {label}."
        )
    host = endpoint.hostname
    if ":" in host:
        host = f"[{host}]"
    port = f":{endpoint.port}" if endpoint.port else ""
    return f"{endpoint.scheme}://{host}{port}"


def _cli_version() -> str:
    try:
        return pkg_version("morphy-cli")
    except PackageNotFoundError:
        return "0.5.0"


def _system_memory_gb() -> Optional[float]:
    """Return total physical RAM in GiB when reliably measurable."""
    system = platform.system()
    if system == "Windows":
        try:
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return round(stat.ullTotalPhys / (1024 ** 3), 2)
        except Exception:
            return None
    elif system == "Linux":
        try:
            with open("/proc/meminfo", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        kb = int(line.split()[1])
                        return round(kb / (1024 ** 2), 2)
        except Exception:
            return None
    return None


def _probe_gpu() -> Optional[list[dict[str, str]]]:
    """Probe NVIDIA GPU name and total memory via nvidia-smi if available."""
    if not shutil.which("nvidia-smi"):
        return None
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        gpus = []
        for line in proc.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",", 1)]
            if parts:
                gpus.append({"name": parts[0], "memory": parts[1] if len(parts) > 1 else "unknown"})
        return gpus or None
    except Exception:
        return None


def _probe_docker() -> dict[str, Any]:
    """Check whether Docker CLI and Linux/container daemon are reachable."""
    if not shutil.which("docker"):
        return {"installed": False, "running": False}
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=8.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return {"installed": True, "running": True, "server_version": proc.stdout.strip()}
        return {"installed": True, "running": False}
    except Exception:
        return {"installed": True, "running": False}


def _probe_engine(engine_url: str) -> dict[str, Any]:
    """Probe sample liveness (`/api/health`), sample NL capability (`/api/sample/schema`), and live DB readiness (`/api/engine/health`)."""
    safe_url = validate_endpoint_url(engine_url, label="Engine URL")
    result: dict[str, Any] = {
        "url": safe_url,
        "reachable": False,
        "sample_ready": False,
        "live_database_ready": False,
        "freeform_available": None,
    }
    try:
        with httpx.Client(timeout=3.0, follow_redirects=False) as http:
            health_resp = http.get(f"{safe_url}/api/health")
            result["reachable"] = True
            if not (200 <= health_resp.status_code < 300):
                result["status_code"] = health_resp.status_code
                return result
            try:
                health_data = health_resp.json()
            except ValueError:
                result["error"] = "InvalidJSON"
                return result
            if not isinstance(health_data, dict):
                result["error"] = "InvalidHealthPayload"
                return result

            status_val = health_data.get("status")
            service_val = health_data.get("service")
            result["status"] = status_val
            result["service"] = service_val
            result["version"] = health_data.get("version")
            result["sample_ready"] = status_val == "ready" and service_val == "sample"

            # Check sample generation availability without inventing /api/health fields
            try:
                schema_resp = http.get(f"{safe_url}/api/sample/schema")
                if 200 <= schema_resp.status_code < 300:
                    schema_data = schema_resp.json()
                    if isinstance(schema_data, dict) and isinstance(
                        schema_data.get("freeform_available"), bool
                    ):
                        result["freeform_available"] = schema_data["freeform_available"]
            except Exception:
                pass

            # Check live control-plane database readiness separately
            try:
                live_resp = http.get(f"{safe_url}/api/engine/health")
                result["live_status_code"] = live_resp.status_code
                if 200 <= live_resp.status_code < 300:
                    live_data = live_resp.json()
                    result["live_database_ready"] = (
                        isinstance(live_data, dict)
                        and live_data.get("status") == "ready"
                        and live_data.get("service") == "live-control-plane"
                    )
            except Exception:
                result["live_database_ready"] = False
            return result
    except Exception as exc:
        result["error"] = type(exc).__name__
        return result


def _probe_ollama(
    ollama_url: Optional[str] = None,
    pinned_model: Optional[str] = None,
) -> dict[str, Any]:
    """Check local Ollama reachability and configured/pinned model without exposing env secrets."""
    raw_url = ollama_url or os.getenv("MORPHY_OLLAMA_URL") or DEFAULT_OLLAMA_URL
    model = (pinned_model or os.getenv("MORPHY_OLLAMA_MODEL") or DEFAULT_PINNED_MODEL).strip()
    try:
        safe_url = validate_endpoint_url(raw_url, label="Ollama URL")
    except ValueError as exc:
        return {
            "url": "(invalid URL)",
            "reachable": False,
            "pinned_model": model,
            "pinned_installed": False,
            "error": str(exc),
        }

    try:
        with httpx.Client(timeout=2.5, follow_redirects=False) as http:
            resp = http.get(f"{safe_url}/api/tags")
        if resp.is_error:
            return {"url": safe_url, "reachable": False, "pinned_model": model, "pinned_installed": False}
        data = resp.json()
        models = [m.get("name", "") for m in data.get("models", []) if isinstance(m, dict) and m.get("name")]
        pinned_installed = any(
            m == model or m.startswith(f"{model}:")
            for m in models
        )
        return {
            "url": safe_url,
            "reachable": True,
            "installed_models": models,
            "pinned_model": model,
            "pinned_installed": pinned_installed,
        }
    except Exception:
        return {"url": safe_url, "reachable": False, "pinned_model": model, "pinned_installed": False}


def _probe_hf_cache() -> dict[str, dict[str, Any]]:
    """Inspect local HuggingFace hub cache for offline embedding/reranker snapshots."""
    hf_home = os.getenv("HF_HUB_CACHE") or os.getenv("HUGGINGFACE_HUB_CACHE")
    cache_root = Path(hf_home) if hf_home else Path.home() / ".cache" / "huggingface" / "hub"
    results: dict[str, dict[str, Any]] = {}
    for repo_id in _HF_MODELS:
        folder = cache_root / ("models--" + repo_id.replace("/", "--"))
        snapshots_dir = folder / "snapshots"
        ref_main = folder / "refs" / "main"
        revisions: list[str] = []
        if snapshots_dir.is_dir():
            revisions = sorted(p.name for p in snapshots_dir.iterdir() if p.is_dir())
        has_ref_main = ref_main.is_file()
        results[repo_id] = {
            "cached": bool(revisions),
            "revisions": revisions,
            "has_ref_main": has_ref_main,
            "offline_repo_lookup_ready": bool(revisions) and has_ref_main,
        }
    return results


def _probe_local_services() -> dict[str, dict[str, Any]]:
    """Probe loopback test-stack TCP ports without sending credentials."""
    out: dict[str, dict[str, Any]] = {}
    for name, port in _LOCAL_SERVICE_PORTS:
        reachable = False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                reachable = True
        except OSError:
            reachable = False
        out[name] = {"port": port, "reachable": reachable}
    return out


def collect_diagnostics(
    *,
    engine_url: str = "http://127.0.0.1:8000",
    ollama_url: Optional[str] = None,
    pinned_model: Optional[str] = None,
) -> dict[str, Any]:
    """Collect safe runtime, engine, Ollama, HF cache, local DB ports, Docker, and hardware diagnostics."""
    return {
        "cli": {
            "version": _cli_version(),
            "python": platform.python_version(),
            "platform": f"{platform.system()} {platform.release()}",
        },
        "system": {
            "cpu_count": os.cpu_count(),
            "memory_gb": _system_memory_gb(),
            "gpus": _probe_gpu(),
        },
        "engine": _probe_engine(engine_url),
        "ollama": _probe_ollama(ollama_url=ollama_url, pinned_model=pinned_model),
        "hf_cache": _probe_hf_cache(),
        "local_services": _probe_local_services(),
        "docker": _probe_docker(),
    }


def format_doctor_report(report: dict[str, Any]) -> str:
    """Format diagnostics as human-readable text without credentials or DSNs."""
    cli = report["cli"]
    sys_info = report["system"]
    engine = report["engine"]
    ollama = report["ollama"]
    docker = report["docker"]

    ram_text = f"{sys_info['memory_gb']} GiB" if sys_info.get("memory_gb") is not None else "unknown"
    lines = [
        "=== MORPHY Doctor ===",
        f"CLI version:    {cli['version']} (Python {cli['python']}, {cli['platform']})",
        f"CPU cores:      {sys_info['cpu_count'] or 'unknown'}",
        f"System RAM:     {ram_text}",
    ]
    if sys_info.get("gpus"):
        gpu_desc = ", ".join(f"{g['name']} ({g['memory']})" for g in sys_info["gpus"])
        lines.append(f"GPU:            {gpu_desc}")
    else:
        lines.append("GPU:            none detected")

    if engine.get("sample_ready"):
        lines.append(
            f"Sample engine:  ready at {engine['url']} "
            f"(service={engine.get('service')}, version={engine.get('version', 'unknown')})"
        )
        if engine.get("live_database_ready"):
            lines.append("Live database:  ready (control-plane database reachable)")
        else:
            code = engine.get("live_status_code")
            detail = f"HTTP {code}" if code else "unavailable"
            lines.append(f"Live database:  not ready ({detail}; sample mode only)")
        if engine.get("freeform_available") is True:
            lines.append("Sample NL gen:  enabled")
        elif engine.get("freeform_available") is False:
            lines.append("Sample NL gen:  disabled on engine (curated examples + manual SQL only)")
    elif engine.get("reachable"):
        err = engine.get("error") or f"HTTP {engine.get('status_code')}"
        lines.append(f"Sample engine:  unhealthy at {engine['url']} ({err})")
    else:
        lines.append(f"Sample engine:  not reachable at {engine['url']} ({engine.get('error', 'offline')})")

    if ollama.get("reachable"):
        models = ollama.get("installed_models") or []
        models_str = ", ".join(models) if models else "none"
        lines.append(f"Ollama:         reachable at {ollama['url']} (models: {models_str})")
        if not ollama.get("pinned_installed"):
            lines.append(
                f"Model action:   configured model '{ollama['pinned_model']}' not installed; "
                f"run `ollama pull {ollama['pinned_model']}`"
            )
    else:
        err_suffix = f" ({ollama['error']})" if ollama.get("error") else ""
        lines.append(f"Ollama:         not reachable at {ollama['url']}{err_suffix}")

    if docker.get("running"):
        lines.append(f"Docker:         running (server {docker.get('server_version')})")
    elif docker.get("installed"):
        lines.append("Docker:         installed, daemon not running (start Docker Desktop for local Supabase)")
    else:
        lines.append("Docker:         not installed")

    hf_cache = report.get("hf_cache") or {}
    for repo_id, info in hf_cache.items():
        if info.get("cached"):
            rev = info["revisions"][0][:12]
            warn = "" if info.get("has_ref_main") else " (missing refs/main; use snapshot path offline)"
            lines.append(f"HF model:       {repo_id} cached ({rev}){warn}")
        else:
            lines.append(f"HF model:       {repo_id} not cached locally")

    local_services = report.get("local_services") or {}
    if local_services:
        svc_summary = ", ".join(
            f"{name}:{info['port']}={'up' if info['reachable'] else 'down'}"
            for name, info in local_services.items()
        )
        lines.append(f"Local ports:    {svc_summary}")

    return "\n".join(lines)
