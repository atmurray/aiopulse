# TLV Records — All Inbound Handlers — Design

Date: 2026-12-22
Sub-project 2 of 3 (remaining inbound handlers). Sub-project 1 (codec +
health path) is done; sub-project 3 is outbound builders and new commands.

## Problem

Message bodies are record streams, but eight handlers still parse fixed
offsets. A capture sweep shows every message type decodes cleanly as
records, with a universal envelope: `record(code = sn-echo, len 0)` +
`record(MARKER, len 0)` + type-specific records. The existing parsers walk
blind through record headers and land on values by arithmetic accident.

## Record map (verified unless noted)

| code | meaning |
|---|---|
| `0x0000` MARKER | envelope marker, len 0 |
| `0x0010` COUNT | entry count (1 byte) in list messages |
| `0x000e` NAME | name string |
| `0x000f` TYPE | display attr (room icon / roller type / scene icon) |
| `0x0101` ROLLER_ID | 6-byte roller id |
| `0x0200` ROOM_REF | 8 bytes; `[0:4]` is the room id |
| `0x0278` SERIAL | serial string |
| `0x0103` MOVE_VALUE | percent or opcode (`0x10` up, `0x12` down) |
| `0x0104` POSITION_BLOB | `[0]` state, `[1]` percent, `[2]` flags |
| `0x0102` ITEM_ID | 2 bytes, logged only |
| `0x0210` SCENE_ID, `0x0213` SCENE_MODE, `0x0252` SCENE_TAIL | scene entries (`0x0252` repeats) |
| `0x0253`/`0x0255`/`0x0256`/`0x0257` | hub firmware / wifi / MAC / IP |
| `0x0254` HUB_UNKNOWN | logged only |
| `0x000c` DISCOVER_DATA | 6-byte discover payload |
| `0x0221`/`0x023b`/`0x023c`/`0x0222`/`0x023d` | timer state / hour / minute / days / type (from embedded fixture headers; entries unverified on the wire) |

## Design

### 1. Shared pieces

- `utils.parse_envelope(data) -> tuple[int, list[tuple[int, bytes]]]`:
  decode records; `seq = records[0][0]` when `records[0][1] == b""`; drop the
  leading seq record and the `MARKER` record; return `(seq, rest)`.
- `utils.percent_from_records(records) -> tuple[int, int]`:
  `MOVE_VALUE == 0x10` → `(0, _)`; `== 0x12` → `(100, _)`; else
  `POSITION_BLOB[1]`; flags = `POSITION_BLOB[2]`; missing pieces → 0.
  This preserves the current decode exactly, including the opcode special
  cases (verified against real bytes).
- `utils.unpack_roller_percent` is superseded and **removed** (with its
  tests) once no caller remains.
- `TLVCode` gains the table's codes.

### 2. Handlers (body → fields, behavior preserving)

| handler | mapping |
|---|---|
| hubinfo | `0x0253`→`firmware_name`, `0x0255`→`wifi_module`, `0x0256`→`mac_address`, `0x0257`→`ip_address`; `0x0254` logged |
| roomlist | `COUNT`; entries keyed on `ROOM_REF`: `room_id = ROOM_REF[0:4]`, `0x000f`→`icon`, `NAME`→`name` |
| rollerlist | `COUNT`; entries keyed on `ROLLER_ID`: id, `ROOM_REF`→room, `0x000f`→`type`, `NAME`, `SERIAL`, percent/flags helper; `ITEM_ID` logged |
| scenelist | `COUNT`; entries keyed on `SCENE_ID`: id, `0x000f`→`icon`, `NAME`, `SCENE_MODE`→`mode`; `SCENE_TAIL` logged |
| timerlist | `COUNT`; entries keyed on `0x0101`-style id record: `NAME`, `0x000f`→`icon`, `0x0221`→`state`, `0x023b`→`hour`, `0x023c`→`minute`, `0x0222`→`days`, `0x023d`→timer type; device-timer branch reads the device id record + percent record; scene-timer branch reads the scene id record |
| position | `ROLLER_ID`, percent/flags helper |
| roller_updated | `ROLLER_ID`, `ROOM_REF`, `0x000f`→`type`, `NAME`, percent/flags helper |
| discover | `DISCOVER_DATA` presence validated, logged |
| authinfo | envelope decode + debug-log all records (the handler currently extracts and discards one string) |

Timer entries are the least-verified (capture had an empty list); their
record codes come from the fixture's embedded headers. Where a field has no
record, it stays unset and the record is debug-logged.

### 3. Error handling

Missing required records (e.g. no `ROLLER_ID`) → `InvalidResponseException`,
matching today's short-message guards. `decode_tlvs` truncation errors
propagate unchanged.

## Testing

- `parse_envelope` / `percent_from_records` unit tests (seq extraction,
  marker handling, opcode special cases, missing-blob defaults).
- All handler fixtures rebuilt as record streams via `encode_tlv` +
  `build_message_body` (new shared helper in `tests/conftest.py`);
  every existing assertion stays identical (behavior preservation).
- Record-order independence: one reordered-entry test per entry style
  (room, roller, scene, timer) — fixed-offset parsing cannot pass these.
- One capture-realism test: the real hub-info and roller-list byte bodies
  decode to the expected entities.
- Full suite + `ruff` + `mypy` green.

## Artifact hygiene

Codes and layouts stated as protocol facts verified on the wire (timer
codes noted as fixture-derived); no provenance references.

## Delivery

Branch `fix/tlv-all-handlers` off `develop`; CHANGELOG `[Unreleased]` —
Changed: all inbound handlers parse TLV records (behavior preserving);
Removed: `utils.unpack_roller_percent`.
