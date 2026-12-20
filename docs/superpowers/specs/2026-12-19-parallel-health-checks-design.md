# Parallel Health Checks — Design

Date: 2026-12-19
Branch: `fix/health-updater-resilience` (amends the 0.6.0 work from
`2026-12-19-health-updater-resilience-design.md`, unreleased)

## Problem

Real-world testing showed health checks run sequentially, one roller per ~60s,
despite each roller having its own `health_updater` task. Root cause (code
trace): `get_health`'s skip gate (`if self.hub.command_lock.locked(): return
SKIPPED`) treats "another health check's send is in flight" as "a user command
is in flight". When updaters wake together, the first one takes the wire lock;
the rest see it locked, return `SKIPPED` (DEBUG-logged, invisible) and retry in
60s. Exactly one roller is checked per round; N rollers take N×60s per sweep.

## Protocol model (user-confirmed)

- **One unacked command at a time.** A command must wait for its ack (empty
  message) or its ack timeout before the next may send. This serialization is
  protocol-mandated and accepted for all commands — health checks and blind
  operations alike.
- **Commands need not wait for a data response.** Responses (roller health,
  position, …) arrive asynchronously and correlate by message type/id
  (`response_rollerhealth` carries `roller_id`). After the ack, the sender is
  free to send the next command while earlier responses are still outstanding.

Therefore health checks should **pipeline through the ack** — serialized only
for one ack window each (milliseconds on a healthy hub) — and wait for their
data responses **concurrently**, outside the pipeline.

## Changes

1. **Delete the skip gate** in `Roller.get_health` (roller.py, the
   `command_lock.locked()` check). It is the storm source and is unnecessary
   under the protocol: a health check never holds the wire beyond its ack.
2. **`HealthStatus` loses `SKIPPED`** — members become `OK`, `NO_RESPONSE`,
   `FAILED`. Nothing produces `SKIPPED` after (1). The branch is unpushed and
   0.6.0 unreleased, so amend the CHANGELOG `[0.6.0]` entry in place instead of
   deprecating.
3. **`health_updater`** loses the `SKIPPED` branch and the `HEALTH_SKIP_RETRY`
   constant. Healthy interval (3600s) and failure backoff (30s→1h cap) unchanged.
4. **Document the invariant** in `send_command`'s docstring: one unacked
   command at a time; callers wait only for the ack; data responses arrive
   asynchronously and correlate by message type/id.
5. **CHANGELOG `[0.6.0]`** amended: `HealthStatus` lists
   `OK`/`NO_RESPONSE`/`FAILED`; note health checks run concurrently per roller.

## Testing

- Delete `test_get_health_skipped` and `test_skip_cadence`.
- Add a parallelism test: two rollers on one hub, both `get_health()` awaited
  concurrently via `asyncio.gather` against a stub transport with a barrier —
  the send handler **delays each ack ~20ms** (so the wire lock is provably held
  while the sibling check runs) and withholds both `response_rollerhealth`
  emissions until **both** sends have been received. Assert both return `OK`
  and both sends were observed. Under the old skip behavior the second check
  sees the lock held, returns `SKIPPED`, the barrier never completes, and the
  test times out — so the test fails before the fix and passes after.
- Existing tests (backoff progression, reset-on-OK, cancellation, two-cycle
  protocol, OSError recovery, ack/handshake bounds) stay green.

## Error handling (unchanged)

`FAILED` when the send raises; `NO_RESPONSE` when no data response arrives
within `HEALTH_RESPONSE_TIMEOUT` (30s); `OK` otherwise. Backoff policy per the
original design. Against a silent hub, queued commands each wait one ack
timeout (health 2s; blind ops 3s×retries) — protocol-mandated, identical to
blind-vs-blind contention.

## Side effects

Closes two deferred review minors: the `SKIPPED` TOCTOU advisory, and
skip-path cross-talk. The deferred stale-ack race minor is unchanged and stays
deferred.

## Delivery

One small commit series on `fix/health-updater-resilience` (branch is under
real-world test, unpushed; 0.6.0 not yet released).
