"""Tests for voicekit.metrics Prometheus text exposition."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from voicekit.metrics import MetricsRegistry, _escape_label_value
from voicekit.probe import ProbeErrorReason, ProbeResult
from voicekit.report import CdrRecord

FROZEN_FAMILIES = (
    "voicekit_trunk_up",
    "voicekit_trunk_rtt_seconds",
    "voicekit_asr_ratio",
    "voicekit_calls_attempted_total",
    "voicekit_pdd_seconds",
    "voicekit_probe_errors_total",
)


def test_metrics_render_includes_all_six_frozen_families_with_help_and_type() -> None:
    registry = MetricsRegistry(trunks=["asterisk-local"])
    text = registry.render()
    for name in FROZEN_FAMILIES:
        assert f"# HELP {name} " in text
        assert f"# TYPE {name} " in text
    assert 'voicekit_asr_ratio{trunk="asterisk-local"} 0' in text
    assert 'voicekit_calls_attempted_total{trunk="asterisk-local"} 0' in text


def test_metrics_record_probe_results_and_histograms() -> None:
    registry = MetricsRegistry(trunks=["t1"])
    registry.record_probe_result(
        ProbeResult(trunk="t1", ok=True, status_code=200, rtt_seconds=0.02)
    )
    registry.record_probe_result(
        ProbeResult(
            trunk="t1",
            ok=False,
            status_code=None,
            rtt_seconds=None,
            error_reason=ProbeErrorReason.TIMEOUT,
            error_detail="timed out",
        )
    )
    text = registry.render()
    assert 'voicekit_trunk_up{trunk="t1"} 0' in text
    assert 'voicekit_probe_errors_total{trunk="t1",reason="timeout"} 1' in text
    assert 'voicekit_trunk_rtt_seconds_bucket{trunk="t1",le="0.01"} 0' in text
    assert 'voicekit_trunk_rtt_seconds_bucket{trunk="t1",le="0.025"} 1' in text
    assert 'voicekit_trunk_rtt_seconds_bucket{trunk="t1",le="+Inf"} 1' in text
    assert 'voicekit_trunk_rtt_seconds_sum{trunk="t1"} 0.02' in text
    assert 'voicekit_trunk_rtt_seconds_count{trunk="t1"} 1' in text


def test_metrics_non_2xx_records_rtt_and_ignores_provisional_or_garbage_rtt() -> None:
    registry = MetricsRegistry(trunks=["t1"])
    # Final non-2xx: trunk_up=0, RTT observed, NO probe_errors_total increment.
    registry.record_probe_result(
        ProbeResult(
            trunk="t1",
            ok=False,
            status_code=503,
            rtt_seconds=0.04,
            error_reason=None,
            error_detail="SIP 503 Service Unavailable",
        )
    )
    # Provisional 1xx (even with rtt_seconds populated) must not observe RTT.
    registry.record_probe_result(
        ProbeResult(
            trunk="t1",
            ok=False,
            status_code=100,
            rtt_seconds=0.01,
            error_reason=ProbeErrorReason.TIMEOUT,
            error_detail="provisional only",
        )
    )
    # Garbage reply (status_code=None) must not observe RTT even if rtt_seconds were passed.
    registry.record_probe_result(
        ProbeResult(
            trunk="t1",
            ok=False,
            status_code=None,
            rtt_seconds=0.02,
            error_reason=ProbeErrorReason.BAD_RESPONSE,
            error_detail="malformed",
        )
    )

    text = registry.render()
    assert 'voicekit_trunk_up{trunk="t1"} 0' in text
    assert 'voicekit_trunk_rtt_seconds_count{trunk="t1"} 1' in text
    assert 'voicekit_trunk_rtt_seconds_sum{trunk="t1"} 0.04' in text
    assert 'voicekit_probe_errors_total{trunk="t1",reason="timeout"} 1' in text
    assert 'voicekit_probe_errors_total{trunk="t1",reason="bad_response"} 1' in text
    assert "503" not in text


def test_metrics_record_cdr_records_is_idempotent_snapshot() -> None:
    registry = MetricsRegistry(trunks=["carrier-a"])
    t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)
    records = [
        CdrRecord(
            call_id="c1",
            trunk="carrier-a",
            started_at=t0,
            answered_at=t0.replace(second=1),
            ended_at=t0.replace(minute=1),
            destination="+1",
        ),
        CdrRecord(
            call_id="c2",
            trunk="carrier-a",
            started_at=t0,
            answered_at=None,
            ended_at=t0.replace(second=10),
            destination="+2",
        ),
    ]
    registry.record_cdr_records(records)
    first_render = registry.render()
    registry.record_cdr_records(records)
    second_render = registry.render()

    assert first_render == second_render
    assert 'voicekit_asr_ratio{trunk="carrier-a"} 0.5' in second_render
    assert 'voicekit_calls_attempted_total{trunk="carrier-a"} 2' in second_render
    assert 'voicekit_pdd_seconds_bucket{trunk="carrier-a",le="1"} 1' in second_render
    assert 'voicekit_pdd_seconds_count{trunk="carrier-a"} 1' in second_render


def test_metrics_label_escaping_handles_quotes_backslashes_and_newlines() -> None:
    raw = 'edge\\"a\nb'
    assert _escape_label_value(raw) == 'edge\\\\\\"a\\nb'

    registry = MetricsRegistry(trunks=[raw])
    registry.record_probe_result(ProbeResult(trunk=raw, ok=True, status_code=200, rtt_seconds=0.01))
    text = registry.render()
    assert 'voicekit_trunk_up{trunk="edge\\\\\\"a\\nb"} 1' in text


def test_metrics_rejects_non_enum_error_reason() -> None:
    registry = MetricsRegistry()
    with pytest.raises(TypeError):
        registry.inc_probe_error("t1", "timeout")  # type: ignore[arg-type]
