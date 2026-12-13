# Drill 3 — node maintenance on a cluster with one node

**2026-12-13, 09:02–09:10 CET (08:02–08:10Z).** Prod namespace, because that is where the PDB is.

## Hypothesis

`kubectl drain` is the operation every Kubernetes tutorial treats as routine. On a single-node
cluster it is not routine: the node is the whole cluster, and a PDB that guarantees one available
replica is a promise the scheduler cannot keep when there is nowhere to put the replacement.
The drill tests the *admission* behaviour rather than pretending to test failover.

## Action

The drain was not run for real — that would have taken Argo CD, Prometheus and every workload
down at once. Instead the node was cordoned and the eviction API was called directly, which is
exactly what `drain` does pod by pod:

```
kubectl cordon k3s-lab-vnic                                    # 08:02:10Z
POST /api/v1/namespaces/voice-prod/pods/<A>/eviction            # 08:02:34Z  → 201 Success
POST /api/v1/namespaces/voice-prod/pods/<B>/eviction            # 08:02:38Z  → 429
```

## Observation

| Time (Z) | What |
| --- | --- |
| 08:02:10 | node cordoned (`Ready,SchedulingDisabled`) |
| 08:02:34 | evict prod replica A → **201 Success**; PDB `disruptionsAllowed` 1 → 0, `currentHealthy` 2 → 1 |
| 08:02:38 | evict prod replica B → **429 TooManyRequests: cannot evict pod as it would violate the pod's disruption budget** |
| 08:02:39 | replacement pod `Pending` — the node is cordoned, so nothing can schedule |
| 08:03–08:08 | `kubectl drain --dry-run=server` **hung for the full five minutes** and was killed by the command timeout |
| 08:09 | uncordoned by hand (the drain never got that far) |
| 08:10 | both replicas Ready, PDB `disruptionsAllowed` back to 1, app Healthy |

## What this actually proves

1. **The PDB works.** The second eviction was refused with a real 429, not a warning. A drain
   would have stalled at exactly the same point.
2. **On one node the PDB and the scheduler deadlock.** The replacement cannot be scheduled, so
   `currentHealthy` cannot recover, so `disruptionsAllowed` stays 0, so the drain never proceeds.
   The five-minute dry-run hang is that deadlock, live.
3. **`--dry-run=server` on `drain` still evaluates evictions**, which is why it hung instead of
   printing a plan. A dry run that behaves like the real thing is useful right up until it blocks
   your terminal for five minutes.

## What I would change

- **A single-node cluster needs `--disable-eviction` or a documented "this is a reboot, not a
  drain"** in the runbook. Right now the honest sentence is: draining the only node is a full
  outage, and the PDB cannot save a workload that has nowhere to reschedule.
- **The replacement going `Pending` should alert.** A pod Pending for more than two minutes on a
  cluster with spare capacity is a bug; on a single node it is a maintenance signal. Neither is
  currently watched.
- **Cordoning should be a script with a restore step**, for the same reason drill 6 needs one: a
  maintenance action that has to be undone by memory is a future incident. This drill left the
  node cordoned for seven minutes because the command that was supposed to uncordon it never ran.
