"""Roller blind entity that hangs off the hub."""

from __future__ import annotations

import asyncio
import logging
from enum import Enum
from typing import TYPE_CHECKING

import aiopulse.utils as utils
from aiopulse.const import CommandType
from aiopulse.entities import HubEntity

if TYPE_CHECKING:
    from aiopulse.hub import Hub
    from aiopulse.room import Room

_LOGGER = logging.getLogger(__name__)

HEALTH_ACK_TIMEOUT = 2.0
HEALTH_RESPONSE_TIMEOUT = 30.0
HEALTH_INTERVAL = 3600
HEALTH_RETRY_MIN = 30
HEALTH_RETRY_MAX = 3600
HEALTH_SKIP_RETRY = 60


class HealthStatus(Enum):
    """Result of a roller health check."""

    OK = "ok"
    NO_RESPONSE = "no_response"
    FAILED = "failed"
    SKIPPED = "skipped"


class Roller(HubEntity):
    """Representation of a Roller blind."""

    def __init__(self, hub: Hub, roller_id: int) -> None:
        """Init a new roller blind.

        Args:
            hub: The hub instance.
            roller_id: The unique roller identifier.
        """
        super().__init__(hub, roller_id)
        self.id: int  # Override type from HubEntity
        self.type: int | None = None
        self.serial: str | None = None
        self.room_id: bytes | None = None
        self.room: Room | None = None
        self.battery: int | None = None
        self.closed_percent: int | None = None
        self.flags: int = 0

        self._health_event = asyncio.Event()
        self.health_task = hub._schedule_callback(self.health_updater)

    def __del__(self) -> None:
        """Cancel health updater task on deletion."""
        if self.health_task:
            self.health_task.cancel()

    def health_updated(self) -> None:
        """Signal that health data has been received."""
        self._health_event.set()

    async def health_updater(self) -> None:
        """Periodically update roller health until cancelled."""
        consecutive_failures = 0
        try:
            while True:
                status = await self.get_health()
                if status is HealthStatus.OK:
                    consecutive_failures = 0
                    delay = HEALTH_INTERVAL
                elif status is HealthStatus.SKIPPED:
                    delay = HEALTH_SKIP_RETRY
                else:
                    consecutive_failures += 1
                    delay = min(
                        HEALTH_RETRY_MIN * 2 ** (consecutive_failures - 1),
                        HEALTH_RETRY_MAX,
                    )
                    _LOGGER.debug(
                        f"{self.hub.host}:{self.name}: next health check in "
                        f"{delay}s (attempt {consecutive_failures})"
                    )
                await asyncio.sleep(delay)
        finally:
            _LOGGER.info(f"{self.hub.host}:{self.name}: health updater stopped")

    def __str__(self) -> str:
        """Returns string representation of roller."""
        return (
            "Name: {} ID: {} Serial: {} Room: {} Type: {} Closed %: {} Battery %: {}"
            " Flags: {:08b}"
        ).format(
            self.name,
            self.id,
            self.serial,
            self.room.name if self.room else "None",
            self.type,
            self.closed_percent,
            self.battery,
            self.flags,
        )

    async def move_to(self, percent: int) -> None:
        """Send command to move the roller to a percentage closed.

        Args:
            percent: Target position (0-100).
        """
        message = (
            bytes.fromhex("0000000000000101")
            + bytes.fromhex("0600")
            + utils.pack_int(int(self.id), 6)
            + bytes.fromhex("03010100")
            + bytes.fromhex("190401030001")
            + utils.pack_int(percent, 2)
            + bytes.fromhex("ff")
        )
        _LOGGER.info(f"{self.hub.host}:{self.name}: sending blind move to {percent}%")
        await self.hub.send_command(
            CommandType.MOVE_TO.to_bytes(4, "big"), bytes.fromhex("2201"), message
        )

    async def move_up(self) -> None:
        """Send command to move the roller to fully open."""
        message = (
            bytes.fromhex("0000000000000101")
            + bytes.fromhex("0600")
            + utils.pack_int(int(self.id), 6)
            + bytes.fromhex("03010100")
            + bytes.fromhex("10")
            + bytes.fromhex("ff")
        )
        _LOGGER.info(f"{self.hub.host}:{self.name}: sending blind up")
        await self.hub.send_command(
            CommandType.MOVE.to_bytes(4, "big"), bytes.fromhex("2201"), message
        )

    async def move_stop(self) -> None:
        """Send command to stop the roller."""
        message = (
            bytes.fromhex("0000000000000101")
            + bytes.fromhex("0600")
            + utils.pack_int(int(self.id), 6)
            + bytes.fromhex("03010100")
            + bytes.fromhex("11")
            + bytes.fromhex("ff")
        )
        _LOGGER.info(f"{self.hub.host}:{self.name}: sending blind stop")
        await self.hub.send_command(
            CommandType.MOVE.to_bytes(4, "big"), bytes.fromhex("2201"), message
        )

    async def move_down(self) -> None:
        """Send command to move the roller to fully closed."""
        message = (
            bytes.fromhex("0000000000000101")
            + bytes.fromhex("0600")
            + utils.pack_int(int(self.id), 6)
            + bytes.fromhex("03010100")
            + bytes.fromhex("12")
            + bytes.fromhex("ff")
        )
        _LOGGER.info(f"{self.hub.host}:{self.name}: sending blind down")
        await self.hub.send_command(
            CommandType.MOVE.to_bytes(4, "big"), bytes.fromhex("2201"), message
        )

    async def get_health(self) -> HealthStatus:
        """Request health information from the roller.

        Returns:
            Outcome of the health check.
        """
        if self.hub.command_lock.locked():
            _LOGGER.debug(
                f"{self.hub.host}:{self.name}: health check skipped for "
                f"roller {self.id}, command in flight"
            )
            return HealthStatus.SKIPPED
        message = (
            bytes.fromhex("0000000000000101")
            + bytes.fromhex("0600")
            + utils.pack_int(int(self.id), 6)
            + bytes.fromhex("410201000E4202010004")
            + bytes.fromhex("ff")
        )
        _LOGGER.info(
            f"{self.hub.host}:{self.name}: sending health check for "
            f"roller {self.id}"
        )
        self._health_event.clear()
        try:
            await self.hub.send_command(
                CommandType.GET_HEALTH.to_bytes(4, "big"),
                bytes.fromhex("2A01"),
                message,
                timeout=HEALTH_ACK_TIMEOUT,
                retries=1,
            )
        except Exception as inst:
            _LOGGER.warning(
                f"{self.hub.host}:{self.name}: health check failed for "
                f"roller {self.id}: {inst}"
            )
            return HealthStatus.FAILED
        try:
            await asyncio.wait_for(
                self._health_event.wait(), timeout=HEALTH_RESPONSE_TIMEOUT
            )
        except TimeoutError:
            _LOGGER.warning(
                f"{self.hub.host}:{self.name}: health check timed out, no "
                f"response for roller {self.id}"
            )
            return HealthStatus.NO_RESPONSE
        return HealthStatus.OK
