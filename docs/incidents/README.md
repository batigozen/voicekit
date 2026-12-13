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
| 2 | Memory limit below the working set | **done** — 20Mi survived, 12Mi OOM-looped, Degraded after 120 s | [02-memory-starvation.md](02-memory-starvation.md) |
| 3 | Node maintenance on one node | **done** — PDB refused the second eviction with a 429; drain hung | [03-node-drain.md](03-node-drain.md) |
| 4 | Release that is Ready but cannot reach the trunk | **done** — hook failed, alert fired, 13 min to restore | [04-bad-rollout.md](04-bad-rollout.md) |
| 5 | Config drift vs Argo self-heal | **done** — 16 s, no human | [05-config-drift.md](05-config-drift.md) |
| 6 | Dependency failure (peer down) | **done** — alert in 1 min 54 s | [06-dependency-failure.md](06-dependency-failure.md) |

All six are done. Three of them changed the platform rather than just describing it:

- **Drill 4** produced `retry.limit: 2` (five retries turned a two-minute detection into a
  thirteen-minute restore) and the Argo CD scrape + `ArgoAppDegraded`/`ArgoAppStuckOutOfSync`
  rules — before that, a wedged application was invisible.
- **Drill 2** measured the real memory floor (about 20 MB against a 128Mi limit) and produced
  `progressDeadlineSeconds: 120`: a rollout that can never become ready used to say
  `Progressing` for ten minutes.
- **Drill 3** showed the PDB refusing an eviction with a real 429, and a `drain --dry-run=server`
  hanging for five minutes on the single-node deadlock.

Open follow-ups the drills named: an alert on pods Pending for more than two minutes, and a
verified restore path for anything that cordons or suspends self-heal.
