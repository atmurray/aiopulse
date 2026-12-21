# Sequence Correlation — Design

Date: 2026-12-21

## Problem

1. `Hub.sequence` increments without bound and `pack_int(…, 2)` raises
   `OverflowError` after 32767 commands — a long-running connection dies on
   a counter wrap.
2. Request and response are not correlated. A response that arrives late
   (e.g. after its check's window expired) can satisfy the *next* request's
   wait on the same roller — mis-attributing another attempt's answer and
   hiding the true hub latency.
3. The response-to-request pairing rule is undocumented in the code.

## Wire rule (verified 7/7 round trips against hub behavior)

A command's response message begins with the request's sequence number
incremented by one, little-endian: `response_sn == (request_sn + 1) & 0xFFFF`.
It occupies the first two bytes of the message delivered to the response
handler (currently part of the handler's skipped prefix). Empty
acknowledgement frames carry no payload and therefore no identifier —
ack-to-command matching remains limited to one-in-flight serialization
(documented limitation).

## Design

### 1. SN flow

- `Hub._pending_sn: int` — `send_command` records the sequence number it
  packs (one in-flight command at a time, so a single slot suffices).
- `response_rollerhealth` extracts `response_sn` from its message's first two
  bytes and passes it to `health_updated(response_sn)`.
- `Roller.health_updated(response_sn: int | None = None)` stores
  `self._health_response_sn` and sets `_health_event`.
- `get_health` validates the response against its own request:

```python
request_sn = self.hub._pending_sn          # after the send returns
expected = (request_sn + 1) & 0xFFFF
deadline = loop.time() + HEALTH_RESPONSE_TIMEOUT   # one overall window
while True:
    remaining = deadline - loop.time()
    if remaining <= 0: return HealthStatus.NO_RESPONSE
    try:
        await asyncio.wait_for(self._health_event.wait(), timeout=remaining)
    except TimeoutError:
        return HealthStatus.NO_RESPONSE
    if self._health_response_sn is None or self._health_response_sn == expected:
        return HealthStatus.OK
    self._health_event.clear()   # stale: a late answer to a previous attempt
```

A stale response is ignored for status purposes (its battery data was
already applied by the handler) and the check keeps waiting within the same
window. `None` (unparsable echo) fails open for firmware variations.

### 2. Sequence wrap

`self.sequence = (self.sequence + 2) & 0xFFFF` in `send_command` (the packed
value is captured in `_pending_sn` first). Handshake traffic is sent raw and
unaffected.

### 3. Observability

`rec_message` extracts the echo slot (`message[17:19]`, after `06` + topic +
length + message type; handlers keep receiving `message[17:]` unchanged) and
debug-logs it per message. This keeps the pairing rule verifiable from logs
alone and settles the semantics of the same slot in streamed list messages
(open question: those carry values unrelated to `request_sn + 1`).

## Error handling (unchanged outcomes)

Stale SN → keep waiting; deadline expiry → `NO_RESPONSE`; send failures →
`FAILED`; `CancelledError` propagates.

## Testing

1. `build_health_response(roller_id, response_sn)` gains the SN argument;
   stubs pass `hub._pending_sn + 1` captured at send time (the rule itself).
2. Accept: matching echo → `OK` (existing integration tests thread the SN).
3. Stale rejection: first response carries a wrong SN and is ignored (check
   keeps waiting), second carries the matching SN → `OK`.
4. Wrap: `sequence = 65534` → one `send_command` → `sequence == 0`, no
   `OverflowError`, `_pending_sn == 65534`.
5. Echo debug-log appears for a message frame (caplog).
6. Full suite + `ruff` + `mypy` green.

## Artifact hygiene

All artifacts state the protocol rule plainly — no provenance references.

## Delivery

Branch `fix/sn-correlation` off `develop`; patch-level fix (no API changes
beyond `health_updated`'s optional parameter).
