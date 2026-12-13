"""Rule-based toll-fraud scoring over CDRs, per trunk.

This is a heuristic, not a machine-learning model. It looks for the classic
compromised-extension premium-rate pattern: a burst of calls to expensive
destinations, placed outside business hours, at a dial rate no human produces.

The CDR schema has no extension column, so every signal is aggregated per trunk.

For each trunk::

    premium_share      = premium_calls / calls             (0.0 when calls == 0)
    out_of_hours_share = out_of_hours_calls / calls        (0.0 when calls == 0)
    rate_spike         = min(1.0, max_dials_per_hour / dial_rate_reference)
    score = 100 * (w0 * premium_share + w1 * out_of_hours_share + w2 * rate_spike)

rounded to one decimal place, with ``(w0, w1, w2) = SCORE_WEIGHTS``.
``max_dials_per_hour`` is the largest number of calls whose ``started_at`` falls in
the same UTC clock hour (``%Y-%m-%dT%H``), not a rolling window. A call is out of
hours when its UTC start hour ``h`` is outside the half-open ``[start, end)``
business-hours interval.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC
from typing import Any

from voicekit.report import CdrRecord, ReportError

PREMIUM_PREFIXES: tuple[str, ...] = ("1900", "449", "882", "883", "979", "0900", "0906", "0909")
BUSINESS_HOURS: tuple[int, int] = (8, 20)  # UTC, half-open [start, end)
DIAL_RATE_REFERENCE: float = 30.0  # calls/hour/trunk that counts as a spike
SCORE_WEIGHTS: tuple[float, float, float] = (0.6, 0.3, 0.1)  # premium, out-of-hours, rate

_NON_DIGIT_RE = re.compile(r"\D")
_BUSINESS_HOURS_RE = re.compile(r"^\s*(\d{1,2})\s*-\s*(\d{1,2})\s*$")


class FraudConfigError(ReportError):
    """Raised for an invalid fraud-scoring option (maps to exit code 2)."""


@dataclass(frozen=True, slots=True)
class TrunkRisk:
    """Toll-fraud risk signals and combined score for one trunk."""

    trunk: str
    calls: int
    premium_calls: int
    out_of_hours_calls: int
    max_dials_per_hour: int
    premium_share: float
    out_of_hours_share: float
    score: float


def _digits(value: str) -> str:
    return _NON_DIGIT_RE.sub("", value)


def _matching_prefix(destination: str, prefixes: tuple[str, ...]) -> str | None:
    """Return the longest prefix (in digits) that the destination's digits start with."""
    digits = _digits(destination)
    if not digits:
        return None
    candidates = sorted((_digits(p) for p in prefixes), key=len, reverse=True)
    for candidate in candidates:
        if candidate and digits.startswith(candidate):
            return candidate
    return None


def is_premium(destination: str, prefixes: tuple[str, ...] = PREMIUM_PREFIXES) -> bool:
    """Return True if the destination's digits start with a premium-rate prefix.

    Everything non-numeric is stripped first, so ``"+1 900 555"`` is matched as
    ``"1900555"``. Candidates are tried longest first, so when both ``"1900"`` and
    ``"900"`` are configured, ``"1900"`` is the prefix that matches.
    """
    return _matching_prefix(destination, prefixes) is not None


def _validate_business_hours(business_hours: tuple[int, int]) -> None:
    start, end = business_hours
    if not (0 <= start < end <= 24):
        raise FraudConfigError(
            f"invalid business hours {start}-{end}: expected 0 <= START < END <= 24"
        )


def score_trunk(
    key: str,
    records: Sequence[CdrRecord],
    *,
    prefixes: tuple[str, ...] = PREMIUM_PREFIXES,
    business_hours: tuple[int, int] = BUSINESS_HOURS,
    dial_rate_reference: float = DIAL_RATE_REFERENCE,
) -> TrunkRisk:
    """Score one trunk's records; see the module docstring for the formula."""
    _validate_business_hours(business_hours)
    if dial_rate_reference <= 0:
        raise FraudConfigError(f"dial rate reference must be > 0, got {dial_rate_reference}")

    start, end = business_hours
    calls = len(records)
    premium_calls = 0
    out_of_hours_calls = 0
    per_hour: Counter[str] = Counter()
    for rec in records:
        started = rec.started_at.astimezone(UTC)
        if is_premium(rec.destination, prefixes):
            premium_calls += 1
        if not (start <= started.hour < end):
            out_of_hours_calls += 1
        per_hour[started.strftime("%Y-%m-%dT%H")] += 1

    max_dials_per_hour = max(per_hour.values(), default=0)
    premium_share = premium_calls / calls if calls else 0.0
    out_of_hours_share = out_of_hours_calls / calls if calls else 0.0
    rate_spike = min(1.0, max_dials_per_hour / dial_rate_reference)
    w_premium, w_hours, w_rate = SCORE_WEIGHTS
    score = round(
        100.0 * (w_premium * premium_share + w_hours * out_of_hours_share + w_rate * rate_spike),
        1,
    )
    return TrunkRisk(
        trunk=key,
        calls=calls,
        premium_calls=premium_calls,
        out_of_hours_calls=out_of_hours_calls,
        max_dials_per_hour=max_dials_per_hour,
        premium_share=premium_share,
        out_of_hours_share=out_of_hours_share,
        score=score,
    )


def score_records(records: Sequence[CdrRecord], **kwargs: Any) -> tuple[TrunkRisk, ...]:
    """Score every trunk present in `records`, highest score first, then by trunk name.

    Keyword arguments are passed through to :func:`score_trunk`. Trunks with no
    records are not invented: an empty input yields an empty tuple.
    """
    groups: dict[str, list[CdrRecord]] = defaultdict(list)
    for rec in records:
        groups[rec.trunk].append(rec)
    risks = [score_trunk(trunk, recs, **kwargs) for trunk, recs in groups.items()]
    return tuple(sorted(risks, key=lambda r: (-r.score, r.trunk)))


_TABLE_HEADERS: tuple[str, ...] = (
    "TRUNK",
    "CALLS",
    "PREMIUM",
    "OUT_OF_HOURS",
    "MAX_PER_HOUR",
    "PREMIUM_SHARE",
    "OOH_SHARE",
    "SCORE",
)


def format_risk_table(risks: Sequence[TrunkRisk]) -> str:
    """Render risks as an aligned plain-text table (header only when empty)."""
    rows = [
        (
            r.trunk,
            str(r.calls),
            str(r.premium_calls),
            str(r.out_of_hours_calls),
            str(r.max_dials_per_hour),
            f"{r.premium_share * 100.0:.1f}%",
            f"{r.out_of_hours_share * 100.0:.1f}%",
            f"{r.score:.1f}",
        )
        for r in risks
    ]
    all_rows = [_TABLE_HEADERS, *rows]
    widths = [max(len(row[i]) for row in all_rows) for i in range(len(_TABLE_HEADERS))]

    def _fmt(cols: Sequence[str]) -> str:
        first = f"{cols[0]:<{widths[0]}}"
        rest = "  ".join(f"{cols[i]:>{widths[i]}}" for i in range(1, len(cols)))
        return f"{first}  {rest}"

    sep = "  ".join("-" * w for w in widths)
    lines = [_fmt(_TABLE_HEADERS), sep, *(_fmt(row) for row in rows)]
    return "\n".join(lines) + "\n"


def risks_to_json(risks: Sequence[TrunkRisk]) -> str:
    """Serialize risks as a JSON array of objects, one per trunk, in the given order."""
    return json.dumps([asdict(r) for r in risks], indent=2)


def parse_business_hours(spec: str) -> tuple[int, int]:
    """Parse ``START-END`` UTC hours (0-24, START < END) such as ``"8-20"``."""
    match = _BUSINESS_HOURS_RE.match(spec)
    if match is None:
        raise FraudConfigError(f"invalid business hours {spec!r}: expected START-END, e.g. 8-20")
    hours = (int(match.group(1)), int(match.group(2)))
    _validate_business_hours(hours)
    return hours


def parse_premium_prefixes(spec: str) -> tuple[str, ...]:
    """Parse a comma-separated list of numeric premium prefixes such as ``"1900,0900"``."""
    items = tuple(item.strip() for item in spec.split(","))
    if not items or any(not item for item in items):
        raise FraudConfigError(
            f"invalid premium prefixes {spec!r}: expected comma-separated digits, e.g. 1900,0900"
        )
    bad = [item for item in items if not (item.isascii() and item.isdigit())]
    if bad:
        raise FraudConfigError(f"invalid premium prefixes {spec!r}: non-numeric entries {bad}")
    return items
