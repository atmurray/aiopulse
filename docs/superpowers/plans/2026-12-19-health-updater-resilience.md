# Health Updater Resilience Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `health_updater` survive transient hub outages with backoff, replace the lock-as-event response handshakes with events, and bound every await in the command/connect path.

**Architecture:** Locks become true mutexes; `asyncio.Event` carries response signals. `Roller.get_health()` runs the full request/response cycle and returns a `HealthStatus`; `health_updater` is a flat retry loop. `send_command` uses a shared ack event plus `async with command_lock` and a bounded handshake wait. Spec: `docs/superpowers/specs/2026-12-19-health-updater-resilience-design.md`.

**Tech Stack:** Python 3.12+, asyncio, pytest + pytest-asyncio (asyncio_mode=auto), mypy, ruff (line-length 88), black.

## Global Constraints

- Python `>=3.12`; no new dependencies beyond existing `psutil`.
- Formatting: black, `line-length = 88`; ruff rules `E,F,I,N,W,UP` (N818 ignored).
- All new logs use the `f"{self.hub.host}:{self.name}: ..."` convention and identify the roller id for health messages.
- `CancelledError` must never be swallowed; it propagates (it is `BaseException`, so `except Exception` blocks cannot catch it).
- Every await in send/connect paths must have a bound (no bare `handshake.wait()`, no bare `create_connection`).
- TDD: failing test first, minimal implementation, full suite + `ruff` + `mypy` green at each task end.
- Work branch: `fix/health-updater-resilience` off `master`.

---

## File Structure

| File | Responsibility |
|---|---|
| `aiopulse/hub.py` (modify) | `send_command` ack-event handshake, `rec_message` ack, bounded handshake wait; delete `send_healthcheck`/`health_lock` |
| `aiopulse/roller.py` (modify) | `HealthStatus` enum, `_health_event` signalling, `get_health` cycle, `health_updater` backoff loop |
| `aiopulse/transport.py` (modify) | Bounded TCP `create_connection` (`CONNECT_TIMEOUT`) |
| `tests/test_hub.py` (modify) | Rewrite `TestHubSendCommand`, `test_rec_message_acknowledgement`; delete `TestHubSendHealthcheck` |
| `tests/test_roller.py` (modify) | Health event/status tests, `health_updater` tests, protocol-level integration tests |
| `tests/test_transport.py` (modify) | TCP connect timeout tests |
| `CHANGELOG.md` (modify) | 0.6.0 entry |
| `pyproject.toml`, `setup.py`, `aiopulse/__init__.py` (modify) | Version 0.5.3 → 0.6.0 |

---

### Task 1: Command ack event and bounded `send_command` (hub.py)

**Files:**
- Modify: `aiopulse/hub.py` (`__init__` ~line 42, `rec_message` ~line 620-626, `send_command` ~line 707-742)
- Test: `tests/test_hub.py` (`TestHubSendCommand` ~line 634, `test_rec_message_acknowledgement` ~line 532)

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces: `Hub._ack_event: asyncio.Event`; `Hub.send_command(command: bytes, message_type: bytes, message: bytes, timeout: float = 3.0, retries: int = 3) -> None` — raises `NotRunningException` when not running, `TimeoutError` when handshake incomplete; `protocol.send` errors propagate but `command_lock` is always released. Module constant `HANDSHAKE_TIMEOUT = 30.0`. Task 2 calls `send_command(..., timeout=2.0, retries=1)`.

- [ ] **Step 1: Create the work branch**

```bash
git checkout -b fix/health-updater-resilience
```

- [ ] **Step 2: Write the failing tests**

Replace the whole `TestHubSendCommand` class body in `tests/test_hub.py` with:

```python
class TestHubSendCommand:
    @pytest.mark.asyncio
    async def test_send_command_not_running(self, hub, mock_transport):
        hub.running = False
        with pytest.raises(NotRunningException):
            await hub.send_command(
                CommandType.GET_HUB_INFO.to_bytes(4, "big"),
                bytes.fromhex("F000"),
                b"\x00" * 7,
            )

    @pytest.mark.asyncio
    async def test_send_command_success(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        mock_transport.send = MagicMock(
            side_effect=lambda buffer: hub.rec_message(b"")
        )

        await hub.send_command(
            CommandType.GET_HUB_INFO.to_bytes(4, "big"),
            bytes.fromhex("F000"),
            b"\x00" * 7,
        )
        assert mock_transport.send.call_count == 1
        assert not hub.command_lock.locked()

    @pytest.mark.asyncio
    async def test_send_command_timeout_retries(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        mock_transport.send = MagicMock()

        await hub.send_command(
            CommandType.GET_HUB_INFO.to_bytes(4, "big"),
            bytes.fromhex("F000"),
            b"\x00" * 7,
            timeout=0.01,
            retries=2,
        )
        assert mock_transport.send.call_count == 2
        assert not hub.command_lock.locked()

    @pytest.mark.asyncio
    async def test_send_command_lock_free_after_send_raise(
        self, hub, mock_transport
    ):
        hub.running = True
        hub.handshake.set()
        mock_transport.send = MagicMock(side_effect=OSError("socket dead"))

        with pytest.raises(OSError):
            await hub.send_command(
                CommandType.GET_HUB_INFO.to_bytes(4, "big"),
                bytes.fromhex("F000"),
                b"\x00" * 7,
            )
        assert not hub.command_lock.locked()

    @pytest.mark.asyncio
    async def test_send_command_handshake_timeout(self, hub, mock_transport):
        hub.running = True
        hub.handshake.clear()

        with patch("aiopulse.hub.HANDSHAKE_TIMEOUT", 0.01):
            with pytest.raises(TimeoutError):
                await hub.send_command(
                    CommandType.GET_HUB_INFO.to_bytes(4, "big"),
                    bytes.fromhex("F000"),
                    b"\x00" * 7,
                )
        assert not hub.command_lock.locked()
```

Replace `test_rec_message_acknowledgement` in `class TestHubRecMessage` with:

```python
    def test_rec_message_acknowledgement(self, hub):
        assert not hub._ack_event.is_set()
        hub.rec_message(b"")
        assert hub._ack_event.is_set()
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `python -m pytest tests/test_hub.py -k "SendCommand or acknowledgement" -v`
Expected: FAIL/ERROR — `test_send_command_success` and `test_rec_message_acknowledgement` fail on missing `_ack_event`; `test_send_command_lock_free_after_send_raise` fails with `command_lock` left locked; `test_send_command_handshake_timeout` fails (no timeout, hangs or passes wrongly).

- [ ] **Step 4: Implement**

In `aiopulse/hub.py`, add the module constant directly below the module docstring/imports block (before `class Hub`):

```python
HANDSHAKE_TIMEOUT = 30.0
```

In `Hub.__init__`, immediately after `self.command_lock: asyncio.Lock = asyncio.Lock()` add:

```python
        self._ack_event: asyncio.Event = asyncio.Event()
```

Replace the `else` branch at the end of `rec_message` (currently releases `command_lock`) with:

```python
        else:
            """message is the acknowledgement of a command"""
            self._ack_event.set()
```

Replace the entire `send_command` method with:

```python
    async def send_command(
        self,
        command: bytes,
        message_type: bytes,
        message: bytes,
        timeout: float = 3.0,
        retries: int = 3,
    ) -> None:
        """Send payload to the hub and wait for its acknowledgement.

        Args:
            command: Command identifier bytes.
            message_type: Message type bytes.
            message: Message payload.
            timeout: Seconds to wait for each acknowledgement.
            retries: Maximum number of send attempts.

        Raises:
            NotRunningException: If the hub is not running.
            TimeoutError: If the handshake does not complete in time.
        """
        if not self.running:
            raise errors.NotRunningException
        try:
            await asyncio.wait_for(self.handshake.wait(), timeout=HANDSHAKE_TIMEOUT)
        except TimeoutError:
            _LOGGER.warning(f"{self.host}: Handshake not complete, command aborted")
            raise
        data = message_type + utils.pack_int(self.sequence, 2) + message
        checksum = bytes([sum(data) & 0xFF])
        self.sequence += 2
        command_header = const.HEADER + command + bytes.fromhex("05") + self.topic
        length = len(data) + 1
        buffer = command_header + utils.pack_int(length, 2) + data + checksum
        _LOGGER.debug(f"{self.host}: Sending buffer {buffer.hex()}")

        async with self.command_lock:
            self._ack_event.clear()
            for _attempt in range(retries):
                self.protocol.send(buffer)
                try:
                    await asyncio.wait_for(self._ack_event.wait(), timeout=timeout)
                    _LOGGER.info(f"{self.host}: command successful.")
                    return
                except TimeoutError:
                    _LOGGER.warning(f"{self.host}: command timed out.")
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `python -m pytest tests/test_hub.py -k "SendCommand or acknowledgement" -v`
Expected: PASS (6 tests). Then `python -m pytest tests/ -q` — full suite still green (old `test_rec_message_acknowledgement` lock dance is gone; nothing else depends on the ack protocol yet).

- [ ] **Step 6: Lint and typecheck**

Run: `python -m ruff check aiopulse tests && python -m mypy aiopulse`
Expected: no errors.

- [ ] **Step 7: Commit**

```bash
git add aiopulse/hub.py tests/test_hub.py
git commit -m "fix: replace command ack lock handshake with event and bound waits"
```

---

### Task 2: Roller health event, `HealthStatus`, `get_health` cycle; delete `send_healthcheck`

**Files:**
- Modify: `aiopulse/roller.py` (imports ~line 1-13, `__init__` ~line 40, `health_updated` ~line 48, `get_health` ~line 188-200)
- Modify: `aiopulse/hub.py` (`__init__` ~line 43, `response_rollerhealth` ~line 545-546, `send_healthcheck` ~line 744-759 — delete all three)
- Test: `tests/test_roller.py` (fixture ~line 18-23, replace `test_get_health`/`test_health_updated_*` ~line 115-130)
- Test: `tests/test_hub.py` (delete `class TestHubSendHealthcheck` ~line 683-712)

**Interfaces:**
- Consumes: `Hub.send_command(command, message_type, message, timeout=2.0, retries=1)` from Task 1.
- Produces: `HealthStatus` enum in `aiopulse/roller.py` with members `OK`, `NO_RESPONSE`, `FAILED`, `SKIPPED`; `Roller._health_event: asyncio.Event`; `Roller.get_health() -> HealthStatus`; module constants `HEALTH_ACK_TIMEOUT = 2.0`, `HEALTH_RESPONSE_TIMEOUT = 30.0`; `Roller.health_updated()` sets `_health_event`. `Hub.send_healthcheck` and `Hub.health_lock` no longer exist. Task 3 consumes `HealthStatus` and `get_health`.

- [ ] **Step 1: Write the failing tests**

In `tests/test_roller.py`, change the imports to:

```python
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import aiopulse.utils as utils
from aiopulse.roller import HealthStatus, Roller
```

Replace the `roller` fixture inside `class TestRoller`:

```python
    @pytest.fixture
    def roller(self, hub_mock):
        hub_mock.command_lock = asyncio.Lock()
        r = Roller(hub_mock, 123)
        r.health_task = MagicMock()
        yield r
```

Add `hub_mock.command_lock = asyncio.Lock()` — also add a module-level helper after the imports:

```python
def build_health_response(roller_id: int) -> bytes:
    """Build a response_rollerhealth payload for the given roller id."""
    return (
        b"\x00" * 12
        + utils.pack_int(roller_id, 6)
        + b"A"
        + b"\x00" * 4
        + b"B"
        + b"\x00" * 4
        + b"C"
        + b"\x00" * 4
        + b"\x00" * 3
        + b"\x0a"
        + b"\x00"
        + b"\x00" * 8
        + b"\x00\x00"
    )
```

Replace `test_get_health`, `test_health_updated_releases_lock`, and `test_health_updated_no_lock` in `class TestRoller` with:

```python
    @pytest.mark.asyncio
    async def test_get_health_ok(self, roller):
        async def respond(*args, **kwargs):
            roller.health_updated()

        roller.hub.send_command = AsyncMock(side_effect=respond)
        status = await roller.get_health()
        assert status is HealthStatus.OK

    @pytest.mark.asyncio
    async def test_get_health_failed_on_oserror(self, roller):
        roller.hub.send_command = AsyncMock(
            side_effect=OSError("[Errno 113] Host is unreachable")
        )
        status = await roller.get_health()
        assert status is HealthStatus.FAILED

    @pytest.mark.asyncio
    async def test_get_health_no_response(self, roller):
        roller.hub.send_command = AsyncMock()
        with patch("aiopulse.roller.HEALTH_RESPONSE_TIMEOUT", 0.01):
            status = await roller.get_health()
        assert status is HealthStatus.NO_RESPONSE

    @pytest.mark.asyncio
    async def test_get_health_skipped(self, roller):
        roller.hub.send_command = AsyncMock()
        await roller.hub.command_lock.acquire()
        try:
            status = await roller.get_health()
        finally:
            roller.hub.command_lock.release()
        assert status is HealthStatus.SKIPPED
        roller.hub.send_command.assert_not_awaited()

    def test_health_updated_sets_event(self, roller):
        roller.health_updated()
        assert roller._health_event.is_set()
```

Add a new class at the end of `tests/test_roller.py`:

```python
class TestRollerHealthIntegration:
    @pytest.mark.asyncio
    async def test_get_health_two_cycles_full_protocol(self, hub, mock_transport):
        """Two complete request/response cycles prove no deadlock."""
        roller = Roller(hub, 123)
        hub.rollers[roller.id] = roller
        hub.running = True
        hub.handshake.set()

        mock_transport.send = MagicMock(
            side_effect=lambda buffer: (
                hub.response_rollerhealth(build_health_response(123)),
                hub.rec_message(b""),
            )
        )

        status1 = await roller.get_health()
        status2 = await roller.get_health()
        assert status1 is HealthStatus.OK
        assert status2 is HealthStatus.OK
        assert roller.battery == 19
        assert mock_transport.send.call_count == 2

    @pytest.mark.asyncio
    async def test_get_health_send_raises_then_recovers(self, hub, mock_transport):
        """Issue #20 scenario: OSError then recovery, lock never leaked."""
        roller = Roller(hub, 123)
        hub.rollers[roller.id] = roller
        hub.running = True
        hub.handshake.set()

        calls = {"n": 0}

        def flaky_send(buffer):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("[Errno 113] Host is unreachable")
            hub.response_rollerhealth(build_health_response(123))
            hub.rec_message(b"")

        mock_transport.send = MagicMock(side_effect=flaky_send)

        status1 = await roller.get_health()
        assert status1 is HealthStatus.FAILED
        assert not hub.command_lock.locked()

        status2 = await roller.get_health()
        assert status2 is HealthStatus.OK
        assert not hub.command_lock.locked()
```

In `tests/test_hub.py`, delete the entire `class TestHubSendHealthcheck` (its `test_send_healthcheck` method).

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_roller.py -k "get_health or health_updated" -v`
Expected: FAIL/ERROR — `HealthStatus` import error, `hub.send_healthcheck` missing, `health_lock` attribute errors.

- [ ] **Step 3: Implement**

In `aiopulse/roller.py`, add `from enum import Enum` to the imports and add after the `_LOGGER` line:

```python
HEALTH_ACK_TIMEOUT = 2.0
HEALTH_RESPONSE_TIMEOUT = 30.0


class HealthStatus(Enum):
    """Result of a roller health check."""

    OK = "ok"
    NO_RESPONSE = "no_response"
    FAILED = "failed"
    SKIPPED = "skipped"
```

In `Roller.__init__`, replace `self.health_lock = asyncio.Lock()` with:

```python
        self._health_event = asyncio.Event()
```

Replace `health_updated` with:

```python
    def health_updated(self) -> None:
        """Signal that health data has been received."""
        self._health_event.set()
```

Replace `get_health` with:

```python
    async def get_health(self) -> HealthStatus:
        """Request health information from the roller.

        Returns:
            Outcome of the health check.
        """
        if self.hub.command_lock.locked():
            _LOGGER.debug(
                f"{self.hub.host}:{self.name}: health check skipped for "
                f"roller {self.id}, command in flight"
            )
            return HealthStatus.SKIPPED
        message = (
            bytes.fromhex("0000000000000101")
            + bytes.fromhex("0600")
            + utils.pack_int(int(self.id), 6)
            + bytes.fromhex("410201000E4202010004")
            + bytes.fromhex("ff")
        )
        _LOGGER.info(f"{self.hub.host}:{self.name}: sending health check")
        self._health_event.clear()
        try:
            await self.hub.send_command(
                CommandType.GET_HEALTH.to_bytes(4, "big"),
                bytes.fromhex("2A01"),
                message,
                timeout=HEALTH_ACK_TIMEOUT,
                retries=1,
            )
        except Exception as inst:
            _LOGGER.warning(
                f"{self.hub.host}:{self.name}: health check failed for "
                f"roller {self.id}: {inst}"
            )
            return HealthStatus.FAILED
        try:
            await asyncio.wait_for(
                self._health_event.wait(), timeout=HEALTH_RESPONSE_TIMEOUT
            )
        except TimeoutError:
            _LOGGER.warning(
                f"{self.hub.host}:{self.name}: health check timed out, no "
                f"response for roller {self.id}"
            )
            return HealthStatus.NO_RESPONSE
        return HealthStatus.OK
```

In `aiopulse/hub.py`, make three deletions:

1. In `__init__`, delete `self.health_lock: asyncio.Lock = asyncio.Lock()`.
2. At the end of `response_rollerhealth`, delete:

```python
        if self.health_lock.locked():
            self.health_lock.release()
```

3. Delete the entire `send_healthcheck` method.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_roller.py tests/test_hub.py -v`
Expected: PASS — all roller health tests, integration tests, and hub tests green. Note: `test_get_health_two_cycles_full_protocol` and `test_get_health_send_raises_then_recovers` run through real `send_command`/`response_rollerhealth`/`rec_message` code.

- [ ] **Step 5: Full suite, lint, typecheck**

Run: `python -m pytest tests/ -q && python -m ruff check aiopulse tests && python -m mypy aiopulse`
Expected: all green. Confirm no references remain: `python -m ruff check --select F401,F821 aiopulse` plus `Select-String -Path aiopulse\*.py,tests\*.py -Pattern "send_healthcheck|health_lock"` returns nothing.

- [ ] **Step 6: Commit**

```bash
git add aiopulse/roller.py aiopulse/hub.py tests/test_roller.py tests/test_hub.py
git commit -m "fix: use per-roller response event for health checks, drop lock handshake"
```

---

### Task 3: `health_updater` flat retry loop with backoff (roller.py)

**Files:**
- Modify: `aiopulse/roller.py` (`health_updater` ~line 55-79)
- Test: `tests/test_roller.py` (new `TestRollerHealthUpdater` class)

**Interfaces:**
- Consumes: `HealthStatus` and `get_health() -> HealthStatus` from Task 2.
- Produces: module constants `HEALTH_INTERVAL = 3600`, `HEALTH_RETRY_MIN = 30`, `HEALTH_RETRY_MAX = 3600`, `HEALTH_SKIP_RETRY = 60`; `health_updater()` never returns normally — it loops until `CancelledError` propagates.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_roller.py` (imports already include `AsyncMock`, `MagicMock`, `patch`, `HealthStatus`):

```python
class TestRollerHealthUpdater:
    @pytest.fixture
    def roller(self):
        hub_mock = MagicMock()
        hub_mock.host = "192.168.1.100"
        hub_mock.command_lock = asyncio.Lock()
        hub_mock._schedule_callback = MagicMock(return_value=MagicMock())
        r = Roller(hub_mock, 123)
        r.health_task = MagicMock()
        yield r

    @pytest.mark.asyncio
    async def test_backoff_progression(self, roller):
        delays = []
        call = {"n": 0}

        async def fake_get_health():
            call["n"] += 1
            if call["n"] >= 4:
                raise asyncio.CancelledError
            return HealthStatus.FAILED

        async def fake_sleep(delay):
            delays.append(delay)

        roller.get_health = fake_get_health
        with patch("asyncio.sleep", new=fake_sleep):
            with pytest.raises(asyncio.CancelledError):
                await roller.health_updater()
        assert delays == [30, 60, 120]

    @pytest.mark.asyncio
    async def test_interval_resets_on_ok(self, roller):
        delays = []
        statuses = [
            HealthStatus.FAILED,
            HealthStatus.FAILED,
            HealthStatus.OK,
            asyncio.CancelledError,
        ]

        async def fake_get_health():
            result = statuses.pop(0)
            if isinstance(result, type) and issubclass(result, BaseException):
                raise result()
            return result

        async def fake_sleep(delay):
            delays.append(delay)

        roller.get_health = fake_get_health
        with patch("asyncio.sleep", new=fake_sleep):
            with pytest.raises(asyncio.CancelledError):
                await roller.health_updater()
        assert delays == [30, 60, 3600]

    @pytest.mark.asyncio
    async def test_skip_cadence(self, roller):
        delays = []

        async def fake_get_health():
            if delays:
                raise asyncio.CancelledError
            return HealthStatus.SKIPPED

        async def fake_sleep(delay):
            delays.append(delay)

        roller.get_health = fake_get_health
        with patch("asyncio.sleep", new=fake_sleep):
            with pytest.raises(asyncio.CancelledError):
                await roller.health_updater()
        assert delays == [60]

    @pytest.mark.asyncio
    async def test_cancel_propagates(self, roller):
        async def block_forever():
            await asyncio.Event().wait()

        roller.get_health = block_forever
        task = asyncio.create_task(roller.health_updater())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()

    @pytest.mark.asyncio
    async def test_logs_stopped(self, roller, caplog):
        import logging

        async def fake_get_health():
            raise asyncio.CancelledError

        roller.get_health = fake_get_health
        with caplog.at_level(logging.INFO):
            with pytest.raises(asyncio.CancelledError):
                await roller.health_updater()
        assert any("health updater stopped" in r.message for r in caplog.records)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_roller.py::TestRollerHealthUpdater -v`
Expected: FAIL — current `health_updater` calls `get_health()` first then sleeps 3600 via lock acquire; `test_backoff_progression` sees no `[30, 60, 120]` delays (delays list empty or wrong).

- [ ] **Step 3: Implement**

In `aiopulse/roller.py`, add the constants after `HEALTH_RESPONSE_TIMEOUT`:

```python
HEALTH_INTERVAL = 3600
HEALTH_RETRY_MIN = 30
HEALTH_RETRY_MAX = 3600
HEALTH_SKIP_RETRY = 60
```

Replace the entire `health_updater` method with:

```python
    async def health_updater(self) -> None:
        """Periodically update roller health until cancelled."""
        consecutive_failures = 0
        try:
            while True:
                status = await self.get_health()
                if status is HealthStatus.OK:
                    consecutive_failures = 0
                    delay = HEALTH_INTERVAL
                elif status is HealthStatus.SKIPPED:
                    delay = HEALTH_SKIP_RETRY
                else:
                    consecutive_failures += 1
                    delay = min(
                        HEALTH_RETRY_MIN * 2 ** (consecutive_failures - 1),
                        HEALTH_RETRY_MAX,
                    )
                    _LOGGER.debug(
                        f"{self.hub.host}:{self.name}: next health check in "
                        f"{delay}s (attempt {consecutive_failures})"
                    )
                await asyncio.sleep(delay)
        finally:
            _LOGGER.info(f"{self.hub.host}:{self.name}: health updater stopped")
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_roller.py::TestRollerHealthUpdater -v`
Expected: PASS (5 tests).

- [ ] **Step 5: Full suite, lint, typecheck**

Run: `python -m pytest tests/ -q && python -m ruff check aiopulse tests && python -m mypy aiopulse`
Expected: all green.

- [ ] **Step 6: Commit**

```bash
git add aiopulse/roller.py tests/test_roller.py
git commit -m "fix: retry health updates with capped exponential backoff"
```

---

### Task 4: Bounded TCP connect (transport.py)

**Files:**
- Modify: `aiopulse/transport.py` (`do_connection` ~line 188-201)
- Test: `tests/test_transport.py` (new `TestHubTransportTcpConnect` class)

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces: module constant `CONNECT_TIMEOUT = 15.0` in `aiopulse/transport.py`; `HubTransportTcp.do_connection()` raises `TimeoutError` when the connection cannot be established in time. `connect()` propagates it from its `connect_task`.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_transport.py` (imports already include `asyncio`, `AsyncMock`, `MagicMock`, `patch`, `pytest`, `HubTransportTcp`):

```python
class TestHubTransportTcpConnect:
    @pytest.mark.asyncio
    async def test_connect_success(self):
        tcp = HubTransportTcp(host="192.168.1.100")
        with patch.object(asyncio, "get_running_loop") as mock_get_loop:
            mock_loop = MagicMock()
            mock_get_loop.return_value = mock_loop
            mock_loop.create_connection = AsyncMock(
                return_value=(MagicMock(), MagicMock())
            )
            await tcp.connect()
            mock_loop.create_connection.assert_called_once()

    @pytest.mark.asyncio
    async def test_connect_timeout(self):
        tcp = HubTransportTcp(host="192.168.1.100")

        async def hang(*args, **kwargs):
            await asyncio.Event().wait()

        with patch.object(asyncio, "get_running_loop") as mock_get_loop:
            mock_loop = MagicMock()
            mock_get_loop.return_value = mock_loop
            mock_loop.create_connection = hang
            with patch("aiopulse.transport.CONNECT_TIMEOUT", 0.01):
                with pytest.raises(TimeoutError):
                    await tcp.connect()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_transport.py::TestHubTransportTcpConnect -v`
Expected: `test_connect_timeout` FAILS (no `CONNECT_TIMEOUT` attribute; or the hang never times out and the test hangs — if it hangs, cancel it and note that the bound is missing). `test_connect_success` may already pass.

- [ ] **Step 3: Implement**

In `aiopulse/transport.py`, add the constant below the `_LOGGER` line:

```python
CONNECT_TIMEOUT = 15.0
```

In `HubTransportTcp.do_connection`, replace:

```python
        # The following blocks until a connection is made
        writetransport, _ = await loop.create_connection(
            lambda: self, self.host or "", self.port
        )
```

with:

```python
        writetransport, _ = await asyncio.wait_for(
            loop.create_connection(lambda: self, self.host or "", self.port),
            timeout=CONNECT_TIMEOUT,
        )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_transport.py::TestHubTransportTcpConnect -v`
Expected: PASS (2 tests).

- [ ] **Step 5: Full suite, lint, typecheck**

Run: `python -m pytest tests/ -q && python -m ruff check aiopulse tests && python -m mypy aiopulse`
Expected: all green.

- [ ] **Step 6: Commit**

```bash
git add aiopulse/transport.py tests/test_transport.py
git commit -m "fix: bound TCP connect so hub reconnect loop cannot stall"
```

---

### Task 5: CHANGELOG, version bump, final verification

**Files:**
- Modify: `CHANGELOG.md`
- Modify: `pyproject.toml` (`current_version`, `version`), `setup.py` (`version="0.5.3"`), `aiopulse/__init__.py` (`__version__`)

**Interfaces:**
- Consumes: Tasks 1-4 complete and green.
- Produces: release notes for 0.6.0; version 0.6.0 across the four bumpver-pattern files.

- [ ] **Step 1: Add the CHANGELOG entry**

In `CHANGELOG.md`, insert directly below the `and this project adheres to [Semantic Versioning]...` line:

```markdown
## [0.6.0] - 2026-12-19

### Changed
- `Roller.get_health()` returns a `HealthStatus` result (`OK`, `NO_RESPONSE`, `FAILED`, `SKIPPED`) instead of `None`
- `send_command()` raises `TimeoutError` if the hub handshake does not complete within 30 seconds

### Removed
- `Hub.send_healthcheck()` and `Hub.health_lock`, `Roller.health_lock` - replaced by a per-roller `asyncio.Event` response signal

### Fixed
- `health_updater` task dying permanently on transient hub errors (issue #20)
- `command_lock` leaked when `protocol.send` raised, freezing all future commands
- Unbounded `handshake.wait()` in `send_command` could hang callers forever
- Unbounded TCP `create_connection` could stall the hub reconnect loop
- Health-check log messages now identify the roller (`host:name: ... roller id`)
```

- [ ] **Step 2: Run the full verification suite**

Run: `python -m pytest tests/ -q && python -m ruff check aiopulse tests && python -m mypy aiopulse`
Expected: all green. If `pre-commit` is installed, also `pre-commit run --all-files` and fix any findings (black formatting is authoritative).

- [ ] **Step 3: Commit the changelog**

```bash
git add CHANGELOG.md
git commit -m "docs: changelog for 0.6.0 health updater resilience"
```

- [ ] **Step 4: Bump the version to 0.6.0**

Primary path (bumpver is configured in `pyproject.toml`):

```bash
python -m bumpver update --minor
```

If bumpver is not installed, apply the same edits manually — `pyproject.toml`:
- `current_version = "0.5.3"` → `current_version = "0.6.0"`
- `version = "0.5.3"` → `version = "0.6.0"`

`setup.py`: `version="0.5.3"` → `version="0.6.0"`. `aiopulse/__init__.py`: `__version__ = "0.5.3"` → `__version__ = "0.6.0"`. Then commit manually:

```bash
git add pyproject.toml setup.py aiopulse/__init__.py
git commit -m "Bump version 0.5.3 -> 0.6.0"
```

- [ ] **Step 5: Final smoke check**

Run: `python -m pytest tests/ -q`
Expected: green. Then `git log --oneline -6` shows one commit per task (branch `fix/health-updater-resilience`).

---

## Self-Review Notes

- Spec coverage: §1 signalling → Task 2 (health event) + Task 1 (ack event); §2 policy + logging → Task 3 + Task 2 log strings; §3.1-3.2 → Task 1; §3.3 → Task 4; §3.4 → Task 2 deletions; §4 API changes → Tasks 2/3 code + Task 5 changelog; Testing §1-8 → Tasks 1-3 test steps; Delivery → Task 1 Step 1.
- Refinement vs spec (non-contradicting): `get_health` sends with `timeout=HEALTH_ACK_TIMEOUT (2.0), retries=1` so the ack window does not stack onto the 30s response window; worst-case detection stays ~32s and the response event remains the success criterion.
- Type consistency: `HealthStatus` members `OK/NO_RESPONSE/FAILED/SKIPPED` used identically in Tasks 2 and 3; `get_health() -> HealthStatus` in both; `HANDSHAKE_TIMEOUT`, `CONNECT_TIMEOUT`, `HEALTH_ACK_TIMEOUT`, `HEALTH_RESPONSE_TIMEOUT` referenced as patchable module globals exactly as defined.
