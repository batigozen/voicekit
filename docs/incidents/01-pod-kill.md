# Drill 1 — hard-kill the only replica

**2026-12-12, 19:52–19:53 CET (18:52Z).** Environment: dev overlay, `voicekit` 1 replica,
image `v0.2.0@sha256:8d5e6e40…`. Cluster: single-node k3s, Prometheus scraping at 30 s.

## Hypothesis

Killing the pod (`PodChaos`-style hard kill, no graceful SIGTERM) takes the service to zero
endpoints for a few seconds. Because the scrape-gap alert is 5 minutes, nothing fires — and
that is the correct behaviour, not a gap: an 18-second outage is not a page.

## Action

```
kubectl -n voice delete pod voicekit-54678d4d87-brcbr --grace-period=0 --force   # 18:52:33Z
```

`--grace-period=0 --force` is deliberate: a normal `delete` sends SIGTERM, lets the process
close cleanly and skips the failure mode being tested.

## Observation

| Time (Z) | What |
| --- | --- |
| 18:52:33 | pod force-killed |
| 18:52:34 | replacement `voicekit-54678d4d87-sqcxt` scheduled, not ready |
| 18:52:45 | container started, failing readiness |
| 18:52:51 | **Ready** — 18 s after the kill |

- `voicekit_trunk_up{trunk="sip-peer"}` was `1` again on the next scrape.
- `voicekit_trunk_rtt_seconds_count` restarted at `1`: the exporter started from nothing, it
  did not resume. A counter that kept climbing would have meant the old process survived.
- Restart count on the new pod is `0` — this was a deletion, not a crash.
- No alert fired. `VoicekitNotScraped` needs `up{job="voicekit"} == 0` for 5 minutes; the gap
  was 18 seconds. Had the replacement stuck in `Pending` (image pull, node pressure), the
  alert would have fired at the 5-minute mark with the runbook link.

## Recovery time

**18 seconds, no human action.** Detection: none. Recovery was faster than any page could have
been, which is the point — the deployment controller is the first responder.

## What I would change

1. **The real gap is the single replica.** Eighteen seconds of zero endpoints on a
   single-replica deployment is 100% of capacity. Prod runs two replicas for exactly this
   reason; dev keeps one so that failure is visible while drilling.
2. **Add a `PodDisruptionBudget`** (`minAvailable: 1`) to the base, so a *voluntary*
   disruption — node drain, upgrade — cannot take both prod replicas at once. Involuntary
   kills are not covered by a PDB, and saying that out loud is half the interview answer.
3. **Catch "no endpoints" faster than "no scrape".** `kube_endpoint_address_available{namespace="voice"} == 0`
   for 1m is a better early signal than waiting 5m for `up == 0`, because it fires while the
   replacement is still Pending.

## MTTR note

Detection time here is effectively infinite (no alert), so MTTR is `recovery only` = 18 s.
That is fine for a lab with one replica; it is not a policy. The availability panel should
annotate this drill so the number is not mistaken for a good MTTR.
