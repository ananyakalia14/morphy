"""Environment, engine, and local model diagnostics for `morphy doctor`."""

from importlib.metadata import PackageNotFoundError, version as pkg_version
import os
import platform
import shutil
import subprocess
from typing import Any, Optional
import httpx

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_PINNED_MODEL = "qwen2.5-coder:7b"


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
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return {"installed": True, "running": True, "server_version": proc.stdout.strip()}
        return {"installed": True, "running": False}
    except Exception:
        return {"installed": True, "running": False}


def _probe_engine(engine_url: str) -> dict[str, Any]:
    """Query `/api/health` on the configured MORPHY engine."""
    url = engine_url.rstrip("/")
    try:
        with httpx.Client(timeout=3.0, follow_redirects=False) as http:
            resp = http.get(f"{url}/api/health")
        if resp.is_error:
            return {"url": url, "reachable": True, "status_code": resp.status_code, "healthy": False}
        data = resp.json()
        info: dict[str, Any] = {
            "url": url,
            "reachable": True,
            "healthy": True,
            "status": data.get("status"),
            "service": data.get("service"),
            "version": data.get("version"),
        }
        if "capabilities" in data:
            info["capabilities"] = data["capabilities"]
        if "inference" in data:
            info["inference"] = data["inference"]
        return info
    except Exception as exc:
        return {"url": url, "reachable": False, "healthy": False, "error": type(exc).__name__}


def _probe_ollama(ollama_url: str = DEFAULT_OLLAMA_URL, pinned_model: str = DEFAULT_PINNED_MODEL) -> dict[str, Any]:
    """Check local Ollama reachability and installed models without exposing env secrets."""
    url = ollama_url.rstrip("/")
    try:
        with httpx.Client(timeout=2.5, follow_redirects=False) as http:
            resp = http.get(f"{url}/api/tags")
        if resp.is_error:
            return {"url": url, "reachable": False, "pinned_model": pinned_model, "pinned_installed": False}
        models = [m.get("name", "") for m in resp.json().get("models", []) if m.get("name")]
        pinned_installed = any(
            m == pinned_model or m.startswith(f"{pinned_model}:")
            for m in models
        )
        return {
            "url": url,
            "reachable": True,
            "installed_models": models,
            "pinned_model": pinned_model,
            "pinned_installed": pinned_installed,
        }
    except Exception:
        return {"url": url, "reachable": False, "pinned_model": pinned_model, "pinned_installed": False}


def collect_diagnostics(
    *,
    engine_url: str = "http://127.0.0.1:8000",
    ollama_url: str = DEFAULT_OLLAMA_URL,
    pinned_model: str = DEFAULT_PINNED_MODEL,
) -> dict[str, Any]:
    """Collect safe runtime, engine, Ollama, Docker, and hardware diagnostics."""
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

    if engine.get("healthy"):
        lines.append(
            f"Engine:         reachable at {engine['url']} "
            f"(service={engine.get('service', 'unknown')}, version={engine.get('version', 'unknown')})"
        )
        if engine.get("capabilities"):
            lines.append(f"Capabilities:   {engine['capabilities']}")
        if engine.get("inference"):
            lines.append(f"Inference:      {engine['inference']}")
    elif engine.get("reachable"):
        lines.append(f"Engine:         reachable at {engine['url']} (HTTP {engine.get('status_code')})")
    else:
        lines.append(f"Engine:         not reachable at {engine['url']} ({engine.get('error', 'offline')})")

    if ollama.get("reachable"):
        models = ollama.get("installed_models") or []
        models_str = ", ".join(models) if models else "none"
        lines.append(f"Ollama:         reachable at {ollama['url']} (models: {models_str})")
        if not ollama.get("pinned_installed"):
            lines.append(
                f"Model action:   pinned model '{ollama['pinned_model']}' not installed; "
                f"run `ollama pull {ollama['pinned_model']}`"
            )
    else:
        lines.append(f"Ollama:         not reachable at {ollama['url']}")

    if docker.get("running"):
        lines.append(f"Docker:         running (server {docker.get('server_version')})")
    elif docker.get("installed"):
        lines.append("Docker:         installed, daemon not running (start Docker Desktop for local Supabase)")
    else:
        lines.append("Docker:         not installed")

    return "\n".join(lines)
