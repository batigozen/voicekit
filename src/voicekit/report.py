"""CDR CSV parsing, aggregation, and tabular reporting."""

from __future__ import annotations

import csv
import math
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

EXPECTED_COLUMNS: tuple[str, ...] = (
    "call_id",
    "trunk",
    "started_at",
    "answered_at",
    "ended_at",
    "destination",
)

_WINDOW_RE = re.compile(r"^(\d+)([smhd])$")
_WINDOW_UNITS: dict[str, str] = {
    "s": "seconds",
    "m": "minutes",
    "h": "hours",
    "d": "days",
}


class ReportError(Exception):
    """Base error for CDR reporting failures (maps to exit code 2)."""


class CdrParseError(ReportError):
    """Raised when a CDR CSV file contains a malformed header or data row."""

    def __init__(self, row_number: int, message: str) -> None:
        self.row_number = row_number
        super().__init__(f"CDR parse error on row {row_number}: {message}")


@dataclass(frozen=True, slots=True)
class CdrRecord:
    """Single validated Call Detail Record."""

    call_id: str
    trunk: str
    started_at: datetime
    answered_at: datetime | None
    ended_at: datetime
    destination: str

    @property
    def is_answered(self) -> bool:
        return self.answered_at is not None

    @property
    def pdd_seconds(self) -> float | None:
        if self.answered_at is None:
            return None
        return (self.answered_at - self.started_at).total_seconds()

    @property
    def duration_seconds(self) -> float | None:
        if self.answered_at is None:
            return None
        return (self.ended_at - self.answered_at).total_seconds()

    @property
    def hour_bucket_utc(self) -> str:
        ts = self.started_at.astimezone(UTC)
        return ts.strftime("%Y-%m-%dT%H:00Z")


@dataclass(frozen=True, slots=True)
class BucketStats:
    """Aggregated call quality statistics for a trunk, hour, or total."""

    key: str
    attempted: int
    answered: int
    asr: float
    mean_pdd_seconds: float | None
    p95_pdd_seconds: float | None
    mean_duration_seconds: float | None


@dataclass(frozen=True, slots=True)
class CdrReport:
    """Complete CDR report split by trunk, UTC hour, and overall totals."""

    by_trunk: tuple[BucketStats, ...]
    by_hour: tuple[BucketStats, ...]
    totals: BucketStats


def parse_iso_utc(raw: str, *, field_name: str, row_number: int) -> datetime:
    """Parse an ISO-8601 timestamp with timezone information and normalize to UTC."""
    value = raw.strip()
    if not value:
        raise CdrParseError(row_number, f"missing required timestamp '{field_name}'")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise CdrParseError(
            row_number, f"invalid ISO-8601 timestamp for '{field_name}': {raw!r}"
        ) from exc
    if dt.tzinfo is None:
        raise CdrParseError(
            row_number, f"timestamp '{field_name}' must include UTC timezone offset: {raw!r}"
        )
    return dt.astimezone(UTC)


def parse_window(spec: str) -> timedelta:
    """Parse a duration window string such as '15m', '1h', '30s', or '2d'."""
    match = _WINDOW_RE.match(spec.strip())
    if match is None:
        raise ReportError(
            f"invalid window {spec!r}: expected positive integer followed by s, m, h, or d"
        )
    amount = int(match.group(1))
    unit = match.group(2)
    if amount <= 0:
        raise ReportError(f"invalid window {spec!r}: duration must be greater than zero")
    try:
        return timedelta(**{_WINDOW_UNITS[unit]: amount})
    except OverflowError as exc:
        raise ReportError(f"invalid window {spec!r}: duration out of range") from exc


def load_cdrs(path: str | Path) -> list[CdrRecord]:
    """Load and strictly validate CDR records from a CSV file."""
    csv_path = Path(path)
    if not csv_path.exists():
        raise ReportError(f"CDR file not found: {csv_path}")
    if not csv_path.is_file():
        raise ReportError(f"CDR path is not a file: {csv_path}")

    records: list[CdrRecord] = []
    try:
        with csv_path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle)
            try:
                header = next(reader)
            except StopIteration as exc:
                raise CdrParseError(1, "empty CSV file; missing header row") from exc

            normalized_header = tuple(col.strip() for col in header)
            if normalized_header != EXPECTED_COLUMNS:
                raise CdrParseError(
                    1,
                    f"expected columns {list(EXPECTED_COLUMNS)}, got {list(normalized_header)}",
                )

            for row_number, row in enumerate(reader, start=2):
                if len(row) != len(EXPECTED_COLUMNS):
                    raise CdrParseError(
                        row_number,
                        f"expected {len(EXPECTED_COLUMNS)} columns, got {len(row)}",
                    )
                call_id, trunk, raw_started, raw_answered, raw_ended, destination = (
                    col.strip() for col in row
                )
                if not call_id:
                    raise CdrParseError(row_number, "missing 'call_id'")
                if not trunk:
                    raise CdrParseError(row_number, "missing 'trunk'")
                if not destination:
                    raise CdrParseError(row_number, "missing 'destination'")

                started_at = parse_iso_utc(
                    raw_started, field_name="started_at", row_number=row_number
                )
                ended_at = parse_iso_utc(raw_ended, field_name="ended_at", row_number=row_number)
                answered_at = (
                    parse_iso_utc(raw_answered, field_name="answered_at", row_number=row_number)
                    if raw_answered
                    else None
                )

                if ended_at < started_at:
                    raise CdrParseError(row_number, "'ended_at' precedes 'started_at'")
                if answered_at is not None:
                    if answered_at < started_at:
                        raise CdrParseError(row_number, "'answered_at' precedes 'started_at'")
                    if ended_at < answered_at:
                        raise CdrParseError(row_number, "'ended_at' precedes 'answered_at'")

                records.append(
                    CdrRecord(
                        call_id=call_id,
                        trunk=trunk,
                        started_at=started_at,
                        answered_at=answered_at,
                        ended_at=ended_at,
                        destination=destination,
                    )
                )
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise ReportError(f"unable to read CDR file {csv_path}: {exc}") from exc

    return records


def filter_by_window(
    records: Sequence[CdrRecord],
    window: timedelta | None,
    *,
    reference_time: datetime | None = None,
) -> list[CdrRecord]:
    """Filter CDR records to those starting within `window` ending at `reference_time`.

    When `reference_time` is omitted, the latest `started_at` in `records` is used so
    historical CDR files can still be sliced reproducibly with `--window`.
    """
    if window is None or not records:
        return list(records)
    ref = reference_time if reference_time is not None else max(r.started_at for r in records)
    try:
        cutoff = ref - window
    except OverflowError:
        return [r for r in records if r.started_at <= ref]
    return [r for r in records if cutoff <= r.started_at <= ref]


def percentile(values: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile (0..100) over a non-empty sequence."""
    if not values:
        raise ValueError("cannot compute percentile of empty sequence")
    if not (0.0 <= pct <= 100.0):
        raise ValueError(f"percentile must be between 0 and 100, got {pct}")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return ordered[lower]
    fraction = rank - lower
    return ordered[lower] + fraction * (ordered[upper] - ordered[lower])


def _aggregate_bucket(key: str, records: Sequence[CdrRecord]) -> BucketStats:
    attempted = len(records)
    pdds = [r.pdd_seconds for r in records if r.pdd_seconds is not None]
    durations = [r.duration_seconds for r in records if r.duration_seconds is not None]
    answered = len(pdds)
    asr = (answered / attempted) if attempted > 0 else 0.0
    mean_pdd = (sum(pdds) / answered) if answered > 0 else None
    p95_pdd = percentile(pdds, 95.0) if answered > 0 else None
    mean_dur = (sum(durations) / answered) if answered > 0 else None
    return BucketStats(
        key=key,
        attempted=attempted,
        answered=answered,
        asr=asr,
        mean_pdd_seconds=mean_pdd,
        p95_pdd_seconds=p95_pdd,
        mean_duration_seconds=mean_dur,
    )


def build_report(records: Sequence[CdrRecord]) -> CdrReport:
    """Aggregate CDR records per trunk, per UTC hour, and overall totals."""
    trunk_groups: dict[str, list[CdrRecord]] = defaultdict(list)
    hour_groups: dict[str, list[CdrRecord]] = defaultdict(list)
    for rec in records:
        trunk_groups[rec.trunk].append(rec)
        hour_groups[rec.hour_bucket_utc].append(rec)

    by_trunk = tuple(
        _aggregate_bucket(trunk, trunk_groups[trunk]) for trunk in sorted(trunk_groups)
    )
    by_hour = tuple(_aggregate_bucket(hour, hour_groups[hour]) for hour in sorted(hour_groups))
    totals = _aggregate_bucket("TOTAL", records)
    return CdrReport(by_trunk=by_trunk, by_hour=by_hour, totals=totals)


def _format_bucket_table(
    first_col_header: str,
    rows: Sequence[BucketStats],
    totals: BucketStats,
) -> str:
    headers = (
        first_col_header,
        "ATTEMPTED",
        "ANSWERED",
        "ASR",
        "MEAN_PDD_S",
        "P95_PDD_S",
        "MEAN_DUR_S",
    )

    def _to_cells(stat: BucketStats) -> tuple[str, ...]:
        asr_str = f"{stat.asr * 100.0:.1f}%"
        mean_pdd = f"{stat.mean_pdd_seconds:.3f}" if stat.mean_pdd_seconds is not None else "-"
        p95_pdd = f"{stat.p95_pdd_seconds:.3f}" if stat.p95_pdd_seconds is not None else "-"
        mean_dur = (
            f"{stat.mean_duration_seconds:.1f}" if stat.mean_duration_seconds is not None else "-"
        )
        return (
            stat.key,
            str(stat.attempted),
            str(stat.answered),
            asr_str,
            mean_pdd,
            p95_pdd,
            mean_dur,
        )

    data_cells = [_to_cells(r) for r in rows]
    total_cells = _to_cells(totals)
    all_rows = [headers, *data_cells, total_cells]
    widths = [max(len(r[i]) for r in all_rows) for i in range(len(headers))]

    def _fmt(cols: Sequence[str]) -> str:
        first = f"{cols[0]:<{widths[0]}}"
        rest = "  ".join(f"{cols[i]:>{widths[i]}}" for i in range(1, len(cols)))
        return f"{first}  {rest}"

    sep = "  ".join("-" * w for w in widths)
    lines = [
        _fmt(headers),
        sep,
        *(_fmt(c) for c in data_cells),
        sep,
        _fmt(total_cells),
    ]
    return "\n".join(lines)


def format_report(report: CdrReport) -> str:
    """Render per-trunk and per-hour UTC tables as aligned plain text."""
    trunk_section = _format_bucket_table("TRUNK", report.by_trunk, report.totals)
    hour_section = _format_bucket_table("HOUR_UTC", report.by_hour, report.totals)
    return f"By Trunk\n{trunk_section}\n\nBy Hour (UTC)\n{hour_section}\n"
