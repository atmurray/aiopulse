# TCP Frame Reassembly — Design

Date: 2026-12-21

## Problem

TCP is a byte stream: `StreamReader.read(n)` returns as soon as any bytes are
available, not message-aligned. `HubTransportTcp.receive()` passes those raw
chunks to `Hub.response_parse`, which computes each frame's end and raises
`InvalidResponseException` when `msg_end > len(response)`. Consequences today:

- A frame split across two TCP segments is discarded as a protocol error and
  the stream desynchronizes afterwards (the segment remainder is misparsed).
- The partial tail of a multi-frame read is discarded the same way.
- `Hub.get_response(target)` (handshake) matches its prefix against a raw read
  and returns `read[8:]`, which can overshoot into the next frame.

## Design

### 1. One framing definition — `utils.frame_length`

```python
def frame_length(buffer: bytes) -> int | None:
    """Byte length of the inbound frame at the start of buffer.

    Returns None when the buffer is too short to contain a complete frame
    header/length prefix. Raises InvalidResponseException on a bad frame
    magic or an implausible frame length.
    """
```

Computes exactly what `response_parse` computes today: magic `00000003`
check; `msg_len = buffer[4]` (`ptr = 5`); optional `msg_blocks = buffer[5]`
(`ptr = 6`) when `msg_len > 127`; end = `ptr + msg_len + 128 * (msg_blocks - 1)`.

Failure guards:
- bad magic → `errors.InvalidResponseException` (unchanged behavior)
- computed end > 65535 (the transport read size) → `InvalidResponseException`
  instead of buffering garbage
- too short for the length prefix (< 5 bytes, or < 6 when `msg_len > 127`) →
  `None` (more bytes needed)

`response_parse` uses this helper for its length math so the rule exists in
exactly one place; its per-frame parsing is otherwise unchanged.

### 2. Reassembly in `Hub.get_response`

`Hub` gains `_recv_buffer: bytes`. `get_response()` loops:

1. If `_recv_buffer` holds a complete frame (`frame_length` returns an end
   `<= len(buffer)`), cut the frame out, keep the remainder in `_recv_buffer`,
   and return it.
2. Otherwise append `await self.protocol.receive()` and repeat.

Contract preserved exactly:

- No `target_response`: the caller receives one complete frame **including**
  its magic — what `response_parse` consumes (previously it received a raw
  read which could contain several frames plus a partial one).
- With `target_response`: prefix validation `frame[0:n] == HEADER + target`
  (where `n = len(HEADER + target_response)`, currently 8..45 bytes depending
  on the handshake step) is unchanged; the return value is `frame[n:]` instead
  of `read[n:]`, making it frame-bounded instead of read-bounded.

A frame split across N reads is waited on until complete — never discarded.

Amendment (found while implementing): two behaviors that the raw-read
contract had implicit are now explicit —

- With `target_response`, a complete frame that does not match the target is
  dispatched to `response_parse` and the wait continues until the expected
  frame arrives (this is what the old read-tailed handling did with frames
  bundled into one read; without it, an intervening keepalive frame would
  abort the handshake).
- A framing error (bad magic) discards the buffered data before raising, so
  a garbage stream cannot pin the receive loop in a raise/retry cycle.

### 3. Lifecycle and edges

- `_recv_buffer` is reset at the start of `connect()` and in `disconnect()`;
  bytes from a previous session must never leak into a new handshake.
- The buffer survives `response_parser`'s 30s keepalive timeout: a slow frame
  is not lost at the timeout boundary; reassembly resumes on the next call.
- Empty read (`receive()` returning `b""`, i.e. the peer closed) raises
  `NotConnectedException` from `get_response`, which propagates through
  `response_parser` to `run()`'s reconnect loop. This also removes the
  current silent spin on EOF.
- Known accepted quirk (unchanged): if a frame stalls past the keepalive
  timeout and a ping response is appended behind the partial bytes, the two
  can interleave. This is no worse than today's behavior; out of scope.

## Testing

All with mocked transport returning byte chunks; existing suite stays green
(complete-frame behavior is unchanged):

1. Frame split 2-ways and 3-ways across reads → `get_response` returns the
   whole frame.
2. Two frames in one chunk → two calls return each in order; a later call
   gets a subsequent frame.
3. Frame split with a trailing partial of the next frame → order preserved,
   nothing lost.
4. Handshake `get_response(target)` with a split frame; prefix validation
   intact (wrong prefix still raises).
5. Bad magic and oversized computed length → `InvalidResponseException`.
6. Empty read → `NotConnectedException`.
7. `utils.frame_length` unit tests: single-byte and multi-block lengths,
   short-buffer `None` cases, the guards above.

## Artifact hygiene

All artifacts (spec, plan, commits, code, docstrings, CHANGELOG) state only
first-principles reasoning — standard byte-stream framing — with no
reference to provenance or comparative sources.

## Delivery

New branch off `master`; patch-level fix (no API changes).
