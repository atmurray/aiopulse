# Parallel Health Checks Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Health checks run concurrently per roller — remove the skip gate that serialized them one roller per 60s.

**Architecture:** Delete `get_health`'s `command_lock.locked()` skip gate (it treats sibling health sends as user commands). The ack pipeline remains the only serialization (protocol-mandated: one unacked command at a time); data responses stay parallel via per-roller events. `HealthStatus.SKIPPED` and `HEALTH_SKIP_RETRY` become dead and are removed. Spec: `docs/superpowers/specs/2026-12-19-parallel-health-checks-design.md`.

**Tech Stack:** Python 3.12+, asyncio, pytest + pytest-asyncio (asyncio_mode=auto), mypy, ruff (line-length 88), black.

## Global Constraints

- Python `>=3.12`; no new dependencies beyond existing `psutil`.
- Formatting: black, `line-length = 88`; ruff rules `E,F,I,N,W,UP` (N818 ignored).
- All health logs use the `f"{self.hub.host}:{self.name}: ..."` convention and identify the roller id.
- `CancelledError` must never be swallowed; it propagates (it is `BaseException`, so `except Exception` blocks cannot catch it).
- Every await in send/connect paths must have a bound.
- TDD: failing test first, minimal implementation, full suite + `ruff` + `mypy` green at each task end.
- Work branch: `fix/health-updater-resilience` — already checked out (HEAD `1338788`).

---

## File Structure

| File | Responsibility |
|---|---|
| `aiopulse/roller.py` (modify) | Delete skip gate + `SKIPPED` member + `HEALTH_SKIP_RETRY` + updater `SKIPPED` branch |
| `aiopulse/hub.py` (modify) | `send_command` docstring: document ack-only wait + async response correlation |
| `tests/test_roller.py` (modify) | Add barrier parallelism test; delete `test_get_health_skipped`, `test_skip_cadence` |
| `CHANGELOG.md` (modify) | Amend `[0.6.0]` entry (unreleased) |

---

### Task 1: Remove the health-check skip gate

**Files:**
- Modify: `aiopulse/roller.py` (`HealthStatus` enum ~line 23-30, constants ~line 31-35, `health_updater` ~line 69-92, `get_health` ~line 175-221)
- Modify: `aiopulse/hub.py` (`send_command` docstring ~line 706-730)
- Modify: `tests/test_roller.py` (`TestRoller::test_get_health_skipped` ~line 150-160, `TestRollerHealthUpdater::test_skip_cadence` ~line 275-295, `TestRollerHealthIntegration` class)
- Modify: `CHANGELOG.md` (`[0.6.0]` entry)

**Interfaces:**
- Consumes: `HealthStatus`, `get_health() -> HealthStatus`, `Roller._health_event`, `build_health_response(roller_id: int) -> bytes` (test helper), `Hub.send_command(...)`, `hub.rec_message(b"")` ack path, `hub.response_rollerhealth(...)`.
- Produces: `HealthStatus` enum members exactly `OK`, `NO_RESPONSE`, `FAILED` (`SKIPPED` removed — no other code references it; `demo.py` ignores `get_health`'s return). No later tasks.

- [ ] **Step 1: Write the failing parallelism test**

Add to `class TestRollerHealthIntegration` in `tests/test_roller.py` (imports already include `asyncio`, `MagicMock`, `pytest`, `HealthStatus`, `Roller`, `utils`; the module already defines `build_health_response`):

```python
    @pytest.mark.asyncio
    async def test_get_health_parallel_checks(self, hub, mock_transport):
        """Two concurrent health checks both send and both succeed (barrier).

        The stub acks each send after 20ms and withholds both
        response_rollerhealth emissions until BOTH sends are received. If the
        second check is skipped (the old behavior), only one send ever
        happens, the barrier never releases, and this test fails.
        """
        roller1 = Roller(hub, 123)
        roller2 = Roller(hub, 456)
        hub.rollers[roller1.id] = roller1
        hub.rollers[roller2.id] = roller2
        hub.running = True
        hub.handshake.set()

        sends_seen = {"n": 0}
        loop = asyncio.get_running_loop()

        def on_send(buffer: bytes) -> None:
            sends_seen["n"] += 1

            def ack_and_maybe_respond() -> None:
                hub.rec_message(b"")
                if sends_seen["n"] == 2:
                    hub.response_rollerhealth(build_health_response(123))
                    hub.response_rollerhealth(build_health_response(456))

            loop.call_later(0.02, ack_and_maybe_respond)

        mock_transport.send = MagicMock(side_effect=on_send)

        with patch("aiopulse.roller.HEALTH_RESPONSE_TIMEOUT", 0.5):
            results = await asyncio.wait_for(
                asyncio.gather(roller1.get_health(), roller2.get_health()),
                timeout=5.0,
            )
        assert results == [HealthStatus.OK, HealthStatus.OK]
        assert sends_seen["n"] == 2
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `python -m pytest tests/test_roller.py::TestRollerHealthIntegration::test_get_health_parallel_checks -v`
Expected: FAIL — `assert [HealthStatus.NO_RESPONSE, HealthStatus.SKIPPED] == [HealthStatus.OK, HealthStatus.OK]` (the second `get_health` hits the skip gate while the first holds `command_lock` in its delayed-ack wait; the barrier never releases so the first times out after the patched 0.5s). The test should fail in well under 5s.

- [ ] **Step 3: Implement — delete the skip machinery**

In `aiopulse/roller.py`, replace the `HealthStatus` enum and the constants block (currently):

```python
HEALTH_ACK_TIMEOUT = 2.0
HEALTH_RESPONSE_TIMEOUT = 30.0


class HealthStatus(Enum):
    """Result of a roller health check."""

    OK = "ok"
    NO_RESPONSE = "no_response"
    FAILED = "failed"
    SKIPPED = "skipped"


HEALTH_INTERVAL = 3600
HEALTH_RETRY_MIN = 30
HEALTH_RETRY_MAX = 3600
HEALTH_SKIP_RETRY = 60
```

with:

```python
HEALTH_ACK_TIMEOUT = 2.0
HEALTH_RESPONSE_TIMEOUT = 30.0


class HealthStatus(Enum):
    """Result of a roller health check."""

    OK = "ok"
    NO_RESPONSE = "no_response"
    FAILED = "failed"


HEALTH_INTERVAL = 3600
HEALTH_RETRY_MIN = 30
HEALTH_RETRY_MAX = 3600
```

In `health_updater`, replace the status-dispatch block (currently):

```python
                status = await self.get_health()
                if status is HealthStatus.OK:
                    consecutive_failures = 0
                    delay = HEALTH_INTERVAL
                elif status is HealthStatus.SKIPPED:
                    delay = HEALTH_SKIP_RETRY
                else:
```

with:

```python
                status = await self.get_health()
                if status is HealthStatus.OK:
                    consecutive_failures = 0
                    delay = HEALTH_INTERVAL
                else:
```

In `get_health`, delete the skip gate — this exact block:

```python
        if self.hub.command_lock.locked():
            _LOGGER.debug(
                f"{self.hub.host}:{self.name}: health check skipped for "
                f"roller {self.id}, command in flight"
            )
            return HealthStatus.SKIPPED
```

(leaving the `message = (...)` assignment as the method's first statement; the docstring above it is unchanged).

In `aiopulse/hub.py`, replace the ENTIRE `send_command` docstring with (preserving the documented Raises from the ack-timeout contract):

```python
        """Send payload to the hub and wait for its acknowledgement.

        One unacked command at a time: this call returns once the hub has
        acknowledged the command (or an ack timeout / retry exhaustion).
        Data responses arrive asynchronously and correlate by message type
        and id (e.g. roller id), so callers send the next command as soon as
        the ack arrives rather than waiting for responses here.

        Args:
            command: Command identifier bytes.
            message_type: Message type bytes.
            message: Message payload.
            timeout: Seconds to wait for each acknowledgement.
            retries: Maximum number of send attempts.

        Raises:
            NotRunningException: If the hub is not running.
            TimeoutError: If the handshake does not complete in time, or if
                all acknowledgement retries are exhausted.
        """
```

- [ ] **Step 4: Delete the two obsolete tests**

In `tests/test_roller.py`, delete `TestRoller::test_get_health_skipped` (the one asserting `HealthStatus.SKIPPED` and `send_command.assert_not_awaited()`) and `TestRollerHealthUpdater::test_skip_cadence` (the one asserting `delays == [60]`).

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python -m pytest tests/test_roller.py -v`
Expected: PASS — `test_get_health_parallel_checks` green (both `OK`, both sends observed) and every remaining roller test green. Then `python -m pytest tests/ -q` — full suite green (203 - 2 deleted + 1 added = 202 tests). If `tests/test_hub.py::TestHubDiscover::test_discover_with_hub` flakes, re-run once (pre-existing, test-only).

- [ ] **Step 6: Lint and typecheck**

Run: `python -m ruff check aiopulse tests && python -m mypy aiopulse`
Expected: no errors. Also confirm no leftovers: search `aiopulse` and `tests` for `SKIPPED` and `HEALTH_SKIP_RETRY` — expect zero matches.

- [ ] **Step 7: Amend the CHANGELOG**

In `CHANGELOG.md`'s `[0.6.0]` section, replace the first `### Changed` bullet and the `### Removed` section's bullet list so they read:

```markdown
### Changed
- `Roller.get_health()` returns a `HealthStatus` result (`OK`, `NO_RESPONSE`, `FAILED`) instead of `None`
- `send_command()` raises `TimeoutError` if the hub handshake does not complete within 30 seconds, or if all acknowledgement retries are exhausted (ack timeouts previously returned silently)

### Removed
- `Hub.send_healthcheck()` and `Hub.health_lock`, `Roller.health_lock` - replaced by a per-roller `asyncio.Event` response signal
- `HealthStatus.SKIPPED` - health checks queue behind in-flight commands instead of skipping
```

and insert this bullet at the TOP of the `### Fixed` list:

```markdown
- Health checks were serialized one roller per minute by a skip gate that treated sibling health sends as user commands; they now run concurrently per roller (shared ack pipeline, parallel data responses)
```

Leave every other `[0.6.0]` bullet unchanged.

- [ ] **Step 8: Commit**

```bash
git add aiopulse/roller.py aiopulse/hub.py tests/test_roller.py CHANGELOG.md
git commit -m "fix: run health checks concurrently per roller"
```

---

## Self-Review Notes

- Spec coverage: problem/skip-gate deletion → Task 1 Step 3; `SKIPPED` removal + CHANGELOG amend → Steps 3/7; updater simplification → Step 3; `send_command` docstring invariant → Step 3; barrier test → Steps 1-2; deleted tests → Step 4. No gaps.
- Type consistency: `HealthStatus.OK/NO_RESPONSE/FAILED` used identically in the enum edit, updater block, and test assertions; `build_health_response`/`Hub`/`mock_transport` names match `tests/conftest.py` and existing tests exactly.
- No placeholders; every step carries exact code or exact commands.
