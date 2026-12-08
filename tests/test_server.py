"""Tests for voicekit.server HTTP endpoints and readiness lifecycle."""

from __future__ import annotations

import http.client
import threading
from pathlib import Path

from voicekit.config import AppConfig, TrunkConfig
from voicekit.server import create_server

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _http_get(port: int, path: str) -> tuple[int, str, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        return resp.status, resp.getheader("Content-Type", ""), body
    finally:
        conn.close()


def test_server_healthz_readyz_metrics_and_404() -> None:
    gate = threading.Event()
    ok_bytes = (FIXTURES_DIR / "sip_200_ok.txt").read_bytes()

    def gated_transport(_host: str, _port: int, _payload: bytes, _timeout: float) -> bytes:
        gate.wait(timeout=5.0)
        return ok_bytes

    config = AppConfig(
        trunks=(TrunkConfig(name="asterisk-local", host="127.0.0.1", port=5060),),
        timeout=1.0,
        probe_interval=60.0,
        http_port=0,
    )
    server, runner = create_server(config, host="127.0.0.1", transport=gated_transport)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    runner.start()

    try:
        port = server.server_port

        status, _, body = _http_get(port, "/healthz")
        assert status == 200
        assert body == "ok\n"

        # Before the first probe round completes, /readyz must return 503.
        status, _, body = _http_get(port, "/readyz")
        assert status == 503
        assert "not ready" in body

        # Release the fake transport so the first probe round finishes.
        gate.set()
        assert server.ready_event.wait(timeout=3.0)

        status, _, body = _http_get(port, "/readyz")
        assert status == 200
        assert body == "ready\n"

        status, content_type, body = _http_get(port, "/metrics")
        assert status == 200
        assert "text/plain" in content_type
        assert 'voicekit_trunk_up{trunk="asterisk-local"} 1' in body
        assert "# HELP voicekit_trunk_rtt_seconds " in body
        assert "# TYPE voicekit_probe_errors_total counter" in body

        status, _, _ = _http_get(port, "/unknown")
        assert status == 404
    finally:
        runner.stop()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=3.0)
