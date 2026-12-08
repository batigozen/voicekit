"""Tests for voicekit.cli exit codes and output routing."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from voicekit import cli
from voicekit.probe import ProbeErrorReason, ProbeResult

SAMPLE_CDR_PATH = Path(__file__).resolve().parent.parent / "sample" / "cdrs.csv"


def test_cli_probe_missing_config_returns_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "nope.yaml"
    code = cli.main(["probe", "--config", str(missing)])
    assert code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "config_error" in captured.err


def test_cli_probe_exits_0_when_all_ok_and_1_when_any_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = tmp_path / "trunks.yaml"
    cfg.write_text("trunks:\n  - name: t1\n    host: 127.0.0.1\n    port: 5060\n", encoding="utf-8")

    monkeypatch.setattr(
        cli,
        "probe_all",
        lambda _trunks, _timeout: [
            ProbeResult(trunk="t1", ok=True, status_code=200, rtt_seconds=0.01)
        ],
    )
    assert cli.main(["probe", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "t1" in out and "OK" in out

    monkeypatch.setattr(
        cli,
        "probe_all",
        lambda _trunks, _timeout: [
            ProbeResult(
                trunk="t1",
                ok=False,
                status_code=None,
                rtt_seconds=None,
                error_reason=ProbeErrorReason.TIMEOUT,
                error_detail="timed out",
            )
        ],
    )
    assert cli.main(["probe", "--config", str(cfg)]) == 1
    out = capsys.readouterr().out
    assert "t1" in out and "FAIL" in out


def test_cli_report_success_and_malformed_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["report", "--cdr", str(SAMPLE_CDR_PATH)]) == 0
    captured = capsys.readouterr()
    assert "By Trunk" in captured.out
    assert "TOTAL" in captured.out

    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text(
        "call_id,trunk,started_at,answered_at,ended_at,destination\n"
        "c1,t1,BADDATE,,2026-12-08T10:00:00Z,+1\n",
        encoding="utf-8",
    )
    assert cli.main(["report", "--cdr", str(bad_csv)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "row 2" in captured.err


def test_cli_serve_missing_config_returns_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "missing.yaml"
    assert cli.main(["serve", "--config", str(missing)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "config_error" in captured.err


def test_cli_probe_invalid_host_returns_exit_2_clean_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = tmp_path / "nonascii.yaml"
    cfg.write_text("trunks:\n  - name: bad\n    host: bücher.example\n", encoding="utf-8")
    assert cli.main(["probe", "--config", str(cfg)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    err_lines = captured.err.strip().splitlines()
    assert len(err_lines) == 1
    assert "config_error: trunk 'bad' has invalid host 'bücher.example'" in err_lines[0]


def test_cli_report_non_utf8_and_overflow_window_return_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_bytes(b"call_id,trunk,started_at,answered_at,ended_at,destination\n\xff\n")
    assert cli.main(["report", "--cdr", str(bad_csv)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert len(captured.err.strip().splitlines()) == 1

    assert cli.main(["report", "--cdr", str(SAMPLE_CDR_PATH), "--window", "999999999999d"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    err_lines = captured.err.strip().splitlines()
    assert len(err_lines) == 1
    assert "invalid window" in err_lines[0]


def test_cli_serve_port_in_use_returns_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = tmp_path / "trunks.yaml"
    cfg.write_text("trunks:\n  - name: t1\n    host: 127.0.0.1\n", encoding="utf-8")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.bind(("0.0.0.0", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]

        assert cli.main(["serve", "--config", str(cfg), "--port", str(busy_port)]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    err_lines = captured.err.strip().splitlines()
    assert len(err_lines) == 1
    assert str(busy_port) in err_lines[0]
