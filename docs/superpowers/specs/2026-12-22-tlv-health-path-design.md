# TLV Records — Health Path — Design

Date: 2026-12-22
Sub-project 1 of 3 (codec + health path). Later: remaining inbound handlers;
outbound builders and new commands.

## Problem

Message bodies are record streams (`u16 LE code | u16 LE len | value`), but
aiopulse parses them at fixed offsets — the skipped regions are unrecognised
records, and the request builder hardcodes hex. The health path is the
best-understood case (verified frame-by-frame against hub traffic) and is
itself a general register read: records `0x0241` (count) / `0x0242` (address)
query, `0x0243` (data) answers with a register blob.

Verified record map (health, post-envelope):

| direction | records |
|---|---|
| request | `0x0241` = 14 (count), `0x0242` = 4 (address) |
| response | `0x0241`, `0x0242` (echoes), `0x0243` len 14 (register blob) |

Register blob (14 bytes @ address 4): `[0]`, `[1:4]` unknown; `[4:6]` battery
volts (int + fraction/256); `[6:14]` unknown.

## Design

### 1. Codec (`aiopulse/utils.py`)

```python
def encode_tlv(code: int, value: bytes) -> bytes
def decode_tlvs(data: bytes) -> list[tuple[int, bytes]]
```

- Encode: `pack_int(code, 2) + pack_int(len(value), 2) + value`. Callers own
  the message trailer.
- Decode: walk records while a full `4 + len` record fits; stop at a record
  whose code's low byte is `0xff` (the `ff` + checksum trailer that
  `rec_message` validates) or at end of data. Values may contain `0xff`
  freely — only record starts are checked. A record whose length extends
  past the data raises `InvalidResponseException`.
- Record codes: `TLVCode(IntEnum)` in `const.py` — `READ_COUNT = 0x0241`,
  `READ_ADDRESS = 0x0242`, `READ_DATA = 0x0243`.

### 2. Health path

- `get_health`'s request body becomes `encode_tlv(READ_COUNT,
  bytes([HEALTH_REGISTER_COUNT])) + encode_tlv(READ_ADDRESS,
  bytes([HEALTH_REGISTER_ADDRESS]))` inside the unchanged envelope and `ff`
  trailer. Named constants in `roller.py`: `HEALTH_REGISTER_ADDRESS = 4`,
  `HEALTH_REGISTER_COUNT = 14`.
- `response_rollerhealth` keeps its envelope parsing (sn-echo, roller id)
  and replaces the fixed skips with `decode_tlvs(message[ptr:])`; battery
  volts come from the `READ_DATA` blob at `[4:6]`; a missing/short blob
  raises `InvalidResponseException`. Unknown blob regions keep debug
  logging as raw hex. Downstream behavior (`battery_from_voltage`,
  `battery_voltage`, `health_updated(sn)`, SN validation) is unchanged.

## Testing

1. Codec: encode layout bytes; multi-record round trip; stop-at-`ff`;
   stop-at-end; truncated record raises.
2. Builder round-trip: capture `get_health`'s message, decode it back to
   `[(READ_COUNT, 0x0e), (READ_ADDRESS, 0x04)]`.
3. Handler behavior preserved: `build_health_response` (moved to
   `tests/conftest.py`, shared by both test modules) emits a true record
   stream with 10.0 V at blob `[4:6]`; existing assertions stand
   (`battery == 1`, `battery_voltage == 10.0`, SN correlation, stale
   rejection, wrap boundary).
4. Full suite + `ruff` + `mypy` green.

## Artifact hygiene

Record codes and layouts are stated as protocol facts verified on the wire;
no provenance references.

## Delivery

Branch `fix/tlv-health-path` off `develop`; CHANGELOG `[Unreleased]` —
Changed: health messages built and parsed as TLV records (behavior
preserving).
