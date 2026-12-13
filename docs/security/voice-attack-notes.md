# SIP attack notes — attacking my own peer

**Scope:** `sip-peer` in the `voice` namespace of my own k3s lab, from a pod inside the same
cluster. Nothing outside my infrastructure was touched, and the only "attacker" is a Job I wrote.
**Dates:** 2026-12-13, 08:2x–08:4xZ. **Tooling:** `redcell/attack.py` (in `voice-platform-config`),
run as a Kubernetes Job in a `redcell` namespace, using only the Python standard library.

Why this exists: an SBC that answers SIP on the internet is attacked continuously by scanners.
Knowing what this stack gives away, what it costs to abuse it, and what evidence it leaves is the
difference between a lab and a service.

## Method

Three phases, each measured before and after remediation:

1. **Enumeration** — `OPTIONS` at 5060/5061/5080/8080 with five well-known scanner User-Agents
   (`friendly-scanner`, `sipvicious`, `sipcli`, `sipsak`, `pplsip`), recording status, `Server`
   header and RTT.
2. **Authentication abuse** — 12 `REGISTER` attempts with a small password list.
3. **Flood** — `INVITE` at 200 pps. Two client modes: synchronous (send one, wait for the reply)
   and asynchronous (send at a fixed 200 pps, count replies). Only the async mode is a fair test
   of a rate limiter — the sync one measures the client once the server stops answering.

## Findings

### F1 — No rate limiting on any request (high)

2000 `INVITE`s at 200 pps produced **2000 answers**, mean RTT **1.6 ms**, max 9.3 ms. The peer
does not slow down, throttle or drop anything; every packet costs a reply. On an internet-facing
socket that is both free CPU burn and a reflection surface — the attacker spoofs a victim's
address and the peer answers the victim.

### F2 — Nothing is logged (high, for operations)

The same 2000-request attack produced **zero log lines**. No source addresses, no User-Agents,
no timestamps. Any incident response would have started from nothing, and `fail2ban` — the plan's
original detection — is impossible on a service that writes no log to read.

### F3 — Version disclosure (low)

`Server: kamailio (6.0.1 (aarch64/linux))` on every reply. One `OPTIONS` from a scanner names the
product, the version and the architecture. That is the beginning of "which CVE applies to you".

### F4 — No authentication surface at all (informational)

12 `REGISTER` attempts returned `405 Method Not Allowed` with no challenge, because the peer
implements nothing but `OPTIONS`. The plan's "REGISTER brute force, then tune fail2ban" does not
apply to this component; the attack became a general flood instead. Worth stating plainly: the
absence of an exploit path here is a property of a 31-line config, not of a hardened one.

## Remediation (merged as `security(peer): rate-limit per source, log every request`)

Config-only, in `base/config/kamailio.cfg` — no image rebuild, so the change is reviewable in Git:

- `pike` at **32 requests per 2 s per source** (~16/s), checked before anything is answered.
  Normal traffic is far below it: voicekit probes once per 30 s per replica and the PostSync hook
  sends six probes over ~30 s.
- Blocked packets are **dropped silently**, not answered with 503: a reply is work, and an error
  advertises that a limit exists.
- One `WARN` line per blocked source (`src`, method, User-Agent), one `INFO` line per request.
- `server_header="Server: sip"`.

## Evidence after remediation

| Measurement | Before | After |
| --- | --- | --- |
| 400-packet flood at 200 pps | 400 answered (100 %) | **32 answered (8 %)**, 368 blocked |
| 2000-packet flood at 200 pps | 2000 answered (100 %) | **19 answered (0.95 %)** |
| Log lines from the flood | 0 | 1 per request, 1 per block |
| `Server` header | `kamailio (6.0.1 (aarch64/linux))` | `sip` |
| Normal monitoring | — | `voicekit_trunk_up 1`, PostSync hook passes |

The 32 answers are exactly the pike window; the rest never got a reply. Sample log line:

```
WARNING: <script>: pike-block src=10.42.0.87:51150 method=INVITE ua=[friendly-scanner]
```

## What the detection caught, and what it missed

**Caught:** every blocked packet, with source and User-Agent; normal probes unaffected; the flood
cannot be used to exhaust the peer's reply budget any more.

**Missed — and this is the honest part:** at the time of the drill, none of it reached
Prometheus, so the detection was forensic rather than operational. That has since been fixed, and
not the way this document first planned.

`xhttp_prom.so` is the obvious route and it does not work in this build: the module loads, but it
exports **no script functions** — `xhttp_prom_reply` and `xhttp_prom_dispatch` both fail to parse
(`unknown command, missing loadmodule?` while the module is demonstrably loaded). Its exports are
KEMI-only, which would mean dragging an interpreter module in behind it.

What shipped instead: `statsd.so` (which *does* export script functions) increments `pike_block`
for every refusal, a `prom/statsd-exporter` sidecar in the peer pod turns that into a Prometheus
counter on port 9102, a ServiceMonitor scrapes it, and `SipPeerRateLimiting` fires when the rate
stays above six refusals a minute for five minutes.

Proven end to end: a 5-minute flood at 50 pps was refused continuously and the alert went
**firing** with `rate(pike_block[5m]) = 40.2/s` in the `voice` namespace.

**Also missed:** the peer is still a stateless 405 machine with no TLS and no authentication. The
rate limit protects availability, not integrity. That is acceptable for a probe target inside a
cluster and unacceptable for anything reachable from the internet — which is exactly the line the
build plan draws ("the Asterisk trunk is a local test peer, not a real one").

## Next

- The toll-fraud piece from the plan: a scorer over CDR rows that flags a trunk whose
  premium-prefix share jumps, replayed from a synthetic 02:00 incident. **Shipped** as
  `voicekit fraud`; the 02:00 replay scores 92.5 and exits 1.
- Alert on *volume* as well as refusals: a slow scan that stays under the pike limit is invisible
  to both the limiter and this alert.

## Addendum — the defence took out the monitoring (same day)

Two hours after the fix above, `voicekit_trunk_up{trunk="sip-peer"}` went to 0 and stayed there.
The peer was healthy; the prober had 142 consecutive `reason=timeout` errors. The peer's log had
the answer:

```
WARNING: <script>: pike-block src=10.42.0.77:49954 method=OPTIONS ua=[<null>]
```

`10.42.0.77` is the voicekit pod. **The rate limit blocked the health check at a rate of one
request every thirty seconds** against a limit of sixteen per second. pike's IP tree is a
probabilistic structure with shared nodes, so a 200 pps flood from one pod (`10.42.0.87`) can
poison a neighbouring address' counter — and even without the collision, the design was wrong.

**The real mistake was not pike's tree.** A defence that rate-limits its own health probes
removes the signal that would report the problem, and the resulting `VoicekitTrunkDown` alert was
therefore *true and useless at the same time*: it described a fault the peer had created itself.
The alert worked; the system lied to it.

**Fix:** `OPTIONS` is answered before the limiter — one stateless reply, the cheapest request the
peer serves — and `INVITE`/`REGISTER` stay behind pike. Verified together, which is the part that
matters:

| Check | Result |
| --- | --- |
| 400-packet INVITE flood at 200 pps | 399 sent, **41 answered**, 358 blocked |
| Monitoring during that flood | `voicekit_trunk_up 1`, probes 1.8 ms |
| Monitoring before the fix | `voicekit_trunk_up 0`, 142 timeouts |

**Lesson for the write-up:** when adding throttling, test the monitoring path *while* attacking,
not just before and after. Two green measurements either side of a red one is how this survived
an hour of review.
