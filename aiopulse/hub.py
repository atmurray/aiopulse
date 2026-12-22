"""Acmeda Pulse Hub Interface."""

import asyncio
import logging
import warnings
from collections.abc import AsyncGenerator, Callable

# from aiopulse import Roller, Room, Scene, Timer
import aiopulse
import aiopulse.const as const
import aiopulse.errors as errors
import aiopulse.transport
import aiopulse.utils as utils
from aiopulse.callbacks import CallbackMixin
from aiopulse.const import CommandType, ResponseType, TLVCode

_LOGGER = logging.getLogger(__name__)

HANDSHAKE_TIMEOUT = 30.0
ACK_TIMEOUT = 3.0
ACK_RETRIES = 3
ACK_RETRY_BACKOFF = 0.5
KEEPALIVE_INTERVAL = 30.0
HEALTH_RESPONSE_TIMEOUT = 90.0
HEALTH_INTERVAL = 3600
HEALTH_RETRY_MIN = 30
HEALTH_RETRY_MAX = 3600


class Hub(CallbackMixin):
    """Representation of an Acmeda Pulse Hub."""

    def __init__(
        self,
        host: str | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        ack_timeout: float = ACK_TIMEOUT,
        ack_retries: int = ACK_RETRIES,
        ack_retry_backoff: float = ACK_RETRY_BACKOFF,
        keepalive_interval: float = KEEPALIVE_INTERVAL,
        health_response_timeout: float = HEALTH_RESPONSE_TIMEOUT,
        health_interval: int = HEALTH_INTERVAL,
        health_retry_min: int = HEALTH_RETRY_MIN,
        health_retry_max: int = HEALTH_RETRY_MAX,
    ) -> None:
        """Init the hub."""
        super().__init__()
        if loop is not None:
            warnings.warn(
                "loop parameter is deprecated and will be removed in a future release",
                DeprecationWarning,
                stacklevel=2,
            )
            self.loop: asyncio.events.AbstractEventLoop = loop
        else:
            self.loop = asyncio.get_running_loop()
        self.topic: bytes = str.encode("Smart_Id1_y:")
        self.sequence: int = 4
        self._pending_sn: int = 0
        self.ack_timeout = ack_timeout
        self.ack_retries = ack_retries
        self.ack_retry_backoff = ack_retry_backoff
        self.keepalive_interval = keepalive_interval
        self.health_response_timeout = health_response_timeout
        self.health_interval = health_interval
        self.health_retry_min = health_retry_min
        self.health_retry_max = health_retry_max
        self.handshake: asyncio.Event = asyncio.Event()
        self.command_lock: asyncio.Lock = asyncio.Lock()
        self._ack_event: asyncio.Event = asyncio.Event()
        self.update_complete: asyncio.Event = asyncio.Event()
        self.health_check_lock: asyncio.Lock = asyncio.Lock()
        self._disconnecting: bool = False
        self._recv_buffer: bytes = b""
        self.response_task: asyncio.Task[None] | None = None
        self.running: bool = False

        self.id: str | None = None
        self.host: str | None = host
        self.mac_address: str | None = None
        self.ip_address: str | None = None
        self.firmware_name: str | None = None
        self.wifi_module: str | None = None

        self.protocol = aiopulse.transport.HubTransportTcp(host)

        self.rollers: dict[int, aiopulse.Roller] = {}
        self.rooms: dict[bytes, aiopulse.Room] = {}
        self.scenes: dict[bytes, aiopulse.Scene] = {}
        self.timers: dict[bytes, aiopulse.Timer] = {}

        self.handshake.clear()

    def __str__(self) -> str:
        """Returns string representation of the hub."""
        return (
            f"ID: {self.id} "
            f"Host: {self.host} "
            f"MAC: {self.mac_address} "
            f"Firmware: {self.firmware_name} "
            f"WiFi: {self.wifi_module} "
        )

    @staticmethod
    async def discover(  # type: ignore[misc]
        timeout: float = 5.0,
        bind_address: str | None = None,
    ) -> AsyncGenerator["Hub", None]:
        """Use a broadcast udp packet to find hubs on the lan.

        Args:
            timeout: Timeout for discovery in seconds.
            bind_address: Local interface to bind to (e.g., '10.0.0.24').
                         If None, binds to all interfaces.
        """
        discover_client = aiopulse.transport.HubTransportUdpBroadcast()
        hub_queue: asyncio.Queue[Hub | None] = asyncio.Queue()

        await discover_client.connect(bind_address=bind_address)

        addrs_seen: set[tuple[str, int]] = set()
        receive_task: asyncio.Task[None] | None = None

        async def _receive_responses() -> None:
            """Receive discover responses and start interrogation tasks."""
            try:
                while True:
                    response, addr = await discover_client.receive()
                    _LOGGER.debug(
                        "%s: Received discover response: %s",
                        addr[0],
                        response.hex(),
                    )

                    if addr not in addrs_seen:
                        addrs_seen.add(addr)
                        _LOGGER.info(f"{addr[0]}: Discovered hub on port {addr[1]}")
                        asyncio.create_task(_interrogate_and_queue(addr[0]))
            except asyncio.CancelledError:
                pass

        async def _interrogate_and_queue(host: str) -> None:
            """Interrogate a hub and put result in queue."""
            hub = await Hub._interrogate_hub(host)
            await hub_queue.put(hub)

        try:
            # Send discover broadcast
            discover_client.send(const.HEADER + CommandType.DISCOVER.to_bytes(4, "big"))
            _LOGGER.info("Discovering hubs on the LAN...")

            # Start receive task
            receive_task = asyncio.create_task(_receive_responses())

            # Yield hubs as they complete interrogation
            try:
                async with asyncio.timeout(timeout):
                    while True:
                        hub = await hub_queue.get()
                        if hub is not None:
                            yield hub
            except TimeoutError:
                pass

        finally:
            if receive_task:
                receive_task.cancel()
                try:
                    await receive_task
                except asyncio.CancelledError:
                    pass
            _LOGGER.info("Discovery complete")
            await discover_client.close()

    @staticmethod
    async def _interrogate_hub(host: str) -> "Hub | None":
        """Connect to a discovered hub to get its info, then disconnect.

        Args:
            host: The hub's IP address.

        Returns:
            Hub instance if successful, None otherwise.
        """
        hub = Hub(host)
        try:
            await hub.connect()
            await hub.disconnect()
            return hub
        except errors.CannotConnectException:
            _LOGGER.warning(f"{host}: Couldn't connect to discovered hub")
        except errors.InvalidResponseException as inst:
            _LOGGER.warning(f"{host}: Couldn't interrogate discovered hub: {inst}")
        except OSError as inst:
            _LOGGER.warning(f"{host}: Connection error: {inst}")
        return None

    async def connect(self, host: str | None = None) -> bool:
        """Try and connect to the hub.

        Raises:
            errors.CannotConnectException: If the transport cannot connect or
                the handshake exchange does not complete within
                HANDSHAKE_TIMEOUT seconds.
            errors.InvalidResponseException: If the hub returns an unexpected
                response during the handshake.
        """
        self._recv_buffer = b""
        if host:
            self.host = host

        try:
            await self.protocol.connect(self.host)
        except OSError as inst:
            raise errors.CannotConnectException(str(inst))

        if self.handshake.is_set():
            _LOGGER.warning(f"{self.host} Handshake already completed")
            return False

        try:
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                if self.protocol.is_udp:  # udp
                    # self.protocol.send(const.HEADER + const.COMMAND_DISCOVER)
                    # response = await self.get_response()
                    self.protocol.send(
                        const.HEADER + CommandType.CONNECT.to_bytes(4, "big")
                    )
                    raw_id = await self.get_response(
                        ResponseType.CONNECT.to_bytes(4, "big")
                    )
                else:  # TCP
                    self.protocol.send(
                        const.HEADER + CommandType.CONNECT.to_bytes(4, "big")
                    )
                    raw_id = await self.get_response(
                        ResponseType.CONNECT.to_bytes(4, "big")
                    )

                self.id = raw_id[2:].decode("utf-8")

                self.protocol.send(
                    const.HEADER + CommandType.LOGIN.to_bytes(4, "big") + raw_id
                )
                response = await self.get_response(
                    ResponseType.LOGIN.to_bytes(4, "big")
                )

                if response[0] != 0:
                    raise errors.InvalidResponseException

                self.protocol.send(
                    const.HEADER
                    + CommandType.SETID.to_bytes(4, "big")
                    + bytes.fromhex("05")
                    + self.topic
                    + bytes.fromhex("16000e0001000000000000000c000600120311073816ff9b")
                )

                response = await self.get_response(
                    ResponseType.SETID.to_bytes(4, "big")
                )
                self.response_parse(response)

                self.protocol.send(
                    const.HEADER
                    + CommandType.UNKNOWN1.to_bytes(4, "big")
                    + bytes.fromhex("05")
                    + self.topic
                    + bytes.fromhex("1100150002000000000000006002010030ffa9")
                )

                response = await self.get_response(
                    ResponseType.UNKNOWN1.to_bytes(4, "big")
                    + bytes.fromhex("06")
                    + self.topic
                    + bytes.fromhex("16000f0002000000000000000c000600120311073816ff9d")
                )
                self.response_parse(response)

                response = await self.get_response(
                    ResponseType.SETID.to_bytes(4, "big")
                )
                self.response_parse(response)

                _LOGGER.info(f"{self.host}: Handshake complete")
                self.handshake.set()
        except TimeoutError:
            await self.disconnect()
            raise errors.CannotConnectException(
                f"{self.host}: handshake timed out after {HANDSHAKE_TIMEOUT}s"
            )

        return True

    async def disconnect(self) -> None:
        """Disconnect from the hub.

        Concurrent calls collapse into a single disconnect.
        """
        if self._disconnecting:
            return
        self._disconnecting = True
        try:
            _LOGGER.debug(f"{self.host}: Disconnecting")
            await self.protocol.close()
            self._recv_buffer = b""
            self.handshake.clear()
            _LOGGER.info(f"{self.host}: Disconnected")
        finally:
            self._disconnecting = False

    async def get_response(self, target_response: bytes | None = None) -> bytes:
        """Get the next complete response frame from the hub.

        Frames may span TCP reads; partial data is buffered until a
        complete frame is available. Without target_response each call
        returns the next frame. With target_response, complete frames that
        do not match are dispatched to response_parse and the wait
        continues until the expected frame arrives.

        Args:
            target_response: Optional response type the frame must begin
                with (header + target prefix match).

        Returns:
            Without target_response, the complete frame including magic.
            With target_response, the frame after the header + target
            prefix.

        Raises:
            InvalidResponseException: If the framing is invalid or a
                dispatched frame fails to parse. Framing errors discard
                the buffered data.
            NotConnectedException: If the connection is closed.
        """
        while True:
            if self._recv_buffer:
                try:
                    frame_len = utils.frame_length(self._recv_buffer)
                except errors.InvalidResponseException:
                    self._recv_buffer = b""
                    raise
                if frame_len is not None and frame_len <= len(self._recv_buffer):
                    frame = self._recv_buffer[:frame_len]
                    self._recv_buffer = self._recv_buffer[frame_len:]
                    if not target_response:
                        return frame
                    length = len(const.HEADER + target_response)
                    if frame[0:length] == const.HEADER + target_response:
                        return frame[length:]
                    self.response_parse(frame)
                    continue
            data = await self.protocol.receive()
            if not data:
                raise errors.NotConnectedException("Connection closed by hub")
            self._recv_buffer += data

    def response_hubinfo(self, message: bytes) -> None:
        """Receive start of hub information."""
        if len(message) < 10:
            raise errors.InvalidResponseException(
                f"Hub info message too short: {len(message)} bytes",
                response=message,
            )
        _, records = utils.parse_envelope(message)
        fields = dict(records)
        if TLVCode.HUB_FIRMWARE not in fields:
            raise errors.InvalidResponseException(
                f"Hub info missing firmware record: {len(message)} bytes",
                response=message,
            )
        self.firmware_name = fields[TLVCode.HUB_FIRMWARE].decode("utf-8", "ignore")
        self.wifi_module = fields.get(TLVCode.HUB_WIFI, b"").decode("utf-8", "ignore")
        self.mac_address = fields.get(TLVCode.HUB_MAC, b"").decode("utf-8", "ignore")
        self.ip_address = fields.get(TLVCode.HUB_IP, b"").decode("utf-8", "ignore")
        if TLVCode.HUB_UNKNOWN in fields:
            _LOGGER.debug(
                f"{self.host}: hub record 0x0254: {fields[TLVCode.HUB_UNKNOWN].hex()}"
            )
        _LOGGER.info(f"{self.host}: Hub info: {self}")
        self.notify_callback(const.UpdateType.info)

    def response_roller_updated(self, message: bytes) -> None:
        """Receive change of roller information."""
        if len(message) < 10:
            raise errors.InvalidResponseException(
                f"Roller updated message too short: {len(message)} bytes",
                response=message,
            )
        _, records = utils.parse_envelope(message)
        fields = dict(records)
        if TLVCode.ROLLER_ID not in fields:
            raise errors.InvalidResponseException(
                f"Roller updated missing roller id: {len(message)} bytes",
                response=message,
            )
        roller_id = utils.unpack_int(fields[TLVCode.ROLLER_ID], 0, 6)[0]
        room_id = fields.get(TLVCode.ROOM_REF, b"")[:4]
        roller_type = fields.get(TLVCode.TYPE, b"\x00")[0]
        roller_name = fields.get(TLVCode.NAME, b"").decode("utf-8", "ignore")
        roller_percent, roller_flags = utils.percent_from_records(records)
        if roller_id not in self.rollers:
            self.rollers[roller_id] = aiopulse.Roller(self, roller_id)
        roller = self.rollers[roller_id]
        roller.name = roller_name
        # doesn't seem to come through in update
        # roller.serial = roller_serial
        roller.room_id = room_id
        roller.type = roller_type
        if room_id in self.rooms:
            roller.room = self.rooms[room_id]
        else:
            roller.room = None
        roller.closed_percent = roller_percent
        roller.flags = roller_flags
        _LOGGER.info(f"{self.host}: Roller updated: {roller}")
        roller.notify_callback()
        self.notify_callback(const.UpdateType.rollers)

    def response_discard(self, message: bytes) -> None:
        """Discard response."""

    def response_roomlist(self, message: bytes) -> None:
        """Receive room list."""
        _, records = utils.parse_envelope(message)
        if not records:
            raise errors.InvalidResponseException(
                f"Room list message too short: {len(message)} bytes",
                response=message,
            )
        entries: list[dict[int, bytes]] = [{}]
        for code, value in records:
            if code == TLVCode.COUNT:
                continue
            if code == TLVCode.ROOM_REF and TLVCode.ROOM_REF in entries[-1]:
                entries.append({})
            if code in (TLVCode.ROOM_REF, TLVCode.TYPE, TLVCode.NAME):
                entries[-1][code] = value
            else:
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

    def response_rollerlist(self, message: bytes) -> None:
        """Receive roller blind list."""
        _, records = utils.parse_envelope(message)
        if not records:
            raise errors.InvalidResponseException(
                f"Roller list message too short: {len(message)} bytes",
                response=message,
            )
        entries: list[dict[int, bytes]] = [{}]
        for code, value in records:
            if code == TLVCode.COUNT:
                continue
            if code == TLVCode.ROLLER_ID and TLVCode.ROLLER_ID in entries[-1]:
                entries.append({})
            if code in (
                TLVCode.ROLLER_ID,
                TLVCode.ROOM_REF,
                TLVCode.TYPE,
                TLVCode.NAME,
                TLVCode.SERIAL,
                TLVCode.MOVE_VALUE,
                TLVCode.POSITION_BLOB,
            ):
                entries[-1][code] = value
            else:
                _LOGGER.debug(
                    f"{self.host}: roller record 0x{code:04x}: {value.hex()}"
                )
        for entry in entries:
            if TLVCode.ROLLER_ID not in entry:
                continue
            roller_id = utils.unpack_int(entry[TLVCode.ROLLER_ID], 0, 6)[0]
            if roller_id not in self.rollers:
                self.rollers[roller_id] = aiopulse.Roller(self, roller_id)
            roller = self.rollers[roller_id]
            roller.name = entry.get(TLVCode.NAME, b"").decode("utf-8", "ignore")
            roller.serial = entry.get(TLVCode.SERIAL, b"").decode("utf-8", "ignore")
            roller.room_id = entry.get(TLVCode.ROOM_REF, b"")[:4]
            roller.type = entry.get(TLVCode.TYPE, b"\x00")[0]
            if roller.room_id in self.rooms:
                roller.room = self.rooms[roller.room_id]
            else:
                roller.room = None
            roller.closed_percent, roller.flags = utils.percent_from_records(
                list(entry.items())
            )
            _LOGGER.info(f"{self.host}: Roller updated: {roller}")
            roller.notify_callback()

        self.notify_callback(const.UpdateType.rollers)

    def response_scenelist(self, message: bytes) -> None:
        """Receive scene list."""
        _, records = utils.parse_envelope(message)
        if not records:
            raise errors.InvalidResponseException(
                f"Scene list message too short: {len(message)} bytes",
                response=message,
            )
        entries: list[dict[int, bytes]] = [{}]
        for code, value in records:
            if code == TLVCode.COUNT:
                continue
            if code == TLVCode.SCENE_ID and TLVCode.SCENE_ID in entries[-1]:
                entries.append({})
            if code in (
                TLVCode.SCENE_ID,
                TLVCode.TYPE,
                TLVCode.NAME,
                TLVCode.SCENE_MODE,
            ):
                entries[-1][code] = value
            else:
                _LOGGER.debug(f"{self.host}: scene record 0x{code:04x}: {value.hex()}")
        for entry in entries:
            scene_id = entry.get(TLVCode.SCENE_ID, b"")[:4]
            if not scene_id:
                continue
            if scene_id not in self.scenes:
                self.scenes[scene_id] = aiopulse.Scene(self, scene_id)
            scene = self.scenes[scene_id]
            scene.icon = entry.get(TLVCode.TYPE, b"\x00")[0]
            scene.name = entry.get(TLVCode.NAME, b"").decode("utf-8", "ignore")
            scene.mode = entry.get(TLVCode.SCENE_MODE, b"\x00")[0]
            _LOGGER.info(f"{self.host}: Scene updated: {scene}")
        self.notify_callback(const.UpdateType.scenes)

    def response_timerlist(self, message: bytes) -> None:
        """Receive timer list."""
        _, records = utils.parse_envelope(message)
        if not records:
            raise errors.InvalidResponseException(
                f"Timer list message too short: {len(message)} bytes",
                response=message,
            )
        entries: list[dict[int, bytes]] = [{}]
        for code, value in records:
            if code == TLVCode.COUNT:
                continue
            if code == TLVCode.TIMER_ID and TLVCode.TIMER_ID in entries[-1]:
                entries.append({})
            if code in (
                TLVCode.TIMER_ID,
                TLVCode.TYPE,
                TLVCode.NAME,
                TLVCode.TIMER_STATE,
                TLVCode.TIMER_HOUR,
                TLVCode.TIMER_MINUTE,
                TLVCode.TIMER_DAYS,
                TLVCode.TIMER_TYPE,
                TLVCode.ROLLER_ID,
                TLVCode.SCENE_ID,
                TLVCode.POSITION_BLOB,
            ):
                entries[-1][code] = value
            else:
                _LOGGER.debug(f"{self.host}: timer record 0x{code:04x}: {value.hex()}")
        for entry in entries:
            timer_id = entry.get(TLVCode.TIMER_ID, b"")
            if not timer_id:
                continue
            timer_name = entry.get(TLVCode.NAME, b"").decode("utf-8", "ignore")
            timer_type = entry.get(TLVCode.TIMER_TYPE, b"")
            entity: aiopulse.Roller | aiopulse.Scene | None = None
            if timer_type == b"\x00\x01\x03\x01":  # Device Timer
                roller_id = utils.unpack_int(
                    entry.get(TLVCode.ROLLER_ID, b"\x00" * 6), 0, 6
                )[0]
                percent = utils.percent_from_records(list(entry.items()))[0]
                _LOGGER.debug(f"Timer {timer_name} at {percent}%")
                if roller_id in self.rollers:
                    entity = self.rollers[roller_id]
            elif timer_type == b"\x00\x00\x10\x02":  # Scene Timer
                scene_id = entry.get(TLVCode.SCENE_ID, b"")[:4]
                if scene_id in self.scenes:
                    entity = self.scenes[scene_id]
            else:
                _LOGGER.error(
                    f"{self.host}: Unexpected timer type received: {timer_type.hex()}"
                )
                return

            if timer_id not in self.timers:
                self.timers[timer_id] = aiopulse.Timer(self, timer_id)
            timer = self.timers[timer_id]
            timer.icon = entry.get(TLVCode.TYPE, b"\x00")[0]
            timer.name = timer_name
            timer.state = entry.get(TLVCode.TIMER_STATE, b"\x00")[0]
            timer.hour = entry.get(TLVCode.TIMER_HOUR, b"\x00")[0]
            timer.minute = entry.get(TLVCode.TIMER_MINUTE, b"\x00")[0]
            timer.days = entry.get(TLVCode.TIMER_DAYS, b"\x00")[0]
            timer.entity = entity

            _LOGGER.info(f"Timer added: {timer}")
        self.update_complete.set()
        self.notify_callback(const.UpdateType.timers)

    def response_authinfo(self, message: bytes) -> None:
        """Receive acmeda account information."""
        if len(message) < 15:
            raise errors.InvalidResponseException(
                f"Auth info message too short: {len(message)} bytes",
                response=message,
            )
        _, records = utils.parse_envelope(message)
        for code, value in records:
            _LOGGER.debug(f"{self.host}: auth record 0x{code:04x}: {value.hex()}")

    def response_position(self, message: bytes) -> None:
        """Receive change of roller position information."""
        if len(message) < 12:
            raise errors.InvalidResponseException(
                f"Position message too short: {len(message)} bytes",
                response=message,
            )
        _, records = utils.parse_envelope(message)
        fields = dict(records)
        if TLVCode.ROLLER_ID not in fields:
            raise errors.InvalidResponseException(
                f"Position message missing roller id: {len(message)} bytes",
                response=message,
            )
        roller_id = utils.unpack_int(fields[TLVCode.ROLLER_ID], 0, 6)[0]
        roller_percent, roller_flags = utils.percent_from_records(records)
        if roller_id in self.rollers:
            self.rollers[roller_id].closed_percent = roller_percent
            self.rollers[roller_id].flags = roller_flags
            self.rollers[roller_id].notify_callback()
            _LOGGER.info(f"{self.host}: Roller updated: {self.rollers[roller_id]}")
        else:
            _LOGGER.warning(
                f"{self.host}: Received position update for unknown roller {roller_id}"
            )

    def response_rollerhealth(self, message: bytes) -> None:
        """Receive change of roller health information."""
        if len(message) < 12:
            raise errors.InvalidResponseException(
                f"Roller health message too short: {len(message)} bytes",
                response=message,
            )
        response_sn, _ = utils.unpack_int(message, 0, 2)
        ptr = 12
        roller_id, ptr = utils.unpack_int(message, ptr, 6)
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
        if roller_id in self.rollers:
            self.rollers[roller_id].battery_voltage = charge
            self.rollers[roller_id].battery = roller_battery
            _LOGGER.info(
                f"{self.host}: Roller health updated: {self.rollers[roller_id]}"
            )
            self.rollers[roller_id].health_updated(response_sn)
            self.rollers[roller_id].notify_callback()

    def response_discover(self, message: bytes) -> None:
        """Receive after discover broadcast packet."""
        if len(message) < 10:
            raise errors.InvalidResponseException(
                f"Discover message too short: {len(message)} bytes",
                response=message,
            )
        _, records = utils.parse_envelope(message)
        data = next(
            (value for code, value in records if code == TLVCode.DISCOVER_DATA), None
        )
        if data is None:
            raise errors.InvalidResponseException(
                f"Discover message missing data record: {len(message)} bytes",
                response=message,
            )
        _LOGGER.debug(f"{self.host}: discover data: {data.hex()}")

    class Receiver:
        """Wraps around a function that gets called for received messages."""

        def __init__(self, name: str, function: "Callable[[Hub, bytes], None]") -> None:
            """Constructor for message receiver class."""
            self.name = name
            self.function = function

        def execute(self, target: "Hub", message: bytes) -> None:
            """Executor function."""
            self.function(target, message)

    msgmap = {
        bytes.fromhex("1600"): Receiver("hub info", response_hubinfo),
        bytes.fromhex("0d00"): Receiver("hub info updated", response_discard),
        bytes.fromhex("0101"): Receiver("room list", response_roomlist),
        bytes.fromhex("3301"): Receiver("scene list", response_scenelist),
        bytes.fromhex("2101"): Receiver("roller list", response_rollerlist),
        bytes.fromhex("4101"): Receiver("timer list", response_timerlist),
        bytes.fromhex("0800"): Receiver("auth info", response_authinfo),
        bytes.fromhex("2301"): Receiver("position", response_position),
        bytes.fromhex("2501"): Receiver("roller info updated", response_roller_updated),
        bytes.fromhex("4301"): Receiver("timer created", response_discard),
        bytes.fromhex("4501"): Receiver("timer device updated", response_discard),
        bytes.fromhex("4901"): Receiver("timer info updated", response_discard),
        bytes.fromhex("4701"): Receiver("timer deleted", response_discard),
        bytes.fromhex("2b01"): Receiver("roller health", response_rollerhealth),
        bytes.fromhex("0f00"): Receiver("discover response", response_discover),
    }

    def rec_ping(self, message: bytes) -> None:
        """Receive a ping from the hub."""
        _LOGGER.debug(f"{self.host}: Received hub ping response")

    def rec_message(self, message: bytes) -> None:
        """Receive and decode a message from the hub."""
        if message:
            if message[0] != 6:
                _LOGGER.error(f"{self.host}: First message byte not 0x06")
                raise errors.InvalidResponseException

            if message[1 : (1 + len(self.topic))] != self.topic:
                _LOGGER.error(
                    f"{self.host}: Received invalid topic: "
                    f"{message[1 : (1 + len(self.topic))].hex()}, "
                    f"expected: {self.topic.hex()}"
                )
                raise errors.InvalidResponseException

            data_start = 1 + len(self.topic) + 2
            if len(message) > data_start + 1:
                expected = sum(message[data_start:-1]) & 0xFF
                if message[-1] != expected:
                    _LOGGER.error(
                        f"{self.host}: Message checksum mismatch: "
                        f"got 0x{message[-1]:02x}, expected 0x{expected:02x}"
                    )
                    raise errors.InvalidResponseException(
                        "Message checksum mismatch", response=message
                    )

            ptr = 1 + len(self.topic)
            _, ptr = utils.unpack_int(message, ptr, 2)
            mtype = message[ptr : (ptr + 2)]
            ptr = ptr + 2
            if mtype in self.msgmap:
                _LOGGER.info(f"{self.host}: Parsing {self.msgmap[mtype].name}")
                if len(message) >= ptr + 2:
                    sn_echo, _ = utils.unpack_int(message, ptr, 2)
                    _LOGGER.debug(f"{self.host}: response sn echo {sn_echo}")
                self.msgmap[mtype].execute(self, message[ptr:])
            else:
                _LOGGER.warning(
                    "%s: Unable to parse message %s message %s",
                    self.host,
                    mtype.hex(),
                    message.hex(),
                )
        else:
            """message is the acknowledgement of a command"""
            self._ack_event.set()

    respmap = {
        22: Receiver("ping", rec_ping),
        145: Receiver("message", rec_message),
    }

    def response_parse(self, response: bytes) -> None:
        """Decode response."""
        while response:
            ptr = 0
            header, ptr = utils.unpack_bytes(response, ptr, 4)
            if header != bytes.fromhex("00000003"):
                _LOGGER.warning(f"{self.host}: Unknown response: {response[0:4].hex()}")
                raise errors.InvalidResponseException

            try:
                msg_end = utils.frame_length(response)
                if msg_end is None or msg_end > len(response):
                    raise errors.InvalidResponseException

                msg_len, ptr = utils.unpack_int(response, ptr, 1)
                msg_blocks = 1

                if msg_len > 127:
                    msg_blocks, ptr = utils.unpack_int(response, ptr, 1)

                _, ptr = utils.unpack_bytes(response, ptr, 2)
                mtype, ptr = utils.unpack_int(response, ptr, 1)

                message = response[ptr:msg_end]
                response = response[msg_end:]

                if mtype in Hub.respmap:
                    _LOGGER.debug(
                        f"{self.host}: Received response: {mtype} "
                        f"{Hub.respmap[mtype].name} content: {message.hex()}"
                    )
                    Hub.respmap[mtype].execute(self, message)
                else:
                    _LOGGER.warning(
                        f"{self.host}: Received unknown response type: "
                        f"{mtype}, "
                        f"trying to decode anyway. Message: {message.hex()}"
                    )
                    self.rec_message(message)

            except Exception:
                logging.exception(
                    f"{self.host}: Exception raised when parsing response: "
                    f"{response.hex()}"
                )
                raise errors.InvalidResponseException

    async def response_parser(self) -> None:
        """Receive a response from the hub and work out what message it is."""
        _LOGGER.debug(f"{self.host}: Starting response parser")
        while self.handshake.is_set():
            """Only catch exceptions that can be recovered from without reconnecting"""
            try:
                async with asyncio.timeout(self.keepalive_interval):
                    response = await self.get_response()
                if len(response) > 0:
                    self.response_parse(response)
            except TimeoutError:
                _LOGGER.debug(f"{self.host}: Receive timeout, sending ping keepalive")
                self.protocol.send(const.HEADER + CommandType.PING.to_bytes(4, "big"))
            except errors.InvalidResponseException:
                _LOGGER.debug(f"{self.host}: Invalid response, sending ping keepalive")
                self.protocol.send(const.HEADER + CommandType.PING.to_bytes(4, "big"))

    async def update(self) -> None:
        """Update all hub information (includes scenes, rooms, and rollers)."""
        self.update_complete.clear()
        await self.send_command(
            CommandType.GET_HUB_INFO.to_bytes(4, "big"),
            bytes.fromhex("F000"),
            bytes.fromhex("000000000000FF"),
        )
        _LOGGER.debug(f"{self.host}: Hub update command sent")

    async def send_command(
        self,
        command: bytes,
        message_type: bytes,
        message: bytes,
        timeout: float | None = None,
        retries: int | None = None,
        label: str | None = None,
    ) -> int:
        """Send payload to the hub and wait for its acknowledgement.

        One unacked command at a time: this call returns once the hub has
        acknowledged the command (or an ack timeout / retry exhaustion).
        Data responses arrive asynchronously and correlate by message type
        and id (e.g. roller id), so callers send the next command as soon as
        the ack arrives rather than waiting for responses here.

        Args:
            command: Command identifier bytes.
            message_type: Message type bytes.
            message: Message payload.
            timeout: Seconds to wait for each acknowledgement; defaults to
                the hub's `ack_timeout`.
            retries: Maximum number of send attempts; defaults to the hub's
                `ack_retries`.
            label: Description logged at the wire-send moment, once the
                command has the wire (i.e. after any previous command's ack).

        Returns:
            The sequence number packed into the request.

        Raises:
            NotRunningException: If the hub is not running.
            TimeoutError: If the handshake does not complete in time, or if
                all acknowledgement retries are exhausted.
        """
        if not self.running:
            raise errors.NotRunningException
        try:
            await asyncio.wait_for(self.handshake.wait(), timeout=HANDSHAKE_TIMEOUT)
        except TimeoutError:
            _LOGGER.warning(f"{self.host}: Handshake not complete, command aborted")
            raise

        if timeout is None:
            timeout = self.ack_timeout
        if retries is None:
            retries = self.ack_retries

        async with self.command_lock:
            request_sn = self.sequence
            self._pending_sn = request_sn
            data = message_type + utils.pack_int(request_sn, 2) + message
            checksum = bytes([sum(data) & 0xFF])
            self.sequence = request_sn + 1
            if self.sequence > 0xFFFF:
                self.sequence = 1
            command_header = const.HEADER + command + bytes.fromhex("05") + self.topic
            length = len(data) + 1
            buffer = command_header + utils.pack_int(length, 2) + data + checksum
            self._ack_event.clear()
            for _attempt in range(retries):
                if label:
                    _LOGGER.info(f"{self.host}:{label}")
                _LOGGER.debug(f"{self.host}: Sending buffer {buffer.hex()}")
                self.protocol.send(buffer)
                try:
                    await asyncio.wait_for(self._ack_event.wait(), timeout=timeout)
                    _LOGGER.info(f"{self.host}: command {command.hex()} successful.")
                    return request_sn
                except TimeoutError:
                    _LOGGER.warning(f"{self.host}: command timed out.")
                if _attempt + 1 < retries:
                    await asyncio.sleep(self.ack_retry_backoff)
            raise TimeoutError(
                f"{self.host}: command timed out after {retries} attempts"
            )

    async def run(self) -> None:
        """Start hub by connecting then awaiting for messages.

        Runs until the stop() method is called.
        """
        if self.running:
            _LOGGER.warning(f"{self.host}: Already running")
            return
        self.running = True
        while self.running:
            try:
                _LOGGER.info(f"{self.host}: Connecting")
                await self.connect()
                # await self.update()
                self._schedule_callback(self.update)
                await self.response_parser()
            except errors.CannotConnectException as inst:
                _LOGGER.warning(f"{self.host}: Connect failed {inst}")
            except errors.InvalidResponseException as inst:
                _LOGGER.warning(f"{self.host}: Handshake failed {inst}")
                await self.disconnect()
            except errors.NotConnectedException:
                _LOGGER.debug(f"{self.host}: Disconnected, stopping parser")
            except OSError as inst:
                _LOGGER.warning(f"{self.host}: Unexpected protocol failure: {inst}")
            except Exception as inst:
                _LOGGER.error(f"{self.host}: Uncaught exception occurred: {inst}")
                del self.protocol
                self.protocol = aiopulse.transport.HubTransportTcp(self.host)
            finally:
                if self.handshake.is_set():
                    await self.disconnect()
                if self.running:
                    await asyncio.sleep(5)
        _LOGGER.debug(f"{self.host}: Stopped")

    async def stop(self) -> None:
        """Tell hub to stop and await for it to disconnect."""
        if not self.running:
            _LOGGER.warning(f"{self.host}: Already stopped")
            return
        _LOGGER.debug(f"{self.host}: Stopping")
        for roller in self.rollers.values():
            if roller.health_task:
                roller.health_task.cancel()
        self.rooms.clear()
        self.scenes.clear()
        self.timers.clear()
        self.rollers.clear()
        self.running = False
        await self.disconnect()
