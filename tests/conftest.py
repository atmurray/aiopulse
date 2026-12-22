import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import aiopulse.transport
import aiopulse.utils as utils
from aiopulse.const import TLVCode
from aiopulse.hub import Hub


@pytest.fixture
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def mock_transport():
    transport = MagicMock(spec=aiopulse.transport.HubTransportTcp)
    transport.is_udp = False
    transport.host = "192.168.1.100"
    transport.send = MagicMock()
    transport.close = AsyncMock()
    return transport


@pytest.fixture
def hub(event_loop, mock_transport):
    with patch.object(
        aiopulse.transport, "HubTransportTcp", return_value=mock_transport
    ):
        h = Hub(host="192.168.1.100", loop=event_loop)
        h.running = False
        h._schedule_callback = MagicMock(return_value=MagicMock())
        yield h


@pytest.fixture
def connected_hub(hub, mock_transport):
    hub.handshake.set()
    hub.id = "12345"
    hub.running = True
    mock_transport.receive = AsyncMock()
    return hub


@pytest.fixture
def mock_discover_client():
    client = MagicMock()
    client.connect = AsyncMock()
    client.send = MagicMock()
    client.receive = AsyncMock()
    client.close = AsyncMock()
    return client

def build_health_response(roller_id: int, response_sn: int) -> bytes:
    """Build a response_rollerhealth message: envelope + TLV records."""
    register = b"\x00" + b"\xb4\x64\x28" + b"\x0a\x00" + b"\x00" * 6 + b"\x09\x44"
    return (
        utils.pack_int(response_sn, 2)
        + b"\x00" * 6
        + b"\x01\x01\x06\x00"
        + utils.pack_int(roller_id, 6)
        + utils.encode_tlv(TLVCode.READ_COUNT, b"\x0e")
        + utils.encode_tlv(TLVCode.READ_ADDRESS, b"\x04")
        + utils.encode_tlv(TLVCode.READ_DATA, register)
        + b"\xff\x00"
    )

def build_message_body(seq: int, records: list[tuple[int, bytes]]) -> bytes:
    """Build a handler message body: seq record, marker, then records."""
    body = utils.encode_tlv(seq, b"") + utils.encode_tlv(TLVCode.MARKER, b"")
    for code, value in records:
        body += utils.encode_tlv(code, value)
    return body + b"\xff\x00"
