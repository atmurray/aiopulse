# TCP Frame Reassembly Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Inbound frames that span TCP reads are buffered until complete instead of being discarded.

**Architecture:** A pure `utils.frame_length()` helper owns the frame-boundary rule (the same `msg_end` math `response_parse` uses today). `Hub.get_response` accumulates `protocol.receive()` chunks in `Hub._recv_buffer` and returns exactly one complete frame per call, preserving its existing contract (full frame when no target; `frame[n:]` after prefix check when a target is given). Spec: `docs/superpowers/specs/2026-12-21-tcp-frame-reassembly-design.md`.

**Tech Stack:** Python 3.12+, asyncio, pytest + pytest-asyncio (asyncio_mode=auto), mypy, ruff (line-length 88), black.

## Global Constraints

- Python `>=3.12`; no new dependencies beyond existing `psutil`.
- Formatting: black, `line-length = 88`; ruff rules `E,F,I,N,W,UP` (N818 ignored).
- `CancelledError` must never be swallowed; it propagates.
- Every await in send/connect/receive paths must have a bound.
- TDD: failing test first, minimal implementation, full suite + `ruff` + `mypy` green at each task end.
- Artifact hygiene: every artifact states only first-principles reasoning (standard byte-stream framing); no provenance references, no comparative phrasing about other software, no external source paths.

---

## File Structure

| File | Responsibility |
|---|---|
| `aiopulse/utils.py` (modify) | `frame_length()` — single definition of the inbound frame boundary |
| `aiopulse/hub.py` (modify) | `_recv_buffer` reassembly in `get_response`; `response_parse` uses the helper; buffer resets in `connect`/`disconnect` |
| `tests/test_utils.py` (modify) | Unit tests for `frame_length` |
| `tests/test_hub.py` (modify) | Reassembly/contract tests for `get_response` |
| `CHANGELOG.md` (modify) | `[Unreleased]` entry |

---

### Task 1: Frame boundary helper and reassembly

**Files:**
- Modify: `aiopulse/utils.py` (after `unpack_roller_percent`, ~line 85)
- Modify: `aiopulse/hub.py` (`__init__` ~line 44, `connect` ~line 185, `disconnect` ~line 265, `get_response` ~line 275, `response_parse` ~line 655)
- Test: `tests/test_utils.py`, `tests/test_hub.py`
- Modify: `CHANGELOG.md`

**Interfaces:**
- Consumes: `aiopulse.errors.InvalidResponseException`, `NotConnectedException`; `Hub.protocol.receive() -> bytes`; `const.HEADER`.
- Produces: `aiopulse.utils.frame_length(buffer: bytes) -> int | None`; `Hub._recv_buffer: bytes`; `Hub.get_response(target_response: bytes | None = None) -> bytes` (contract unchanged except frame-boundedness and `NotConnectedException` on EOF).

- [ ] **Step 1: Create the work branch**

```bash
git checkout -b fix/tcp-frame-reassembly
```

- [ ] **Step 2: Write the failing `frame_length` tests**

Add to `tests/test_utils.py` (add `import pytest` and `from aiopulse.errors import InvalidResponseException` to the file's imports if not present; `import aiopulse.utils as utils` is already the established import form):

```python
class TestFrameLength:
    def test_single_block_frame(self):
        frame = bytes.fromhex("00000003") + b"\x05" + b"\x00" * 5
        assert utils.frame_length(frame) == 10

    def test_multi_block_frame(self):
        frame = bytes.fromhex("00000003") + b"\xc8\x02" + b"\x00" * 10
        assert utils.frame_length(frame) == 334

    def test_short_buffer_magic(self):
        assert utils.frame_length(b"\x00\x00") is None

    def test_short_buffer_length(self):
        assert utils.frame_length(bytes.fromhex("00000003")) is None

    def test_short_buffer_blocks(self):
        assert utils.frame_length(bytes.fromhex("00000003c8")) is None

    def test_bad_magic(self):
        with pytest.raises(InvalidResponseException):
            utils.frame_length(b"\xff" * 8)

    def test_implausible_length(self):
        frame = bytes.fromhex("00000003") + b"\xc8\x02" + b"\x00" * 10
        with patch("aiopulse.utils.MAX_FRAME_LENGTH", 64):
            with pytest.raises(InvalidResponseException):
                utils.frame_length(frame)
```

(`test_single_block_frame`: end = 5 + 5 = 10. `test_multi_block_frame`: msg_len=200>127, msg_blocks=2, end = 6 + 200 + 128 = 334. The patch target requires `from unittest.mock import patch` in the imports.)

- [ ] **Step 3: Run the tests to verify they fail**

Run: `python -m pytest tests/test_utils.py -v`
Expected: FAIL — `AttributeError: module 'aiopulse.utils' has no attribute 'frame_length'` (or equivalent) on every test.

- [ ] **Step 4: Implement `frame_length`**

In `aiopulse/utils.py`, add the import and the constant + function (module already documents serialisation helpers; raise via the project's error type):

```python
from aiopulse.errors import InvalidResponseException

MAX_FRAME_LENGTH = 65535


def frame_length(buffer: bytes) -> int | None:
    """Byte length of the inbound frame at the start of buffer.

    Args:
        buffer: Bytes buffer to inspect.

    Returns:
        Frame length in bytes, or None if the buffer is too short to
        contain a complete frame header/length prefix.

    Raises:
        InvalidResponseException: If the frame magic is wrong or the
            computed frame length is implausible.
    """
    if len(buffer) < 4:
        return None
    if buffer[0:4] != bytes.fromhex("00000003"):
        raise InvalidResponseException("Invalid frame magic", response=buffer[:4])
    if len(buffer) < 5:
        return None
    msg_len = buffer[4]
    ptr = 5
    msg_blocks = 1
    if msg_len > 127:
        if len(buffer) < 6:
            return None
        msg_blocks = buffer[5]
        ptr = 6
    msg_end = ptr + msg_len + 128 * (msg_blocks - 1)
    if msg_end > MAX_FRAME_LENGTH:
        raise InvalidResponseException(
            f"Implausible frame length: {msg_end}", response=buffer[:ptr]
        )
    return msg_end
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python -m pytest tests/test_utils.py -v`
Expected: PASS (7 tests).

- [ ] **Step 6: Write the failing `get_response` reassembly tests**

Add to `tests/test_hub.py` (imports already include `asyncio`, `AsyncMock`, `MagicMock`, `patch`, `pytest`, error types; add `NotConnectedException` to the `aiopulse.errors` import if missing):

```python
class TestGetResponseReassembly:
    @pytest.mark.asyncio
    async def test_frame_split_across_reads(self, hub, mock_transport):
        frame = bytes.fromhex("00000003") + b"\x0a" + b"x" * 10
        mock_transport.receive = AsyncMock(side_effect=[frame[:6], frame[6:]])
        result = await hub.get_response()
        assert result == frame

    @pytest.mark.asyncio
    async def test_frame_split_three_ways(self, hub, mock_transport):
        frame = bytes.fromhex("00000003") + b"\x0a" + b"y" * 10
        mock_transport.receive = AsyncMock(
            side_effect=[frame[:2], frame[2:9], frame[9:]]
        )
        result = await hub.get_response()
        assert result == frame

    @pytest.mark.asyncio
    async def test_two_frames_in_one_chunk(self, hub, mock_transport):
        frame1 = bytes.fromhex("00000003") + b"\x05" + b"a" * 5
        frame2 = bytes.fromhex("00000003") + b"\x05" + b"b" * 5
        mock_transport.receive = AsyncMock(return_value=frame1 + frame2)
        assert await hub.get_response() == frame1
        assert await hub.get_response() == frame2

    @pytest.mark.asyncio
    async def test_partial_tail_preserved(self, hub, mock_transport):
        frame1 = bytes.fromhex("00000003") + b"\x05" + b"a" * 5
        frame2 = bytes.fromhex("00000003") + b"\x05" + b"b" * 5
        mock_transport.receive = AsyncMock(
            side_effect=[frame1 + frame2[:4], frame2[4:]]
        )
        assert await hub.get_response() == frame1
        assert await hub.get_response() == frame2

    @pytest.mark.asyncio
    async def test_target_prefix_split_frame(self, hub, mock_transport):
        target = b"\x07\x00\x00\x00"
        frame = bytes.fromhex("00000003") + target + b"\x00" * 3
        mock_transport.receive = AsyncMock(side_effect=[frame[:5], frame[5:]])
        result = await hub.get_response(target)
        assert result == b"\x00" * 4

    @pytest.mark.asyncio
    async def test_target_mismatch_raises(self, hub, mock_transport):
        frame = bytes.fromhex("00000003") + b"\x07\x00\x00\x00" + b"\x00" * 3
        mock_transport.receive = AsyncMock(return_value=frame)
        with pytest.raises(InvalidResponseException):
            await hub.get_response(b"\x01\x02\x03\x04")

    @pytest.mark.asyncio
    async def test_empty_read_raises_not_connected(self, hub, mock_transport):
        mock_transport.receive = AsyncMock(return_value=b"")
        with pytest.raises(NotConnectedException):
            await hub.get_response()

    @pytest.mark.asyncio
    async def test_bad_magic_raises(self, hub, mock_transport):
        mock_transport.receive = AsyncMock(return_value=b"\xff" * 8)
        with pytest.raises(InvalidResponseException):
            await hub.get_response()
```

(`test_target_prefix_split_frame`: frame bytes `[4:8]` must equal `target`, and `msg_len = frame[4] = 7` gives a frame length of `5 + 7 = 12`, so the frame is 12 bytes and the payload after the 8-byte prefix is 4 zero bytes.)

- [ ] **Step 7: Run the tests to verify they fail**

Run: `python -m pytest tests/test_hub.py::TestGetResponseReassembly -v`
Expected: FAIL — `test_frame_split_across_reads` raises `InvalidResponseException` or returns a partial frame; `test_empty_read_raises_not_connected` loops or returns `b""` instead of raising; the multi-frame tests lose frame2.

- [ ] **Step 8: Implement reassembly in `Hub`**

In `aiopulse/hub.py` `__init__`, immediately after `self._ack_event: asyncio.Event = asyncio.Event()` add:

```python
        self._recv_buffer: bytes = b""
```

At the start of `connect()` (first line inside the method body) add:

```python
        self._recv_buffer = b""
```

In `disconnect()`, immediately before `self.handshake.clear()` add:

```python
        self._recv_buffer = b""
```

Replace the entire `get_response` method with:

```python
    async def get_response(self, target_response: bytes | None = None) -> bytes:
        """Get the next complete response frame from the hub.

        Frames may span TCP reads; partial data is buffered until a
        complete frame is available.

        Args:
            target_response: Optional response type the frame must begin
                with (header + target prefix match).

        Returns:
            Without target_response, the complete frame including magic.
            With target_response, the frame after the header + target
            prefix.

        Raises:
            InvalidResponseException: If the frame is invalid or does not
                match target_response.
            NotConnectedException: If the connection is closed.
        """
        while True:
            if self._recv_buffer:
                frame_len = utils.frame_length(self._recv_buffer)
                if frame_len is not None and frame_len <= len(self._recv_buffer):
                    frame = self._recv_buffer[:frame_len]
                    self._recv_buffer = self._recv_buffer[frame_len:]
                    break
            data = await self.protocol.receive()
            if not data:
                raise errors.NotConnectedException("Connection closed by hub")
            self._recv_buffer += data
        if not target_response:
            return frame
        length = len(const.HEADER + target_response)
        if frame[0:length] != const.HEADER + target_response:
            raise errors.InvalidResponseException
        return frame[length:]
```

In `response_parse`, replace the frame-length computation inside the `try` block:

```python
            try:
                msg_len, ptr = utils.unpack_int(response, ptr, 1)
                msg_blocks = 1

                if msg_len > 127:
                    msg_blocks, ptr = utils.unpack_int(response, ptr, 1)

                msg_end = ptr + msg_len + 128 * (msg_blocks - 1)

                if msg_end > len(response):
                    raise errors.InvalidResponseException
```

with:

```python
            try:
                msg_end = utils.frame_length(response)
                if msg_end is None or msg_end > len(response):
                    raise errors.InvalidResponseException

                msg_len, ptr = utils.unpack_int(response, ptr, 1)
                msg_blocks = 1

                if msg_len > 127:
                    msg_blocks, ptr = utils.unpack_int(response, ptr, 1)
```

(The parse below this point — the 2-byte skip, `mtype`, `message = response[ptr:msg_end]`, `response = response[msg_end:]` — is unchanged.)

- [ ] **Step 9: Run the tests to verify they pass**

Run: `python -m pytest tests/test_hub.py::TestGetResponseReassembly tests/test_utils.py -v`
Expected: PASS (15 tests). Then `python -m pytest tests/ -q` — full suite green (existing parser/handshake tests exercise complete frames and must not change behavior; if `tests/test_hub.py::TestHubDiscover::test_discover_with_hub` flakes, re-run once — pre-existing).

- [ ] **Step 10: Lint and typecheck**

Run: `python -m ruff check aiopulse tests && python -m mypy aiopulse`
Expected: no errors.

- [ ] **Step 11: Add the CHANGELOG entry**

In `CHANGELOG.md`, insert directly below the `and this project adheres to [Semantic Versioning]...` line:

```markdown
## [Unreleased]

### Fixed
- Inbound frames split across TCP reads were discarded as protocol errors; frames are now reassembled and a closed connection is reported instead of spinning
```

- [ ] **Step 12: Commit**

```bash
git add aiopulse/utils.py aiopulse/hub.py tests/test_utils.py tests/test_hub.py CHANGELOG.md
git commit -m "fix: reassemble inbound frames across tcp reads"
```

---

## Self-Review Notes

- Spec coverage: §1 helper → Steps 2-5; §2 reassembly + contract → Steps 6-9 (`test_target_prefix_split_frame` pins `frame[n:]`, `test_two_frames_in_one_chunk`/`test_partial_tail_preserved` pin multi-frame handling); §3 lifecycle → `_recv_buffer` resets (Step 8), EOF (`test_empty_read_raises_not_connected`), timeout survival (buffer is instance state — covered by `test_partial_tail_preserved` semantics); §4 testing list → Steps 2/6; §5 hygiene → Global Constraints; §6 delivery → Step 1.
- One deviation from the spec's test list, deliberate: the spec lists a triggerable oversized-length test — with 1-byte fields the maximum computable length is 32773, so the guard can only fire if `MAX_FRAME_LENGTH` is lowered; the test patches it to 64 (still covers the guard).
- Type consistency: `frame_length(buffer: bytes) -> int | None` identical in Steps 4 and 8; `_recv_buffer` name identical throughout; `MAX_FRAME_LENGTH` patch target matches the definition site.
