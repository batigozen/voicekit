# Drill 4 — a release that is Ready but cannot reach the trunk

**2026-12-12, 20:17–20:37 CET (19:17–19:37Z).** Dev overlay. The first drill that tests the
PostSync probe rather than the deployment controller.

## Hypothesis

A bad release does not always crash. The dangerous version is the one that starts, passes its
readiness probe and serves metrics — while being functionally blind. If Argo runs the probe as
a `PostSync` hook, that release should fail its own sync and nobody has to notice a flat graph.

## Action

One line, in `voice-platform-config`:

```diff
-    host: sip-peer
+    host: sip-peer.invalid     # PR #22, merged 19:17:26Z
```

`voicekit`'s readiness probe checks the HTTP server, not the trunk, so the pods stay `Ready`
with the trunk unreachable. That is the failure mode being tested.

## Observation

| Time (Z) | What |
| --- | --- |
| 19:17:26 | bad config merged to `main` |
| 19:20:40 | Argo noticed — ~3 min, the git cache TTL, not the 60 s reconcile |
| ~19:21 | pods rolled, `Ready` in about 20 s; exporter serving `trunk_up 0` |
| 19:21:49 | hook attempt 6 fails: `unreachable: [Errno -2] Name or service not known` |
| 19:22 | hook Job **Failed** — `no healthy answer after 6 attempts` |
| 19:22 | sync: `one or more synchronization tasks completed unsuccessfully` |
| ~19:23 | **`VoicekitTrunkDown` firing** (2 min after `trunk_up` hit 0) |
| 19:24:05 | revert merged |
| 19:33 | Argo picks the revert up, but the app is wedged on the old operation |
| 19:37 | sync **Succeeded**, hook passes, pod rolled, trunk back to 200 |

Detection took about two minutes and did not need a human. Recovery took **thirteen minutes**,
and almost none of it was the application's fault — see below.

## What went wrong after the failure

The hook did its job and then Argo made things worse:

1. `syncPolicy.retry.limit: 5` with backoff up to 3 minutes re-ran the whole sync five times.
   Every retry re-applied the same broken revision and created another failing hook Job. A
   probe that has failed six times with a DNS error will not pass on attempt four.
2. The application sat in `operationState.phase: Running` with its retries exhausted, so the
   revert could not sync: Argo was still "busy" with the old operation. Removing the
   `operation` field did not cancel it, and `--subresource=status` patches do not work on this
   Application CRD.
3. It cleared only when the retry loop ended and a fresh sync ran against the new revision.

## What I would change

- **`retry.limit: 2`, `maxDuration: 1m`.** Five retries over 13 minutes turns a two-minute
  detection into a quarter-hour incident, and the retries cannot succeed.
- **Alert on Argo, not only on the trunk.** Nothing told me the app was stuck: the trunk alert
  was about the symptom, and `operationState` is not scraped. Exporting Argo CD's own metrics
  and alerting on `argocd_app_info{sync_status="OutOfSync"}` for 5 minutes would have caught the
  wedge in the first two minutes.
- **Know the cancel path.** `argocd app terminate-op` is the tool; it was not installed here,
  and the kubectl fallback did not work. That is a gap in the runbook, not a mystery.

## The point worth keeping

The hook is what made this a *classified* failure rather than a mystery: the sync says Failed,
the hook's log says exactly which trunk and which error, and the alert identifies the trunk in
two minutes. Everything after that was tooling ergonomics.
