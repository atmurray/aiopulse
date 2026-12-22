# Send Policy Configuration — Design

Date: 2026-12-22

## Problem

The send path's policy values are implicit: ack timeout and retry count are
signature defaults, the keepalive interval is a bare literal in
`response_parser`, and retries fire back-to-back with no pause. Consumers
cannot inspect or tune the policy per hub, and a hub that is merely slow is
hammered with three immediate attempts.

Command debouncing is deliberately out of scope: this is a library API —
`move_to(50)` must act now; coalescing belongs to the calling application.

## Design

### 1. Config surface

Named constants in `aiopulse/hub.py` become the defaults for per-hub
configuration, stored as **public mutable attributes** so they can be
reconfigured at runtime (e.g. by Home Assistant):

```python
ACK_TIMEOUT = 3.0          # per-attempt wait for the empty ack
ACK_RETRIES = 3            # total send attempts per command
ACK_RETRY_BACKOFF = 0.5    # pause between attempts
KEEPALIVE_INTERVAL = 30.0  # silence before the parser pings

Hub(host, ..., ack_timeout=ACK_TIMEOUT, ack_retries=ACK_RETRIES,
    ack_retry_backoff=ACK_RETRY_BACKOFF, keepalive_interval=KEEPALIVE_INTERVAL)
```

### 2. Call-time resolution

`send_command`'s `timeout`/`retries` parameters become `float | None` /
`int | None` sentinels; when `None`, the **hub instance's** value is read at
call time (`timeout = self.ack_timeout if timeout is None else timeout`).
Explicit per-call values therefore keep priority (health checks pass
`timeout=2.0, retries=1`), and assigning `hub.ack_timeout = 5.0` after init
takes effect on the next command. `response_parser` reads
`self.keepalive_interval` per iteration.

### 3. Retry backoff

Between send attempts (not after the last): `await
asyncio.sleep(self.ack_retry_backoff)`. `CancelledError` propagates. Defaults
are numerically unchanged except a 3-attempt command now pauses 0.5 s between
attempts (worst case +1 s against a silent hub).

## Testing

1. Defaults: a fresh `Hub` exposes the constant values; init kwargs override.
2. Runtime reconfiguration: set `hub.ack_timeout = 0.01; hub.ack_retries = 1`
   after init → `send_command` raises `TimeoutError` after one quick attempt.
3. Backoff: with `ack_retries = 3`, patched `asyncio.sleep` records exactly two
   calls of `ack_retry_backoff`; `retries=1` records none.
4. Per-call args win over hub values.
5. Keepalive: `hub.keepalive_interval = 0.05` with a hanging receive → the ping
   fires.
6. Full suite + `ruff` + `mypy` green.

## Artifact hygiene

Policy values are ordinary engineering constants; no provenance references.

## Delivery

Branch `fix/send-policy-config` off `develop`; CHANGELOG `[Unreleased]`
entries (Added: per-hub configuration; Changed: retries pause between
attempts).
