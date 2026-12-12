# Incidents — six drills, run on purpose

Layer 5 of the build plan. Each entry follows the same shape: hypothesis → action →
observation with real timestamps → recovery time → what I would change. Written the same day
the drill ran, from Prometheus and `kubectl` output, not from memory.

Measurement notes, so the numbers can be read honestly:

- Prometheus scrapes every 30 s, so any "time to recover" below 30 s is confirmed by `kubectl`
  timestamps, not by a graph point.
- Drills run against the **dev** overlay (one replica, `voice` namespace) unless stated
  otherwise, because that is where failure is visible. Prod (`voice-prod`, two replicas) is
  the thing that is supposed to hold.
- Times are CET (UTC+1) with the UTC stamp in the table, because the cluster logs in UTC and
  the person reading this does not.

| # | Drill | Status | Postmortem |
| --- | --- | --- | --- |
| 1 | Hard-kill the only replica | **done** — 18 s, no alert | [01-pod-kill.md](01-pod-kill.md) |
| 2 | Memory limit below the working set | pending | — |
| 3 | Node drain | pending | — |
| 4 | Release that is Ready but cannot reach the trunk | **done** — hook failed, alert fired, 13 min to restore | [04-bad-rollout.md](04-bad-rollout.md) |
| 5 | Config drift vs Argo self-heal | **done** — 16 s, no human | [05-config-drift.md](05-config-drift.md) |
| 6 | Dependency failure (peer down) | **done** — alert in 1 min 54 s | [06-dependency-failure.md](06-dependency-failure.md) |

Drills 2 and 3 remain: a memory limit worth starving (the current 128Mi is above the working
set, so it needs a deliberate squeeze), and a node drain on a cluster that has exactly one node —
which is a drill about admission, not about failover.

Drill 4 also produced two fixes worth doing: `retry.limit: 5` turned a two-minute detection into
a thirteen-minute restore, and nothing alerts on Argo's own sync status, so a wedged application
is invisible until someone looks.
