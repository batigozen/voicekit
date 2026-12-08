"""Tests for voicekit.report."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from voicekit.report import (
    CdrParseError,
    ReportError,
    build_report,
    filter_by_window,
    format_report,
    load_cdrs,
    parse_window,
    percentile,
)

SAMPLE_CDR_PATH = Path(__file__).resolve().parent.parent / "sample" / "cdrs.csv"


def _write_csv(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "cdrs.csv"
    path.write_text(body, encoding="utf-8")
    return path


def test_parse_window_valid_and_invalid() -> None:
    assert parse_window("30s") == timedelta(seconds=30)
    assert parse_window("15m") == timedelta(minutes=15)
    assert parse_window("4h") == timedelta(hours=4)
    assert parse_window("2d") == timedelta(days=2)

    for bad in ("0m", "-5m", "15x", "abc", "", "999999999999d"):
        with pytest.raises(ReportError):
            parse_window(bad)


def test_percentile_calculation() -> None:
    assert percentile([1.5], 95.0) == 1.5
    assert percentile([1.0, 2.0, 3.0, 4.0, 5.0], 50.0) == 3.0
    assert percentile([1.0, 2.0, 3.0, 4.0, 5.0], 95.0) == pytest.approx(4.8)

    with pytest.raises(ValueError):
        percentile([], 95.0)
    with pytest.raises(ValueError):
        percentile([1.0], 120.0)


def test_load_cdrs_and_build_report_accuracy(tmp_path: Path) -> None:
    csv_path = _write_csv(
        tmp_path,
        "\n".join(
            [
                "call_id,trunk,started_at,answered_at,ended_at,destination",
                "c1,trunk-a,2026-12-08T10:00:00Z,2026-12-08T10:00:01Z,2026-12-08T10:01:01Z,+12125550101",
                "c2,trunk-a,2026-12-08T10:10:00Z,2026-12-08T10:10:03Z,2026-12-08T10:12:03Z,+12125550102",
                "c3,trunk-a,2026-12-08T10:20:00Z,,2026-12-08T10:20:20Z,+12125550103",
                "c4,trunk-b,2026-12-08T11:05:00Z,,2026-12-08T11:05:15Z,+442079460101",
            ]
        )
        + "\n",
    )

    records = load_cdrs(csv_path)
    assert len(records) == 4

    report = build_report(records)
    assert [b.key for b in report.by_trunk] == ["trunk-a", "trunk-b"]

    trunk_a = report.by_trunk[0]
    assert trunk_a.attempted == 3
    assert trunk_a.answered == 2
    assert trunk_a.asr == pytest.approx(2 / 3)
    assert trunk_a.mean_pdd_seconds == pytest.approx(2.0)
    assert trunk_a.p95_pdd_seconds == pytest.approx(2.9)
    assert trunk_a.mean_duration_seconds == pytest.approx(90.0)

    trunk_b = report.by_trunk[1]
    assert trunk_b.attempted == 1
    assert trunk_b.answered == 0
    assert trunk_b.asr == 0.0
    assert trunk_b.mean_pdd_seconds is None
    assert trunk_b.p95_pdd_seconds is None
    assert trunk_b.mean_duration_seconds is None

    assert [h.key for h in report.by_hour] == ["2026-12-08T10:00Z", "2026-12-08T11:00Z"]
    assert report.totals.attempted == 4
    assert report.totals.answered == 2
    assert report.totals.asr == pytest.approx(0.5)

    rendered = format_report(report)
    assert "By Trunk" in rendered
    assert "By Hour (UTC)" in rendered
    assert "trunk-a" in rendered
    assert "2026-12-08T10:00Z" in rendered
    assert "TOTAL" in rendered


def test_filter_by_window_slices_trailing_records(tmp_path: Path) -> None:
    csv_path = _write_csv(
        tmp_path,
        "\n".join(
            [
                "call_id,trunk,started_at,answered_at,ended_at,destination",
                "c1,trunk-a,2026-12-08T10:00:00Z,2026-12-08T10:00:01Z,2026-12-08T10:01:01Z,+1",
                "c2,trunk-a,2026-12-08T10:50:00Z,2026-12-08T10:50:01Z,2026-12-08T10:51:01Z,+1",
                "c3,trunk-a,2026-12-08T11:00:00Z,2026-12-08T11:00:01Z,2026-12-08T11:01:01Z,+1",
            ]
        )
        + "\n",
    )
    records = load_cdrs(csv_path)
    filtered = filter_by_window(records, timedelta(minutes=15))
    assert [r.call_id for r in filtered] == ["c2", "c3"]


@pytest.mark.parametrize(
    ("csv_body", "expected_row"),
    [
        ("", 1),
        ("bad,header\n", 1),
        (
            "call_id,trunk,started_at,answered_at,ended_at,destination\n"
            "c1,trunk-a,2026-12-08T10:00:00Z,2026-12-08T10:00:01Z\n",
            2,
        ),
        (
            "call_id,trunk,started_at,answered_at,ended_at,destination\n"
            "c1,trunk-a,2026-12-08T10:00:00Z,2026-12-08T10:00:01Z,2026-12-08T10:01:01Z,+1\n"
            "c2,trunk-a,not-a-timestamp,,2026-12-08T10:02:00Z,+1\n",
            3,
        ),
        (
            "call_id,trunk,started_at,answered_at,ended_at,destination\n"
            "c1,trunk-a,2026-12-08T10:00:00,,2026-12-08T10:01:00Z,+1\n",
            2,
        ),
        (
            "call_id,trunk,started_at,answered_at,ended_at,destination\n"
            "c1,trunk-a,2026-12-08T10:05:00Z,,2026-12-08T10:01:00Z,+1\n",
            2,
        ),
        (
            "call_id,trunk,started_at,answered_at,ended_at,destination\n"
            "c1,trunk-a,2026-12-08T10:05:00Z,2026-12-08T10:04:00Z,2026-12-08T10:06:00Z,+1\n",
            2,
        ),
        (
            "call_id,trunk,started_at,answered_at,ended_at,destination\n"
            "c1,trunk-a,2026-12-08T10:05:00Z,2026-12-08T10:06:00Z,2026-12-08T10:05:30Z,+1\n",
            2,
        ),
        (
            "call_id,trunk,started_at,answered_at,ended_at,destination\n"
            ",trunk-a,2026-12-08T10:05:00Z,,2026-12-08T10:06:00Z,+1\n",
            2,
        ),
    ],
)
def test_load_cdrs_malformed_reports_row_number(
    tmp_path: Path,
    csv_body: str,
    expected_row: int,
) -> None:
    csv_path = _write_csv(tmp_path, csv_body)
    with pytest.raises(CdrParseError) as exc_info:
        load_cdrs(csv_path)
    assert exc_info.value.row_number == expected_row
    assert f"row {expected_row}" in str(exc_info.value)


def test_load_cdrs_missing_file_raises_report_error(tmp_path: Path) -> None:
    with pytest.raises(ReportError, match="not found"):
        load_cdrs(tmp_path / "does-not-exist.csv")


def test_load_cdrs_non_utf8_and_csv_error_raise_report_error(tmp_path: Path) -> None:
    non_utf8 = tmp_path / "binary.csv"
    non_utf8.write_bytes(b"call_id,trunk,started_at,answered_at,ended_at,destination\n\xff\xfe\n")
    with pytest.raises(ReportError, match="unable to read CDR file"):
        load_cdrs(non_utf8)

    oversized = tmp_path / "oversized.csv"
    oversized.write_text(
        "call_id,trunk,started_at,answered_at,ended_at,destination\n"
        + ("a" * 200_000)
        + ",t1,2026-12-08T10:00:00Z,,2026-12-08T10:01:00Z,+1\n",
        encoding="utf-8",
    )
    with pytest.raises(ReportError, match="unable to read CDR file"):
        load_cdrs(oversized)


def test_sample_cdrs_file_is_valid_and_multi_trunk_multi_hour() -> None:
    records = load_cdrs(SAMPLE_CDR_PATH)
    assert len(records) >= 35
    report = build_report(records)
    assert len(report.by_trunk) == 3
    assert len(report.by_hour) == 4
    assert 0.0 < report.totals.asr < 1.0
