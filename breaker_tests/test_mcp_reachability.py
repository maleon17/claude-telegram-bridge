"""Direct HTTP MCP reachability is bounded, cached, and isolated from other servers."""
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
from unittest.mock import MagicMock, patch


ROOT = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory(prefix="mcp_reachability_") as scratch:
    TMP = Path(scratch)
    MCP_DIR = TMP / "installed"
    MCP_DIR.mkdir()
    (MCP_DIR / "brokered_mcp_exchange_mcp.py").write_text("# fixture\n")
    EXCHANGE = TMP / "exchange"
    EXCHANGE.mkdir()
    os.environ.update(
        TELEGRAM_BOT_TOKEN="fake", OWNER_ID="1000000001", BRIDGE_ISOLATION="on",
        BRIDGE_STATE_FILE=str(TMP / "state.json"), BRIDGE_PEOPLE_FILE=str(TMP / "people.json"),
        BRIDGE_TENANT_CONTROL_DIR=str(TMP / "control"), BRIDGE_ISOLATED_MCP_DIR=str(MCP_DIR),
    )
    sys.path.insert(0, str(ROOT))
    import runtime  # noqa: E402
    import tenant_mcp_broker as broker  # noqa: E402

    TENANT = "1000000002"
    PHONE = "http://phone.invalid:8486/mcp?token=secret-value"
    DEFS = {
        "phone": {"type": "http", "url": PHONE, "headers": {"Authorization": "secret-header"}},
        "stdio": {"type": "stdio", "command": "/bin/true", "env": {"SECRET": "stdio-only"}},
        "brokered": {"type": "http", "url": "http://broker.invalid:9999/mcp"},
    }
    GRANTS = {"phone": {"direct": True}, "stdio": {"direct": True},
              "brokered": {"tools": ["*"]}}

    def clear_cache():
        with runtime._mcp_probe_lock:
            runtime._mcp_probe_cache.clear()
            runtime._mcp_probe_pending.clear()
            runtime._mcp_probe_logged.clear()

    def stage(role="admin", definitions=None, grants=None):
        info = {"exchange": str(EXCHANGE), "home": str(TMP), "role": role}
        with patch.object(broker, "server_definitions", return_value=definitions or DEFS), \
                patch.object(broker, "tenant_grants", return_value=grants or GRANTS), \
                patch.object(runtime, "ensure_tenant", return_value=info), \
                patch.object(runtime, "codex_bridge_dir", return_value=None):
            runtime.stage_tenant_control(TENANT)
        return json.loads((EXCHANGE / "mcp.json").read_text())["mcpServers"]

    # Reachable direct HTTP keeps its validated definition and stages it unchanged.
    clear_cache()
    with patch.object(runtime.socket, "create_connection", return_value=MagicMock()) as connect:
        servers = stage()
        assert servers["phone"] == DEFS["phone"]
        assert servers["stdio"]["env"] == {"SECRET": "stdio-only"}
        assert servers["brokered"]["env"]["BROKERED_SERVER"] == "brokered"
        connect.assert_called_once_with(("phone.invalid", 8486), timeout=1.5)
        assert stage()["phone"] == DEFS["phone"]
        connect.assert_called_once()  # positive result is cached

    # A failed probe skips only direct HTTP and prints no URL, header, or token.
    clear_cache()
    output = io.StringIO()
    with patch.object(runtime.socket, "create_connection", side_effect=ConnectionRefusedError) as connect, \
            contextlib.redirect_stdout(output):
        servers = stage()
        assert "phone" not in servers and "stdio" in servers and "brokered" in servers
        assert "phone" not in json.loads((TMP / "control" / TENANT / "mcp.json").read_text())["mcpServers"]
        stage()
        connect.assert_called_once()  # negative result is cached
    assert output.getvalue().count("MCP server phone unreachable, skipped for this start: connection refused") == 1
    assert all(secret not in output.getvalue() for secret in (PHONE, "secret-value", "secret-header"))

    # Once TTL expires, the next staging picks up a recovered server.
    with runtime._mcp_probe_lock:
        reachable, reason, _ = runtime._mcp_probe_cache[("phone.invalid", 8486)]
        runtime._mcp_probe_cache[("phone.invalid", 8486)] = (reachable, reason, 0)
    with patch.object(runtime.socket, "create_connection", return_value=MagicMock()) as connect:
        assert "phone" in stage()
        connect.assert_called_once()

    clear_cache()
    with patch.object(runtime.socket, "create_connection", side_effect=socket.timeout) as connect, \
            contextlib.redirect_stdout(output):
        assert "phone" not in stage()
        connect.assert_called_once_with(("phone.invalid", 8486), timeout=1.5)
    assert "connection timed out" in output.getvalue()

    # Bad ports are rejected without connecting; absent ports use scheme defaults.
    clear_cache()
    bad = {"bad": {"type": "http", "url": "http://phone.invalid:not-a-port/mcp?token=hidden"}}
    with patch.object(runtime.socket, "create_connection") as connect, contextlib.redirect_stdout(output):
        assert "bad" not in stage(definitions=bad, grants={"bad": {"direct": True}})
        connect.assert_not_called()
    assert "MCP server bad unreachable, skipped for this start: invalid URL port" in output.getvalue()
    assert "token=hidden" not in output.getvalue()

    for scheme, port in (("http", 80), ("https", 443)):
        clear_cache()
        definitions = {"default": {"type": "http", "url": f"{scheme}://default.invalid/mcp"}}
        with patch.object(runtime.socket, "create_connection", return_value=MagicMock()) as connect:
            assert "default" in stage(definitions=definitions, grants={"default": {"direct": True}})
            connect.assert_called_once_with(("default.invalid", port), timeout=1.5)

    # A member has no direct servers and performs no probe; brokered remains available.
    clear_cache()
    with patch.object(runtime.socket, "create_connection") as connect:
        servers = stage(role="member")
        assert "phone" not in servers and "stdio" not in servers and "brokered" in servers
        connect.assert_not_called()

    # Simultaneous starts share one in-flight probe per host and port.
    clear_cache()
    started = threading.Event()
    release = threading.Event()
    barrier = threading.Barrier(6)
    calls = []
    errors = []

    def slow_connect(address, timeout):
        calls.append((address, timeout))
        started.set()
        assert release.wait(1)
        return MagicMock()

    def worker():
        try:
            barrier.wait(timeout=2)
            result = runtime._direct_http_reachable(PHONE)
            assert result == (True, ""), result
        except Exception as exc:
            errors.append(exc)

    with patch.object(runtime.socket, "create_connection", side_effect=slow_connect):
        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        assert started.wait(1)
        release.set()
        for thread in threads:
            thread.join(timeout=2)
        assert all(not thread.is_alive() for thread in threads)
    assert not errors, errors
    assert calls == [(('phone.invalid', 8486), 1.5)], calls

print("CLOSED: direct HTTP MCP reachability, staging, TTL, and concurrent cache checks.")
