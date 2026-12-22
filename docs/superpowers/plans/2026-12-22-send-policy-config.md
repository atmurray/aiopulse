# Send Policy Configuration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the send policy (ack timeout, retries, backoff, keepalive) named, per-hub configurable, and runtime-mutable.

**Architecture:** Module constants are the defaults for `Hub.__init__` kwargs stored as public attributes; `send_command` resolves `None` sentinels against those attributes at call time and sleeps `ack_retry_backoff` between attempts. Spec: `docs/superpowers/specs/2026-12-22-send-policy-config-design.md`.

**Tech Stack:** Python 3.12+, asyncio, pytest + pytest-asyncio (asyncio_mode=auto), mypy, ruff (line-length 88), black.

## Global Constraints

- Python `>=3.12`; no new dependencies beyond existing `psutil`.
- Formatting: black, `line-length = 88`; ruff rules `E,F,I,N,W,UP` (N818 ignored).
- `CancelledError` must never be swallowed; it propagates.
- Every await in send/connect/receive paths must have a bound.
- TDD: failing test first, minimal implementation, full suite + `ruff` + `mypy` green.
- Artifact hygiene: no provenance references.

---

## File Structure

| File | Responsibility |
|---|---|
| `aiopulse/hub.py` (modify) | Policy constants, `Hub.__init__` kwargs/attributes, call-time resolution, retry backoff, keepalive constant use |
| `tests/test_hub.py` (modify) | `TestHubConfig` class |
| `CHANGELOG.md` (modify) | `[Unreleased]` entries |

---

### Task 1: Per-hub send policy

**Files:**
- Modify: `aiopulse/hub.py` (module constants ~line 19, `__init__` ~line 30-50, `send_command` ~line 780-860, `response_parser` ~line 715)
- Test: `tests/test_hub.py`
- Modify: `CHANGELOG.md`

**Interfaces:**
- Consumes: existing `send_command(command, message_type, message, timeout, retries, label)` callers (`update`, `move_*`, `get_health` — all unchanged in behavior).
- Produces: `hub.ACK_TIMEOUT = 3.0`, `hub.ACK_RETRIES = 3`, `hub.ACK_RETRY_BACKOFF = 0.5`, `hub.KEEPALIVE_INTERVAL = 30.0`; `Hub(host, loop=None, ack_timeout=..., ack_retries=..., ack_retry_backoff=..., keepalive_interval=...)`; public attributes `Hub.ack_timeout/ack_retries/ack_retry_backoff/keepalive_interval`; `send_command(timeout: float | None = None, retries: int | None = None, ...)`.

- [ ] **Step 1: Create the work branch**

```bash
git checkout -b fix/send-policy-config
```

- [ ] **Step 2: Write the failing config tests**

Add to `tests/test_hub.py` (imports: add `Hub` is already imported; `AsyncMock`, `MagicMock`, `patch`, `pytest`, `CommandType`, `const` all present):

```python
class TestHubConfig:
    def test_defaults_match_constants(self, hub):
        assert hub.ack_timeout == 3.0
        assert hub.ack_retries == 3
        assert hub.ack_retry_backoff == 0.5
        assert hub.keepalive_interval == 30.0

    def test_init_kwargs_override(self):
        hub = Hub(
            host="192.168.1.100",
            ack_timeout=5.0,
            ack_retries=7,
            ack_retry_backoff=1.5,
            keepalive_interval=60.0,
        )
        assert hub.ack_timeout == 5.0
        assert hub.ack_retries == 7
        assert hub.ack_retry_backoff == 1.5
        assert hub.keepalive_interval == 60.0

    @pytest.mark.asyncio
    async def test_runtime_reconfiguration(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        hub.ack_timeout = 0.01
        hub.ack_retries = 1
        mock_transport.send = MagicMock()

        with pytest.raises(TimeoutError):
            await hub.send_command(
                CommandType.GET_HUB_INFO.to_bytes(4, "big"),
                bytes.fromhex("F000"),
                b"\x00" * 7,
            )
        assert mock_transport.send.call_count == 1

    @pytest.mark.asyncio
    async def test_backoff_between_attempts(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        hub.ack_timeout = 0.01
        hub.ack_retries = 3
        hub.ack_retry_backoff = 0.05
        mock_transport.send = MagicMock()

        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            with pytest.raises(TimeoutError):
                await hub.send_command(
                    CommandType.GET_HUB_INFO.to_bytes(4, "big"),
                    bytes.fromhex("F000"),
                    b"\x00" * 7,
                )
        assert mock_transport.send.call_count == 3
        assert mock_sleep.await_count == 2
        mock_sleep.assert_awaited_with(0.05)

    @pytest.mark.asyncio
    async def test_per_call_args_win(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        hub.ack_retries = 5
        mock_transport.send = MagicMock(
            side_effect=lambda buffer: hub.rec_message(b"")
        )
        await hub.send_command(
            CommandType.GET_HUB_INFO.to_bytes(4, "big"),
            bytes.fromhex("F000"),
            b"\x00" * 7,
            timeout=1.0,
            retries=1,
        )
        assert mock_transport.send.call_count == 1

    @pytest.mark.asyncio
    async def test_keepalive_interval_used(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        hub.keepalive_interval = 0.05
        mock_transport.send = MagicMock()

        async def hang(*args, **kwargs):
            await asyncio.Event().wait()

        mock_transport.receive = AsyncMock(side_effect=hang)
        task = asyncio.create_task(hub.response_parser())
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        mock_transport.send.assert_called_with(
            const.HEADER + CommandType.PING.to_bytes(4, "big")
        )
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `python -m pytest tests/test_hub.py::TestHubConfig -q --tb=line`
Expected: FAIL/ERROR — `TypeError: __init__() got an unexpected keyword argument 'ack_timeout'` (and the attribute assertions fail on the `hub` fixture).

- [ ] **Step 4: Implement the config surface and retry path**

In `aiopulse/hub.py`, next to `HANDSHAKE_TIMEOUT = 30.0` add:

```python
ACK_TIMEOUT = 3.0
ACK_RETRIES = 3
ACK_RETRY_BACKOFF = 0.5
KEEPALIVE_INTERVAL = 30.0
```

In `Hub.__init__`, extend the signature (keep `loop` and its deprecation handling exactly as-is) with:

```python
        ack_timeout: float = ACK_TIMEOUT,
        ack_retries: int = ACK_RETRIES,
        ack_retry_backoff: float = ACK_RETRY_BACKOFF,
        keepalive_interval: float = KEEPALIVE_INTERVAL,
```

and in the body (next to `self.sequence: int = 4`) add:

```python
        self.ack_timeout = ack_timeout
        self.ack_retries = ack_retries
        self.ack_retry_backoff = ack_retry_backoff
        self.keepalive_interval = keepalive_interval
```

In `send_command`, change the signature defaults and docstring Args:

```python
        timeout: float | None = None,
        retries: int | None = None,
```

and after the handshake block, before the `async with self.command_lock:` add:

```python
        if timeout is None:
            timeout = self.ack_timeout
        if retries is None:
            retries = self.ack_retries
```

In the retry loop, at the end of each failed attempt (after the `except TimeoutError: ... warning`), add the backoff pause:

```python
                if _attempt + 1 < retries:
                    await asyncio.sleep(self.ack_retry_backoff)
```

In `response_parser`, replace `async with asyncio.timeout(30):` with:

```python
                async with asyncio.timeout(self.keepalive_interval):
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python -m pytest tests/test_hub.py::TestHubConfig -q`
Expected: PASS (6 tests). Then `python -m pytest tests/ -q` — full suite green (health's explicit `timeout=2.0, retries=1` keeps working; `test_send_command_timeout_retries` passes explicit values; the integration stubs are unaffected).

- [ ] **Step 6: Lint and typecheck**

Run: `python -m ruff check aiopulse tests && python -m mypy aiopulse`
Expected: no errors.

- [ ] **Step 7: Add the CHANGELOG entries**

In `CHANGELOG.md`'s `[Unreleased]` section:

```markdown
### Added
- Per-hub send policy configuration: `ack_timeout`, `ack_retries`, `ack_retry_backoff`, `keepalive_interval` (module constants as defaults, settable at init and at runtime)

### Changed
- Retries pause `ack_retry_backoff` between attempts instead of hammering immediately
```

(merge with existing `[Unreleased]` Added/Changed bullets; only these two lines are new.)

- [ ] **Step 8: Commit**

```bash
git add aiopulse/hub.py tests/test_hub.py CHANGELOG.md
git commit -m "feat: make send policy configurable per hub"
```

---

## Self-Review Notes

- Spec coverage: §1 constants/kwargs/attributes → Step 4; §2 call-time resolution → Step 4 (`None` sentinels) + tests 2/5 (runtime reconfiguration, per-call wins); §3 backoff → Step 4 + test 3; testing list 1-6 → Steps 2/5/6; delivery → Steps 1/7/8.
- Type consistency: `timeout: float | None` / `retries: int | None` used identically in Step 4; attribute names identical across Steps 2 and 4; constants match test 1's literals.
- Note: `test_defaults_match_constants` pins the literal values (3.0/3/0.5/30.0) — if a constant is retuned, the test documents the new default deliberately.
