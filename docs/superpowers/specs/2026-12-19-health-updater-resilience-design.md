# Health Updater Resilience — Design

Date: 2026-12-19
Replaces: PR #21 (`adamcousins:fix/health-check-timeouts`)
Fixes: Issue #20 — `health_updater` task dies permanently when hub goes offline

## Context

Issue #20 reports that `health_updater` in `aiopulse/roller.py` exits permanently
when `get_health()` raises `OSError` or `NotRunningException` (hub briefly
offline), after which battery state never updates until Home Assistant restarts.
PR #21 proposed a retry wrapper plus a rework of the health-lock handshake. A
code review of PR #21 found:

1. The lock-handshake rework deadlocks `health_updater` after its first poll
   (`asyncio.Lock` used as a response signal is non-reentrant; the response path
   always leaves the lock free, so the "did the hub respond?" check can never
   time out and the next `acquire()` blocks forever).
2. `send_healthcheck` leaks `health_lock` when `send_command` raises — the
   exact issue #20 scenario deadlocks on the first retry.
3. The new tests mock the entire lock protocol and pass over the deadlock.
4. Pre-existing hazards likely explain the reporter's unresolved lockup:
   unbounded `handshake.wait()`, `command_lock` leak on send failure, unbounded
   TCP `create_connection`.

This design fixes the health protocol and, in a deliberate full resilience pass,
the adjacent pre-existing hazards. It follows the direction already set in
`2026-08-01-codebase-modernization-design.md` §2.3 (event-based health
signalling).

## Goals

- `health_updater` survives transient hub disconnects and retries with backoff.
- Response signalling uses events, not lock release, and is exactly correlated.
- No lock is ever leaked on an exception path; no await in the send path is
  unbounded.
- Tests exercise real protocol code with real events and stubbed transport.

## Non-goals

- Rewriting hub.py's message router with sequence-correlated futures (the empty
  command ack carries no sequence, so correlation is impossible for acks).
- Fixing the flaky `test_discover_with_hub` timing race (pre-existing, separate).
- UDP discovery/broadcast paths (already bounded).

## Design

### 1. Response signalling — locks become mutexes only

Three lock-as-event handshakes are replaced by events:

**Roller health** (exact correlation: `response_rollerhealth` carries `roller_id`):

- `Roller.health_lock: asyncio.Lock` → `Roller._health_event: asyncio.Event`.
- `health_updated()` sets `_health_event` (no try/except needed).
- `get_health()` owns the full request/response cycle and returns a
  `HealthStatus` enum (`OK`, `NO_RESPONSE`, `FAILED`, `SKIPPED`), defined as a
  module-level `enum.Enum` in `aiopulse/roller.py`:
  1. If a user command is in flight (`hub.command_lock.locked()`), return
     `SKIPPED` without sending (health is low priority; hub is evidently alive).
  2. `_health_event.clear()`.
  3. `await hub.send_command(GET_HEALTH, ...)` — `OSError`,
     `NotRunningException`, `NotConnectedException` map to `FAILED`.
  4. `await asyncio.wait_for(_health_event.wait(), timeout=30)` — `TimeoutError`
     maps to `NO_RESPONSE`.
  5. Otherwise `OK`.
- `Hub.send_healthcheck` and `Hub.health_lock` are deleted. The hub only routes
  `response_rollerhealth` → `rollers[roller_id].health_updated()`
  (`notify_callback()` kept). The trailing `health_lock.release()` in
  `response_rollerhealth` is deleted.

**Command ack** (serialized by `command_lock`, so one shared event is safe):

- `Hub._ack_event: asyncio.Event`, set by the empty-message path in
  `rec_message` (hub.py:624-626).
- `send_command` restructure:
  `await asyncio.wait_for(self.handshake.wait(), timeout=30)` (raises
  `TimeoutError`) → build buffer → `async with self.command_lock:` (true mutex)
  → `_ack_event.clear()` → `protocol.send(buffer)` → retry loop:
  `await asyncio.wait_for(_ack_event.wait(), timeout)` with the existing
  `retries=3, timeout=3.0` policy, then log and return (timeouts stay
  non-raising for user commands, preserving current HA-facing behavior).

**Residual race (accepted, documented):** an empty ack cannot be correlated to a
command, so a very late ack could trip the next request's cleared event.
Commands are serialized and acks arrive in milliseconds; the window is
negligible. The health response path is immune (exact `roller_id` correlation).

### 2. `health_updater` policy

Flat loop; `get_health()` never raises except `CancelledError`:

```python
HEALTH_INTERVAL = 3600       # healthy cadence
HEALTH_RETRY_MIN = 30        # first backoff step
HEALTH_RETRY_MAX = 3600      # backoff cap
HEALTH_SKIP_RETRY = 60       # SKIPPED — neither success nor failure

async def health_updater(self) -> None:
    consecutive_failures = 0
    try:
        while True:
            status = await self.get_health()
            if status is HealthStatus.OK:
                consecutive_failures = 0
                delay = HEALTH_INTERVAL
            elif status is HealthStatus.SKIPPED:
                delay = HEALTH_SKIP_RETRY
            else:  # NO_RESPONSE or FAILED
                consecutive_failures += 1
                delay = min(HEALTH_RETRY_MIN * 2 ** (consecutive_failures - 1),
                            HEALTH_RETRY_MAX)
            await asyncio.sleep(delay)
    finally:
        _LOGGER.info(f"{self.hub.host}:{self.name}: health updater stopped")
```

- **Cancellation:** `CancelledError` propagates; the `finally` logs "stopped".
  The old swallow-into-`running = False` broke `task.cancel()` semantics used by
  `__del__` (roller.py:44-46). Tests assert the task ends *cancelled*.
- **Cadence:** 30s → 60s → 120s … capped at 1h; reset on any `OK`.
- **`SKIPPED` is not failure:** retry in 60s without backoff growth.

**Logging (explicit user requirement):** every health-path message identifies
which health check it refers to, using the codebase's `host:name` convention.
`get_health()` logs the outcome (it owns error mapping); `health_updater` logs
only the chosen backoff at debug level:

- `get_health()` on no response (warning):
  `f"{self.hub.host}:{self.name}: health check timed out, no response for roller {self.id}"`
- `get_health()` on failure (warning):
  `f"{self.hub.host}:{self.name}: health check failed for roller {self.id}: {inst}"`
- `get_health()` on skip (debug):
  `f"{self.hub.host}:{self.name}: health check skipped for roller {self.id}, command in flight"`
- `health_updater()` backoff (debug):
  `f"{self.hub.host}:{self.name}: next health check in {delay}s (attempt {n})"`

This replaces the identity-less `"Health-check timed out."` in the deleted
`send_healthcheck`.

### 3. Resilience pass

1. **`handshake.wait()` bounded** (hub.py:716): `send_command` wraps it in
   `asyncio.wait_for(..., timeout=30)` and raises `TimeoutError`. Behavior
   change: `move_to`/`move_up`/… can now raise instead of hanging forever —
   intentional.
2. **`command_lock` leak** (hub.py:725-742): fixed structurally by
   `async with self.command_lock`. A `protocol.send` raise exits with the lock
   free.
3. **TCP connect bounded** (transport.py:195): `do_connection` wraps
   `loop.create_connection` in `asyncio.wait_for(..., timeout=15)` so `run()`'s
   5s reconnect loop cannot stall for the full TCP timeout. UDP paths untouched.
4. **Dead state removed:** `Hub.health_lock` (hub.py:43) deleted. Verified the
   only caller of `send_healthcheck` is `roller.get_health`.

### 4. API changes

- `Hub.send_healthcheck(...)` removed (in-repo only caller updated).
- `Roller.health_lock` / `Hub.health_lock` removed.
- `Roller.get_health()` return type changes from `None` to `HealthStatus`.
- `send_command` can raise `TimeoutError` from `handshake.wait()`.
- CHANGELOG entry; version bump via existing bumpver flow (minor: 0.5.x → 0.6.0
  given the small public-API removals).

## Testing

Real `asyncio.Event`/`Lock` objects and real protocol code; only the transport
is stubbed.

Integration-style (would have caught every PR #21 Critical):

1. Two consecutive healthy polls — stub answers `GET_HEALTH` with a
   `response_rollerhealth` frame + empty ack; assert two full `get_health()`
   cycles complete and `_health_event` is free between them.
2. `send_command` raises then recovers — stub raises `OSError` once then
   succeeds; assert `FAILED` → retry proceeds and `command_lock` is free after
   the raise.
3. No response → `NO_RESPONSE` within the 30s window (patched clock) and
   `health_updater` schedules the exponential delay.
4. Skip policy — hold `command_lock`, assert `SKIPPED` and no send.

Unit:

5. `send_command` ack cycle (stubbed empty ack); timeout → retries → warning;
   raises leave `command_lock` free.
6. `handshake.wait()` timeout raises `TimeoutError`.
7. `health_updater` loop: backoff progression 30→60→…→cap, reset on `OK`,
   `CancelledError` ends the task cancelled, `finally` logs.
8. `health_updated()` sets the event with no waiter (no swallowed `RuntimeError`).

Rewrite existing tests that assert the old `health_lock` protocol; patch
`asyncio.sleep` in all time-based tests (no real 30s sleeps).

## Verification gates

- `python -m pytest` — full suite, runs in seconds.
- `ruff` and `mypy` clean (project config: line length 88).
- `pre-commit run --all-files`.
- Manual trace of the four issue #20 scenarios against the new code paths.

## Delivery

New branch `fix/health-updater-resilience` off `master`, as a replacement for
PR #21 (the fork cannot be pushed to). PR #21 and issue #20 get a pointer to the
replacement.
