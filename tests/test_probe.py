"""Tests for voicekit.probe using captured SIP fixtures and fake transports."""

from __future__ import annotations

import errno
import socket
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from voicekit.config import TrunkConfig
from voicekit.probe import (
    BadSipResponseError,
    ProbeErrorReason,
    ProbeResult,
    build_options_request,
    classify_os_error,
    format_probe_table,
    parse_sip_response,
    probe_all,
    probe_trunk,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _fixture_bytes(name: str) -> bytes:
    return (FIXTURES_DIR / name).read_bytes()


def _step_clock(values: list[float]):
    iterator = iter(values)
    return lambda: next(iterator)


def test_build_options_request_has_required_headers_and_crlf() -> None:
    raw = build_options_request(
        "10.1.2.3",
        5060,
        local_host="10.0.0.5",
        local_port=5070,
        branch="z9hG4bKfixed",
        call_id="abc@10.0.0.5",
        from_tag="tag123",
    )
    text = raw.decode("ascii")
    assert text.endswith("\r\n\r\n")
    lines = text.split("\r\n")
    assert lines[0] == "OPTIONS sip:10.1.2.3:5060 SIP/2.0"

    header_names = {line.split(":", 1)[0] for line in lines[1:] if line}
    expected = {
        "Via",
        "Max-Forwards",
        "From",
        "To",
        "Call-ID",
        "CSeq",
        "Contact",
        "Content-Length",
    }
    assert expected.issubset(header_names)
    assert "Via: SIP/2.0/UDP 10.0.0.5:5070;branch=z9hG4bKfixed;rport" in lines
    assert "CSeq: 1 OPTIONS" in lines
    assert "Content-Length: 0" in lines


def test_build_options_request_brackets_ipv6_host() -> None:
    raw = build_options_request("::1", 5060, local_host="::1")
    text = raw.decode("ascii")
    assert text.startswith("OPTIONS sip:[::1]:5060 SIP/2.0\r\n")
    assert "To: <sip:[::1]:5060>\r\n" in text


def test_parse_sip_response_200_ok_fixture() -> None:
    resp = parse_sip_response(_fixture_bytes("sip_200_ok.txt"))
    assert resp.version == "SIP/2.0"
    assert resp.status_code == 200
    assert resp.reason_phrase == "OK"
    assert resp.headers["server"] == "Asterisk PBX 20.7.0"
    assert resp.headers["cseq"] == "1 OPTIONS"


def test_parse_sip_response_403_and_503_fixtures() -> None:
    r403 = parse_sip_response(_fixture_bytes("sip_403_forbidden.txt"))
    assert r403.status_code == 403
    assert r403.reason_phrase == "Forbidden"

    r503 = parse_sip_response(_fixture_bytes("sip_503_unavailable.txt"))
    assert r503.status_code == 503
    assert r503.reason_phrase == "Service Unavailable"
    assert r503.headers["retry-after"] == "30"


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"   \r\n",
        b"\xff\xfe\xfd",
        _fixture_bytes("sip_malformed.txt"),
        _fixture_bytes("sip_http_response.txt"),
        b"SIP/2.0 999 Invalid\r\n\r\n",
        b"SIP/2.0 200 OK\r\nBrokenHeaderWithoutColon\r\n\r\n",
    ],
)
def test_parse_sip_response_rejects_invalid_messages(payload: bytes) -> None:
    with pytest.raises(BadSipResponseError):
        parse_sip_response(payload)


def test_probe_trunk_ok_with_fake_transport() -> None:
    trunk = TrunkConfig(name="asterisk-local", host="127.0.0.1", port=5060)
    captured: list[tuple[str, int, bytes, float]] = []

    def fake_transport(
        host: str,
        port: int,
        request_factory: Callable[[str, int], bytes],
        timeout: float,
    ) -> bytes:
        payload = request_factory("10.0.0.5", 41234)
        captured.append((host, port, payload, timeout))
        return _fixture_bytes("sip_200_ok.txt")

    result = probe_trunk(
        trunk,
        timeout=2.5,
        transport=fake_transport,
        clock=_step_clock([10.0, 10.0125]),
    )
    assert result.ok is True
    assert result.status_code == 200
    assert result.rtt_seconds == pytest.approx(0.0125)
    assert result.error_reason is None
    assert len(captured) == 1
    assert captured[0][0] == "127.0.0.1"
    assert captured[0][1] == 5060
    assert captured[0][2].startswith(b"OPTIONS sip:127.0.0.1:5060 SIP/2.0\r\n")
    assert b"Via: SIP/2.0/UDP 10.0.0.5:41234;" in captured[0][2]
    assert b"Contact: <sip:voicekit@10.0.0.5:41234>" in captured[0][2]
    assert captured[0][3] == 2.5


@pytest.mark.parametrize(
    ("fixture", "expected_code", "expected_detail"),
    [
        ("sip_403_forbidden.txt", 403, "SIP 403 Forbidden"),
        ("sip_503_unavailable.txt", 503, "SIP 503 Service Unavailable"),
    ],
)
def test_probe_trunk_non_2xx_is_valid_final_response_without_error_reason(
    fixture: str,
    expected_code: int,
    expected_detail: str,
) -> None:
    trunk = TrunkConfig(name="carrier-east", host="sbc.example.net", port=5060)

    def fake_transport(
        _h: str,
        _p: int,
        request_factory: Callable[[str, int], bytes],
        _t: float,
    ) -> bytes:
        request_factory("127.0.0.1", 40001)
        return _fixture_bytes(fixture)

    result = probe_trunk(
        trunk,
        timeout=5.0,
        transport=fake_transport,
        clock=_step_clock([1.0, 1.04]),
    )
    assert result.ok is False
    assert result.status_code == expected_code
    assert result.rtt_seconds == pytest.approx(0.04)
    assert result.error_reason is None
    assert result.error_detail == expected_detail

    table = format_probe_table([result])
    data_line = table.splitlines()[-1]
    assert f" {expected_code} " in data_line
    assert data_line.endswith("  -")


def test_probe_trunk_malformed_reply_returns_bad_response() -> None:
    trunk = TrunkConfig(name="broken-sbc", host="10.0.0.9", port=5060)

    def fake_transport(
        _h: str,
        _p: int,
        request_factory: Callable[[str, int], bytes],
        _t: float,
    ) -> bytes:
        request_factory("127.0.0.1", 40002)
        return _fixture_bytes("sip_malformed.txt")

    result = probe_trunk(
        trunk,
        timeout=5.0,
        transport=fake_transport,
        clock=_step_clock([5.0, 5.02]),
    )
    assert result.ok is False
    assert result.status_code is None
    assert result.rtt_seconds is None
    assert result.error_reason is ProbeErrorReason.BAD_RESPONSE


def test_probe_trunk_non_ascii_and_crlf_host_map_to_config_error() -> None:
    def unused_transport(
        _h: str,
        _p: int,
        _f: Callable[[str, int], bytes],
        _t: float,
    ) -> bytes:
        raise AssertionError("transport should not be invoked for invalid host")

    for bad_host in ("bücher.example", "127.0.0.1\r\nX-Injected: yes"):
        trunk = TrunkConfig(name="bad", host=bad_host, port=5060)
        result = probe_trunk(trunk, timeout=1.0, transport=unused_transport)
        assert result.ok is False
        assert result.status_code is None
        assert result.rtt_seconds is None
        assert result.error_reason is ProbeErrorReason.CONFIG_ERROR


def test_probe_trunk_lookup_and_value_errors_map_to_config_error() -> None:
    trunk = TrunkConfig(name="bad", host="127.0.0.1", port=5060)

    for exc in (ValueError("bad value"), LookupError("unknown codec")):

        def failing_transport(
            _h: str,
            _p: int,
            _f: Callable[[str, int], bytes],
            _t: float,
            *,
            _exc: Exception = exc,
        ) -> bytes:
            raise _exc

        result = probe_trunk(trunk, timeout=1.0, transport=failing_transport)
        assert result.ok is False
        assert result.status_code is None
        assert result.rtt_seconds is None
        assert result.error_reason is ProbeErrorReason.CONFIG_ERROR


def test_probe_trunk_provisional_only_from_custom_transport_is_timeout() -> None:
    trunk = TrunkConfig(name="prov", host="127.0.0.1", port=5060)

    def provisional_transport(
        _h: str,
        _p: int,
        request_factory: Callable[[str, int], bytes],
        _t: float,
    ) -> bytes:
        request_factory("127.0.0.1", 40003)
        return b"SIP/2.0 100 Trying\r\nContent-Length: 0\r\n\r\n"

    result = probe_trunk(
        trunk,
        timeout=1.0,
        transport=provisional_transport,
        clock=_step_clock([1.0, 1.01]),
    )
    assert result.ok is False
    assert result.status_code is None
    assert result.rtt_seconds is None
    assert result.error_reason is ProbeErrorReason.TIMEOUT


def test_udp_transport_advertises_bound_port_and_skips_provisional_1xx() -> None:
    received: dict[str, object] = {}
    ok_bytes = _fixture_bytes("sip_200_ok.txt")
    trying_bytes = b"SIP/2.0 100 Trying\r\nCSeq: 1 OPTIONS\r\nContent-Length: 0\r\n\r\n"

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.settimeout(3.0)
        srv_port = srv.getsockname()[1]

        def _serve() -> None:
            data, addr = srv.recvfrom(65535)
            received["data"] = data.decode("ascii")
            received["addr"] = addr
            srv.sendto(trying_bytes, addr)
            srv.sendto(ok_bytes, addr)

        thread = threading.Thread(target=_serve, daemon=True)
        thread.start()

        trunk = TrunkConfig(name="loopback", host="127.0.0.1", port=srv_port)
        result = probe_trunk(trunk, timeout=2.0)
        thread.join(timeout=3.0)

    assert result.ok is True
    assert result.status_code == 200
    assert result.rtt_seconds is not None
    assert result.error_reason is None

    client_host, client_port = received["addr"]  # type: ignore[misc]
    req_text = str(received["data"])
    assert client_port != 5060
    assert f"Via: SIP/2.0/UDP {client_host}:{client_port};" in req_text
    assert f"Contact: <sip:voicekit@{client_host}:{client_port}>" in req_text
    assert ":5060;" not in req_text


def test_udp_transport_only_1xx_before_deadline_times_out() -> None:
    trying_bytes = b"SIP/2.0 100 Trying\r\nCSeq: 1 OPTIONS\r\nContent-Length: 0\r\n\r\n"

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.settimeout(3.0)
        srv_port = srv.getsockname()[1]

        def _serve() -> None:
            _, addr = srv.recvfrom(65535)
            srv.sendto(trying_bytes, addr)

        thread = threading.Thread(target=_serve, daemon=True)
        thread.start()

        trunk = TrunkConfig(name="trying-only", host="127.0.0.1", port=srv_port)
        result = probe_trunk(trunk, timeout=0.15)
        thread.join(timeout=3.0)

    assert result.ok is False
    assert result.status_code is None
    assert result.rtt_seconds is None
    assert result.error_reason is ProbeErrorReason.TIMEOUT


@pytest.mark.parametrize(
    ("exc", "expected_reason"),
    [
        (TimeoutError("timed out"), ProbeErrorReason.TIMEOUT),
        (ConnectionRefusedError("connection refused"), ProbeErrorReason.UNREACHABLE),
        (socket.gaierror("name not known"), ProbeErrorReason.UNREACHABLE),
        (OSError(errno.ENETUNREACH, "network unreachable"), ProbeErrorReason.UNREACHABLE),
        (OSError(errno.EACCES, "permission denied"), ProbeErrorReason.SOCKET_ERROR),
    ],
)
def test_probe_trunk_classifies_socket_errors(
    exc: OSError,
    expected_reason: ProbeErrorReason,
) -> None:
    assert classify_os_error(exc) is expected_reason
    trunk = TrunkConfig(name="down-trunk", host="192.0.2.1", port=5060)

    def failing_transport(
        _h: str,
        _p: int,
        _request_factory: Callable[[str, int], bytes],
        _t: float,
    ) -> bytes:
        raise exc

    result = probe_trunk(trunk, timeout=1.0, transport=failing_transport)
    assert result.ok is False
    assert result.status_code is None
    assert result.rtt_seconds is None
    assert result.error_reason is expected_reason


def test_probe_all_and_format_table() -> None:
    trunks = (
        TrunkConfig(name="ok-trunk", host="10.0.0.1", port=5060),
        TrunkConfig(name="bad-trunk", host="10.0.0.2", port=5060),
    )

    def fake_transport(
        host: str,
        _p: int,
        request_factory: Callable[[str, int], bytes],
        _t: float,
    ) -> bytes:
        request_factory("127.0.0.1", 40004)
        if host == "10.0.0.1":
            return _fixture_bytes("sip_200_ok.txt")
        raise TimeoutError("timed out")

    results = probe_all(trunks, timeout=2.0, transport=fake_transport)
    assert [r.ok for r in results] == [True, False]

    table = format_probe_table(
        [
            ProbeResult(trunk="ok-trunk", ok=True, status_code=200, rtt_seconds=0.015),
            ProbeResult(
                trunk="non2xx-trunk",
                ok=False,
                status_code=503,
                rtt_seconds=0.025,
                error_reason=None,
                error_detail="SIP 503 Service Unavailable",
            ),
            ProbeResult(
                trunk="bad-trunk",
                ok=False,
                status_code=None,
                rtt_seconds=None,
                error_reason=ProbeErrorReason.TIMEOUT,
                error_detail="timed out",
            ),
        ]
    )
    assert "TRUNK" in table
    assert "ok-trunk" in table and "OK" in table and "200" in table and "15.00" in table
    assert "non2xx-trunk" in table and "503" in table and "25.00" in table
    assert "bad-trunk" in table and "FAIL" in table and "timeout: timed out" in table
    non2xx_line = next(line for line in table.splitlines() if line.startswith("non2xx-trunk"))
    assert non2xx_line.endswith("  -")
