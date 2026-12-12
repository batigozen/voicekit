# Drill 6 — the dependency disappears

**2026-12-12, 20:37–20:41 CET (19:37–19:41Z).** Dev overlay. The peer is stopped, not the
configuration changed — drill 4 broke the map, this one removes the destination.

## Hypothesis

With `sip-peer` gone, `voicekit_trunk_up` goes to 0 and `VoicekitTrunkDown` fires two minutes
later, with no false positives from the other four rules. Recovery is a scale-up, and the alert
resolves on its own.

**A precondition that is itself a finding:** a self-healing cluster undoes a manual fault. A
`kubectl scale` on `sip-peer` is reverted by Argo in about 16 seconds (drill 5), so the fault
has to be injected with auto-sync suspended — or through Git. This drill suspends
`spec.syncPolicy.automated`, which is the honest way to break a GitOps cluster on purpose.

## Action

```
kubectl -n argocd patch app voice-platform --type json \
  -p '[{"op":"remove","path":"/spec/syncPolicy/automated"}]'    # 19:37:26Z
kubectl -n voice scale deploy/sip-peer --replicas=0
```

## Observation

| Time (Z) | What |
| --- | --- |
| 19:37:26 | peer scaled to 0, auto-sync suspended |
| ~19:38 | `voicekit_trunk_up{trunk="sip-peer"} 0` |
| 19:39:20 | **`VoicekitTrunkDown` firing** — 1 min 54 s after the peer went away |
| 19:39 | other four rules stayed `inactive` (ASR is guarded on real traffic; the exporter is still scraped; no restarts) |
| 19:40:42 | peer scaled back to 1, pod `Ready` in ~15 s |
| ~19:41 | `trunk_up 1`, alert resolved; auto-sync restored |

Detection: **1 min 54 s**, which is the `for: 2m` doing exactly what it says. Recovery: **3 min
16 s** wall clock, of which the actual restore was 15 seconds — the rest was me writing the
timestamps down.

## What the alert did and did not say

`VoicekitTrunkDown` says the trunk is unhealthy. It does not say *which half* broke:
`kube_deployment_status_replicas_available{deployment="sip-peer"} == 0` would have said "the
peer is gone" in fifteen seconds, independently of the probe. Today the only way to tell "peer
down" from "network broken" from "wrong host" is to read the probe's `reason` label and then go
look. That is a runbook step, not a detection.

## What I would change

1. **Add the dependency alert**, not instead of the trunk alert but before it: the peer's
   replicas going to zero is a leading indicator for the trunk alert by up to two minutes.
2. **Script the suspension.** Drills 2, 3 and 6 all need "stop self-heal, inject, restore,
   re-enable self-heal". Doing that by hand at 20:40 is how a lab ends up with auto-sync off for
   a week — the restore step should be a single command that is hard to forget, not a thing I
   promise to remember.
