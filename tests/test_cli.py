"""Tests for voicekit.cli exit codes and output routing."""

from __future__ import annotations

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
