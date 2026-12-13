# Changelog

All notable changes to `voicekit`. The metric names and CLI exit codes are part of the public
contract and will not change without a major version.

## [Unreleased]

### Added

- **A smoke test in the build job**: the built image is started, `/healthz` must answer within
  30 s and `/metrics` must expose a `voicekit_trunk_up` line, or the job fails. Since `promote`
  needs `build`, a container that cannot start never becomes a pin PR. `/healthz` rather than
  `/readyz` on purpose — readiness is false until the first probe round, which would make a
  perfectly good image fail a five-second check.

- `voicekit fraud` / `voicekit.fraud` — a rule-based toll-fraud scorer (a heuristic, not a model)
  over the existing CDR CSV. Per trunk, it combines premium-rate destination share,
  out-of-business-hours share and peak calls per UTC clock hour into a 0–100 score
  (`0.6 / 0.3 / 0.1` weights). It exits `1` when any trunk reaches `--threshold` (default 50), so
  the 02:00 burst to premium numbers from a compromised extension gets a non-zero exit instead of
  only showing up on the invoice. `--window`, `--business-hours`, `--premium-prefixes` and `--json`
  are supported. Scoring is per trunk only, because the CDR has no extension column.

- `docs/security/voice-attack-notes.md` — Layer 6: the peer attacked from a pod in the cluster
  (enumeration, 12 REGISTER attempts, 2000 INVITEs at 200 pps), the measurements that came out,
  and the pike-based remediation that cut answered flood traffic from 100 % to under 1 % while
  writing a log line per block.
- `docs/incidents/` — four of the six Layer 5 drills now: 1 (hard kill), 4 (a release that is
  Ready but cannot reach the trunk — hook failed, alert fired, and Argo's retry policy turned two
  minutes of detection into thirteen of restore), 5 (config drift) and 6 (the peer disappears).
  Drill 1 (hard-kill the only replica: 18 s to ready, no alert
  fired and none should have) and drill 5 (config drift: reverted by Argo in 16 s, plus what
  self-heal does *not* cover). Written from the timestamps, not from memory.

## [0.2.0] - 2026-12-12

### Added

- `promote` pipeline job, `v*` tags only, and only after `build` and `sign` succeed: it rewrites the
  voicekit pin in `voice-platform-config/overlays/dev/kustomization.yaml` and opens a PR there, so a
  release becomes a reviewable one-line diff instead of a hand edit. The pin carries `newTag` for humans
  and `digest` for Argo (kustomize renders `repo:tag@sha256:…`), and re-running the same tag is a no-op.
- `voicekit.promote` — the surgical overlay rewriter behind that job: it touches only the
  `images:` block for the named image, keeps comments and sibling pins, preserves CRLF, re-parses what
  it wrote and refuses to move a tag while an old digest stays behind. 24 tests, `--dry-run` prints the
  diff.
- `pipeline` workflow: `test` (ruff + pytest with an 85% coverage gate), `build` (one image pushed to
  GHCR tagged with the commit SHA), `scan` (Trivy gate on fixable HIGH/CRITICAL, CycloneDX SBOM as an
  artifact) and `sign` (keyless cosign via the workflow's OIDC identity, verified in the same run).
- Every third-party action is pinned to a commit SHA.
- Dependabot for pip, Docker and GitHub Actions, so the base image (and therefore the Trivy gate)
  stays current.

### Changed

- Only `main` and `v*` tags publish and sign an image; a pull request builds the image locally and
  scans that, so reviewing a change never creates a GHCR version (and Dependabot branches do not
  spray images into the registry).
- The base image is pinned by digest; Dependabot proposes digest bumps rather than Python version
  jumps.

### Fixed

- The image now upgrades its Debian packages at build time: the first pipeline run failed the Trivy
  gate on real, fixable CVEs in the `python:3.12-slim` base (OpenSSL 3.5.9, libzstd1).
- The standalone `CI` workflow is folded into `pipeline`.
- Build and scan are one job: a second runner cannot see the first runner's docker daemon, so a
  pull request's locally-built image has to be scanned where it was built.

## [0.1.0] - 2026-12-08

### Added

- `voicekit probe` — RFC 3261 `OPTIONS` over UDP on stdlib sockets; 1xx replies are skipped until a
  final response or the deadline; a valid 3xx–6xx answer means "reachable but unhealthy" rather than a
  probe error; the request advertises the real bound source address.
- `voicekit report` — per-trunk and UTC-hourly ASR, mean/p95 PDD and mean talk duration from a CDR CSV;
  malformed input exits 2 with one line naming the row.
- `voicekit serve` — `/healthz`, `/readyz` (tracks the prober thread and its last completed round) and
  `/metrics` with the six frozen metric families.
- Trunk host validation (ASCII hostname / IPv4 / bracketed IPv6) so a bad config is a clean exit 2, not
  a traceback.
- Dockerfile (`python:3.12-slim`, uid 10001, HEALTHCHECK on `/readyz`) and a test suite of 92 tests at
  93.5% coverage that never touches the network.

### Fixed

- Review findings: uncaught `UnicodeEncodeError` on non-ASCII hosts, provisional responses counted as
  failures, `bad_response` masking real 403/503 rejections, one-way-latched readiness, CDR metrics
  double-counted on re-ingest, RTT histogram polluted by failed probes.
