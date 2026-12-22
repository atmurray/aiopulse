# TLV Records — Health Path — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a TLV record codec and rewire the health request/response path to use it.

**Architecture:** Pure `encode_tlv`/`decode_tlvs` helpers in `utils.py`; `TLVCode` enum in `const.py`; `get_health` builds its register-read records via the encoder; `response_rollerhealth` decodes the record stream and reads battery volts from the `READ_DATA` blob. Spec: `docs/superpowers/specs/2026-12-22-tlv-health-path-design.md`.

**Tech Stack:** Python 3.12+, asyncio, pytest + pytest-asyncio (asyncio_mode=auto), mypy, ruff (line-length 88), black.

## Global Constraints

- Python `>=3.12`; no new dependencies beyond existing `psutil`.
- Formatting: black, `line-length = 88`; ruff rules `E,F,I,N,W,UP` (N818 ignored).
- Logs use the existing `f"{self.hub.host}:{self.name}: ..."` / `f"{self.host}: ..."` conventions.
- `CancelledError` must never be swallowed; it propagates.
- TDD: failing test first, minimal implementation, full suite + `ruff` + `mypy` green.
- Artifact hygiene: protocol facts stated plainly; no provenance references.

---

## File Structure

| File | Responsibility |
|---|---|
| `aiopulse/const.py` (modify) | `TLVCode` IntEnum (READ_COUNT/READ_ADDRESS/READ_DATA) |
| `aiopulse/utils.py` (modify) | `encode_tlv`, `decode_tlvs` |
| `aiopulse/roller.py` (modify) | `HEALTH_REGISTER_*` constants; `get_health` request builder |
| `aiopulse/hub.py` (modify) | `response_rollerhealth` record decoding |
| `tests/conftest.py` (modify) | shared `build_health_response` helper |
| `tests/test_utils.py`, `tests/test_roller.py`, `tests/test_hub.py` (modify) | codec tests, round-trip test, migrated helper call sites |
| `CHANGELOG.md` (modify) | `[Unreleased]` entry |

---

### Task 1: TLV codec and health rewire

**Files:** as above.

**Interfaces:**
- Consumes: `utils.pack_int`/`unpack_int`; `errors.InvalidResponseException`; the existing `get_health`/`response_rollerhealth` envelopes (unchanged).
- Produces: `utils.encode_tlv(code: int, value: bytes) -> bytes`; `utils.decode_tlvs(data: bytes) -> list[tuple[int, bytes]]`; `const.TLVCode` with `READ_COUNT = 0x0241`, `READ_ADDRESS = 0x0242`, `READ_DATA = 0x0243`; `roller.HEALTH_REGISTER_ADDRESS = 4`, `roller.HEALTH_REGISTER_COUNT = 14`; `tests.conftest.build_health_response(roller_id: int, response_sn: int) -> bytes`.

- [ ] **Step 1: Create the work branch**

```bash
git checkout -b fix/tlv-health-path
```

- [ ] **Step 2: Write the failing codec tests**

Add to `tests/test_utils.py` (add `encode_tlv`, `decode_tlvs` to the import list):

```python
class TestTlv:
    def test_encode_layout(self):
        assert encode_tlv(0x0241, b"\x0e") == bytes.fromhex("410201000e")

    def test_round_trip(self):
        data = encode_tlv(0x0241, b"\x0e") + encode_tlv(0x0243, b"\x00" * 14)
        assert decode_tlvs(data) == [(0x0241, b"\x0e"), (0x0243, b"\x00" * 14)]

    def test_stops_at_terminator(self):
        data = encode_tlv(0x0241, b"\x0e") + b"\xff\x00"
        assert decode_tlvs(data) == [(0x0241, b"\x0e")]

    def test_stops_at_end(self):
        data = encode_tlv(0x0242, b"\x04")
        assert decode_tlvs(data) == [(0x0242, b"\x04")]

    def test_truncated_record_raises(self):
        with pytest.raises(InvalidResponseException):
            decode_tlvs(bytes.fromhex("41020a000e"))
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `python -m pytest tests/test_utils.py -q --tb=line`
Expected: FAIL/ERROR — `ImportError: cannot import name 'encode_tlv'`.

- [ ] **Step 4: Implement the codec**

Add to `aiopulse/const.py` (after `ResponseType`):

```python
class TLVCode(IntEnum):
    """TLV record codes used in message bodies."""

    READ_COUNT = 0x0241
    READ_ADDRESS = 0x0242
    READ_DATA = 0x0243
```

Add to `aiopulse/utils.py` (after `frame_length`):

```python
def encode_tlv(code: int, value: bytes) -> bytes:
    """Encode one record: LE u16 code, LE u16 length, then value.

    Args:
        code: Record code.
        value: Record value bytes.

    Returns:
        Encoded record bytes.
    """
    return pack_int(code, 2) + pack_int(len(value), 2) + value


def decode_tlvs(data: bytes) -> list[tuple[int, bytes]]:
    """Decode consecutive records from data into (code, value) pairs.

    Stops at a record whose code begins with 0xff (the message
    terminator) or at the end of the data.

    Args:
        data: Bytes buffer containing consecutive records.

    Returns:
        List of (code, value) tuples in wire order.

    Raises:
        InvalidResponseException: If a record length extends past the data.
    """
    records: list[tuple[int, bytes]] = []
    i = 0
    while i + 4 <= len(data):
        code, ptr = unpack_int(data, i, 2)
        if code & 0xFF == 0xFF:
            break
        length, ptr = unpack_int(data, ptr, 2)
        if i + 4 + length > len(data):
            raise InvalidResponseException(
                f"Truncated record 0x{code:04x}", response=data[i:]
            )
        records.append((code, data[ptr : ptr + length]))
        i = ptr + length
    return records
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python -m pytest tests/test_utils.py -q`
Expected: PASS (5 new tests).

- [ ] **Step 6: Write the failing health-path tests and migrate the shared helper**

Move `build_health_response` from `tests/test_roller.py` to `tests/conftest.py` (module-level function) with the record-stream body:

```python
def build_health_response(roller_id: int, response_sn: int) -> bytes:
    """Build a response_rollerhealth message: envelope + TLV records."""
    register = b"\x00" + b"\xb4\x64\x28" + b"\x0a\x00" + b"\x00" * 6 + b"\x09\x44"
    return (
        utils.pack_int(response_sn, 2)
        + b"\x00" * 6
        + b"\x01\x01\x06\x00"
        + utils.pack_int(roller_id, 6)
        + utils.encode_tlv(TLVCode.READ_COUNT, b"\x0e")
        + utils.encode_tlv(TLVCode.READ_ADDRESS, b"\x04")
        + utils.encode_tlv(TLVCode.READ_DATA, register)
        + b"\xff\x00"
    )
```

(conftest gains `import aiopulse.utils as utils` and `from aiopulse.const import TLVCode`. `tests/test_roller.py` and `tests/test_hub.py` import it as `from tests.conftest import build_health_response` and delete their local copies / inline message literals. `tests/test_hub.py::test_response_rollerhealth` becomes:

```python
    def test_response_rollerhealth(self, hub):
        roller_mock = MagicMock()
        roller_mock.notify_callback = MagicMock()
        roller_mock.health_updated = MagicMock()
        hub.rollers[1] = roller_mock
        hub.response_rollerhealth(build_health_response(1, 5))
        assert roller_mock.battery == 1
        assert roller_mock.battery_voltage == 10.0
        assert roller_mock.health_updated.call_args.args == (5,)
```

and `tests/test_roller.py` gains the builder round-trip test in `TestRoller`:

```python
    @pytest.mark.asyncio
    async def test_get_health_builds_register_read(self, roller):
        captured = {}

        async def capture(*args, **kwargs):
            captured["message"] = kwargs["message"]
            roller.health_updated()
            return 4

        roller.hub.send_command = AsyncMock(side_effect=capture)
        status = await roller.get_health()
        assert status is HealthStatus.OK
        records = utils.decode_tlvs(captured["message"][16:-1])
        assert records == [
            (TLVCode.READ_COUNT, b"\x0e"),
            (TLVCode.READ_ADDRESS, b"\x04"),
        ]
```

(`tests/test_roller.py` gains `import aiopulse.utils as utils` and `from aiopulse.const import TLVCode`.)

- [ ] **Step 7: Run the tests to verify they fail**

Run: `python -m pytest tests/test_roller.py tests/test_hub.py -q --tb=line`
Expected: the round-trip test and `test_response_rollerhealth` FAIL (the request builder still emits hex literals, the handler still parses fixed offsets; the other integration tests fail too since the new helper's record body is not what the old fixed-offset handler expects).

- [ ] **Step 8: Implement the health rewire**

`aiopulse/roller.py`: after `_LOGGER`, add:

```python
HEALTH_REGISTER_ADDRESS = 4
HEALTH_REGISTER_COUNT = 14
```

and extend the import to `from aiopulse.const import CommandType, TLVCode`. Replace the request body in `get_health`:

```python
        message = (
            bytes.fromhex("0000000000000101")
            + bytes.fromhex("0600")
            + utils.pack_int(int(self.id), 6)
            + utils.encode_tlv(TLVCode.READ_COUNT, bytes([HEALTH_REGISTER_COUNT]))
            + utils.encode_tlv(TLVCode.READ_ADDRESS, bytes([HEALTH_REGISTER_ADDRESS]))
            + bytes.fromhex("ff")
        )
```

`aiopulse/hub.py`: extend the const import to include `TLVCode`. In `response_rollerhealth`, after the `response_sn`/`roller_id` parsing, replace the fixed skips and charge extraction with:

```python
        records = utils.decode_tlvs(message[ptr:])
        for code, value in records:
            _LOGGER.debug(f"{self.host}: record 0x{code:04x}: {value.hex()}")
        read_data = next(
            (value for code, value in records if code == TLVCode.READ_DATA), None
        )
        if read_data is None or len(read_data) < 6:
            raise errors.InvalidResponseException(
                "Missing register data in health response", response=message
            )
        charge_int, charge_fraction = read_data[4], read_data[5]
        charge: float = charge_int + charge_fraction / 256.0
        roller_battery = utils.battery_from_voltage(charge)
        _LOGGER.debug(f"Battery: {charge} {roller_battery}")
```

(the `if roller_id in self.rollers:` tail with `battery_voltage`/`battery` assignment, `health_updated(response_sn)`, `notify_callback()` is unchanged).

- [ ] **Step 9: Run the tests to verify they pass**

Run: `python -m pytest tests/ -q`
Expected: PASS (full suite green — the migrated helper keeps `battery == 1` / `battery_voltage == 10.0`, SN correlation, stale rejection, wrap boundary, and the new codec/round-trip tests).

- [ ] **Step 10: Lint and typecheck**

Run: `python -m ruff check aiopulse tests && python -m mypy aiopulse`
Expected: no errors.

- [ ] **Step 11: Add the CHANGELOG entry**

In `CHANGELOG.md`'s `[Unreleased]` `### Changed` section, add:

```markdown
- Health requests and responses are built and parsed as TLV records (behavior preserving)
```

- [ ] **Step 12: Commit**

```bash
git add aiopulse/const.py aiopulse/utils.py aiopulse/roller.py aiopulse/hub.py tests/conftest.py tests/test_utils.py tests/test_roller.py tests/test_hub.py CHANGELOG.md
git commit -m "refactor: parse and build health messages as tlv records"
```

---

## Self-Review Notes

- Spec coverage: codec contract → Steps 2-5; health rewire + blob map → Steps 6-9; testing 1-4 → Steps 2/6/9/10; hygiene → constraints; delivery → Steps 1/11/12.
- Type consistency: `encode_tlv(code: int, value: bytes) -> bytes` / `decode_tlvs(data: bytes) -> list[tuple[int, bytes]]` identical in Steps 2/4/6/8; `build_health_response(roller_id: int, response_sn: int)` identical in Steps 6/8 call sites; `TLVCode.READ_*` used identically throughout.
- Round-trip slice note: the builder test decodes `captured["message"][16:-1]` — the 16-byte outbound prefix and the trailing `ff`; the decoder would also stop at `ff` unaided.
