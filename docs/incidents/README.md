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
| 4 | Bad rollout, `readyz` never passes | pending | — |
| 5 | Config drift vs Argo self-heal | **done** — 16 s, no human | [05-config-drift.md](05-config-drift.md) |
| 6 | Dependency failure (peer down) | pending | — |

Drills 2, 3, 4 and 6 each need a change they do not have yet: a memory limit worth starving, a
second node (or an honest single-node admission), the PostSync probe that classifies a bad
rollout, and a peer that can be stopped without taking the exporter with it.
