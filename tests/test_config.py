"""Tests for voicekit.config."""

from __future__ import annotations

from pathlib import Path

import pytest

from voicekit.config import (
    DEFAULT_HTTP_PORT,
    DEFAULT_PROBE_INTERVAL,
    DEFAULT_PROBE_TIMEOUT,
    ENV_HTTP_PORT,
    ENV_PROBE_INTERVAL,
    ENV_PROBE_TIMEOUT,
    ENV_TRUNKS_FILE,
    ConfigError,
    TrunkConfig,
    load_config,
)


def _write_yaml(tmp_path: Path, content: str, name: str = "trunks.yaml") -> Path:
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


def test_load_config_valid_yaml_and_defaults(tmp_path: Path) -> None:
    cfg_path = _write_yaml(
        tmp_path,
        """
trunks:
  - name: asterisk-local
    host: 127.0.0.1
    port: 5060
  - name: carrier-east
    host: sbc.example.net
  - name: ipv6-peer
    host: "[2001:db8::1]"
timeout: 3.5
""",
    )
    cfg = load_config(cfg_path, env={})
    assert cfg.trunks == (
        TrunkConfig(name="asterisk-local", host="127.0.0.1", port=5060),
        TrunkConfig(name="carrier-east", host="sbc.example.net", port=5060),
        TrunkConfig(name="ipv6-peer", host="[2001:db8::1]", port=5060),
    )
    assert cfg.timeout == 3.5
    assert cfg.probe_interval == DEFAULT_PROBE_INTERVAL
    assert cfg.http_port == DEFAULT_HTTP_PORT
    assert cfg.config_path == cfg_path


def test_load_config_env_overrides_yaml_and_cli_overrides_env(tmp_path: Path) -> None:
    cfg_path = _write_yaml(
        tmp_path,
        """
trunks:
  - name: primary
    host: 10.0.0.1
    port: 5061
timeout: 4
probe_interval: 60
http_port: 9200
""",
    )
    env = {
        ENV_TRUNKS_FILE: str(cfg_path),
        ENV_PROBE_TIMEOUT: "2.5",
        ENV_PROBE_INTERVAL: "15",
        ENV_HTTP_PORT: "9300",
    }

    cfg_env = load_config(None, env=env)
    assert cfg_env.timeout == 2.5
    assert cfg_env.probe_interval == 15.0
    assert cfg_env.http_port == 9300

    cfg_cli = load_config(
        cfg_path,
        env=env,
        timeout_override=1.25,
        probe_interval_override=10.0,
        http_port_override=9400,
    )
    assert cfg_cli.timeout == 1.25
    assert cfg_cli.probe_interval == 10.0
    assert cfg_cli.http_port == 9400


def test_load_config_yaml_defaults_when_optional_fields_omitted(tmp_path: Path) -> None:
    cfg_path = _write_yaml(
        tmp_path,
        """
trunks:
  - name: solo
    host: 127.0.0.1
""",
    )
    cfg = load_config(cfg_path, env={})
    assert cfg.timeout == DEFAULT_PROBE_TIMEOUT
    assert cfg.probe_interval == DEFAULT_PROBE_INTERVAL
    assert cfg.http_port == DEFAULT_HTTP_PORT


def test_load_config_missing_file_raises_config_error(tmp_path: Path) -> None:
    missing = tmp_path / "missing.yaml"
    with pytest.raises(ConfigError, match="config_error"):
        load_config(missing, env={})


def test_load_config_directory_path_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="config_error"):
        load_config(tmp_path, env={})


@pytest.mark.parametrize(
    "yaml_body",
    [
        "not: [valid: yaml",
        "- list_at_root",
        "trunks: []",
        "trunks: 'not-a-list'",
        "trunks:\n  - not-a-mapping",
        "trunks:\n  - host: 127.0.0.1",
        "trunks:\n  - name: a\n    host: ''",
        "trunks:\n  - name: dup\n    host: 1.1.1.1\n  - name: dup\n    host: 2.2.2.2",
        "trunks:\n  - name: a\n    host: 127.0.0.1\n    port: 70000",
        "trunks:\n  - name: a\n    host: 127.0.0.1\n    port: true",
        "trunks:\n  - name: a\n    host: 127.0.0.1\n    port: 50.5",
        "trunks:\n  - name: a\n    host: 127.0.0.1\n    port: abc",
        "trunks:\n  - name: a\n    host: 127.0.0.1\ntimeout: 0",
        "trunks:\n  - name: a\n    host: 127.0.0.1\ntimeout: true",
        "trunks:\n  - name: a\n    host: 127.0.0.1\ntimeout: nope",
        "trunks:\n  - name: a\n    host: 127.0.0.1\nprobe_interval: -5",
        "trunks:\n  - name: a\n    host: 127.0.0.1\nhttp_port: 0",
    ],
)
def test_load_config_validation_errors(tmp_path: Path, yaml_body: str) -> None:
    cfg_path = _write_yaml(tmp_path, yaml_body)
    with pytest.raises(ConfigError, match="config_error"):
        load_config(cfg_path, env={})


def test_load_config_invalid_env_var_raises_config_error(tmp_path: Path) -> None:
    cfg_path = _write_yaml(
        tmp_path,
        "trunks:\n  - name: a\n    host: 127.0.0.1\n",
    )
    with pytest.raises(ConfigError, match=ENV_HTTP_PORT):
        load_config(cfg_path, env={ENV_HTTP_PORT: "not-a-port"})


@pytest.mark.parametrize(
    "bad_host",
    [
        "bücher.example",
        "127.0.0.1\r\nX-Injected: yes",
        "127.0.0.1\n",
        "127.0.0.1 extra",
        " 127.0.0.1 ",
        "sbc.example.net/path",
        "user@sbc.example.net",
        "sbc.example.net;transport=tcp",
        "::1",
        "-bad.example",
        "bad.example.",
    ],
)
def test_load_config_rejects_invalid_trunk_hosts(tmp_path: Path, bad_host: str) -> None:
    escaped = (
        bad_host.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n")
    )
    cfg_path = _write_yaml(
        tmp_path,
        f'trunks:\n  - name: bad-trunk\n    host: "{escaped}"\n',
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config(cfg_path, env={})
    assert str(exc_info.value) == f"config_error: trunk 'bad-trunk' has invalid host {bad_host!r}"
