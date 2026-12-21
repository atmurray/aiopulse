# Sequence Correlation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Correlate health responses to their request by the echoed sequence number, and make the sequence counter wrap instead of overflowing.

**Architecture:** `send_command` records the SN it packs in `Hub._pending_sn` and wraps the counter at 16 bits. `response_rollerhealth` extracts the echoed SN (`payload[0:2] == LE(request_sn + 1)`) and passes it to `health_updated(response_sn)`; `get_health` accepts only a response matching its own request within one overall window, ignoring stale answers. Spec: `docs/superpowers/specs/2026-12-21-sn-correlation-design.md`.

**Tech Stack:** Python 3.12+, asyncio, pytest + pytest-asyncio (asyncio_mode=auto), mypy, ruff (line-length 88), black.

## Global Constraints

- Python `>=3.12`; no new dependencies beyond existing `psutil`.
- Formatting: black, `line-length = 88`; ruff rules `E,F,I,N,W,UP` (N818 ignored).
- All new logs use the `f"{self.hub.host}:{self.name}: ..."` convention (hub-side logs `f"{self.host}: ..."`).
- `CancelledError` must never be swallowed; it propagates.
- Every await in send/connect/receive paths must have a bound.
- TDD: failing test first, minimal implementation, full suite + `ruff` + `mypy` green at each task end.
- Artifact hygiene: artifacts state the protocol rule plainly; no provenance references.

---

## File Structure

| File | Responsibility |
|---|---|
| `aiopulse/hub.py` (modify) | `_pending_sn` tracking, sequence wrap, echo debug-log in `rec_message`, `response_rollerhealth` extracts `response_sn` |
| `aiopulse/roller.py` (modify) | `health_updated(response_sn)`, SN-validated response wait in `get_health` |
| `tests/test_roller.py` (modify) | `build_health_response(roller_id, response_sn)`, threaded call sites, stale-rejection test |
| `tests/test_hub.py` (modify) | wrap test, echo-log test |
| `CHANGELOG.md` (modify) | `[Unreleased]` entries |

---

### Task 1: SN tracking, wrap, and validated response waits

**Files:**
- Modify: `aiopulse/hub.py` (`__init__` ~line 42, `rec_message` ~line 673, `response_rollerhealth` ~line 530, `send_command` ~line 810)
- Modify: `aiopulse/roller.py` (`__init__` ~line 55, `health_updated` ~line 61, `get_health` ~line 195)
- Test: `tests/test_roller.py`, `tests/test_hub.py`
- Modify: `CHANGELOG.md`

**Interfaces:**
- Consumes: `utils.pack_int`/`unpack_int`; `Hub._ack_event`/`command_lock` machinery (unchanged); `HealthStatus` (unchanged).
- Produces: `Hub._pending_sn: int` (the SN packed by the most recent `send_command`); `Roller.health_updated(response_sn: int | None = None)`; `Roller._health_response_sn: int | None`; `build_health_response(roller_id: int, response_sn: int) -> bytes` (test helper).

- [ ] **Step 1: Create the work branch**

```bash
git checkout -b fix/sn-correlation
```

- [ ] **Step 2: Write the failing wrap and echo-log tests**

Add to `tests/test_hub.py` (add `import logging` to the file's imports; `CommandType`, `MagicMock`, `pytest`, `caplog` patterns already in use):

```python
    @pytest.mark.asyncio
    async def test_sequence_wraps(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        hub.sequence = 65534
        mock_transport.send = MagicMock(
            side_effect=lambda buffer: hub.rec_message(b"")
        )
        await hub.send_command(
            CommandType.GET_HUB_INFO.to_bytes(4, "big"),
            bytes.fromhex("F000"),
            b"\x00" * 7,
        )
        assert hub._pending_sn == 65534
        assert hub.sequence == 0

    def test_rec_message_logs_sn_echo(self, hub, caplog):
        message = (
            b"\x06"
            + hub.topic
            + b"\x07\x00"
            + bytes.fromhex("4301")
            + b"\x05\x00"
            + b"\x00" * 4
        )
        with caplog.at_level(logging.DEBUG):
            hub.rec_message(message)
        assert any("response sn echo 5" in r.message for r in caplog.records)
```

(Place them in `TestHubSendCommand` and `TestHubRecMessage` respectively. `4301` is the TIMER_CREATED message type whose handler discards the payload, so the echo parse runs without side effects; the message layout is `06` + topic + length(2) + mtype(2) + echo(2) + payload.)

- [ ] **Step 3: Run the tests to verify they fail**

Run: `python -m pytest tests/test_hub.py -k "sequence_wraps or sn_echo" -v`
Expected: FAIL — `test_sequence_wraps` raises `OverflowError` from `pack_int` (or fails `hub.sequence == 0` if it does not overflow at 65534+2 — actually 65536 does not fit `to_bytes(2)` → `OverflowError`); `test_rec_message_logs_sn_echo` finds no such log line.

- [ ] **Step 4: Implement SN tracking, wrap, and echo logging in `hub.py`**

In `Hub.__init__`, immediately after `self.sequence: int = 4` add:

```python
        self._pending_sn: int = 0
```

In `send_command`, replace:

```python
        data = message_type + utils.pack_int(self.sequence, 2) + message
        checksum = bytes([sum(data) & 0xFF])
        self.sequence += 2
```

with:

```python
        self._pending_sn = self.sequence
        data = message_type + utils.pack_int(self._pending_sn, 2) + message
        checksum = bytes([sum(data) & 0xFF])
        self.sequence = (self._pending_sn + 2) & 0xFFFF
```

In `rec_message`, replace:

```python
            if mtype in self.msgmap:
                _LOGGER.info(f"{self.host}: Parsing {self.msgmap[mtype].name}")
                self.msgmap[mtype].execute(self, message[ptr:])
```

with:

```python
            if mtype in self.msgmap:
                _LOGGER.info(f"{self.host}: Parsing {self.msgmap[mtype].name}")
                if len(message) >= ptr + 2:
                    sn_echo, _ = utils.unpack_int(message, ptr, 2)
                    _LOGGER.debug(f"{self.host}: response sn echo {sn_echo}")
                self.msgmap[mtype].execute(self, message[ptr:])
```

(The handler still receives `message[ptr:]` unchanged.)

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python -m pytest tests/test_hub.py -k "sequence_wraps or sn_echo" -v`
Expected: PASS (2 tests).

- [ ] **Step 6: Write the failing correlation tests**

In `tests/test_roller.py`, change the `build_health_response` helper to carry the echoed SN:

```python
def build_health_response(roller_id: int, response_sn: int) -> bytes:
    """Build a response_rollerhealth payload: LE(request_sn + 1) then roller id."""
    return (
        utils.pack_int(response_sn, 2)
        + b"\x00" * 10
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

Update every call site to capture the request SN at send time and echo `+1`:

- `test_get_health_two_cycles_full_protocol`: the stub becomes
  `mock_transport.send = MagicMock(side_effect=lambda buffer: (hub.response_rollerhealth(build_health_response(123, (hub._pending_sn + 1) & 0xFFFF)), hub.rec_message(b"")))`.
- `test_get_health_send_raises_then_recovers`: in `flaky_send`, the success branch emits `hub.response_rollerhealth(build_health_response(123, (hub._pending_sn + 1) & 0xFFFF))`.
- `test_get_health_sends_wait_for_ack`: in `on_send`, capture `request_sn = hub._pending_sn` and have `respond` emit `build_health_response(123 if which == 1 else 456, (request_sn + 1) & 0xFFFF)`.
- `test_health_send_log_at_send_time`: in `on_send`, capture `request_sn = hub._pending_sn`; the `call_later(0.30, hub.response_rollerhealth, ...)` becomes `call_later(0.30, hub.response_rollerhealth, build_health_response(123 if sends["n"] == 1 else 456, (request_sn + 1) & 0xFFFF))` (capture the built message at `on_send` time so `request_sn` is the right one).

Add the stale-rejection test to `TestRollerHealthIntegration`:

```python
    @pytest.mark.asyncio
    async def test_stale_response_ignored(self, hub, mock_transport):
        """A late answer to a previous request must not satisfy this check."""
        roller = Roller(hub, 123)
        hub.rollers[roller.id] = roller
        hub.running = True
        hub.handshake.set()

        loop = asyncio.get_running_loop()

        def on_send(buffer: bytes) -> None:
            request_sn = hub._pending_sn

            def stale() -> None:
                hub.rec_message(b"")
                hub.response_rollerhealth(build_health_response(123, 2))

            def fresh() -> None:
                hub.response_rollerhealth(
                    build_health_response(123, (request_sn + 1) & 0xFFFF)
                )

            loop.call_later(0.01, stale)
            loop.call_later(0.2, fresh)

        mock_transport.send = MagicMock(side_effect=on_send)

        with patch("aiopulse.roller.HEALTH_RESPONSE_TIMEOUT", 1.0):
            status = await roller.get_health()
        assert status is HealthStatus.OK
```

(The stale echo `2` can never equal `(request_sn + 1) & 0xFFFF` for the fixture hub whose first request SN is 4 → expected 5.)

- [ ] **Step 7: Run the tests to verify they fail**

Run: `python -m pytest tests/test_roller.py -q --tb=line`
Expected: the updated integration tests FAIL (responses echo `0` from the old 12-zero prefix → no longer match `expected_sn` → `NO_RESPONSE`), and `test_stale_response_ignored` fails likewise.

- [ ] **Step 8: Implement extraction and validation**

In `aiopulse/hub.py` `response_rollerhealth`, replace:

```python
        ptr = 12
        roller_id, ptr = utils.unpack_int(message, ptr, 6)
```

with:

```python
        response_sn, _ = utils.unpack_int(message, 0, 2)
        ptr = 12
        roller_id, ptr = utils.unpack_int(message, ptr, 6)
```

and replace `self.rollers[roller_id].health_updated()` with:

```python
            self.rollers[roller_id].health_updated(response_sn)
```

In `aiopulse/roller.py` `__init__`, immediately after `self._health_event = asyncio.Event()` add:

```python
        self._health_response_sn: int | None = None
```

Replace `health_updated` with:

```python
    def health_updated(self, response_sn: int | None = None) -> None:
        """Signal that health data has been received."""
        _LOGGER.debug(
            f"{self.hub.host}:{self.name}: health response received for "
            f"roller {self.id} (check #{self._check_seq})"
        )
        self._health_response_sn = response_sn
        self._health_event.set()
```

In `get_health`, replace the single response wait:

```python
        self._health_event.clear()
        try:
            await self.hub.send_command(
```

(the clear is now paired with a reset) — i.e. change that line to:

```python
        self._health_event.clear()
        self._health_response_sn = None
        try:
            await self.hub.send_command(
```

and replace the trailing response wait:

```python
        try:
            await asyncio.wait_for(
                self._health_event.wait(), timeout=HEALTH_RESPONSE_TIMEOUT
            )
        except TimeoutError:
            _LOGGER.warning(
                f"{self.hub.host}:{self.name}: health check timed out, no "
                f"response for roller {self.id} (check #{check_seq})"
            )
            return HealthStatus.NO_RESPONSE
        return HealthStatus.OK
```

with:

```python
        request_sn = self.hub._pending_sn
        expected_sn = (request_sn + 1) & 0xFFFF
        loop = asyncio.get_running_loop()
        deadline = loop.time() + HEALTH_RESPONSE_TIMEOUT
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(self._health_event.wait(), timeout=remaining)
            except TimeoutError:
                break
            if (
                self._health_response_sn is None
                or self._health_response_sn == expected_sn
            ):
                return HealthStatus.OK
            self._health_event.clear()
        _LOGGER.warning(
            f"{self.hub.host}:{self.name}: health check timed out, no "
            f"response for roller {self.id} (check #{check_seq})"
        )
        return HealthStatus.NO_RESPONSE
```

- [ ] **Step 9: Run the tests to verify they pass**

Run: `python -m pytest tests/test_roller.py tests/test_hub.py -q`
Expected: PASS. Then `python -m pytest tests/ -q` — full suite green.

- [ ] **Step 10: Lint and typecheck**

Run: `python -m ruff check aiopulse tests && python -m mypy aiopulse`
Expected: no errors.

- [ ] **Step 11: Add the CHANGELOG entries**

In `CHANGELOG.md`'s `[Unreleased]` section, extend to:

```markdown
## [Unreleased]

### Added
- Health responses are matched to their request by the echoed sequence number; a late answer to a previous request no longer satisfies the next check

### Fixed
- Inbound frames split across TCP reads were discarded as protocol errors; frames are now reassembled and a closed connection is reported instead of spinning
- Command sequence counter now wraps at 16 bits instead of overflowing after 32767 commands
```

- [ ] **Step 12: Commit**

```bash
git add aiopulse/hub.py aiopulse/roller.py tests/test_roller.py tests/test_hub.py CHANGELOG.md
git commit -m "fix: correlate health responses to requests and wrap sequence counter"
```

---

## Self-Review Notes

- Spec coverage: §1 SN flow → Steps 6-8; §2 wrap → Steps 2-4; §3 observability → Steps 2/4; error handling → the wait loop in Step 8; testing list 1-6 → Steps 2/6/7/9/10; hygiene → constraints; delivery → Step 1.
- Type consistency: `health_updated(response_sn: int | None = None)` identical in Steps 6 (helper docstring), 8 (definition) and the hub call site; `build_health_response(roller_id: int, response_sn: int)` identical in Step 6 and all call sites; `_pending_sn`/`_health_response_sn` names consistent.
- Note: `test_get_health_ok` and `test_get_health_failed_on_oserror` stay unchanged — `health_updated()` without a SN fails open (`None`), matching the spec.
