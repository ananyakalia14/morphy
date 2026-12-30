import pytest

from app.engine.evaluate_guarded_offline import audit_network, loopback


@pytest.mark.parametrize("host", ["127.0.0.1", "127.2.3.4", "::1", b"127.0.0.1"])
def test_local_addresses_allowed(host):
    assert loopback(host)
    audit_network("socket.connect", (object(), (host, 11434)))
    audit_network("socket.getaddrinfo", (host, 11434, 0, 0, 0))


@pytest.mark.parametrize("host", ["example.com", "localhost", "192.0.2.2", "10.1.2.3", "0.0.0.0", "::", "127.0.0.1.example.com", b"\xff"])
def test_nonlocal_addresses_rejected(host):
    assert not loopback(host)
    with pytest.raises(PermissionError):
        audit_network("socket.connect", (object(), (host, 443)))
    with pytest.raises(PermissionError):
        audit_network("socket.getaddrinfo", (host, 443, 0, 0, 0))
    with pytest.raises(PermissionError):
        audit_network("socket.sendto", (object(), (host, 443)))


def test_connected_sendmsg_and_local_unix_socket_handling():
    audit_network("socket.sendmsg", (object(), None))
    with pytest.raises(PermissionError):
        audit_network("socket.connect", (object(), "/unverified.sock"))


def test_installed_hook_rejects_external_audit_event():
    import subprocess
    import sys
    code = """import sys
from app.engine.evaluate_guarded_offline import audit_network
sys.addaudithook(audit_network)
try:
    sys.audit('socket.connect', None, ('192.0.2.2', 443))
except PermissionError:
    print('blocked')
else:
    raise SystemExit(1)
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "blocked"


@pytest.mark.parametrize("value", ["https://example.com", "0", "65536", "-1", "", "11435/other"])
def test_alternate_port_rejects_non_numeric_or_out_of_bounds(monkeypatch, value):
    from app.engine.evaluate_guarded_offline import benchmark_url
    monkeypatch.setenv("MORPHY_BENCHMARK_OLLAMA_PORT", value)
    with pytest.raises(ValueError):
        benchmark_url()


def test_alternate_port_remains_numeric_loopback(monkeypatch):
    from app.engine.evaluate_guarded_offline import benchmark_url
    monkeypatch.setenv("MORPHY_BENCHMARK_OLLAMA_PORT", "11435")
    assert benchmark_url() == "http://127.0.0.1:11435"
