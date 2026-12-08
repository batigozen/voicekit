"""Configuration loading and validation for voicekit."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_TRUNKS_FILE = "trunks.yaml"
DEFAULT_PROBE_TIMEOUT = 5.0
DEFAULT_PROBE_INTERVAL = 30.0
DEFAULT_HTTP_PORT = 9100

ENV_TRUNKS_FILE = "VOICEKIT_TRUNKS_FILE"
ENV_PROBE_TIMEOUT = "VOICEKIT_PROBE_TIMEOUT"
ENV_PROBE_INTERVAL = "VOICEKIT_PROBE_INTERVAL"
ENV_HTTP_PORT = "VOICEKIT_HTTP_PORT"

_HOST_DNS_OR_IPV4_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?\Z")
_HOST_IPV6_RE = re.compile(r"^\[[0-9A-Fa-f:.]+\]\Z")


class ConfigError(Exception):
    """Raised when voicekit configuration is missing or invalid."""


@dataclass(frozen=True, slots=True)
class TrunkConfig:
    """Configuration for a single SIP trunk target."""

    name: str
    host: str
    port: int = 5060


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Validated runtime configuration for voicekit."""

    trunks: tuple[TrunkConfig, ...]
    timeout: float = DEFAULT_PROBE_TIMEOUT
    probe_interval: float = DEFAULT_PROBE_INTERVAL
    http_port: int = DEFAULT_HTTP_PORT
    config_path: Path | None = None


def _parse_positive_float(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool):
        raise ConfigError(f"config_error: {field_name} must be a positive number, got boolean")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            f"config_error: {field_name} must be a positive number, got {value!r}"
        ) from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise ConfigError(f"config_error: {field_name} must be > 0, got {value!r}")
    return parsed


def _parse_port(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"config_error: {field_name} must be an integer port, got boolean")
    if isinstance(value, float):
        raise ConfigError(f"config_error: {field_name} must be an integer port, got {value!r}")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            f"config_error: {field_name} must be an integer port, got {value!r}"
        ) from exc
    if not (1 <= parsed <= 65535):
        raise ConfigError(f"config_error: {field_name} must be between 1 and 65535, got {parsed}")
    return parsed


def _validate_host(value: Any, *, trunk_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"config_error: trunk {trunk_name!r} missing non-empty 'host'")
    if not (_HOST_DNS_OR_IPV4_RE.fullmatch(value) or _HOST_IPV6_RE.fullmatch(value)):
        raise ConfigError(f"config_error: trunk '{trunk_name}' has invalid host {value!r}")
    return value


def _parse_trunks(raw_trunks: Any) -> tuple[TrunkConfig, ...]:
    if not isinstance(raw_trunks, list) or not raw_trunks:
        raise ConfigError("config_error: 'trunks' must be a non-empty list")

    trunks: list[TrunkConfig] = []
    seen_names: set[str] = set()
    for idx, entry in enumerate(raw_trunks, start=1):
        if not isinstance(entry, dict):
            raise ConfigError(f"config_error: trunk #{idx} must be a mapping")

        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ConfigError(f"config_error: trunk #{idx} missing non-empty 'name'")
        name = raw_name.strip()
        if name in seen_names:
            raise ConfigError(f"config_error: duplicate trunk name {name!r}")
        seen_names.add(name)

        host = _validate_host(entry.get("host"), trunk_name=name)

        raw_port = entry.get("port", 5060)
        port = _parse_port(raw_port, field_name=f"trunk {name!r} port")
        trunks.append(TrunkConfig(name=name, host=host, port=port))

    return tuple(trunks)


def load_config(
    config_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    timeout_override: float | None = None,
    probe_interval_override: float | None = None,
    http_port_override: int | None = None,
) -> AppConfig:
    """Load and validate configuration from YAML with env-var and CLI overrides.

    Precedence (highest to lowest): explicit CLI overrides > environment variables >
    YAML values > built-in defaults.
    """
    environ = os.environ if env is None else env

    if config_path is not None:
        resolved_path = Path(config_path)
    elif environ.get(ENV_TRUNKS_FILE, "").strip():
        resolved_path = Path(environ[ENV_TRUNKS_FILE].strip())
    else:
        resolved_path = Path(DEFAULT_TRUNKS_FILE)

    if not resolved_path.exists():
        raise ConfigError(f"config_error: config file not found: {resolved_path}")
    if not resolved_path.is_file():
        raise ConfigError(f"config_error: config path is not a file: {resolved_path}")

    try:
        raw_text = resolved_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"config_error: unable to read {resolved_path}: {exc}") from exc

    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"config_error: invalid YAML in {resolved_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError(f"config_error: top-level YAML in {resolved_path} must be a mapping")

    trunks = _parse_trunks(data.get("trunks"))

    if timeout_override is not None:
        timeout = _parse_positive_float(timeout_override, field_name="timeout")
    elif environ.get(ENV_PROBE_TIMEOUT, "").strip():
        timeout = _parse_positive_float(
            environ[ENV_PROBE_TIMEOUT].strip(), field_name=ENV_PROBE_TIMEOUT
        )
    elif "timeout" in data and data["timeout"] is not None:
        timeout = _parse_positive_float(data["timeout"], field_name="timeout")
    else:
        timeout = DEFAULT_PROBE_TIMEOUT

    if probe_interval_override is not None:
        probe_interval = _parse_positive_float(probe_interval_override, field_name="probe_interval")
    elif environ.get(ENV_PROBE_INTERVAL, "").strip():
        probe_interval = _parse_positive_float(
            environ[ENV_PROBE_INTERVAL].strip(), field_name=ENV_PROBE_INTERVAL
        )
    elif "probe_interval" in data and data["probe_interval"] is not None:
        probe_interval = _parse_positive_float(data["probe_interval"], field_name="probe_interval")
    else:
        probe_interval = DEFAULT_PROBE_INTERVAL

    if http_port_override is not None:
        http_port = _parse_port(http_port_override, field_name="http_port")
    elif environ.get(ENV_HTTP_PORT, "").strip():
        http_port = _parse_port(environ[ENV_HTTP_PORT].strip(), field_name=ENV_HTTP_PORT)
    elif "http_port" in data and data["http_port"] is not None:
        http_port = _parse_port(data["http_port"], field_name="http_port")
    else:
        http_port = DEFAULT_HTTP_PORT

    return AppConfig(
        trunks=trunks,
        timeout=timeout,
        probe_interval=probe_interval,
        http_port=http_port,
        config_path=resolved_path,
    )
