"""Serialisation / Deserialisation helpers."""
from __future__ import annotations

from aiopulse.const import TLVCode
from aiopulse.errors import InvalidResponseException


def unpack_int(buffer: bytes, ptr: int, length: int) -> tuple[int, int]:
    """Unpack an int of specified length from the buffer and advance the pointer.

    Args:
        buffer: The bytes buffer to read from.
        ptr: Current position in the buffer.
        length: Number of bytes to read.

    Returns:
        Tuple of (value, new_pointer).
    """
    return (
        int.from_bytes(buffer[ptr : (ptr + length)], "little", signed=False),
        ptr + length,
    )


def pack_int(value: int, length: int) -> bytes:
    """Pack an int for serialisation.

    Args:
        value: The integer value to pack.
        length: Number of bytes to use.

    Returns:
        Bytes representation.
    """
    return value.to_bytes(length, "little", signed=False)


def unpack_bytes(
    buffer: bytes, ptr: int, length: int | None = None
) -> tuple[bytes, int]:
    """Unpack a specified number of bytes from the buffer and advance the pointer.

    Args:
        buffer: The bytes buffer to read from.
        ptr: Current position in the buffer.
        length: Number of bytes to read, or None to read length prefix.

    Returns:
        Tuple of (bytes, new_pointer).
    """
    ptr_new = ptr
    if not length:
        length, ptr_new = unpack_int(buffer, ptr, 2)
    return (buffer[(ptr_new) : (ptr_new + length)], ptr_new + length)


def unpack_string(
    buffer: bytes, ptr: int, length: int | None = None
) -> tuple[str, int]:
    """Unpack a specified number of characters from the buffer and advance the pointer.

    Args:
        buffer: The bytes buffer to read from.
        ptr: Current position in the buffer.
        length: Number of bytes to read, or None to read length prefix.

    Returns:
        Tuple of (string, new_pointer).
    """
    str_new, ptr_new = unpack_bytes(buffer, ptr, length=None)
    return (str_new.decode("utf-8", "ignore"), ptr_new)


def unpack_roller_percent(buffer: bytes, ptr: int) -> tuple[int, int]:
    """Unpack roller close percentage.

    Args:
        buffer: The bytes buffer to read from.
        ptr: Current position in the buffer.

    Returns:
        Tuple of (percent, new_pointer).
    """
    ptr += 4
    roller_state, ptr = unpack_bytes(buffer, ptr, 1)
    ptr += 5  # unknown field
    if roller_state == b"\x10":  # roller is open
        ptr += 1  # unused percent field
        return 0, ptr
    elif roller_state == b"\x12":  # roller is closed
        ptr += 1  # unused percent field
        return 100, ptr
    else:  # read roller percent
        return unpack_int(buffer, ptr, 1)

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

LIPO_CELLS = 3
LIPO_OCV: tuple[tuple[float, int], ...] = (
    (4.20, 100),
    (4.15, 95),
    (4.11, 90),
    (4.08, 85),
    (4.02, 80),
    (3.98, 75),
    (3.95, 70),
    (3.91, 65),
    (3.87, 60),
    (3.85, 55),
    (3.84, 50),
    (3.82, 45),
    (3.80, 40),
    (3.78, 35),
    (3.76, 30),
    (3.74, 25),
    (3.72, 20),
    (3.70, 15),
    (3.68, 10),
    (3.60, 5),
    (3.30, 0),
)


def battery_from_voltage(voltage: float) -> int:
    """State-of-charge percent for a pack voltage (open-circuit model).

    Interpolates linearly over a standard 3-cell Li-ion resting
    discharge curve; values outside the table clamp to 0/100.

    Args:
        voltage: Pack voltage in volts.

    Returns:
        Charge percentage 0-100.
    """
    cell = voltage / LIPO_CELLS
    if cell >= LIPO_OCV[0][0]:
        return 100
    if cell <= LIPO_OCV[-1][0]:
        return 0
    for (high_v, high_p), (low_v, low_p) in zip(LIPO_OCV, LIPO_OCV[1:]):
        if cell >= low_v:
            percent = low_p + (cell - low_v) * (high_p - low_p) / (high_v - low_v)
            return round(percent)
    return 0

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
