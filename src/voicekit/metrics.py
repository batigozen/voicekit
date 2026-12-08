"""Thread-safe Prometheus text exposition metrics registry (stdlib only)."""

from __future__ import annotations

import threading
from collections.abc import Iterable, Sequence

from voicekit.probe import ProbeErrorReason, ProbeResult
from voicekit.report import CdrRecord, build_report

RTT_BUCKETS: tuple[float, ...] = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0)
PDD_BUCKETS: tuple[float, ...] = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: dict[str, str]) -> str:
    parts = [f'{key}="{_escape_label_value(val)}"' for key, val in labels.items()]
    return "{" + ",".join(parts) + "}"


def _format_float(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".") if value != 0 else "0"


class _HistogramSeries:
    __slots__ = ("buckets", "counts", "total_sum", "total_count")

    def __init__(self, buckets: tuple[float, ...]) -> None:
        self.buckets = buckets
        self.counts = [0] * len(buckets)
        self.total_sum = 0.0
        self.total_count = 0

    def observe(self, value: float) -> None:
        for idx, bound in enumerate(self.buckets):
            if value <= bound:
                self.counts[idx] += 1
        self.total_sum += value
        self.total_count += 1


class MetricsRegistry:
    """In-memory registry for voicekit's six frozen Prometheus metric families."""

    def __init__(self, trunks: Iterable[str] = ()) -> None:
        self._lock = threading.Lock()
        self._trunk_up: dict[str, int] = {}
        self._trunk_rtt: dict[str, _HistogramSeries] = {}
        self._asr_ratio: dict[str, float] = {}
        self._calls_attempted: dict[str, int] = {}
        self._pdd_seconds: dict[str, _HistogramSeries] = {}
        self._probe_errors: dict[tuple[str, ProbeErrorReason], int] = {}
        self.register_trunks(trunks)

    def register_trunks(self, trunks: Iterable[str]) -> None:
        """Pre-register configured trunks with zero initial CDR gauges/counters."""
        with self._lock:
            for trunk in trunks:
                self._asr_ratio.setdefault(trunk, 0.0)
                self._calls_attempted.setdefault(trunk, 0)

    def record_probe_result(self, result: ProbeResult) -> None:
        """Update trunk liveness, RTT histogram, and probe error counter from a probe."""
        with self._lock:
            self._trunk_up[result.trunk] = 1 if result.ok else 0
            if (
                result.rtt_seconds is not None
                and result.status_code is not None
                and 200 <= result.status_code <= 699
            ):
                series = self._trunk_rtt.get(result.trunk)
                if series is None:
                    series = _HistogramSeries(RTT_BUCKETS)
                    self._trunk_rtt[result.trunk] = series
                series.observe(result.rtt_seconds)
            if not result.ok and result.error_reason is not None:
                key = (result.trunk, result.error_reason)
                self._probe_errors[key] = self._probe_errors.get(key, 0) + 1

    def inc_probe_error(self, trunk: str, reason: ProbeErrorReason, amount: int = 1) -> None:
        """Increment voicekit_probe_errors_total for a trunk and fixed error reason."""
        if not isinstance(reason, ProbeErrorReason):
            raise TypeError(f"reason must be a ProbeErrorReason, got {reason!r}")
        with self._lock:
            key = (trunk, reason)
            self._probe_errors[key] = self._probe_errors.get(key, 0) + amount

    def set_asr_ratio(self, trunk: str, ratio: float) -> None:
        """Set voicekit_asr_ratio for a trunk."""
        with self._lock:
            self._asr_ratio[trunk] = ratio

    def inc_calls_attempted(self, trunk: str, amount: int = 1) -> None:
        """Increment voicekit_calls_attempted_total for a trunk."""
        with self._lock:
            self._calls_attempted[trunk] = self._calls_attempted.get(trunk, 0) + amount

    def observe_pdd(self, trunk: str, pdd_seconds: float) -> None:
        """Observe a post-dial delay value in seconds for a trunk."""
        with self._lock:
            series = self._pdd_seconds.get(trunk)
            if series is None:
                series = _HistogramSeries(PDD_BUCKETS)
                self._pdd_seconds[trunk] = series
            series.observe(pdd_seconds)

    def record_cdr_records(self, records: Sequence[CdrRecord]) -> None:
        """Ingest CDR records as a snapshot into ASR, calls attempted, and PDD metrics."""
        report = build_report(records)
        with self._lock:
            for trunk_name in list(self._asr_ratio):
                self._asr_ratio[trunk_name] = 0.0
            for stat in report.by_trunk:
                self._asr_ratio[stat.key] = stat.asr
                self._calls_attempted[stat.key] = stat.attempted
                self._pdd_seconds.pop(stat.key, None)
            for rec in records:
                if rec.pdd_seconds is not None:
                    series = self._pdd_seconds.get(rec.trunk)
                    if series is None:
                        series = _HistogramSeries(PDD_BUCKETS)
                        self._pdd_seconds[rec.trunk] = series
                    series.observe(rec.pdd_seconds)

    def render(self) -> str:
        """Render all six metric families in Prometheus text exposition format."""
        lines: list[str] = []
        with self._lock:
            lines.append("# HELP voicekit_trunk_up Trunk availability from last SIP OPTIONS probe.")
            lines.append("# TYPE voicekit_trunk_up gauge")
            for trunk in sorted(self._trunk_up):
                labels = _format_labels({"trunk": trunk})
                lines.append(f"voicekit_trunk_up{labels} {self._trunk_up[trunk]}")

            lines.append(
                "# HELP voicekit_asr_ratio "
                "Answer-seizure ratio over the CDR window (0 if no calls)."
            )
            lines.append("# TYPE voicekit_asr_ratio gauge")
            for trunk in sorted(self._asr_ratio):
                labels = _format_labels({"trunk": trunk})
                lines.append(f"voicekit_asr_ratio{labels} {_format_float(self._asr_ratio[trunk])}")

            lines.append(
                "# HELP voicekit_calls_attempted_total Total calls attempted per SIP trunk."
            )
            lines.append("# TYPE voicekit_calls_attempted_total counter")
            for trunk in sorted(self._calls_attempted):
                labels = _format_labels({"trunk": trunk})
                lines.append(
                    f"voicekit_calls_attempted_total{labels} {self._calls_attempted[trunk]}"
                )

            lines.append(
                "# HELP voicekit_probe_errors_total "
                "Total SIP OPTIONS probe errors by trunk and reason."
            )
            lines.append("# TYPE voicekit_probe_errors_total counter")
            sorted_errors = sorted(
                self._probe_errors,
                key=lambda item: (item[0], item[1].value),
            )
            for trunk, reason in sorted_errors:
                labels = _format_labels({"trunk": trunk, "reason": reason.value})
                lines.append(
                    f"voicekit_probe_errors_total{labels} {self._probe_errors[(trunk, reason)]}"
                )

            lines.append("# HELP voicekit_pdd_seconds Post-dial delay distribution in seconds.")
            lines.append("# TYPE voicekit_pdd_seconds histogram")
            for trunk in sorted(self._pdd_seconds):
                self._render_histogram(
                    lines, "voicekit_pdd_seconds", trunk, self._pdd_seconds[trunk]
                )

            lines.append(
                "# HELP voicekit_trunk_rtt_seconds SIP OPTIONS round-trip time in seconds."
            )
            lines.append("# TYPE voicekit_trunk_rtt_seconds histogram")
            for trunk in sorted(self._trunk_rtt):
                self._render_histogram(
                    lines, "voicekit_trunk_rtt_seconds", trunk, self._trunk_rtt[trunk]
                )

        return "\n".join(lines) + "\n"

    @staticmethod
    def _render_histogram(
        lines: list[str],
        metric_name: str,
        trunk: str,
        series: _HistogramSeries,
    ) -> None:
        for bound, count in zip(series.buckets, series.counts, strict=True):
            labels = _format_labels({"trunk": trunk, "le": _format_float(bound)})
            lines.append(f"{metric_name}_bucket{labels} {count}")
        inf_labels = _format_labels({"trunk": trunk, "le": "+Inf"})
        lines.append(f"{metric_name}_bucket{inf_labels} {series.total_count}")
        base_labels = _format_labels({"trunk": trunk})
        lines.append(f"{metric_name}_sum{base_labels} {_format_float(series.total_sum)}")
        lines.append(f"{metric_name}_count{base_labels} {series.total_count}")
