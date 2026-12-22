"""Roller blind entity that hangs off the hub."""

from __future__ import annotations

import asyncio
import logging
from enum import Enum
from typing import TYPE_CHECKING

import aiopulse.utils as utils
from aiopulse.const import CommandType, TLVCode
from aiopulse.entities import HubEntity

if TYPE_CHECKING:
    from aiopulse.hub import Hub
    from aiopulse.room import Room

_LOGGER = logging.getLogger(__name__)

HEALTH_REGISTER_ADDRESS = 4
HEALTH_REGISTER_COUNT = 14
UPDATE_GATE_TIMEOUT = 60.0


class HealthStatus(Enum):
    """Result of a roller health check."""

    OK = "ok"
    NO_RESPONSE = "no_response"
    FAILED = "failed"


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
        self.battery_voltage: float | None = None
        self.closed_percent: int | None = None
        self.flags: int = 0

        self._health_event = asyncio.Event()
        self._health_response_sn: int | None = None
        self._check_seq = 0
        self.health_task = hub._schedule_callback(self.health_updater)

    def __del__(self) -> None:
        """Cancel health updater task on deletion."""
        if self.health_task:
            self.health_task.cancel()

    def health_updated(self, response_sn: int | None = None) -> None:
        """Signal that health data has been received."""
        _LOGGER.debug(
            f"{self.hub.host}:{self.name}: health response received for "
            f"roller {self.id} (check #{self._check_seq})"
        )
        self._health_response_sn = response_sn
        self._health_event.set()

    async def health_updater(self) -> None:
        """Periodically update roller health until cancelled."""
        try:
            await asyncio.wait_for(
                self.hub.update_complete.wait(), timeout=UPDATE_GATE_TIMEOUT
            )
        except TimeoutError:
            pass
        consecutive_failures = 0
        try:
            while True:
                status = await self.get_health()
                if status is HealthStatus.OK:
                    consecutive_failures = 0
                    delay = self.hub.health_interval
                else:
                    consecutive_failures += 1
                    delay = min(
                        self.hub.health_retry_min * 2 ** (consecutive_failures - 1),
                        self.hub.health_retry_max,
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
            "Name: {} ID: {} Serial: {} Room: {} Type: {} Closed %: {}"
            " Battery %: {} Battery V: {} Flags: {:08b}"
        ).format(
            self.name,
            self.id,
            self.serial,
            self.room.name if self.room else "None",
            self.type,
            self.closed_percent,
            self.battery,
            self.battery_voltage,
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

        One health check is in flight per hub at a time: the hub's radio
        cannot overlap queries, so checks queue behind each other.

        Returns:
            Outcome of the health check.
        """
        async with self.hub.health_check_lock:
            return await self._get_health()

    async def _get_health(self) -> HealthStatus:
        """Run one health check (caller holds the hub health lock)."""
        self._check_seq += 1
        check_seq = self._check_seq
        message = (
            bytes.fromhex("0000000000000101")
            + bytes.fromhex("0600")
            + utils.pack_int(int(self.id), 6)
            + utils.encode_tlv(TLVCode.READ_COUNT, bytes([HEALTH_REGISTER_COUNT]))
            + utils.encode_tlv(
                TLVCode.READ_ADDRESS, bytes([HEALTH_REGISTER_ADDRESS])
            )
            + bytes.fromhex("ff")
        )
        self._health_event.clear()
        self._health_response_sn = None
        try:
            request_sn = await self.hub.send_command(
                CommandType.GET_HEALTH.to_bytes(4, "big"),
                bytes.fromhex("2A01"),
                message,
                retries=1,
                label=(
                    f"{self.name}: sending health check for "
                    f"roller {self.id} (check #{check_seq})"
                ),
            )
        except TimeoutError:
            request_sn = self.hub._pending_sn
            _LOGGER.debug(
                f"{self.hub.host}:{self.name}: health check ack timed out for "
                f"roller {self.id} (check #{check_seq}), awaiting response"
            )
        except Exception as inst:
            _LOGGER.warning(
                f"{self.hub.host}:{self.name}: health check failed for "
                f"roller {self.id} (check #{check_seq}): {inst}"
            )
            return HealthStatus.FAILED
        expected_sn = ((request_sn + 1) & 0xFFFF) or 1
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.hub.health_response_timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(self._health_event.wait(), timeout=remaining)
            except TimeoutError:
                break
            if (
                self._health_response_sn is None
                or self._health_response_sn == expected_sn
            ):
                return HealthStatus.OK
            self._health_event.clear()
        _LOGGER.warning(
            f"{self.hub.host}:{self.name}: health check timed out, no "
            f"response for roller {self.id} (check #{check_seq})"
        )
        return HealthStatus.NO_RESPONSE
