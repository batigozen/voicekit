"""Stdlib UDP SIP OPTIONS prober and response parser."""

from __future__ import annotations

import errno
import logging
import re
import secrets
import socket
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from voicekit.config import TrunkConfig

logger = logging.getLogger(__name__)

_STATUS_LINE_RE = re.compile(r"^(SIP/2\.0)\s+(\d{3})(?:\s+(.*))?$")
_UNREACHABLE_ERRNOS = frozenset(
    {
        errno.ECONNREFUSED,
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
        errno.ENETDOWN,
        errno.EHOSTDOWN,
    }
)

Transport = Callable[[str, int, Callable[[str, int], bytes], float], bytes]


class ProbeErrorReason(StrEnum):
    """Fixed enumeration of probe error reasons exposed in metrics."""

    TIMEOUT = "timeout"
    SOCKET_ERROR = "socket_error"
    BAD_RESPONSE = "bad_response"
    UNREACHABLE = "unreachable"
    CONFIG_ERROR = "config_error"


class BadSipResponseError(ValueError):
    """Raised when a SIP response cannot be parsed as a valid SIP/2.0 reply."""


@dataclass(frozen=True, slots=True)
class SipResponse:
    """Parsed SIP/2.0 status line and headers."""

    version: str
    status_code: int
    reason_phrase: str
    headers: dict[str, str]


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Outcome of probing a single SIP trunk with OPTIONS."""

    trunk: str
    ok: bool
    status_code: int | None
    rtt_seconds: float | None
    error_reason: ProbeErrorReason | None = None
    error_detail: str = ""


def _validate_sip_host(host: str) -> None:
    if "\r" in host or "\n" in host:
        raise ValueError(f"SIP host must not contain CR or LF: {host!r}")
    host.encode("ascii")


def _format_sip_host(host: str) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def build_options_request(
    host: str,
    port: int,
    *,
    local_host: str = "127.0.0.1",
    local_port: int = 5060,
    branch: str | None = None,
    call_id: str | None = None,
    from_tag: str | None = None,
) -> bytes:
    """Construct a minimal RFC 3261 SIP OPTIONS request over UDP."""
    _validate_sip_host(host)
    _validate_sip_host(local_host)
    target_host = _format_sip_host(host)
    src_host = _format_sip_host(local_host)
    via_branch = branch if branch is not None else f"z9hG4bK{secrets.token_hex(8)}"
    sip_call_id = call_id if call_id is not None else f"{uuid.uuid4()}@{src_host}"
    tag = from_tag if from_tag is not None else secrets.token_hex(6)

    lines = [
        f"OPTIONS sip:{target_host}:{port} SIP/2.0",
        f"Via: SIP/2.0/UDP {src_host}:{local_port};branch={via_branch};rport",
        "Max-Forwards: 70",
        f"From: <sip:voicekit@{src_host}>;tag={tag}",
        f"To: <sip:{target_host}:{port}>",
        f"Call-ID: {sip_call_id}",
        "CSeq: 1 OPTIONS",
        f"Contact: <sip:voicekit@{src_host}:{local_port}>",
        "Content-Length: 0",
        "",
        "",
    ]
    return "\r\n".join(lines).encode("ascii")


def parse_sip_response(raw: bytes | str) -> SipResponse:
    """Parse a raw SIP/2.0 response into its status code, reason phrase, and headers."""
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BadSipResponseError("response is not valid UTF-8") from exc
    else:
        text = raw

    if not text or not text.strip():
        raise BadSipResponseError("empty SIP response")

    lines = text.splitlines()
    status_line = lines[0].strip()
    match = _STATUS_LINE_RE.match(status_line)
    if match is None:
        raise BadSipResponseError(f"malformed SIP status line: {status_line!r}")

    version = match.group(1)
    status_code = int(match.group(2))
    if not (100 <= status_code <= 699):
        raise BadSipResponseError(f"SIP status code out of range: {status_code}")
    reason_phrase = (match.group(3) or "").strip()

    headers: dict[str, str] = {}
    for line in lines[1:]:
        if line == "":
            break
        if ":" not in line:
            raise BadSipResponseError(f"malformed SIP header line: {line!r}")
        key, value = line.split(":", 1)
        headers[key.strip().lower()] = value.strip()

    return SipResponse(
        version=version,
        status_code=status_code,
        reason_phrase=reason_phrase,
        headers=headers,
    )


def udp_transport(
    host: str,
    port: int,
    request_factory: Callable[[str, int], bytes],
    timeout: float,
) -> bytes:
    """Send a UDP datagram to host:port and return the first final SIP reply."""
    lookup_host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    addrinfos = socket.getaddrinfo(lookup_host, port, type=socket.SOCK_DGRAM)
    if not addrinfos:
        raise socket.gaierror(f"no UDP address resolved for {host}:{port}")
    family, socktype, proto, _, sockaddr = addrinfos[0]
    with socket.socket(family, socktype, proto) as sock:
        sock.bind(("", 0))
        sock.connect(sockaddr)
        sockname = sock.getsockname()
        local_host, local_port = str(sockname[0]), int(sockname[1])
        payload = request_factory(local_host, local_port)
        deadline = time.monotonic() + timeout
        sock.settimeout(timeout)
        sock.sendall(payload)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for final SIP response")
            sock.settimeout(remaining)
            raw = sock.recv(65535)
            try:
                parsed = parse_sip_response(raw)
            except BadSipResponseError:
                return raw
            if 100 <= parsed.status_code < 200:
                logger.debug(
                    "Ignoring provisional SIP %d %s from %s:%d",
                    parsed.status_code,
                    parsed.reason_phrase,
                    host,
                    port,
                )
                continue
            return raw


def classify_os_error(exc: OSError) -> ProbeErrorReason:
    """Map socket/OS exceptions onto the fixed ProbeErrorReason enum."""
    if isinstance(exc, TimeoutError):
        return ProbeErrorReason.TIMEOUT
    if isinstance(exc, (socket.gaierror, ConnectionRefusedError)):
        return ProbeErrorReason.UNREACHABLE
    if exc.errno in _UNREACHABLE_ERRNOS:
        return ProbeErrorReason.UNREACHABLE
    return ProbeErrorReason.SOCKET_ERROR


def probe_trunk(
    trunk: TrunkConfig,
    timeout: float,
    *,
    transport: Transport | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> ProbeResult:
    """Send one SIP OPTIONS request to a trunk and return a structured ProbeResult."""
    send = udp_transport if transport is None else transport

    def _build_request(local_host: str, local_port: int) -> bytes:
        return build_options_request(
            trunk.host,
            trunk.port,
            local_host=local_host,
            local_port=local_port,
        )

    try:
        _validate_sip_host(trunk.host)
        start = clock()
        raw_reply = send(trunk.host, trunk.port, _build_request, timeout)
    except (UnicodeEncodeError, ValueError, LookupError) as exc:
        logger.warning(
            "SIP probe config error for trunk=%s (%s:%d): %s",
            trunk.name,
            trunk.host,
            trunk.port,
            exc,
        )
        return ProbeResult(
            trunk=trunk.name,
            ok=False,
            status_code=None,
            rtt_seconds=None,
            error_reason=ProbeErrorReason.CONFIG_ERROR,
            error_detail=str(exc),
        )
    except OSError as exc:
        reason = classify_os_error(exc)
        logger.warning(
            "SIP probe failed for trunk=%s (%s:%d) reason=%s detail=%s",
            trunk.name,
            trunk.host,
            trunk.port,
            reason.value,
            exc,
        )
        return ProbeResult(
            trunk=trunk.name,
            ok=False,
            status_code=None,
            rtt_seconds=None,
            error_reason=reason,
            error_detail=str(exc),
        )
    rtt = max(0.0, clock() - start)

    try:
        response = parse_sip_response(raw_reply)
    except BadSipResponseError as exc:
        logger.warning(
            "Invalid SIP response from trunk=%s (%s:%d): %s",
            trunk.name,
            trunk.host,
            trunk.port,
            exc,
        )
        return ProbeResult(
            trunk=trunk.name,
            ok=False,
            status_code=None,
            rtt_seconds=None,
            error_reason=ProbeErrorReason.BAD_RESPONSE,
            error_detail=str(exc),
        )

    if 100 <= response.status_code < 200:
        detail = f"provisional response only: SIP {response.status_code} {response.reason_phrase}"
        logger.warning(
            "SIP probe received only provisional response from trunk=%s (%s:%d): %s",
            trunk.name,
            trunk.host,
            trunk.port,
            detail.strip(),
        )
        return ProbeResult(
            trunk=trunk.name,
            ok=False,
            status_code=None,
            rtt_seconds=None,
            error_reason=ProbeErrorReason.TIMEOUT,
            error_detail=detail.strip(),
        )

    if 200 <= response.status_code < 300:
        logger.info(
            "SIP probe OK for trunk=%s code=%d rtt_ms=%.2f",
            trunk.name,
            response.status_code,
            rtt * 1000.0,
        )
        return ProbeResult(
            trunk=trunk.name,
            ok=True,
            status_code=response.status_code,
            rtt_seconds=rtt,
        )

    detail = f"SIP {response.status_code} {response.reason_phrase}".strip()
    logger.warning(
        "SIP probe non-2xx for trunk=%s code=%d rtt_ms=%.2f detail=%s",
        trunk.name,
        response.status_code,
        rtt * 1000.0,
        detail,
    )
    return ProbeResult(
        trunk=trunk.name,
        ok=False,
        status_code=response.status_code,
        rtt_seconds=rtt,
        error_reason=None,
        error_detail=detail,
    )


def probe_all(
    trunks: Sequence[TrunkConfig],
    timeout: float,
    *,
    transport: Transport | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> list[ProbeResult]:
    """Probe all configured trunks sequentially and return their results."""
    return [probe_trunk(trunk, timeout, transport=transport, clock=clock) for trunk in trunks]


def format_probe_table(results: Sequence[ProbeResult]) -> str:
    """Format probe results into an aligned plain-text table."""
    headers = ("TRUNK", "STATUS", "CODE", "RTT_MS", "ERROR")
    rows: list[tuple[str, str, str, str, str]] = []
    for res in results:
        status = "OK" if res.ok else "FAIL"
        code = str(res.status_code) if res.status_code is not None else "-"
        rtt_ms = f"{res.rtt_seconds * 1000.0:.2f}" if res.rtt_seconds is not None else "-"
        if res.error_reason is None:
            error = "-"
        elif res.error_detail:
            error = f"{res.error_reason.value}: {res.error_detail}"
        else:
            error = res.error_reason.value
        rows.append((res.trunk, status, code, rtt_ms, error))

    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows)) if rows else len(headers[i])
        for i in range(len(headers))
    ]

    def _fmt_row(cols: tuple[str, str, str, str, str]) -> str:
        return (
            f"{cols[0]:<{widths[0]}}  "
            f"{cols[1]:<{widths[1]}}  "
            f"{cols[2]:>{widths[2]}}  "
            f"{cols[3]:>{widths[3]}}  "
            f"{cols[4]}"
        ).rstrip()

    lines = [
        _fmt_row(headers),
        "  ".join("-" * w for w in widths),
        *(_fmt_row(r) for r in rows),
    ]
    return "\n".join(lines) + "\n"
