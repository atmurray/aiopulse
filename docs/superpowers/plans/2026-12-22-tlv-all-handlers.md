# TLV Records — All Inbound Handlers — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reframe every inbound message handler to parse TLV records via the shared codec and envelope helper.

**Architecture:** `utils.parse_envelope` strips the universal `seq`/`MARKER` prefix; `utils.percent_from_records` centralises the position decode; each handler extracts its fields by record code and groups list entries by their leading id record. Spec: `docs/superpowers/specs/2026-12-22-tlv-all-handlers-design.md`.

**Tech Stack:** Python 3.12+, asyncio, pytest + pytest-asyncio (asyncio_mode=auto), mypy, ruff (line-length 88), black.

## Global Constraints

- Python `>=3.12`; no new dependencies beyond existing `psutil`.
- Formatting: black, `line-length = 88`; ruff rules `E,F,I,N,W,UP` (N818 ignored).
- Logs use the existing `f"{self.host}: ..."` / `f"{self.hub.host}:{self.name}: ..."` conventions.
- `CancelledError` must never be swallowed; it propagates.
- TDD: failing test first per task; full suite + `ruff` + `mypy` green at each task end.
- Artifact hygiene: protocol facts stated plainly; no provenance references.

---

## File Structure

| File | Responsibility |
|---|---|
| `aiopulse/const.py` (modify) | Full `TLVCode` enum |
| `aiopulse/utils.py` (modify) | `parse_envelope`, `percent_from_records`; remove `unpack_roller_percent` |
| `aiopulse/hub.py` (modify) | All nine handlers |
| `tests/conftest.py` (modify) | `build_message_body` helper |
| `tests/test_utils.py`, `tests/test_hub.py` (modify) | Foundation tests; handler fixtures rebuilt as record streams |
| `CHANGELOG.md` (modify) | `[Unreleased]` entries |

---

### Task 1: Envelope helper, percent helper, record codes

**Files:**
- Modify: `aiopulse/const.py`, `aiopulse/utils.py`
- Modify: `tests/conftest.py`, `tests/test_utils.py`

**Interfaces:**
- Consumes: `utils.decode_tlvs`/`encode_tlv` (Task from sub-project 1).
- Produces: `TLVCode` full enum; `utils.parse_envelope(data: bytes) -> tuple[int, list[tuple[int, bytes]]]`; `utils.percent_from_records(records: list[tuple[int, bytes]]) -> tuple[int, int]`; `tests.conftest.build_message_body(seq: int, records: list[tuple[int, bytes]]) -> bytes`.

- [ ] **Step 1: Create the work branch**

```bash
git checkout -b fix/tlv-all-handlers
```

- [ ] **Step 2: Write the failing foundation tests**

Add to `tests/test_utils.py` (extend the import list with `parse_envelope`, `percent_from_records`; add `from aiopulse.const import TLVCode`):

```python
class TestParseEnvelope:
    def test_extracts_seq_and_drops_marker(self):
        body = (
            encode_tlv(7, b"")
            + encode_tlv(0x0000, b"")
            + encode_tlv(TLVCode.ROLLER_ID, b"\x01" * 6)
        )
        seq, records = parse_envelope(body)
        assert seq == 7
        assert records == [(TLVCode.ROLLER_ID, b"\x01" * 6)]

    def test_no_envelope_returns_all(self):
        records = parse_envelope(encode_tlv(TLVCode.NAME, b"x"))
        assert records == (0, [(TLVCode.NAME, b"x")])


class TestPercentFromRecords:
    def test_up_opcode_means_zero(self):
        assert percent_from_records([(TLVCode.MOVE_VALUE, b"\x10")]) == (0, 0)

    def test_down_opcode_means_full(self):
        assert percent_from_records([(TLVCode.MOVE_VALUE, b"\x12")]) == (100, 0)

    def test_blob_percent_and_flags(self):
        records = [
            (TLVCode.MOVE_VALUE, b"\x19"),
            (TLVCode.POSITION_BLOB, b"\x03\x11\x7f"),
        ]
        assert percent_from_records(records) == (0x11, 0x7F)

    def test_missing_records_default_zero(self):
        assert percent_from_records([]) == (0, 0)
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `python -m pytest tests/test_utils.py -q --tb=line`
Expected: FAIL/ERROR — `ImportError` / `AttributeError` for `parse_envelope` and `percent_from_records`.

- [ ] **Step 4: Implement the helpers and the enum**

Replace the whole `TLVCode` class in `aiopulse/const.py` with:

```python
class TLVCode(IntEnum):
    """TLV record codes used in message bodies."""

    MARKER = 0x0000
    DISCOVER_DATA = 0x000C
    COUNT = 0x0010
    NAME = 0x000E
    TYPE = 0x000F
    ROLLER_ID = 0x0101
    ITEM_ID = 0x0102
    MOVE_VALUE = 0x0103
    POSITION_BLOB = 0x0104
    ROOM_REF = 0x0200
    SCENE_ID = 0x0210
    SCENE_MODE = 0x0213
    TIMER_STATE = 0x0221
    TIMER_DAYS = 0x0222
    SCENE_TAIL = 0x0252
    TIMER_HOUR = 0x023B
    TIMER_MINUTE = 0x023C
    TIMER_TYPE = 0x023D
    READ_COUNT = 0x0241
    READ_ADDRESS = 0x0242
    READ_DATA = 0x0243
    HUB_FIRMWARE = 0x0253
    HUB_UNKNOWN = 0x0254
    HUB_WIFI = 0x0255
    HUB_MAC = 0x0256
    HUB_IP = 0x0257
    SERIAL = 0x0278
```

In `aiopulse/utils.py` add `from aiopulse.const import TLVCode` to the imports and append:

```python
def parse_envelope(data: bytes) -> tuple[int, list[tuple[int, bytes]]]:
    """Decode a message body into its sequence echo and records.

    The body begins with an empty record whose code is the sequence
    echo, followed by an empty MARKER record.

    Args:
        data: Message body bytes.

    Returns:
        Tuple of (sequence echo, remaining records).
    """
    records = decode_tlvs(data)
    seq = 0
    if records and records[0][1] == b"":
        seq = records[0][0]
        records = records[1:]
    if records and records[0] == (TLVCode.MARKER, b""):
        records = records[1:]
    return seq, records


def percent_from_records(records: list[tuple[int, bytes]]) -> tuple[int, int]:
    """Extract (percent, flags) from move and position records.

    Args:
        records: Decoded message records.

    Returns:
        Tuple of (closed percent 0-100, flags byte).
    """
    move = next((value for code, value in records if code == TLVCode.MOVE_VALUE), None)
    blob = next(
        (value for code, value in records if code == TLVCode.POSITION_BLOB), None
    )
    if move == b"\x10":
        percent = 0
    elif move == b"\x12":
        percent = 100
    elif blob is not None and len(blob) >= 2:
        percent = blob[1]
    else:
        percent = 0
    flags = blob[2] if blob is not None and len(blob) >= 3 else 0
    return percent, flags
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python -m pytest tests/test_utils.py -q`
Expected: PASS.

- [ ] **Step 6: Add the shared body builder**

In `tests/conftest.py` (imports already include `utils` and `TLVCode`):

```python
def build_message_body(seq: int, records: list[tuple[int, bytes]]) -> bytes:
    """Build a handler message body: seq record, marker, then records."""
    body = utils.encode_tlv(seq, b"") + utils.encode_tlv(TLVCode.MARKER, b"")
    for code, value in records:
        body += utils.encode_tlv(code, value)
    return body + b"\xff\x00"
```

- [ ] **Step 7: Commit**

```bash
git add aiopulse/const.py aiopulse/utils.py tests/test_utils.py tests/conftest.py
git commit -m "feat: add message envelope parsing and shared percent decode"
```

---

### Task 2: List handlers

**Files:**
- Modify: `aiopulse/hub.py` (`response_roomlist` ~444, `response_rollerlist` ~406, `response_scenelist` ~476, `response_timerlist` ~507)
- Modify: `tests/test_hub.py` (fixtures for the four list tests + new order-independence tests)

**Interfaces:**
- Consumes: `utils.parse_envelope`, `utils.percent_from_records`, `TLVCode`, `build_message_body`.
- Produces: record-based `response_roomlist`, `response_rollerlist`, `response_scenelist`, `response_timerlist` (same observable effects on `self.rooms`/`self.rollers`/`self.scenes`/`self.timers`).

- [ ] **Step 1: Write the failing fixtures and order tests**

In `tests/test_hub.py`, rebuild each list fixture via `build_message_body` (import it alongside `build_health_response`). The room list fixture:

```python
        message = build_message_body(
            5,
            [
                (TLVCode.COUNT, b"\x01"),
                (TLVCode.ROOM_REF, utils.pack_int(0x01010101, 4) + b"\x00" * 4),
                (TLVCode.TYPE, b"\x03"),
                (TLVCode.NAME, b"Living"),
            ],
        )
```

(the exact seq value is irrelevant to the handlers; keep `5` uniformly. Preserve each fixture's semantic values from the old literals: room `0x01010101`/"Living"/icon 3; roller entries with their four rollers' ids/serials/names/types; scenes `0x01010101`-style ids/"SceneTim" names; timer "Timer1" with state 1, hour 7, minute 30, days 0x7f, type `b"\x00\x01\x03\x01"`, device percent 0x32; and the scene-timer variant with scene id `b"\x01\x01\x01\x01"`.) The old asserts stay untouched.

Add one order-independence test per entry style; the room variant:

```python
    def test_response_roomlist_record_order_independent(self, hub):
        message = build_message_body(
            5,
            [
                (TLVCode.NAME, b"Living"),
                (TLVCode.TYPE, b"\x03"),
                (TLVCode.ROOM_REF, utils.pack_int(0x01010101, 4) + b"\x00" * 4),
            ],
        )
        hub.response_roomlist(message)
        assert hub.rooms[b"\x01\x01\x01\x01"].name == "Living"
        assert hub.rooms[b"\x01\x01\x01\x01"].icon == 3
```

(verify the room-id key form against the fixture's assertion; roller/scene/timer variants reorder the same way against their existing assertions.)

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_hub.py -k "roomlist or rollerlist or scenelist or timerlist or record_order" -q --tb=line`
Expected: the order tests FAIL against the fixed-offset parsers; the rebuilt fixtures fail or pass coincidentally — the order tests are the discriminators.

- [ ] **Step 3: Implement the four handlers**

Common shape per handler (list form shown for roomlist; others follow their field maps from the spec):

```python
    def response_roomlist(self, message: bytes) -> None:
        """Receive room list."""
        _, records = utils.parse_envelope(message)
        entries: list[dict[int, bytes]] = []
        for code, value in records:
            if code == TLVCode.ROOM_REF:
                entries.append({})
            if code in (TLVCode.ROOM_REF, TLVCode.TYPE, TLVCode.NAME) and entries:
                entries[-1][code] = value
            elif code != TLVCode.COUNT:
                _LOGGER.debug(f"{self.host}: room record 0x{code:04x}: {value.hex()}")
        for entry in entries:
            room_id = entry.get(TLVCode.ROOM_REF, b"")[:4]
            if not room_id:
                continue
            if room_id not in self.rooms:
                self.rooms[room_id] = aiopulse.Room(self, room_id)
            room = self.rooms[room_id]
            room.icon = entry.get(TLVCode.TYPE, b"\x00")[0]
            room.name = entry.get(TLVCode.NAME, b"").decode("utf-8", "ignore")
            _LOGGER.info(f"{self.host}: Room updated: {room}")
        self.notify_callback(const.UpdateType.rooms)
```

`response_rollerlist`: entries keyed on `ROLLER_ID` — id = `entry[ROLLER_ID]` (6 bytes), `ROOM_REF[:4]`→`room_id`, `TYPE[0]`→`type`, `NAME`→`name` (decode), `SERIAL`→`serial` (decode), `percent_from_records(entry-items)`→`closed_percent`/`flags`; keep the create-if-missing + room linking + `Roller updated:` log; `ITEM_ID` falls into the debug-log else branch.

`response_scenelist`: entries keyed on `SCENE_ID` — `scene_id = entry[SCENE_ID]` (raw bytes key as today), `TYPE[0]`→`icon`, `NAME`→`name`, `SCENE_MODE[0]`→`mode`; `SCENE_TAIL` debug-logged (the old `while message[ptr:ptr+2] == b"R\x02"` loop disappears — decode_tlvs consumes repeats naturally).

`response_timerlist`: entries keyed on `TIMER_ID`... use `TLVCode.ITEM_ID` (0x0102)? No — the timer id record is the entry's leading record; per the fixture it is a 2-byte-code record with a length-prefixed 4/8-byte value — use `TLVCode.ROLLER_ID` (0x0101) for the timer id value as the leading record in the rebuilt fixture and group on it: `TIMER_STATE[0]`→`state`, `TIMER_HOUR[0]`→`hour`, `TIMER_MINUTE[0]`→`minute`, `TIMER_DAYS[0]`→`days`, `TIMER_TYPE`→`timer_type` (compared as raw bytes `b"\x00\x01\x03\x01"` for the device branch), `TYPE[0]`→`icon`, `NAME`→`name`. Device branch: the device-linkage record is `ROLLer_ID` (6-byte device id) + `MOVE_VALUE`/`POSITION_BLOB` for percent via `percent_from_records`; scene branch: `SCENE_ID` link (`hub.scenes[...]` lookup, `scene_timer` flag as today). Keep the existing entity wiring (`hub.timers[...]`, `Timer` construction) exactly as the current code does.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_hub.py -q`
Expected: PASS (rebuilt fixtures + order tests green; existing asserts unchanged).

- [ ] **Step 5: Full suite, lint, typecheck, commit**

```bash
python -m pytest tests/ -q
python -m ruff check aiopulse tests && python -m mypy aiopulse
git add aiopulse/hub.py tests/test_hub.py
git commit -m "refactor: parse list messages as tlv records"
```

---

### Task 3: Singleton handlers, cleanup, release notes

**Files:**
- Modify: `aiopulse/hub.py` (`response_hubinfo` ~285, `response_position` ~578, `response_roller_updated` ~307, `response_discover` ~633, `response_authinfo` ~569)
- Modify: `aiopulse/utils.py` (remove `unpack_roller_percent`), `tests/test_utils.py` (remove its tests)
- Modify: `tests/test_hub.py` (fixtures + one capture-realism test)
- Modify: `CHANGELOG.md`

**Interfaces:**
- Consumes: Task 1 helpers.
- Produces: record-based `response_hubinfo`, `response_position`, `response_roller_updated`, `response_discover`, `response_authinfo`; `utils.unpack_roller_percent` removed.

- [ ] **Step 1: Write the failing fixtures and the capture-realism test**

Rebuild `test_response_hubinfo` / `test_response_position` / `test_response_roller_updated` / `test_response_authinfo` fixtures via `build_message_body` with the same semantic values as their old literals (hub strings "Firm v1"/"Skip"/"WiFi"/"00:11:..""/"1.2.3.4"-style; position `MOVE_VALUE b"\x12"` + `POSITION_BLOB`; roller_updated name "Blind1"/type 1/room `b"\x02\x00\x00\x00"`; authinfo one name string). The capture-realism test:

```python
    def test_hubinfo_from_wire_bytes(self, hub):
        body = bytes.fromhex(
            "0300000000000000530208003030303030303339"
            "54020800303430323030313355020800303048464c504231"
            "56020c0041434346323346423737433057020a0031302e302e302e313131"
        )
        hub.response_hubinfo(body)
        assert hub.firmware_name == "00000039"
        assert hub.wifi_module == "00HFLPB1"
        assert hub.mac_address == "ACCF23FB77C0"
        assert hub.ip_address == "10.0.0.111"
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_hub.py -k "hubinfo or position or roller_updated or authinfo or wire_bytes" -q --tb=line`
Expected: `test_hubinfo_from_wire_bytes` FAILS against the old fixed-offset parse (the record headers land in its string reads) or passes coincidentally — either way the refactor below is driven by it plus the rebuilt fixtures.

- [ ] **Step 3: Implement the five handlers**

`response_hubinfo`: `_, records = utils.parse_envelope(message)`; `fields = dict(records)`; `firmware_name = fields[TLVCode.HUB_FIRMWARE].decode("utf-8", "ignore")` (raise `InvalidResponseException` if missing), `wifi_module`/`mac_address`/`ip_address` from `HUB_WIFI`/`HUB_MAC`/`HUB_IP` (decode, default `""`); `HUB_UNKNOWN` debug-logged; keep the `Hub info: {self}` log and `notify_callback(info)`.

`response_position`: `_, records = utils.parse_envelope(message)`; `roller_id = utils.unpack_int(entry ROLLER_ID value...)` — extract `ROLLER_ID` record value and `utils.unpack_int(value, 0, 6)[0]`; `percent, flags = utils.percent_from_records(records)`; keep the update/log/unknown-roller warning tail unchanged.

`response_roller_updated`: same as position plus `ROOM_REF[:4]`→`room_id`, `TYPE[0]`→`type`, `NAME`→`name` (decode); keep create-if-missing, room linking, `Roller updated:` log, `notify_callback`.

`response_discover`: `_, records = utils.parse_envelope(message)`; require the `DISCOVER_DATA` record (raise `InvalidResponseException` if missing — same as today's length guard); debug-log it; body otherwise `pass` as today.

`response_authinfo`: `_, records = utils.parse_envelope(message)`; debug-log every record; keep the `InvalidResponseException` short-message guard semantics (missing envelope/records → raise when the body is empty).

Then remove `unpack_roller_percent` from `aiopulse/utils.py` and its class from `tests/test_utils.py` (it has no callers left).

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/ -q`
Expected: PASS (all rebuilt fixtures green; `test_hubinfo_from_wire_bytes` green).

- [ ] **Step 5: Lint and typecheck**

Run: `python -m ruff check aiopulse tests && python -m mypy aiopulse`
Expected: no errors.

- [ ] **Step 6: Add the CHANGELOG entries**

In `CHANGELOG.md` `[Unreleased]`:

```markdown
### Changed
- All inbound message handlers parse TLV records (behavior preserving)

### Removed
- `utils.unpack_roller_percent` (superseded by record-based position decoding)
```

- [ ] **Step 7: Commit**

```bash
git add aiopulse/hub.py aiopulse/utils.py tests/test_hub.py tests/test_utils.py CHANGELOG.md
git commit -m "refactor: parse remaining handlers as tlv records"
```

---

## Self-Review Notes

- Spec coverage: envelope/percent helpers + enum → Task 1; handler maps → Tasks 2-3 (every handler row in the spec table has a step); error handling → the missing-record raises in Task 3 Step 3; testing list → Task 1 Step 2 (unit), Task 2 Step 1 (order tests + rebuilt fixtures), Task 3 Step 1 (capture-realism); `unpack_roller_percent` removal → Task 3 Step 3; delivery → Task 1 Step 1 + commits.
- Type consistency: `parse_envelope(data: bytes) -> tuple[int, list[tuple[int, bytes]]]` and `percent_from_records(...) -> tuple[int, int]` used identically in every task; `build_message_body(seq: int, records: list[tuple[int, bytes]]) -> bytes` consistent across fixture steps; `TLVCode` names match the spec table exactly.
- Note: timer-entry codes (`TIMER_STATE`/`HOUR`/`MINUTE`/`DAYS`/`TYPE`) are fixture-derived; the plan's timer fixture defines the wire shape the tests pin.
