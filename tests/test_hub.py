import asyncio
import logging
import warnings
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import aiopulse.const as const
import aiopulse.hub as hub_module
import aiopulse.transport
import aiopulse.utils as utils
from aiopulse.const import CommandType, ResponseType, TLVCode
from aiopulse.errors import (
    CannotConnectException,
    InvalidResponseException,
    NotConnectedException,
    NotRunningException,
)
from aiopulse.hub import Hub
from tests.conftest import build_health_response, build_message_body


# Helper to create a valid parseable ping response payload
def _ping_response():
    """HEADER + msg_len=3 + unknown(2) + mtype=22(ping)"""
    return const.HEADER + b"\x03\x00\x00\x16"


class TestHubInit:
    def test_init_with_host(self, hub):
        assert hub.host == "192.168.1.100"
        assert hub.topic == b"Smart_Id1_y:"
        assert hub.sequence == 4
        assert hub.running is False
        assert hub.rollers == {}
        assert hub.rooms == {}
        assert hub.scenes == {}
        assert hub.timers == {}
        assert hub._update_callbacks == []

    def test_init_without_host(self, event_loop):
        mock_transport = MagicMock(spec=aiopulse.transport.HubTransportTcp)
        with patch.object(
            aiopulse.transport, "HubTransportTcp", return_value=mock_transport
        ):
            h = Hub(loop=event_loop)
            assert h.host is None
            assert h.running is False

    def test_str(self, hub):
        hub.id = "12345"
        hub.mac_address = "AA:BB:CC:DD:EE:FF"
        hub.firmware_name = "v1.0"
        hub.wifi_module = "ESP8266"
        result = str(hub)
        assert "12345" in result
        assert "AA:BB:CC:DD:EE:FF" in result
        assert "v1.0" in result


class TestHubDeprecation:
    def test_loop_parameter_deprecation(self, event_loop, mock_transport):
        """Passing loop parameter should emit DeprecationWarning."""
        with patch.object(
            aiopulse.transport, "HubTransportTcp", return_value=mock_transport
        ):
            with warnings.catch_warnings(record=True) as w:
                warnings.simplefilter("always")
                Hub(host="192.168.1.100", loop=event_loop)
                assert len(w) == 1
                assert issubclass(w[0].category, DeprecationWarning)
                assert "loop parameter is deprecated" in str(w[0].message)

    def test_no_loop_no_warning(self, mock_transport):
        """When loop is None and get_running_loop succeeds, no deprecation warning."""
        with patch.object(
            aiopulse.transport, "HubTransportTcp", return_value=mock_transport
        ):
            with patch("asyncio.get_running_loop") as mock_get_loop:
                mock_get_loop.return_value = MagicMock()
                with warnings.catch_warnings(record=True) as w:
                    warnings.simplefilter("always")
                    Hub(host="192.168.1.100")
                    assert len(w) == 0
                    mock_get_loop.assert_called_once()


class TestHubCallbacks:
    def test_callback_subscribe(self, hub):
        callback = MagicMock()
        hub.callback_subscribe(callback)
        assert callback in hub._update_callbacks

    def test_callback_unsubscribe(self, hub):
        callback = MagicMock()
        hub._update_callbacks.append(callback)
        hub.callback_unsubscribe(callback)
        assert callback not in hub._update_callbacks

    def test_notify_callback(self, hub):
        callback = MagicMock()
        hub._update_callbacks.append(callback)
        hub.notify_callback(const.UpdateType.info)
        hub._schedule_callback.assert_called_with(callback, const.UpdateType.info)


class TestHubConnect:
    @pytest.mark.asyncio
    async def test_connect_success(self, hub, mock_transport):
        mock_transport.is_udp = False
        mock_transport.send = MagicMock()
        mock_transport.receive = AsyncMock()
        # Responses: CONNECT, LOGIN, SETID, UNKNOWN1, SETID
        unknown1_extra = (
            bytes.fromhex("06")
            + hub.topic
            + bytes.fromhex("16000f0002000000000000000c000600120311073816ff9d")
        )
        unknown1_resp = (
            const.HEADER
            + ResponseType.UNKNOWN1.to_bytes(4, "big")
            + unknown1_extra
            + _ping_response()
        )
        mock_transport.receive.side_effect = [
            const.HEADER
            + ResponseType.CONNECT.to_bytes(4, "big")
            + b"\x00\x00"
            + b"b123456789",
            const.HEADER + ResponseType.LOGIN.to_bytes(4, "big") + b"\x00",
            const.HEADER + ResponseType.SETID.to_bytes(4, "big") + _ping_response(),
            unknown1_resp,
            const.HEADER + ResponseType.SETID.to_bytes(4, "big") + _ping_response(),
        ]

        result = await hub.connect()
        assert result is True
        assert hub.id == "b123456789"
        assert hub.handshake.is_set()

    @pytest.mark.asyncio
    async def test_connect_oserror(self, hub, mock_transport):
        mock_transport.connect = AsyncMock(side_effect=OSError("Connection refused"))

        with pytest.raises(CannotConnectException):
            await hub.connect()
        assert hub.handshake.is_set() is False

    @pytest.mark.asyncio
    async def test_connect_already_handshaken(self, hub, mock_transport):
        hub.handshake.set()
        mock_transport.connect = AsyncMock()

        result = await hub.connect()
        assert result is False

    @pytest.mark.asyncio
    async def test_connect_invalid_response(self, hub, mock_transport):
        mock_transport.send = MagicMock()
        mock_transport.receive = AsyncMock(return_value=b"\x00\x00\x00\x00")

        with pytest.raises(InvalidResponseException):
            await hub.connect()

    @pytest.mark.asyncio
    async def test_connect_handshake_timeout(self, hub, mock_transport):
        """A hub that goes silent mid-handshake must not stall connect()."""
        mock_transport.send = MagicMock()
        mock_transport.connect = AsyncMock()

        async def hang(*args, **kwargs):
            await asyncio.Event().wait()

        mock_transport.receive = AsyncMock(side_effect=hang)
        mock_transport.close = AsyncMock()

        with patch("aiopulse.hub.HANDSHAKE_TIMEOUT", 0.01):
            with pytest.raises(CannotConnectException):
                # Test watchdog only: fails fast if connect() has no bound.
                await asyncio.wait_for(hub.connect(), timeout=2.0)
        assert hub.handshake.is_set() is False
        mock_transport.close.assert_awaited_once()


class TestHubDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect(self, hub, mock_transport):
        hub.handshake.set()
        mock_transport.close = AsyncMock()

        await hub.disconnect()
        mock_transport.close.assert_awaited_once()
        assert hub.handshake.is_set() is False


class TestHubGetResponse:
    @pytest.mark.asyncio
    async def test_get_response_without_target(self, hub, mock_transport):
        frame = bytes.fromhex("00000003") + b"\x05" + b"data!"
        mock_transport.receive = AsyncMock(return_value=frame)
        result = await hub.get_response()
        assert result == frame

    @pytest.mark.asyncio
    async def test_get_response_matches(self, hub, mock_transport):
        target = b"\x08\x00\x00\x00"
        raw = const.HEADER + target + b"extra"
        mock_transport.receive = AsyncMock(return_value=raw)

        result = await hub.get_response(target)
        assert result == b"extra"

    @pytest.mark.asyncio
    async def test_get_response_too_short(self, hub, mock_transport):
        mock_transport.receive = AsyncMock(return_value=b"\x00\x00")

        with pytest.raises(InvalidResponseException):
            await hub.get_response(ResponseType.CONNECT.to_bytes(4, "big"))

    @pytest.mark.asyncio
    async def test_get_response_wrong_header(self, hub, mock_transport):
        mock_transport.receive = AsyncMock(return_value=b"\xff\xff\xff\xff\x00\x00")

        with pytest.raises(InvalidResponseException):
            await hub.get_response(ResponseType.CONNECT.to_bytes(4, "big"))


class TestHubResponseHandlers:
    def test_response_hubinfo(self, hub):
        message = build_message_body(
            5,
            [
                (TLVCode.HUB_FIRMWARE, b"Firm v1"),
                (TLVCode.HUB_UNKNOWN, b"Skip"),
                (TLVCode.HUB_WIFI, b"ESP8266"),
                (TLVCode.HUB_MAC, b"AA:BB:CC:DD:EE:FF"),
                (TLVCode.HUB_IP, b"192.168.1.100"),
            ],
        )
        hub.response_hubinfo(message)
        assert hub.firmware_name == "Firm v1"
        assert hub.wifi_module == "ESP8266"
        assert hub.mac_address == "AA:BB:CC:DD:EE:FF"
        assert hub.ip_address == "192.168.1.100"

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

    def test_response_roller_updated_new_roller(self, hub):
        hub.rooms[b"\x01\x00\x00\x00"] = MagicMock()
        hub.rooms[b"\x01\x00\x00\x00"].name = "Living Room"
        message = build_message_body(
            5,
            [
                (TLVCode.ROLLER_ID, utils.pack_int(1, 6)),
                (TLVCode.ROOM_REF, b"\x01\x00\x00\x00" + b"\x00" * 4),
                (TLVCode.TYPE, b"\x01"),
                (TLVCode.NAME, b"Blind1"),
                (TLVCode.MOVE_VALUE, b"\x12"),
                (TLVCode.POSITION_BLOB, b"\x03\x00\x00"),
            ],
        )
        hub.response_roller_updated(message)
        assert 1 in hub.rollers
        roller = hub.rollers[1]
        assert roller.name == "Blind1"
        assert roller.type == 1
        assert roller.room.name == "Living Room"

    def test_response_roller_updated_existing_roller(self, hub):
        existing = MagicMock()
        existing.name = "OldName"
        hub.rollers[1] = existing
        hub.rooms[b"\x02\x00\x00\x00"] = MagicMock()
        hub.rooms[b"\x02\x00\x00\x00"].name = "Kitchen"
        message = build_message_body(
            5,
            [
                (TLVCode.ROLLER_ID, utils.pack_int(1, 6)),
                (TLVCode.ROOM_REF, b"\x02\x00\x00\x00" + b"\x00" * 4),
                (TLVCode.TYPE, b"\x02"),
                (TLVCode.NAME, b"Blind2"),
                (TLVCode.MOVE_VALUE, b"\x10"),
                (TLVCode.POSITION_BLOB, b"\x03\x00\x00"),
            ],
        )
        hub.response_roller_updated(message)

    def test_response_roomlist(self, hub):
        room_data = build_message_body(
            5,
            [
                (TLVCode.COUNT, b"\x02"),
                (TLVCode.ROOM_REF, b"\x01\x01\x01\x01" + b"\x00" * 4),
                (TLVCode.TYPE, b"\x03"),
                (TLVCode.NAME, b"Living"),
                (TLVCode.ROOM_REF, b"\x02\x02\x02\x02" + b"\x00" * 4),
                (TLVCode.TYPE, b"\x01"),
                (TLVCode.NAME, b"Kitchen"),
            ],
        )
        hub.response_roomlist(room_data)
        assert len(hub.rooms) == 2

    def test_response_roomlist_record_order_independent(self, hub):
        message = build_message_body(
            5,
            [
                (TLVCode.NAME, b"Living"),
                (TLVCode.TYPE, b"\x03"),
                (TLVCode.ROOM_REF, b"\x01\x01\x01\x01" + b"\x00" * 4),
            ],
        )
        hub.response_roomlist(message)
        assert hub.rooms[b"\x01\x01\x01\x01"].name == "Living"
        assert hub.rooms[b"\x01\x01\x01\x01"].icon == 3

    def test_response_rollerlist(self, hub):
        message = build_message_body(
            5,
            [
                (TLVCode.COUNT, b"\x01"),
                (TLVCode.ROLLER_ID, utils.pack_int(1, 6)),
                (TLVCode.ROOM_REF, b"\x01\x00\x00\x00" + b"\x00" * 4),
                (TLVCode.TYPE, b"\x01"),
                (TLVCode.NAME, b"Blind1"),
                (TLVCode.SERIAL, b"S1"),
                (TLVCode.MOVE_VALUE, b"\x12"),
                (TLVCode.POSITION_BLOB, b"\x03\x00\x00"),
            ],
        )
        hub.response_rollerlist(message)
        assert 1 in hub.rollers
        roller = hub.rollers[1]
        assert roller.name == "Blind1"
        assert roller.serial == "S1"
        assert roller.closed_percent == 100

    def test_response_scenelist(self, hub):
        message = build_message_body(
            5,
            [
                (TLVCode.COUNT, b"\x01"),
                (TLVCode.SCENE_ID, b"\x01\x01\x01\x01" + b"\x00" * 4),
                (TLVCode.TYPE, b"\x02"),
                (TLVCode.NAME, b"Scene1"),
            ],
        )
        hub.response_scenelist(message)
        assert len(hub.scenes) == 1
        scene = list(hub.scenes.values())[0]
        assert scene.name == "Scene1"
        assert scene.icon == 2

    def test_response_timerlist_device_timer(self, hub):
        roller_mock = MagicMock()
        hub.rollers[1] = roller_mock
        message = build_message_body(
            5,
            [
                (TLVCode.COUNT, b"\x01"),
                (TLVCode.TIMER_ID, b"\x01\x01\x01\x01"),
                (TLVCode.TYPE, b"\x03"),
                (TLVCode.NAME, b"Timer1"),
                (TLVCode.TIMER_STATE, b"\x01"),
                (TLVCode.TIMER_HOUR, b"\x07"),
                (TLVCode.TIMER_MINUTE, b"\x1e"),
                (TLVCode.TIMER_DAYS, b"\x7f"),
                (TLVCode.TIMER_TYPE, b"\x00\x01\x03\x01"),
                (TLVCode.ROLLER_ID, utils.pack_int(1, 6)),
                (TLVCode.POSITION_BLOB, b"\x03\x32\x00"),
            ],
        )
        hub.response_timerlist(message)
        assert len(hub.timers) == 1

    def test_response_timerlist_scene_timer(self, hub):
        scene_mock = MagicMock()
        hub.scenes[b"\x01\x01\x01\x01"] = scene_mock
        message = build_message_body(
            5,
            [
                (TLVCode.COUNT, b"\x01"),
                (TLVCode.TIMER_ID, b"\x05\x05\x05\x05"),
                (TLVCode.TYPE, b"\x01"),
                (TLVCode.NAME, b"SceneTim"),
                (TLVCode.TIMER_STATE, b"\x01"),
                (TLVCode.TIMER_HOUR, b"\x06"),
                (TLVCode.TIMER_MINUTE, b"\x15"),
                (TLVCode.TIMER_DAYS, b"\x3f"),
                (TLVCode.TIMER_TYPE, b"\x00\x00\x10\x02"),
                (TLVCode.SCENE_ID, b"\x01\x01\x01\x01" + b"\x00" * 4),
            ],
        )
        hub.response_timerlist(message)
        assert len(hub.timers) == 1

    def test_response_authinfo(self, hub):
        message = build_message_body(5, [(TLVCode.NAME, b"ABC")])
        hub.response_authinfo(message)

    def test_response_position(self, hub):
        roller_mock = MagicMock()
        roller_mock.notify_callback = MagicMock()
        hub.rollers[1] = roller_mock
        message = build_message_body(
            5,
            [
                (TLVCode.ROLLER_ID, utils.pack_int(1, 6)),
                (TLVCode.MOVE_VALUE, b"\x12"),
                (TLVCode.POSITION_BLOB, b"\x03\x00\x00"),
            ],
        )
        hub.response_position(message)
        assert roller_mock.closed_percent == 100

    def test_response_rollerhealth(self, hub):
        roller_mock = MagicMock()
        roller_mock.notify_callback = MagicMock()
        roller_mock.health_updated = MagicMock()
        hub.rollers[1] = roller_mock
        hub.response_rollerhealth(build_health_response(1, 5))
        assert roller_mock.battery == 1
        assert roller_mock.battery_voltage == 10.0
        assert roller_mock.health_updated.call_args.args == (5,)

    def test_response_rollerhealth_record_order_independent(self, hub):
        roller_mock = MagicMock()
        roller_mock.notify_callback = MagicMock()
        roller_mock.health_updated = MagicMock()
        hub.rollers[1] = roller_mock
        register = b"\x00" + b"\xb4\x64\x28" + b"\x0a\x00" + b"\x00" * 6 + b"\x09\x44"
        message = (
            utils.pack_int(5, 2)
            + b"\x00" * 6
            + b"\x01\x01\x06\x00"
            + utils.pack_int(1, 6)
            + utils.encode_tlv(TLVCode.READ_DATA, register)
            + b"\xff\x00"
        )
        hub.response_rollerhealth(message)
        assert roller_mock.battery == 1
        assert roller_mock.battery_voltage == 10.0


class TestHubBoundsChecking:
    def test_response_hubinfo_too_short(self, hub):
        """response_hubinfo should raise if message too short."""
        short_message = b"\x00" * 9  # less than 10 bytes
        with pytest.raises(InvalidResponseException):
            hub.response_hubinfo(short_message)

    def test_response_roller_updated_too_short(self, hub):
        """response_roller_updated should raise if message too short."""
        short_message = b"\x00" * 9
        with pytest.raises(InvalidResponseException):
            hub.response_roller_updated(short_message)

    def test_response_roomlist_too_short(self, hub):
        """response_roomlist should raise if message too short."""
        short_message = b"\x00" * 11
        with pytest.raises(InvalidResponseException):
            hub.response_roomlist(short_message)

    def test_response_rollerlist_too_short(self, hub):
        """response_rollerlist should raise if message too short."""
        short_message = b"\x00" * 11
        with pytest.raises(InvalidResponseException):
            hub.response_rollerlist(short_message)

    def test_response_scenelist_too_short(self, hub):
        """response_scenelist should raise if message too short."""
        short_message = b"\x00" * 11
        with pytest.raises(InvalidResponseException):
            hub.response_scenelist(short_message)

    def test_response_timerlist_too_short(self, hub):
        """response_timerlist should raise if message too short."""
        short_message = b"\x00" * 11
        with pytest.raises(InvalidResponseException):
            hub.response_timerlist(short_message)

    def test_response_authinfo_too_short(self, hub):
        """response_authinfo should raise if message too short."""
        short_message = b"\x00" * 14
        with pytest.raises(InvalidResponseException):
            hub.response_authinfo(short_message)

    def test_response_position_too_short(self, hub):
        """response_position should raise if message too short."""
        short_message = b"\x00" * 11
        with pytest.raises(InvalidResponseException):
            hub.response_position(short_message)

    def test_response_rollerhealth_too_short(self, hub):
        """response_rollerhealth should raise if message too short."""
        short_message = b"\x00" * 11
        with pytest.raises(InvalidResponseException):
            hub.response_rollerhealth(short_message)

    def test_response_discover_too_short(self, hub):
        """response_discover should raise if message too short."""
        short_message = b"\x00" * 9
        with pytest.raises(InvalidResponseException):
            hub.response_discover(short_message)


class TestHubRecMessage:
    def test_rec_message_invalid_first_byte(self, hub):
        with pytest.raises(InvalidResponseException):
            hub.rec_message(b"\x07" + hub.topic + b"\x00" * 10)

    def test_rec_message_invalid_topic(self, hub):
        with pytest.raises(InvalidResponseException):
            hub.rec_message(b"\x06" + b"WrongTopic" + b"\x00" * 10)

    def test_rec_message_acknowledgement(self, hub):
        assert not hub._ack_event.is_set()
        hub.rec_message(b"")
        assert hub._ack_event.is_set()

    def test_rec_message_known_type(self, hub):
        message = (
            b"\x06"
            + hub.topic
            + b"\x00\x00"
            + bytes.fromhex("0d00")
            + b"\x00" * 3
            + b"\x0d"
        )
        hub.rec_message(message)

    def test_rec_message_unknown_type(self, hub):
        message = (
            b"\x06"
            + hub.topic
            + b"\x00\x00"
            + bytes.fromhex("ffff")
            + b"\x00" * 3
            + b"\xfe"
        )
        hub.rec_message(message)


    def test_rec_message_logs_sn_echo(self, hub, caplog):
        message = (
            b"\x06"
            + hub.topic
            + b"\x07\x00"
            + bytes.fromhex("4301")
            + b"\x05\x00"
            + b"\x00" * 3
            + b"\x49"
        )
        with caplog.at_level(logging.DEBUG):
            hub.rec_message(message)
        assert any("response sn echo 5" in r.message for r in caplog.records)


    def test_rec_message_checksum_mismatch_raises(self, hub):
        message = (
            b"\x06"
            + hub.topic
            + b"\x07\x00"
            + bytes.fromhex("4301")
            + b"\x05\x00"
            + b"\x00" * 3
            + b"\xff"
        )
        with pytest.raises(InvalidResponseException):
            hub.rec_message(message)

class TestHubResponseParse:
    def test_response_parse_ping(self, hub):
        # msg_len=3 (unknown2 + mtype1), mtype=22(ping, harmless)
        response = const.HEADER + b"\x03\x00\x00\x16"
        hub.response_parse(response)

    def test_response_parse_message(self, hub):
        inner = b"\x06" + hub.topic + b"\x00\x00" + bytes.fromhex("0d00") + b"\x00" * 4
        msg_len = 3 + len(inner)
        response = const.HEADER + bytes([msg_len]) + b"\x00\x00" + b"\x16" + inner
        hub.response_parse(response)

    def test_response_parse_invalid_header(self, hub):
        response = b"\xff\xff\xff\xff\x00\x00"
        with pytest.raises(InvalidResponseException):
            hub.response_parse(response)

    def test_response_parse_truncated(self, hub):
        # msg_len=22 but not enough data follows
        response = const.HEADER + b"\x16\x00\x00\x00"
        with pytest.raises(InvalidResponseException):
            hub.response_parse(response)

    def test_response_parse_multi_block(self, hub):
        # msg_len=128 (>127) triggers multi-block parsing with msg_blocks=1
        # Content: unknown(2) + mtype(22/ping) + 125 zero bytes
        content = b"\x00\x00\x16" + b"\x00" * 125
        response = const.HEADER + b"\x80\x01" + content
        hub.response_parse(response)


class TestHubResponseParser:
    @pytest.mark.asyncio
    async def test_response_parser_timeout(self, hub, mock_transport):
        hub.handshake.set()

        async def slow_timeout():
            await asyncio.sleep(0.001)
            raise TimeoutError

        mock_transport.receive = AsyncMock(side_effect=slow_timeout)
        mock_transport.send = MagicMock()

        task = asyncio.create_task(hub.response_parser())
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.01)
        try:
            await task
        except (asyncio.CancelledError, TimeoutError):
            pass
        mock_transport.send.assert_called_with(
            const.HEADER + CommandType.PING.to_bytes(4, "big")
        )

    @pytest.mark.asyncio
    async def test_response_parser_invalid_response(self, hub, mock_transport):
        hub.handshake.set()

        async def slow_receive():
            await asyncio.sleep(0.001)
            return b"\xff"

        mock_transport.receive = AsyncMock(side_effect=slow_receive)
        mock_transport.send = MagicMock()

        task = asyncio.create_task(hub.response_parser())
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.01)
        try:
            await task
        except (asyncio.CancelledError, TimeoutError):
            pass
        mock_transport.send.assert_called_with(
            const.HEADER + CommandType.PING.to_bytes(4, "big")
        )


class TestHubSendCommand:
    @pytest.mark.asyncio
    async def test_send_command_not_running(self, hub, mock_transport):
        hub.running = False
        with pytest.raises(NotRunningException):
            await hub.send_command(
                CommandType.GET_HUB_INFO.to_bytes(4, "big"),
                bytes.fromhex("F000"),
                b"\x00" * 7,
            )

    @pytest.mark.asyncio
    async def test_send_command_success(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        mock_transport.send = MagicMock(
            side_effect=lambda buffer: asyncio.get_running_loop().call_soon(
                hub.rec_message, b""
            )
        )

        await hub.send_command(
            CommandType.GET_HUB_INFO.to_bytes(4, "big"),
            bytes.fromhex("F000"),
            b"\x00" * 7,
        )
        assert mock_transport.send.call_count == 1
        assert not hub.command_lock.locked()

    @pytest.mark.asyncio
    async def test_send_command_timeout_retries(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        mock_transport.send = MagicMock()

        with pytest.raises(TimeoutError):
            await hub.send_command(
                CommandType.GET_HUB_INFO.to_bytes(4, "big"),
                bytes.fromhex("F000"),
                b"\x00" * 7,
                timeout=0.01,
                retries=2,
            )
        assert mock_transport.send.call_count == 2
        assert not hub.command_lock.locked()

    @pytest.mark.asyncio
    async def test_send_command_lock_free_after_send_raise(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        mock_transport.send = MagicMock(side_effect=OSError("socket dead"))

        with pytest.raises(OSError):
            await hub.send_command(
                CommandType.GET_HUB_INFO.to_bytes(4, "big"),
                bytes.fromhex("F000"),
                b"\x00" * 7,
            )
        assert not hub.command_lock.locked()

    @pytest.mark.asyncio
    async def test_send_command_handshake_timeout(self, hub, mock_transport):
        hub.running = True
        hub.handshake.clear()

        with patch("aiopulse.hub.HANDSHAKE_TIMEOUT", 0.01):
            with pytest.raises(TimeoutError):
                await hub.send_command(
                    CommandType.GET_HUB_INFO.to_bytes(4, "big"),
                    bytes.fromhex("F000"),
                    b"\x00" * 7,
                )
        assert not hub.command_lock.locked()


    @pytest.mark.asyncio
    async def test_sequence_wraps(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        hub.sequence = 65534
        mock_transport.send = MagicMock(
            side_effect=lambda buffer: hub.rec_message(b"")
        )
        await hub.send_command(
            CommandType.GET_HUB_INFO.to_bytes(4, "big"),
            bytes.fromhex("F000"),
            b"\x00" * 7,
        )
        assert hub._pending_sn == 65534
        assert hub.sequence == 65535

    @pytest.mark.asyncio
    async def test_sequence_wraps_to_one(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        hub.sequence = 65535
        mock_transport.send = MagicMock(
            side_effect=lambda buffer: hub.rec_message(b"")
        )
        await hub.send_command(
            CommandType.GET_HUB_INFO.to_bytes(4, "big"),
            bytes.fromhex("F000"),
            b"\x00" * 7,
        )
        assert hub._pending_sn == 65535
        assert hub.sequence == 1


class TestHubRunStop:
    @pytest.mark.asyncio
    async def test_run_already_running(self, hub):
        hub.running = True
        await hub.run()

    @pytest.mark.asyncio
    async def test_run_and_stop(self, hub, mock_transport):
        hub.running = False
        hub.connect = AsyncMock()
        hub.update = AsyncMock()
        hub.disconnect = AsyncMock()
        mock_transport.close = AsyncMock()

        async def mock_response_parser():
            pass

        hub.response_parser = mock_response_parser

        run_task = asyncio.create_task(hub.run())
        await asyncio.sleep(0.05)
        assert hub.running is True

        await hub.stop()
        await run_task
        assert hub.running is False
        hub.disconnect.assert_called_once()

    @pytest.mark.asyncio
    async def test_run_invalid_response_disconnects(self, hub, mock_transport):
        """InvalidResponseException during connect should call disconnect."""
        hub.handshake.clear()

        async def connect_and_stop():
            hub.running = False
            raise InvalidResponseException("test")

        hub.connect = AsyncMock(side_effect=connect_and_stop)
        hub.disconnect = AsyncMock()
        mock_transport.close = AsyncMock()

        await hub.run()
        hub.disconnect.assert_called()

    @pytest.mark.asyncio
    async def test_run_invalid_response_no_duplicate_catch(self, hub, mock_transport):
        """Only one InvalidResponseException catch block should exist in run()."""
        import inspect

        source = inspect.getsource(hub.run)
        count = source.count("except errors.InvalidResponseException")
        assert count == 1, f"Expected 1 InvalidResponseException catch, found {count}"

    @pytest.mark.asyncio
    async def test_stop_already_stopped(self, hub):
        hub.running = False
        await hub.stop()

    @pytest.mark.asyncio
    async def test_stop_clears_data(self, hub, mock_transport):
        hub.running = True
        hub.rooms = {"r1": MagicMock()}
        hub.scenes = {"s1": MagicMock()}
        hub.timers = {"t1": MagicMock()}
        hub.rollers = {"r1": MagicMock()}
        hub.handshake.set()
        mock_transport.close = AsyncMock()

        await hub.stop()
        assert hub.rooms == {}
        assert hub.scenes == {}
        assert hub.timers == {}
        assert hub.rollers == {}
        assert hub.running is False


class TestHubDiscover:
    @pytest.mark.asyncio
    async def test_discover_sets_up_broadcast_client(self):
        with patch.object(aiopulse.transport, "HubTransportUdpBroadcast") as mock_cls:

            async def _receive():
                await asyncio.sleep(0.001)
                raise TimeoutError

            mock_client = MagicMock()
            mock_client.connect = AsyncMock()
            mock_client.send = MagicMock()
            mock_client.receive = AsyncMock(side_effect=_receive)
            mock_client.close = AsyncMock()
            mock_cls.return_value = mock_client

            gen = Hub.discover(timeout=0.5)
            try:
                await asyncio.wait_for(gen.__anext__(), timeout=2.0)
            except (StopAsyncIteration, TimeoutError):
                pass
            finally:
                await gen.aclose()

            mock_client.connect.assert_awaited_once()
            mock_client.send.assert_called_once()

    @pytest.mark.asyncio
    async def test_discover_with_hub(self):
        with (
            patch.object(aiopulse.transport, "HubTransportUdpBroadcast") as mock_cls,
            patch.object(aiopulse.transport, "HubTransportTcp") as mock_tcp_cls,
        ):

            async def _receive():
                await asyncio.sleep(0.001)
                return (b"response", ("192.168.1.100", 12414))

            mock_client = MagicMock()
            mock_client.connect = AsyncMock()
            mock_client.send = MagicMock()
            mock_client.receive = AsyncMock(side_effect=_receive)
            mock_client.close = AsyncMock()
            mock_cls.return_value = mock_client

            ping = _ping_response()
            mock_tcp = MagicMock()
            mock_tcp.is_udp = False
            mock_tcp.connect = AsyncMock()
            mock_tcp.send = MagicMock()
            mock_tcp.receive = AsyncMock()
            unknown1_extra = (
                bytes.fromhex("06")
                + b"Smart_Id1_y:"
                + bytes.fromhex("16000f0002000000000000000c000600120311073816ff9d")
            )
            unknown1_resp = (
                const.HEADER
                + ResponseType.UNKNOWN1.to_bytes(4, "big")
                + unknown1_extra
                + ping
            )
            mock_tcp.receive.side_effect = [
                const.HEADER
                + ResponseType.CONNECT.to_bytes(4, "big")
                + b"\x00\x00"
                + b"12"
                + b"\x00" * 8,
                const.HEADER + ResponseType.LOGIN.to_bytes(4, "big") + b"\x00",
                const.HEADER + ResponseType.SETID.to_bytes(4, "big") + ping,
                unknown1_resp,
                const.HEADER + ResponseType.SETID.to_bytes(4, "big") + ping,
            ]
            mock_tcp.close = AsyncMock()
            mock_tcp_cls.return_value = mock_tcp

            gen = Hub.discover(timeout=0.5)
            hubs = []
            try:
                hub = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
                hubs.append(hub)
            except (StopAsyncIteration, TimeoutError):
                pass
            finally:
                await gen.aclose()

            assert len(hubs) == 1
            assert hubs[0].host == "192.168.1.100"

    @pytest.mark.asyncio
    async def test_discover_connect_failure(self):
        with (
            patch.object(aiopulse.transport, "HubTransportUdpBroadcast") as mock_cls,
            patch.object(aiopulse.transport, "HubTransportTcp") as mock_tcp_cls,
        ):

            async def _receive():
                await asyncio.sleep(0.001)
                return (b"response", ("192.168.1.100", 12414))

            mock_client = MagicMock()
            mock_client.connect = AsyncMock()
            mock_client.send = MagicMock()
            mock_client.receive = AsyncMock(side_effect=_receive)
            mock_client.close = AsyncMock()
            mock_cls.return_value = mock_client

            mock_tcp = MagicMock()
            mock_tcp.connect = AsyncMock(side_effect=CannotConnectException("fail"))
            mock_tcp.close = AsyncMock()
            mock_tcp_cls.return_value = mock_tcp

            gen = Hub.discover(timeout=0.5)
            hubs = []
            try:
                hub = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
                hubs.append(hub)
            except (StopAsyncIteration, TimeoutError):
                pass
            finally:
                await gen.aclose()

            assert hubs == []


class TestHubUpdate:
    @pytest.mark.asyncio
    async def test_update(self, hub, mock_transport):
        hub.running = True
        hub.handshake.set()
        hub.send_command = AsyncMock()

        await hub.update()
        hub.send_command.assert_awaited_once_with(
            CommandType.GET_HUB_INFO.to_bytes(4, "big"),
            bytes.fromhex("F000"),
            bytes.fromhex("000000000000FF"),
        )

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
        frame = bytes.fromhex("00000003") + target + b"\x00" * 4
        mock_transport.receive = AsyncMock(side_effect=[frame[:5], frame[5:]])
        result = await hub.get_response(target)
        assert result == b"\x00" * 4

    @pytest.mark.asyncio
    async def test_non_matching_frame_dispatched(self, hub, mock_transport):
        stray = const.HEADER + ResponseType.PING.to_bytes(4, "big")
        target = b"\x08\x00\x00\x00"
        wanted = const.HEADER + target + b"extra"
        mock_transport.receive = AsyncMock(return_value=stray + wanted)
        result = await hub.get_response(target)
        assert result == b"extra"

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


class TestHubConfig:
    def test_defaults_match_constants(self, hub):
        assert hub.ack_timeout == hub_module.ACK_TIMEOUT
        assert hub.ack_retries == hub_module.ACK_RETRIES
        assert hub.ack_retry_backoff == hub_module.ACK_RETRY_BACKOFF
        assert hub.keepalive_interval == hub_module.KEEPALIVE_INTERVAL
        assert hub.health_response_timeout == hub_module.HEALTH_RESPONSE_TIMEOUT
        assert hub.health_interval == hub_module.HEALTH_INTERVAL
        assert hub.health_retry_min == hub_module.HEALTH_RETRY_MIN
        assert hub.health_retry_max == hub_module.HEALTH_RETRY_MAX

    @pytest.mark.asyncio
    async def test_init_kwargs_override(self):
        hub = Hub(
            host="192.168.1.100",
            ack_timeout=5.0,
            ack_retries=7,
            ack_retry_backoff=1.5,
            keepalive_interval=60.0,
            health_response_timeout=120.0,
            health_interval=1800,
            health_retry_min=60,
            health_retry_max=1800,
        )
        assert hub.ack_timeout == 5.0
        assert hub.ack_retries == 7
        assert hub.ack_retry_backoff == 1.5
        assert hub.keepalive_interval == 60.0
        assert hub.health_response_timeout == 120.0
        assert hub.health_interval == 1800
        assert hub.health_retry_min == 60
        assert hub.health_retry_max == 1800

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

    def test_response_rollerlist_record_order_independent(self, hub):
        message = build_message_body(
            5,
            [
                (TLVCode.NAME, b"Blind1"),
                (TLVCode.SERIAL, b"S1"),
                (TLVCode.MOVE_VALUE, b"\x12"),
                (TLVCode.ROLLER_ID, utils.pack_int(1, 6)),
                (TLVCode.TYPE, b"\x01"),
            ],
        )
        hub.response_rollerlist(message)
        roller = hub.rollers[1]
        assert roller.name == "Blind1"
        assert roller.serial == "S1"
        assert roller.type == 1
        assert roller.closed_percent == 100

    def test_response_scenelist_record_order_independent(self, hub):
        message = build_message_body(
            5,
            [
                (TLVCode.NAME, b"Scene1"),
                (TLVCode.TYPE, b"\x02"),
                (TLVCode.SCENE_ID, b"\x01\x01\x01\x01" + b"\x00" * 4),
            ],
        )
        hub.response_scenelist(message)
        scene = hub.scenes[b"\x01\x01\x01\x01"]
        assert scene.name == "Scene1"
        assert scene.icon == 2

    def test_response_timerlist_record_order_independent(self, hub):
        roller_mock = MagicMock()
        hub.rollers[1] = roller_mock
        message = build_message_body(
            5,
            [
                (TLVCode.NAME, b"Timer1"),
                (TLVCode.TIMER_TYPE, b"\x00\x01\x03\x01"),
                (TLVCode.TIMER_ID, b"\x01\x01\x01\x01"),
                (TLVCode.ROLLER_ID, utils.pack_int(1, 6)),
                (TLVCode.TIMER_STATE, b"\x01"),
            ],
        )
        hub.response_timerlist(message)
        timer = hub.timers[b"\x01\x01\x01\x01"]
        assert timer.name == "Timer1"
        assert timer.state == 1
        assert timer.entity is roller_mock

    @pytest.mark.asyncio
    async def test_stop_cancels_health_updaters(self, hub):
        hub.running = True
        task = MagicMock()
        roller = MagicMock()
        roller.health_task = task
        hub.rollers[1] = roller
        await hub.stop()
        task.cancel.assert_called_once()
        assert hub.rollers == {}

    @pytest.mark.asyncio
    async def test_disconnect_concurrent_calls_close_once(self, hub, mock_transport):
        hub.handshake.set()

        async def slow_close():
            await asyncio.sleep(0.05)

        mock_transport.close = AsyncMock(side_effect=slow_close)
        await asyncio.gather(hub.disconnect(), hub.disconnect())
        assert mock_transport.close.await_count == 1
