# voicekit

[![pipeline](https://github.com/batigozen/voicekit/actions/workflows/pipeline.yml/badge.svg)](https://github.com/batigozen/voicekit/actions/workflows/pipeline.yml)
[![python](https://img.shields.io/badge/python-3.12-blue.svg)](pyproject.toml)
[![image](https://img.shields.io/badge/ghcr.io-batigozen%2Fvoicekit-2496ed)](https://github.com/batigozen/voicekit/pkgs/container/voicekit)
[![license](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

`voicekit` is a lightweight Python 3.12 service for monitoring SIP trunks and summarizing voice quality from Call Detail Records (CDRs). Built for telecom operations teams running on Kubernetes, it actively probes SIP peers with UDP `OPTIONS` pings, aggregates per-trunk and hourly ASR/PDD/duration statistics from CDR exports, and exposes Prometheus metrics alongside `/healthz` and `/readyz` probes with a single runtime dependency (`pyyaml`).

## Quickstart

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
```

Configuration defaults to `trunks.yaml` (see `trunks.yaml.example`) and supports environment variable overrides: `VOICEKIT_TRUNKS_FILE`, `VOICEKIT_PROBE_TIMEOUT`, `VOICEKIT_PROBE_INTERVAL`, and `VOICEKIT_HTTP_PORT`. Missing or invalid configuration logs `config_error` to stderr and exits `2`.

## Commands

### 1. `voicekit probe`

Sends one RFC 3261 SIP `OPTIONS` request per configured trunk over UDP, prints an aligned status table to stdout (logs on stderr), and exits `0` only if every trunk answers `2xx` (`1` otherwise, `2` on config error).

```text
$ voicekit probe --config trunks.yaml.example
2026-12-08 20:02:53,048 WARNING voicekit.probe: SIP probe failed for trunk=asterisk-local (127.0.0.1:5060) reason=unreachable detail=[Errno 111] Connection refused
TRUNK           STATUS  CODE  RTT_MS  ERROR
--------------  ------  ----  ------  -------------------------------------------
asterisk-local  FAIL       -       -  unreachable: [Errno 111] Connection refused
```

### 2. `voicekit report`

Parses a CDR CSV (`call_id,trunk,started_at,answered_at,ended_at,destination`), optionally slices a trailing `--window` (e.g. `15m`, `1h`), and outputs per-trunk and UTC hourly tables with totals. Malformed input exits `2` with a single error naming the offending CSV row number.

```text
$ voicekit report --cdr sample/cdrs.csv
By Trunk
TRUNK           ATTEMPTED  ANSWERED    ASR  MEAN_PDD_S  P95_PDD_S  MEAN_DUR_S
--------------  ---------  --------  -----  ----------  ---------  ----------
asterisk-local         14        13  92.9%       0.737      1.306       163.1
carrier-east           14        11  78.6%       1.739      3.200       194.5
carrier-west           14         9  64.3%       3.433      5.920       167.8
--------------  ---------  --------  -----  ----------  ---------  ----------
TOTAL                  42        33  78.6%       1.806      4.540       174.8

By Hour (UTC)
HOUR_UTC           ATTEMPTED  ANSWERED    ASR  MEAN_PDD_S  P95_PDD_S  MEAN_DUR_S
-----------------  ---------  --------  -----  ----------  ---------  ----------
2026-12-08T10:00Z         10         8  80.0%       1.489      3.225       161.2
2026-12-08T11:00Z         10         8  80.0%       1.819      3.795       183.8
2026-12-08T12:00Z         10         7  70.0%       2.349      5.990       172.9
2026-12-08T13:00Z         12        10  83.3%       1.671      3.577       180.0
-----------------  ---------  --------  -----  ----------  ---------  ----------
TOTAL                     42        33  78.6%       1.806      4.540       174.8
```

### Toll-fraud scoring: `voicekit fraud`

Flags trunks whose call pattern looks like the classic compromised-extension premium-rate fraud:
a burst of calls to expensive destinations, at night, faster than people dial. It is a rule-based
heuristic, not a machine-learning model: three ratios, fixed weights, one threshold. The CDR schema
has no extension column, so scoring is per trunk only.

For each trunk (after the optional `--window` slice):

- `premium_share`: fraction of calls whose destination digits (non-digits stripped) start with a
  premium-rate prefix (default `1900, 449, 882, 883, 979, 0900, 0906, 0909`; override with
  `--premium-prefixes`).
- `out_of_hours_share`: fraction of calls started outside `--business-hours` (UTC, half-open
  `[START, END)`, default `8-20`).
- `rate_spike = min(1.0, max_dials_per_hour / 30)`, where `max_dials_per_hour` is the largest number
  of calls started in the same UTC clock hour.

```
score = 100 * (0.6 * premium_share + 0.3 * out_of_hours_share + 0.1 * rate_spike)   # 0-100, 1 dp
```

Exit `0` if every trunk is below `--threshold` (default `50`), `1` if at least one trunk is at or
above it, `2` on a bad CDR file or option. `--json` prints the same rows as JSON (exit code
unchanged). The sample file is daytime domestic traffic, so all three trunks score low:

```text
$ voicekit fraud --cdr sample/cdrs.csv; echo "exit $?"
TRUNK           CALLS  PREMIUM  OUT_OF_HOURS  MAX_PER_HOUR  PREMIUM_SHARE  OOH_SHARE  SCORE
--------------  -----  -------  ------------  ------------  -------------  ---------  -----
asterisk-local     14        0             0             4           0.0%       0.0%    1.3
carrier-east       14        0             0             4           0.0%       0.0%    1.3
carrier-west       14        0             0             4           0.0%       0.0%    1.3
exit 0
```

For comparison, a single trunk making 40 calls between 01:00 and 03:00 UTC, 35 of them to
`+1 900 …`, scores 89.2 (0.6 × 0.875 + 0.3 × 1.0 + 0.1 × 20/30) and exits `1`.

### 3. `voicekit serve`

Starts a threaded stdlib HTTP server exposing `/healthz` (always `200`), `/readyz` (`503` until the first probe round completes, `200` afterward), and `/metrics` in Prometheus text exposition format, while probing configured trunks in a background thread every `--probe-interval` seconds.

The Docker image ships `trunks.yaml.example` as its default `/app/trunks.yaml` so it starts with no arguments; mount your real `trunks.yaml` (gitignored, excluded from the build context) over `/app/trunks.yaml` at runtime.

```text
$ voicekit serve --config trunks.yaml.example --port 9199 &
$ curl -s localhost:9199/healthz
ok
$ curl -s localhost:9199/readyz
ready
$ curl -s localhost:9199/metrics | head -30
# HELP voicekit_trunk_up Trunk availability from last SIP OPTIONS probe.
# TYPE voicekit_trunk_up gauge
voicekit_trunk_up{trunk="asterisk-local"} 0
# HELP voicekit_asr_ratio Answer-seizure ratio over the CDR window (0 if no calls).
# TYPE voicekit_asr_ratio gauge
voicekit_asr_ratio{trunk="asterisk-local"} 0
# HELP voicekit_calls_attempted_total Total calls attempted per SIP trunk.
# TYPE voicekit_calls_attempted_total counter
voicekit_calls_attempted_total{trunk="asterisk-local"} 0
# HELP voicekit_probe_errors_total Total SIP OPTIONS probe errors by trunk and reason.
# TYPE voicekit_probe_errors_total counter
voicekit_probe_errors_total{trunk="asterisk-local",reason="unreachable"} 1
# HELP voicekit_pdd_seconds Post-dial delay distribution in seconds.
# TYPE voicekit_pdd_seconds histogram
# HELP voicekit_trunk_rtt_seconds SIP OPTIONS round-trip time in seconds.
# TYPE voicekit_trunk_rtt_seconds histogram
```

## Pipeline

One workflow, `.github/workflows/pipeline.yml`, five jobs:

1. **test** — every pull request and push: ruff, `pytest` with an 85% coverage gate.
2. **build** — pushes only: one image, `ghcr.io/batigozen/voicekit:<commit sha>`, with GHA layer cache.
   The SHA tag is immutable, so nothing downstream can silently get a different image.
3. **scan** — Trivy against the pushed *digest*, failing on fixable HIGH/CRITICAL, plus a CycloneDX
   SBOM kept as a build artifact.
4. **sign** — keyless cosign through the workflow's OIDC identity (no long-lived key), verified with
   `cosign verify` in the same run.
5. **promote** — `v*` tags only, and only after `build` and `sign` succeed: rewrites the voicekit pin in
   `voice-platform-config/overlays/dev/kustomization.yaml` and opens a PR there. Merging that PR is the
   deploy, because Argo CD syncs the overlay from `main`.

Every third-party action is pinned to a commit SHA; each job asks for the minimum `permissions:` it
needs. The promote job is the only one that needs a credential beyond `GITHUB_TOKEN`, because a
workflow's own token can only write to its own repository:

- Create a **fine-grained PAT** scoped to `batigozen/voice-platform-config` with `Contents: write` and
  `Pull requests: write`, nothing else.
- Store it in this repository as the secret `PROMOTE_TOKEN`
  (`Settings → Secrets and variables → Actions → New repository secret`).
- Then `git tag v0.2.0 && git push origin v0.2.0`. A missing secret fails the job in its first step with
  that instruction rather than a bare "Input required" from the checkout action.

The pin written to the overlay carries both `newTag` (readable) and `digest` (authoritative): kustomize
renders `ghcr.io/batigozen/voicekit:v0.2.0@sha256:…`, so a retagged image cannot change what the
cluster runs. `python -m voicekit.promote --dry-run` shows the diff without writing it.

## Metric contract

Metric names are frozen to keep dashboards and alert rules stable across releases.

| Metric | Type | Labels | Description |
| --- | --- | --- | --- |
| `voicekit_trunk_up` | `gauge` | `trunk` | `1` if last SIP `OPTIONS` returned `2xx`, else `0` |
| `voicekit_trunk_rtt_seconds` | `histogram` | `trunk` | SIP `OPTIONS` round-trip time (buckets `0.005` → `2` s) |
| `voicekit_asr_ratio` | `gauge` | `trunk` | Answered / attempted ratio over CDR window (`0` if no calls) |
| `voicekit_calls_attempted_total` | `counter` | `trunk` | Total calls attempted per trunk |
| `voicekit_pdd_seconds` | `histogram` | `trunk` | Post-dial delay distribution (buckets `0.05` → `10` s) |
| `voicekit_probe_errors_total` | `counter` | `trunk`, `reason` | Probe failures by fixed `reason` enum |

## Design decisions

- **Why stdlib SIP over UDP**: A full SIP stack (PJSIP, Sofia-SIP) pulls in native C build dependencies and complex dialog state machines that are unnecessary for stateless `OPTIONS` liveness checks. Hand-crafting the RFC 3261 `OPTIONS` datagram and parser on stdlib `socket` keeps the container under 150 MB, makes every wire byte inspectable during incident drills, and allows injecting a fake `transport` callable for deterministic, offline unit tests.
- **Why no third-party metrics library**: Six well-defined metric families take ~150 lines of thread-safe stdlib Python to render in Prometheus text exposition format (0.0.4). Avoiding an external client avoids accidental default process/GC metric noise, keeps the dependency tree down to `pyyaml`, and makes the metric contract explicit in one module.
- **Why a fixed `reason` enum**: Prometheus label cardinality must stay strictly bounded. Raw OS error strings or SIP reason phrases vary wildly across kernels and SBC vendors and can cause time-series explosions. Mapping every failure into the five-value `ProbeErrorReason` enum (`timeout`, `socket_error`, `bad_response`, `unreachable`, `config_error`) guarantees predictable cardinality and clean alert routing.

## Not done yet

- **SIP over TCP / TLS**: Only UDP transport is implemented in this first release; carrier interconnects requiring SIP-TLS and persistent TCP framing will follow in a later layer.
- **Real trunk authentication**: `401`/`407` Digest challenge-response handling and credential management are not yet implemented.
- **Kubernetes deployment**: manifests, Kustomize overlays, ServiceMonitors and the Argo CD Application
  live in the separate `voice-platform-config` repository; this repo only ships the image.
- **Chaos drills and the SIP attack lab**: layers 5 and 6 of the build plan — postmortems, fail2ban,
  toll-fraud scoring — do not exist yet, on either side.
