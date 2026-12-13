"""Command-line interface for voicekit."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from voicekit.config import ConfigError, load_config
from voicekit.fraud import (
    BUSINESS_HOURS,
    PREMIUM_PREFIXES,
    format_risk_table,
    parse_business_hours,
    parse_premium_prefixes,
    risks_to_json,
    score_records,
)
from voicekit.probe import format_probe_table, probe_all
from voicekit.report import (
    ReportError,
    build_report,
    filter_by_window,
    format_report,
    load_cdrs,
    parse_window,
)
from voicekit.server import serve

logger = logging.getLogger(__name__)


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct the top-level voicekit argument parser with subcommands."""
    parser = argparse.ArgumentParser(
        prog="voicekit",
        description="SIP trunk prober, CDR reporter, and Prometheus metrics server.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity written to stderr (default: INFO).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    probe_parser = subparsers.add_parser(
        "probe",
        help="Send one SIP OPTIONS request per configured trunk over UDP.",
    )
    probe_parser.add_argument(
        "--config",
        default=None,
        help="Path to trunks YAML config (default: $VOICEKIT_TRUNKS_FILE or trunks.yaml).",
    )
    probe_parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Per-trunk UDP timeout in seconds.",
    )

    report_parser = subparsers.add_parser(
        "report",
        help="Compute per-trunk and hourly UTC voice quality stats from a CDR CSV.",
    )
    report_parser.add_argument(
        "--cdr",
        required=True,
        help="Path to input CDR CSV file.",
    )
    report_parser.add_argument(
        "--window",
        default=None,
        help="Optional trailing time window (e.g. 15m, 1h, 24h).",
    )

    fraud_parser = subparsers.add_parser(
        "fraud",
        help="Score each trunk for toll-fraud patterns (premium, out-of-hours, dial-rate burst).",
    )
    fraud_parser.add_argument(
        "--cdr",
        required=True,
        help="Path to input CDR CSV file.",
    )
    fraud_parser.add_argument(
        "--window",
        default=None,
        help="Optional trailing time window (e.g. 15m, 1h, 24h).",
    )
    fraud_parser.add_argument(
        "--threshold",
        type=float,
        default=50.0,
        help="Alert threshold on the 0-100 score; exit 1 if any trunk reaches it (default: 50).",
    )
    fraud_parser.add_argument(
        "--business-hours",
        default=f"{BUSINESS_HOURS[0]}-{BUSINESS_HOURS[1]}",
        help="Business hours as START-END UTC hours, half-open (default: %(default)s).",
    )
    fraud_parser.add_argument(
        "--premium-prefixes",
        default=None,
        help=f"Comma-separated premium-rate prefixes (default: {','.join(PREMIUM_PREFIXES)}).",
    )
    fraud_parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON instead of the table.",
    )

    serve_parser = subparsers.add_parser(
        "serve",
        help="Run the HTTP metrics/health server with background SIP trunk probing.",
    )
    serve_parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="HTTP listen port (default: $VOICEKIT_HTTP_PORT or 9100).",
    )
    serve_parser.add_argument(
        "--config",
        default=None,
        help="Path to trunks YAML config (default: $VOICEKIT_TRUNKS_FILE or trunks.yaml).",
    )
    serve_parser.add_argument(
        "--probe-interval",
        type=float,
        default=None,
        help="Seconds between background probe rounds (default: 30).",
    )
    serve_parser.add_argument(
        "--cdr",
        default=None,
        help="Optional CDR CSV file to populate ASR, calls, and PDD metrics.",
    )
    serve_parser.add_argument(
        "--window",
        default=None,
        help="Optional trailing CDR window when --cdr is provided (e.g. 15m).",
    )

    return parser


def _cmd_probe(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config, timeout_override=args.timeout)
    except ConfigError as exc:
        logger.error("%s", exc)
        return 2

    results = probe_all(config.trunks, config.timeout)
    sys.stdout.write(format_probe_table(results))
    sys.stdout.flush()
    return 0 if all(result.ok for result in results) else 1


def _cmd_report(args: argparse.Namespace) -> int:
    try:
        window = parse_window(args.window) if args.window is not None else None
        records = load_cdrs(args.cdr)
    except ReportError as exc:
        logger.error("%s", exc)
        return 2

    filtered = filter_by_window(records, window)
    report = build_report(filtered)
    sys.stdout.write(format_report(report))
    sys.stdout.flush()
    return 0


def _cmd_fraud(args: argparse.Namespace) -> int:
    try:
        business_hours = parse_business_hours(args.business_hours)
        prefixes = (
            parse_premium_prefixes(args.premium_prefixes)
            if args.premium_prefixes is not None
            else PREMIUM_PREFIXES
        )
        window = parse_window(args.window) if args.window is not None else None
        records = load_cdrs(args.cdr)
    except ReportError as exc:
        logger.error("%s", exc)
        return 2

    filtered = filter_by_window(records, window)
    risks = score_records(filtered, prefixes=prefixes, business_hours=business_hours)
    if args.json:
        sys.stdout.write(risks_to_json(risks) + "\n")
    else:
        sys.stdout.write(format_risk_table(risks))
    sys.stdout.flush()

    flagged = [r for r in risks if r.score >= args.threshold]
    for risk in flagged:
        logger.warning(
            "trunk %s scored %.1f (threshold %.1f): possible toll fraud",
            risk.trunk,
            risk.score,
            args.threshold,
        )
    return 1 if flagged else 0


def _cmd_serve(args: argparse.Namespace) -> int:
    try:
        config = load_config(
            args.config,
            probe_interval_override=args.probe_interval,
            http_port_override=args.port,
        )
        cdr_window = parse_window(args.window) if args.window is not None else None
        cdr_path = Path(args.cdr) if args.cdr is not None else None
        if cdr_path is not None:
            # Validate CDR file up front so startup fails fast with exit 2.
            load_cdrs(cdr_path)
    except (ConfigError, ReportError) as exc:
        logger.error("%s", exc)
        return 2

    try:
        return serve(config, cdr_path=cdr_path, cdr_window=cdr_window)
    except OSError as exc:
        logger.error("failed to start server on port %d: %s", config.http_port, exc)
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for the voicekit CLI; returns a process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)

    if args.command == "probe":
        return _cmd_probe(args)
    if args.command == "report":
        return _cmd_report(args)
    if args.command == "fraud":
        return _cmd_fraud(args)
    if args.command == "serve":
        return _cmd_serve(args)
    parser.error(f"unknown command: {args.command}")
    return 2
