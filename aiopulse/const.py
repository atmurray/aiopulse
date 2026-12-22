"""Acmeda Pulse Hub constants."""
from enum import Enum, IntEnum


class UpdateType(Enum):
    """Types of hub updates."""
    info = "info"
    rollers = "rollers"
    rooms = "rooms"
    scenes = "scenes"
    timers = "timers"


class MessageType(IntEnum):
    """Protocol message types for incoming messages."""
    HUB_INFO = 0x1600
    HUB_INFO_UPDATED = 0x0D00
    ROOM_LIST = 0x0101
    SCENE_LIST = 0x3301
    ROLLER_LIST = 0x2101
    TIMER_LIST = 0x4101
    AUTH_INFO = 0x0800
    POSITION = 0x2301
    ROLLER_UPDATED = 0x2501
    TIMER_CREATED = 0x4301
    TIMER_DEVICE_UPDATED = 0x4501
    TIMER_INFO_UPDATED = 0x4901
    TIMER_DELETED = 0x4701
    ROLLER_HEALTH = 0x2B01
    DISCOVER_RESPONSE = 0x0F00


class CommandType(IntEnum):
    """Command message types."""
    DISCOVER = 0x03000003
    CONNECT = 0x03000006
    LOGIN = 0x0F000008
    PING = 0x03000015
    SETID = 0x28000090
    UNKNOWN1 = 0x23000090
    GET_HUB_INFO = 0x1E000090
    MOVE_TO = 0x34000090
    MOVE = 0x2D000090
    GET_HEALTH = 0x32000090


class ResponseType(IntEnum):
    """Response message types."""
    DISCOVER = 0x57000004
    CONNECT = 0x0F000007
    LOGIN = 0x04000009
    PING = 0x03000016
    SETID = 0x03000091
    UNKNOWN1 = 0x28000091
    GET_HUB_INFO = 0x4A000091
    MOVE_TO = 0x34000091
    GET_ROOMS = 0x01000091
    GET_ROLLERS = 0x03000091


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
    TIMER_ID = 0x0220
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


HEADER = bytes.fromhex("00000003")
