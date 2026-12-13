"""Tests for voicekit.fraud and the `voicekit fraud` CLI command."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from voicekit.cli import main
from voicekit.fraud import (
    FraudConfigError,
    TrunkRisk,
    format_risk_table,
    is_premium,
    parse_business_hours,
    parse_premium_prefixes,
    risks_to_json,
    score_records,
    score_trunk,
)
from voicekit.report import CdrRecord, load_cdrs

HEADER = "call_id,trunk,started_at,answered_at,ended_at,destination"
RISK_KEYS = {
    "trunk",
    "calls",
    "premium_calls",
    "out_of_hours_calls",
    "max_dials_per_hour",
    "premium_share",
    "out_of_hours_share",
    "score",
}


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _row(call_id: str, trunk: str, start: datetime, destination: str) -> str:
    return ",".join(
        [
            call_id,
            trunk,
            _iso(start),
            _iso(start + timedelta(seconds=2)),
            _iso(start + timedelta(seconds=62)),
            destination,
        ]
    )


def _quiet_rows(trunk: str, day: int = 8) -> list[str]:
    """Six domestic calls, one per hour from 10:00 to 15:00 UTC."""
    base = datetime(2026, 12, day, 10, 0, tzinfo=UTC)
    return [
        _row(f"q{day}-{i}", trunk, base + timedelta(hours=i), f"02079460{i:03d}") for i in range(6)
    ]


def _burst_rows(trunk: str, day: int = 8) -> list[str]:
    """40 calls from 01:00 to 02:57 UTC, every 3 minutes; 35 to a US 1-900 number."""
    base = datetime(2026, 12, day, 1, 0, tzinfo=UTC)
    rows = []
    for i in range(40):
        dest = "19005550123" if i < 35 else f"02079461{i:03d}"
        rows.append(_row(f"b{day}-{i}", trunk, base + timedelta(minutes=3 * i), dest))
    return rows


def _write_csv(tmp_path: Path, rows: list[str], name: str = "cdrs.csv") -> Path:
    path = tmp_path / name
    path.write_text("\n".join([HEADER, *rows]) + "\n", encoding="utf-8")
    return path


# --- is_premium ---------------------------------------------------------------------------


def test_is_premium_strips_non_numeric() -> None:
    assert is_premium("+1 900 555") is True
    assert is_premium("+1 (900) 555-0123") is True
    assert is_premium("19005550123") is True
    assert is_premium("0906-123-4567") is True
    assert is_premium("+12125550101") is False
    assert is_premium("02079460000") is False
    assert is_premium("") is False
    assert is_premium("anonymous") is False


def test_is_premium_longest_prefix_and_custom_prefixes() -> None:
    from voicekit import fraud

    prefixes = ("900", "1900")
    assert fraud._matching_prefix("+1 900 555", prefixes) == "1900"
    assert fraud._matching_prefix("900555", prefixes) == "900"
    assert is_premium("900555", prefixes) is True
    assert is_premium("1900555", ("900",)) is False
    # An empty prefix must never match everything.
    assert is_premium("12345", ("",)) is False


# --- score_trunk / score_records ----------------------------------------------------------


def test_quiet_daytime_trunk_scores_low(tmp_path: Path) -> None:
    records = load_cdrs(_write_csv(tmp_path, _quiet_rows("trunk-quiet")))
    risk = score_trunk("trunk-quiet", records)
    assert risk.calls == 6
    assert risk.premium_calls == 0
    assert risk.out_of_hours_calls == 0
    assert risk.max_dials_per_hour == 1
    assert risk.score == pytest.approx(0.3)
    assert risk.score < 50.0


def test_premium_night_burst_scores_high(tmp_path: Path) -> None:
    records = load_cdrs(_write_csv(tmp_path, _burst_rows("trunk-hit")))
    risk = score_trunk("trunk-hit", records)
    assert risk.calls == 40
    assert risk.premium_calls == 35
    assert risk.out_of_hours_calls == 40
    assert risk.max_dials_per_hour == 20
    assert risk.premium_share == pytest.approx(0.875)
    assert risk.out_of_hours_share == pytest.approx(1.0)
    # 100 * (0.6 * 0.875 + 0.3 * 1.0 + 0.1 * 20/30) = 89.17 -> 89.2
    assert risk.score == pytest.approx(89.2)


def test_rate_spike_is_capped_and_clock_hour_based() -> None:
    start = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    # 60 calls in one clock hour: rate term caps at 1.0.
    recs = [
        CdrRecord(
            f"c{i}", "t", start + timedelta(seconds=i), None, start + timedelta(seconds=i), "020"
        )
        for i in range(60)
    ]
    risk = score_trunk("t", recs)
    assert risk.max_dials_per_hour == 60
    assert risk.score == pytest.approx(10.0)

    # 12:59 and 13:01 are two minutes apart but different clock hours.
    edge = [
        CdrRecord(
            "a",
            "t",
            datetime(2026, 12, 8, 12, 59, tzinfo=UTC),
            None,
            datetime(2026, 12, 8, 12, 59, tzinfo=UTC),
            "020",
        ),
        CdrRecord(
            "b",
            "t",
            datetime(2026, 12, 8, 13, 1, tzinfo=UTC),
            None,
            datetime(2026, 12, 8, 13, 1, tzinfo=UTC),
            "020",
        ),
    ]
    assert score_trunk("t", edge).max_dials_per_hour == 1


def test_business_hours_are_half_open() -> None:
    def at(hour: int) -> CdrRecord:
        ts = datetime(2026, 12, 8, hour, 30, tzinfo=UTC)
        return CdrRecord(f"h{hour}", "t", ts, None, ts, "020")

    risk = score_trunk("t", [at(7), at(8), at(19), at(20)], business_hours=(8, 20))
    assert risk.out_of_hours_calls == 2


def test_score_trunk_empty_and_invalid_options() -> None:
    risk = score_trunk("t", [])
    assert risk == TrunkRisk("t", 0, 0, 0, 0, 0.0, 0.0, 0.0)
    with pytest.raises(FraudConfigError):
        score_trunk("t", [], business_hours=(20, 8))
    with pytest.raises(FraudConfigError):
        score_trunk("t", [], dial_rate_reference=0.0)


def test_score_records_sorted_and_kwargs_forwarded(tmp_path: Path) -> None:
    rows = _quiet_rows("b-quiet") + _quiet_rows("a-quiet") + _burst_rows("z-hit")
    records = load_cdrs(_write_csv(tmp_path, rows))
    risks = score_records(records)
    assert [r.trunk for r in risks] == ["z-hit", "a-quiet", "b-quiet"]

    # Without the 1900 prefix the burst only scores on hours and rate.
    no_premium = score_records(records, prefixes=("0909",))
    hit = next(r for r in no_premium if r.trunk == "z-hit")
    assert hit.premium_calls == 0
    assert hit.score == pytest.approx(36.7)


def test_empty_cdr_produces_no_rows(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_csv(tmp_path, [])
    assert score_records(load_cdrs(path)) == ()

    table = format_risk_table(())
    lines = table.splitlines()
    assert len(lines) == 2
    assert lines[0].split()[0] == "TRUNK"
    assert json.loads(risks_to_json(())) == []

    assert main(["fraud", "--cdr", str(path)]) == 0
    assert capsys.readouterr().out.splitlines()[0].startswith("TRUNK")
    assert main(["fraud", "--cdr", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_format_risk_table_is_aligned(tmp_path: Path) -> None:
    rows = _quiet_rows("carrier-east") + _burst_rows("pbx")
    risks = score_records(load_cdrs(_write_csv(tmp_path, rows)))
    lines = format_risk_table(risks).splitlines()
    assert len(lines) == 4
    assert len({len(line) for line in lines}) == 1
    assert lines[2].startswith("pbx ")
    assert lines[2].endswith("89.2")
    assert "87.5%" in lines[2]


# --- option parsing -----------------------------------------------------------------------


def test_parse_business_hours() -> None:
    assert parse_business_hours("8-20") == (8, 20)
    assert parse_business_hours("0-24") == (0, 24)
    for bad in ("25-30", "20-8", "8-8", "8", "a-b", "", "-1-5"):
        with pytest.raises(FraudConfigError):
            parse_business_hours(bad)


def test_parse_premium_prefixes() -> None:
    assert parse_premium_prefixes("1900, 0900") == ("1900", "0900")
    for bad in ("", ",", "1900,", "19x0", "+1900"):
        with pytest.raises(FraudConfigError):
            parse_premium_prefixes(bad)


# --- CLI ----------------------------------------------------------------------------------


def test_cli_quiet_trunk_exits_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_csv(tmp_path, _quiet_rows("trunk-quiet"))
    assert main(["fraud", "--cdr", str(path)]) == 0
    out = capsys.readouterr().out
    assert "trunk-quiet" in out


def test_cli_burst_exits_one_and_warns(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_csv(tmp_path, _burst_rows("trunk-hit"))
    assert main(["fraud", "--cdr", str(path)]) == 1
    captured = capsys.readouterr()
    assert "89.2" in captured.out
    assert "WARNING" in captured.err
    assert "trunk-hit" in captured.err

    # The threshold is inclusive and configurable.
    assert main(["fraud", "--cdr", str(path), "--threshold", "89.2"]) == 1
    assert main(["fraud", "--cdr", str(path), "--threshold", "89.3"]) == 0


def test_cli_custom_options_change_score(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_csv(tmp_path, _burst_rows("trunk-hit"))
    # Night is "business hours" and 1900 is not premium: only the rate term remains.
    code = main(
        [
            "fraud",
            "--cdr",
            str(path),
            "--business-hours",
            "0-24",
            "--premium-prefixes",
            "0909",
            "--json",
        ]
    )
    assert code == 0
    (risk,) = json.loads(capsys.readouterr().out)
    assert risk["premium_calls"] == 0
    assert risk["out_of_hours_calls"] == 0
    assert risk["score"] == pytest.approx(6.7)


def test_cli_window_excludes_earlier_burst(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Burst on 2026-12-07 at night, quiet calls on 2026-12-08 10:00-15:00, same trunk.
    rows = _burst_rows("trunk-a", day=7) + _quiet_rows("trunk-a", day=8)
    path = _write_csv(tmp_path, rows)
    quiet_path = _write_csv(tmp_path, _quiet_rows("trunk-a"), name="quiet.csv")
    quiet_only = score_trunk("trunk-a", load_cdrs(quiet_path))

    assert main(["fraud", "--cdr", str(path), "--json"]) == 1
    (unwindowed,) = json.loads(capsys.readouterr().out)
    assert unwindowed["calls"] == 46

    assert main(["fraud", "--cdr", str(path), "--window", "12h", "--json"]) == 0
    (windowed,) = json.loads(capsys.readouterr().out)
    assert windowed["calls"] == 6
    assert windowed["premium_calls"] == 0
    assert windowed["score"] == quiet_only.score


def test_cli_json_keys_and_order(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rows = _quiet_rows("a-quiet") + _burst_rows("m-hit") + _quiet_rows("z-quiet")
    path = _write_csv(tmp_path, rows)
    assert main(["fraud", "--cdr", str(path), "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert isinstance(data, list)
    assert [item["trunk"] for item in data] == ["m-hit", "a-quiet", "z-quiet"]
    for item in data:
        assert set(item) == RISK_KEYS
    scores = [item["score"] for item in data]
    assert scores == sorted(scores, reverse=True)


@pytest.mark.parametrize(
    "extra",
    [
        ["--business-hours", "25-30"],
        ["--business-hours", "20-8"],
        ["--premium-prefixes", ""],
        ["--window", "abc"],
    ],
)
def test_cli_bad_options_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    path = _write_csv(tmp_path, _quiet_rows("trunk-quiet"))
    assert main(["fraud", "--cdr", str(path), *extra]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ERROR" in captured.err


def test_cli_missing_or_malformed_cdr_exits_two(tmp_path: Path) -> None:
    assert main(["fraud", "--cdr", str(tmp_path / "missing.csv")]) == 2
    bad = tmp_path / "bad.csv"
    bad.write_text("not,the,right,header\n", encoding="utf-8")
    assert main(["fraud", "--cdr", str(bad)]) == 2
