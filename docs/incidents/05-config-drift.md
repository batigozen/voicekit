# Drill 5 — config drift and what self-heal actually covers

**2026-12-12, 19:52 CET (18:52Z).** Environment: dev overlay, Argo CD application
`voice-platform` with `automated: {prune: true, selfHeal: true}`.

## Hypothesis

A hand-edit on the cluster is reverted without human action, and faster than the 3-minute
poll interval — Argo watches resources, it does not only poll Git.

## Action

```
kubectl -n voice scale deploy/voicekit --replicas=5    # 18:52:11Z
```

Five replicas when Git says one is the classic drift: a person debugging by hand, a script
that "just needs a bit more", a `kubectl edit` someone forgot.

## Observation

| Time (Z) | What |
| --- | --- |
| 18:52:11 | `spec.replicas` set to 5 by hand |
| 18:52:12 | still 5 |
| 18:52:27 | **back to 1** — 16 s after the edit |

- Reverted in 16 s, well inside the 3-minute poll: Argo CD's resource watch triggered the
  reconciliation.
- No pods were ever scheduled at the new count — the change was undone before the ReplicaSet
  acted on it, so the drill cost nothing.
- The Application stayed `Synced`/`Healthy` throughout; drift never became `OutOfSync` for
  long enough to screenshot.

## Recovery time

**16 seconds, no human action.**

## What self-heal does *not* cover

Worth writing down, because "Argo fixes drift" gets said too broadly:

- **Objects the Application does not manage.** A `kubectl run` pod in `voice` is invisible to
  this app: it is not in Git, so it is neither pruned nor reverted. Prune only removes objects
  that *used to be* in Git.
- **Fields inside a generated object.** `voicekit-trunks` and `sip-peer-config` are
  `configMapGenerator` outputs with a content hash in the name. Editing the live ConfigMap is
  reverted, but the object also disappears on the next render because the hash changes — the
  fix is a new object, not a patch of the old one.
- **Data.** A PVC's contents are not versioned. Nothing here protects the Prometheus volume.

## What I would change

Nothing about Argo — 16 seconds is the tool working. The change belongs in process: drilling
the *unmanaged* case (create a pod that Git has never heard of, watch it survive) is worth
doing once, because it is the failure mode a `selfHeal: true` configuration quietly teaches
people to expect protection from.
