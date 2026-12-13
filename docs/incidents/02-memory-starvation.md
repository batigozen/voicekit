# Drill 2 — the memory limit below the working set

**2026-12-13, 08:41–09:00 CET (07:41–08:00Z).** Dev overlay. The first drill where the container
dies on its own rather than being killed by a human.

## Hypothesis

Drop the memory limit under the working set and the container gets OOM-killed, restarts, and ends
in `CrashLoopBackOff`; `VoicekitRestartLoop` fires on the first restart. The interesting question
is not whether it dies — it is how long the platform takes to *say* "this deploy is broken".

## Action

Two attempts, because the first one measured something better than a guess:

| Time (Z) | Change | Result |
| --- | --- | --- |
| 07:41:25 | `memory: 20Mi`, `requests: 16Mi` (PR #26) | **survived** — 0 restarts, hook passed |
| 07:43:18 | `memory: 12Mi`, `requests: 8Mi` (PR #27) | OOM-killed, exit 137, `CrashLoopBackOff` |

The 20Mi run is the useful measurement: the process's cgroup usage sits at about **20.2 MB**, so
the 128Mi limit it shipped with was roughly six times the requirement. But a limit that *just*
fits is not a limit, so the drill continued at 12Mi.

## Observation

| Time (Z) | What |
| --- | --- |
| 07:43:18 | 12Mi merged; new ReplicaSet starts |
| ~07:43:40 | first `OOMKilled`, exit 137 |
| 07:43:50 | **`VoicekitNotScraped` firing** — no Ready endpoint left |
| 07:44:50 | **`VoicekitRestartLoop` firing** — first restart, `for: 0m` |
| 07:44–07:59 | 6 restarts, `CrashLoopBackOff`, backoff to 5 min |
| 07:47:20 | `progressDeadlineSeconds: 120` merged (see below) |
| ~07:51 | Deployment `Progressing=False/ProgressDeadlineExceeded`, Argo health **Degraded** |
| ~07:56 | **`ArgoAppDegraded` firing** |
| 07:59:18 | revert merged |
| 08:00 | new pod Ready, hook passes (200, 191 ms), health Healthy |

## The finding that was not the drill

Until 07:47 the Deployment reported **`Progressing`** and nothing else. `progressDeadlineSeconds`
defaults to 600 seconds, so a rollout whose pods are OOM-looping looks exactly like a slow but
healthy rollout for ten minutes — Argo will not say `Degraded`, and no alert built on Argo's
health can fire. A restart alert existed; a "this deploy is never going to work" signal did not.

Fixed during the drill: `progressDeadlineSeconds: 120` (a normal roll here takes ~20 s) and
`ArgoAppDegraded` `for: 2m`. After that the app reached Degraded 120 seconds after the rollout
started failing, and the alert fired two minutes later.

## What I would change

- **The limit is still 128Mi, deliberately.** The synthetic floor is 20 MB, but ASR/CDR parsing
  has never run in this cluster; right-sizing to 48Mi on the strength of an idle workload would be
  a guess wearing a lab coat. The measurement is recorded here for when there is real traffic.
- **`VoicekitRestartLoop` keeps firing for 15 minutes after the last restart** (`increase(...[15m])`
  `> 0`). That is defensible for a restarted container and annoying after a fixed one; a
  `for: 0m` on a window is a timestamp, not a duration.
- **`requests: 64Mi` against a 128Mi limit is fine, but requests should track the real working
  set.** Scheduling does not care today on a single fat node; it will on a real cluster.
