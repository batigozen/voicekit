"""Threaded stdlib HTTP server exposing /metrics, /healthz, and /readyz."""

from __future__ import annotations

import logging
import signal
import threading
import time
from collections.abc import Callable
from datetime import timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from voicekit.config import AppConfig
from voicekit.metrics import MetricsRegistry
from voicekit.probe import Transport, probe_all
from voicekit.report import filter_by_window, load_cdrs

logger = logging.getLogger(__name__)

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
PLAIN_TEXT_CONTENT_TYPE = "text/plain; charset=utf-8"


class VoicekitHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server carrying shared metrics and readiness state."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        registry: MetricsRegistry,
        runner: ProbeRunner,
    ) -> None:
        self.registry = registry
        self.runner = runner
        super().__init__(server_address, MetricsRequestHandler)


class MetricsRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for Prometheus metrics and Kubernetes liveness/readiness probes."""

    server: VoicekitHTTPServer

    def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            self._send_text(HTTPStatus.OK, "ok\n", PLAIN_TEXT_CONTENT_TYPE)
            return
        if path == "/readyz":
            if self.server.runner.is_ready():
                self._send_text(HTTPStatus.OK, "ready\n", PLAIN_TEXT_CONTENT_TYPE)
            else:
                self._send_text(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    "not ready\n",
                    PLAIN_TEXT_CONTENT_TYPE,
                )
            return
        if path == "/metrics":
            payload = self.server.registry.render()
            self._send_text(HTTPStatus.OK, payload, PROMETHEUS_CONTENT_TYPE)
            return
        self._send_text(HTTPStatus.NOT_FOUND, "not found\n", PLAIN_TEXT_CONTENT_TYPE)

    def _send_text(self, status: HTTPStatus, body: str, content_type: str) -> None:
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Scrapes arrive every few seconds; keep them out of the default log level.
        logger.debug("HTTP %s - %s", self.address_string(), format % args)


class ProbeRunner:
    """Background worker that probes configured trunks on a fixed interval."""

    def __init__(
        self,
        config: AppConfig,
        registry: MetricsRegistry,
        *,
        transport: Transport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._registry = registry
        self._transport = transport
        self._clock = clock
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_round_finished: float | None = None

    def is_ready(self) -> bool:
        """Return True iff the prober thread is alive and completed a recent round."""
        thread = self._thread
        last = self.last_round_finished
        if thread is None or not thread.is_alive() or last is None:
            return False
        max_age = max(
            2.0 * self._config.probe_interval,
            self._config.probe_interval + self._config.timeout,
        )
        return (self._clock() - last) <= max_age

    def run_once(self) -> None:
        """Execute one full probe round across all configured trunks."""
        results = probe_all(
            self._config.trunks,
            self._config.timeout,
            transport=self._transport,
        )
        for result in results:
            self._registry.record_probe_result(result)
        first = self.last_round_finished is None
        self.last_round_finished = self._clock()
        if first:
            logger.info("Initial SIP probe round complete; service is now ready")

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception:
                logger.exception("Unexpected error during SIP probe round")
            self._stop_event.wait(self._config.probe_interval)

    def start(self) -> None:
        """Start the background probe daemon thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="voicekit-prober", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Signal the probe loop to stop and wait briefly for thread exit."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)


def create_server(
    config: AppConfig,
    *,
    host: str = "0.0.0.0",
    transport: Transport | None = None,
    cdr_path: Path | None = None,
    cdr_window: timedelta | None = None,
) -> tuple[VoicekitHTTPServer, ProbeRunner]:
    """Construct the HTTP server and background probe runner without starting them."""
    registry = MetricsRegistry(trunk.name for trunk in config.trunks)
    if cdr_path is not None:
        records = filter_by_window(load_cdrs(cdr_path), cdr_window)
        registry.record_cdr_records(records)
    runner = ProbeRunner(config, registry, transport=transport)
    server = VoicekitHTTPServer((host, config.http_port), registry, runner)
    return server, runner


def serve(
    config: AppConfig,
    *,
    host: str = "0.0.0.0",
    transport: Transport | None = None,
    cdr_path: Path | None = None,
    cdr_window: timedelta | None = None,
) -> int:
    """Start the HTTP server and background probe loop until interrupted."""
    server, runner = create_server(
        config,
        host=host,
        transport=transport,
        cdr_path=cdr_path,
        cdr_window=cdr_window,
    )

    def _handle_shutdown(signum: int, _frame: Any) -> None:
        logger.info("Received signal %d; shutting down", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    is_main = threading.current_thread() is threading.main_thread()
    prev_sigterm = None
    prev_sigint = None
    if is_main:
        prev_sigterm = signal.signal(signal.SIGTERM, _handle_shutdown)
        prev_sigint = signal.signal(signal.SIGINT, _handle_shutdown)

    logger.info(
        "Starting voicekit server on %s:%d (trunks=%d, interval=%.1fs)",
        host,
        server.server_port,
        len(config.trunks),
        config.probe_interval,
    )
    runner.start()
    try:
        server.serve_forever()
    finally:
        runner.stop()
        server.server_close()
        if is_main:
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
        logger.info("voicekit server stopped")
    return 0
