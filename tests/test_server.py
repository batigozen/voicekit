"""Tests for voicekit.server HTTP endpoints and readiness lifecycle."""

from __future__ import annotations

import http.client
import os
import signal
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path

from voicekit.config import AppConfig, TrunkConfig
from voicekit.metrics import MetricsRegistry
from voicekit.server import ProbeRunner, create_server, serve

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


def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_server_healthz_readyz_metrics_and_404() -> None:
    gate = threading.Event()
    ok_bytes = (FIXTURES_DIR / "sip_200_ok.txt").read_bytes()

    def gated_transport(
        _host: str,
        _port: int,
        request_factory: Callable[[str, int], bytes],
        _timeout: float,
    ) -> bytes:
        request_factory("127.0.0.1", 40100)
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
        assert _wait_until(runner.is_ready, timeout=3.0)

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

        # Stopping the prober must drop /readyz back to 503 while /healthz stays 200.
        runner.stop()
        status, _, body = _http_get(port, "/readyz")
        assert status == 503
        assert "not ready" in body
        status, _, body = _http_get(port, "/healthz")
        assert status == 200
        assert body == "ok\n"
    finally:
        runner.stop()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=3.0)


def test_probe_runner_readiness_lifecycle_and_staleness() -> None:
    now = [100.0]
    gate = threading.Event()
    ok_bytes = (FIXTURES_DIR / "sip_200_ok.txt").read_bytes()

    def gated_transport(
        _host: str,
        _port: int,
        request_factory: Callable[[str, int], bytes],
        _timeout: float,
    ) -> bytes:
        request_factory("127.0.0.1", 40101)
        gate.wait(timeout=5.0)
        return ok_bytes

    config = AppConfig(
        trunks=(TrunkConfig(name="t1", host="127.0.0.1", port=5060),),
        timeout=2.0,
        probe_interval=10.0,
        http_port=0,
    )
    registry = MetricsRegistry(["t1"])
    runner = ProbeRunner(config, registry, transport=gated_transport, clock=lambda: now[0])

    # Not ready before starting or before first round finishes.
    assert runner.is_ready() is False
    runner.start()
    try:
        assert runner.is_ready() is False

        gate.set()
        assert _wait_until(runner.is_ready, timeout=3.0)
        assert runner.last_round_finished == 100.0

        # Still ready at the exact boundary: max(2 * 10, 10 + 2) = 20s.
        now[0] = 120.0
        assert runner.is_ready() is True

        # Not ready once probe_interval window lapses without a new round.
        now[0] = 120.1
        assert runner.is_ready() is False
    finally:
        runner.stop()

    # Not ready after thread exits even if clock is within window.
    now[0] = 105.0
    assert runner.is_ready() is False


def test_serve_starts_and_shuts_down_cleanly_on_sigterm() -> None:
    ok_bytes = (FIXTURES_DIR / "sip_200_ok.txt").read_bytes()

    def ok_transport(
        _host: str,
        _port: int,
        request_factory: Callable[[str, int], bytes],
        _timeout: float,
    ) -> bytes:
        request_factory("127.0.0.1", 40102)
        return ok_bytes

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
        probe_sock.bind(("127.0.0.1", 0))
        free_port = probe_sock.getsockname()[1]

    config = AppConfig(
        trunks=(TrunkConfig(name="t1", host="127.0.0.1", port=5060),),
        timeout=1.0,
        probe_interval=60.0,
        http_port=free_port,
    )

    ready_seen = threading.Event()
    errors: list[Exception] = []

    def _trigger_shutdown() -> None:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                status, _, _ = _http_get(free_port, "/readyz")
                if status == 200:
                    ready_seen.set()
                    break
            except OSError:
                pass
            time.sleep(0.02)
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    killer = threading.Thread(target=_trigger_shutdown, daemon=True)
    killer.start()
    rc = serve(config, host="127.0.0.1", transport=ok_transport)
    killer.join(timeout=3.0)

    assert not errors
    assert ready_seen.is_set()
    assert rc == 0
