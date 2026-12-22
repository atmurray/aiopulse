
from unittest.mock import patch

import pytest

from aiopulse.errors import InvalidResponseException
from aiopulse.const import TLVCode
from aiopulse.utils import (
    battery_from_voltage,
    decode_tlvs,
    encode_tlv,
    frame_length,
    pack_int,
    parse_envelope,
    percent_from_records,
    unpack_bytes,
    unpack_int,
    unpack_roller_percent,
    unpack_string,
)


class TestUnpackInt:
    def test_unpack_single_byte(self):
        value, ptr = unpack_int(b"\x2a\x00\x00\x00", 0, 1)
        assert value == 0x2A
        assert ptr == 1

    def test_unpack_two_bytes(self):
        value, ptr = unpack_int(b"\x34\x12\x00\x00", 0, 2)
        assert value == 0x1234
        assert ptr == 2

    def test_unpack_four_bytes(self):
        value, ptr = unpack_int(b"\xef\xcd\xab\x89", 0, 4)
        assert value == 0x89ABCDEF
        assert ptr == 4

    def test_unpack_with_offset(self):
        value, ptr = unpack_int(b"\x00\x00\x2a\x00", 2, 1)
        assert value == 0x2A
        assert ptr == 3

    def test_unpack_zero(self):
        value, ptr = unpack_int(b"\x00\x00\x00\x00", 0, 2)
        assert value == 0
        assert ptr == 2

    def test_unpack_max_value(self):
        value, ptr = unpack_int(b"\xff\xff\xff\xff", 0, 4)
        assert value == 0xFFFFFFFF
        assert ptr == 4


class TestPackInt:
    def test_pack_single_byte(self):
        result = pack_int(0x2A, 1)
        assert result == b"\x2a"

    def test_pack_two_bytes(self):
        result = pack_int(0x1234, 2)
        assert result == b"\x34\x12"

    def test_pack_four_bytes(self):
        result = pack_int(0x89ABCDEF, 4)
        assert result == b"\xef\xcd\xab\x89"

    def test_pack_zero(self):
        result = pack_int(0, 2)
        assert result == b"\x00\x00"

    def test_pack_max_value(self):
        result = pack_int(0xFFFFFFFF, 4)
        assert result == b"\xff\xff\xff\xff"


class TestUnpackBytes:
    def test_unpack_bytes_with_length(self):
        data, ptr = unpack_bytes(b"\x01\x02\x03\x04", 0, 2)
        assert data == b"\x01\x02"
        assert ptr == 2

    def test_unpack_bytes_without_length(self):
        data, ptr = unpack_bytes(b"\x04\x00\x01\x02\x03\x04", 0)
        assert data == b"\x01\x02\x03\x04"
        assert ptr == 6

    def test_unpack_bytes_with_offset(self):
        data, ptr = unpack_bytes(b"\xAA\xBB\x03\x00\x01\x02\x03", 2)
        assert data == b"\x01\x02\x03"
        assert ptr == 7

    def test_unpack_bytes_empty(self):
        data, ptr = unpack_bytes(b"\x00\x00", 0)
        assert data == b""
        assert ptr == 2


class TestUnpackString:
    def test_unpack_string_ascii(self):
        text, ptr = unpack_string(b"\x05\x00HelloExtra", 0)
        assert text == "Hello"
        assert ptr == 7

    def test_unpack_string_unicode(self):
        text, ptr = unpack_string(b"\x06\x00\xc3\xa9\x63\x72\x61\x73", 0)
        assert text == "\xe9cras"
        assert ptr == 8

    def test_unpack_string_with_offset(self):
        text, ptr = unpack_string(b"\xAA\xBB\x03\x00ABC", 2)
        assert text == "ABC"
        assert ptr == 7


class TestUnpackRollerPercent:
    def test_roller_open(self):
        # roller_state = b"\x10" means open
        buffer = b"\x00\x00\x00\x00\x10\x00\x00\x00\x00\x00\x00"
        percent, ptr = unpack_roller_percent(buffer, 0)
        assert percent == 0
        assert ptr == 11

    def test_roller_closed(self):
        # roller_state = b"\x12" means closed
        buffer = b"\x00\x00\x00\x00\x12\x00\x00\x00\x00\x00\x00"
        percent, ptr = unpack_roller_percent(buffer, 0)
        assert percent == 100
        assert ptr == 11

    def test_roller_percent_value(self):
        # roller_state = b"\x00" -> read percent byte
        buffer = b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x32"
        percent, ptr = unpack_roller_percent(buffer, 0)
        assert percent == 50
        assert ptr == 11

class TestFrameLength:
    def test_single_block_frame(self):
        frame = bytes.fromhex("00000003") + b"\x05" + b"\x00" * 5
        assert frame_length(frame) == 10

    def test_multi_block_frame(self):
        frame = bytes.fromhex("00000003") + b"\xc8\x02" + b"\x00" * 10
        assert frame_length(frame) == 334

    def test_short_buffer_magic(self):
        assert frame_length(b"\x00\x00") is None

    def test_short_buffer_length(self):
        assert frame_length(bytes.fromhex("00000003")) is None

    def test_short_buffer_blocks(self):
        assert frame_length(bytes.fromhex("00000003c8")) is None

    def test_bad_magic(self):
        with pytest.raises(InvalidResponseException):
            frame_length(b"\xff" * 8)

    def test_implausible_length(self):
        frame = bytes.fromhex("00000003") + b"\xc8\x02" + b"\x00" * 10
        with patch("aiopulse.utils.MAX_FRAME_LENGTH", 64):
            with pytest.raises(InvalidResponseException):
                frame_length(frame)

class TestBatteryFromVoltage:
    def test_knots_map_exactly(self):
        assert battery_from_voltage(12.60) == 100
        assert battery_from_voltage(11.52) == 50
        assert battery_from_voltage(9.90) == 0

    def test_midpoint_interpolation(self):
        assert battery_from_voltage(12.30) == 88

    def test_clamps(self):
        assert battery_from_voltage(13.5) == 100
        assert battery_from_voltage(9.0) == 0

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
