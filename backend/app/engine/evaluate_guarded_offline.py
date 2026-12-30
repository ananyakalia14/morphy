"""Offline-only CLI entry point for the synthetic guarded model evaluation.

The process-wide audit hook rejects Python socket connections and DNS requests
outside loopback. Offline/cache-only model settings and telemetry opt-outs are
set before importing the evaluation pipeline. Native extensions and the separate
Ollama daemon are outside the Python audit hook's enforcement boundary.
"""
import asyncio
import ipaddress
import os
import sys


def loopback(host):
    if isinstance(host, bytes):
        try:
            host = host.decode("ascii")
        except UnicodeDecodeError:
            return False
    if not isinstance(host, str):
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def allow_address(address):
    return isinstance(address, tuple) and bool(address) and loopback(address[0])


def audit_network(event, args):
    if event in {"socket.connect", "socket.sendto", "socket.sendmsg"}:
        address = args[-1]
        # A connected socket was already checked on connect. A None sendmsg
        # address only sends through that existing socket.
        if event == "socket.sendmsg" and address is None:
            return
        if not allow_address(address):
            raise PermissionError("Offline benchmark rejects non-loopback socket access")
    elif event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex", "socket.gethostbyaddr"}:
        host = args[0]
        if host is not None and not loopback(host):
            raise PermissionError("Offline benchmark rejects non-loopback name resolution")
    elif event == "socket.getnameinfo" and not allow_address(args[0]):
        raise PermissionError("Offline benchmark rejects non-loopback name resolution")


def benchmark_url():
    value = os.getenv("MORPHY_BENCHMARK_OLLAMA_PORT", "11434")
    if not value.isascii() or not value.isdecimal() or len(value) > 5 or not 1 <= int(value) <= 65535:
        raise ValueError("Benchmark Ollama port must be a numeric TCP port")
    return f"http://127.0.0.1:{int(value)}"


def main():
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      HF_HUB_DISABLE_TELEMETRY="1", DO_NOT_TRACK="1",
                      WANDB_MODE="disabled", MORPHY_REDIS_SEMANTIC="0")
    # Windows' selector uses regular Python sockets for asyncio connects.
    # Local socketpair traffic is permitted; external connections are not.
    if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    sys.addaudithook(audit_network)
    from . import evaluate_guarded
    evaluate_guarded.URL = benchmark_url()
    evaluate_guarded.main()


if __name__ == "__main__":
    main()
