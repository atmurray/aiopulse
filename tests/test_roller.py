import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import aiopulse.utils as utils
from aiopulse.roller import HealthStatus, Roller


def build_health_response(roller_id: int) -> bytes:
    """Build a response_rollerhealth payload for the given roller id."""
    return (
        b"\x00" * 12
        + utils.pack_int(roller_id, 6)
        + b"A"
        + b"\x00" * 4
        + b"B"
        + b"\x00" * 4
        + b"C"
        + b"\x00" * 4
        + b"\x00" * 3
        + b"\x0a"
        + b"\x00"
        + b"\x00" * 8
        + b"\x00\x00"
    )


class TestRoller:
    @pytest.fixture
    def hub_mock(self):
        hub = MagicMock()
        hub.host = "192.168.1.100"
        hub._schedule_callback = MagicMock(return_value=MagicMock())
        return hub

    @pytest.fixture
    def roller(self, hub_mock):
        hub_mock.command_lock = asyncio.Lock()
        r = Roller(hub_mock, 123)
        r.health_task = MagicMock()
        yield r

    def test_init(self, roller):
        assert roller.id == 123
        assert roller.name is None
        assert roller.type is None
        assert roller.serial is None
        assert roller.room_id is None
        assert roller.room is None
        assert roller.battery is None
        assert roller.closed_percent is None
        assert roller.flags == 0
        assert roller._update_callbacks == []

    def test_init_inherits_hub_entity(self, roller):
        assert roller.hub is not None
        assert roller.id == 123

    def test_str(self, roller):
        roller.name = "Test Blind"
        roller.serial = "ABC123"
        roller.closed_percent = 50
        roller.battery = 75
        result = str(roller)
        assert "Test Blind" in result
        assert "ABC123" in result
        assert "50" in result
        assert "75" in result

    def test_str_with_room(self, roller):
        roller.name = "Living Room Blind"
        roller.room = MagicMock()
        roller.room.name = "Living Room"
        result = str(roller)
        assert "Living Room" in result

    def test_callback_subscribe(self, roller):
        callback = MagicMock()
        roller.callback_subscribe(callback)
        assert callback in roller._update_callbacks

    def test_callback_unsubscribe(self, roller):
        callback = MagicMock()
        roller._update_callbacks.append(callback)
        roller.callback_unsubscribe(callback)
        assert callback not in roller._update_callbacks

    def test_callback_unsubscribe_not_found(self, roller):
        callback = MagicMock()
        roller.callback_unsubscribe(callback)
        assert roller._update_callbacks == []

    def test_notify_callback(self, roller):
        callback = MagicMock()
        roller._update_callbacks.append(callback)
        with patch.object(roller, "_schedule_callback") as mock_schedule:
            roller.notify_callback()
            mock_schedule.assert_called_once_with(callback)

    @pytest.mark.asyncio
    async def test_move_to(self, roller):
        roller.hub.send_command = AsyncMock()
        await roller.move_to(50)
        roller.hub.send_command.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_move_up(self, roller):
        roller.hub.send_command = AsyncMock()
        await roller.move_up()
        roller.hub.send_command.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_move_stop(self, roller):
        roller.hub.send_command = AsyncMock()
        await roller.move_stop()
        roller.hub.send_command.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_move_down(self, roller):
        roller.hub.send_command = AsyncMock()
        await roller.move_down()
        roller.hub.send_command.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_health_ok(self, roller):
        async def respond(*args, **kwargs):
            roller.health_updated()

        roller.hub.send_command = AsyncMock(side_effect=respond)
        status = await roller.get_health()
        assert status is HealthStatus.OK

    @pytest.mark.asyncio
    async def test_get_health_log_includes_roller_id(self, roller, caplog):
        import logging

        async def respond(*args, **kwargs):
            roller.health_updated()

        roller.hub.send_command = AsyncMock(side_effect=respond)
        with caplog.at_level(logging.INFO):
            status = await roller.get_health()
        assert status is HealthStatus.OK
        assert any(
            "sending health check for roller 123" in r.message for r in caplog.records
        )

    @pytest.mark.asyncio
    async def test_get_health_failed_on_oserror(self, roller):
        roller.hub.send_command = AsyncMock(
            side_effect=OSError("[Errno 113] Host is unreachable")
        )
        status = await roller.get_health()
        assert status is HealthStatus.FAILED

    @pytest.mark.asyncio
    async def test_get_health_no_response(self, roller):
        roller.hub.send_command = AsyncMock()
        with patch("aiopulse.roller.HEALTH_RESPONSE_TIMEOUT", 0.01):
            status = await roller.get_health()
        assert status is HealthStatus.NO_RESPONSE

    def test_health_updated_sets_event(self, roller):
        roller.health_updated()
        assert roller._health_event.is_set()

    def test_del_cancels_task(self, roller):
        roller.health_task = MagicMock()
        roller.__del__()
        roller.health_task.cancel.assert_called_once()


class TestRollerHealthIntegration:
    @pytest.mark.asyncio
    async def test_get_health_two_cycles_full_protocol(self, hub, mock_transport):
        """Two complete request/response cycles prove no deadlock."""
        roller = Roller(hub, 123)
        hub.rollers[roller.id] = roller
        hub.running = True
        hub.handshake.set()

        mock_transport.send = MagicMock(
            side_effect=lambda buffer: (
                hub.response_rollerhealth(build_health_response(123)),
                hub.rec_message(b""),
            )
        )

        status1 = await roller.get_health()
        status2 = await roller.get_health()
        assert status1 is HealthStatus.OK
        assert status2 is HealthStatus.OK
        assert roller.battery == 19
        assert mock_transport.send.call_count == 2

    @pytest.mark.asyncio
    async def test_get_health_send_raises_then_recovers(self, hub, mock_transport):
        """Issue #20 scenario: OSError then recovery, lock never leaked."""
        roller = Roller(hub, 123)
        hub.rollers[roller.id] = roller
        hub.running = True
        hub.handshake.set()

        calls = {"n": 0}

        def flaky_send(buffer):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("[Errno 113] Host is unreachable")
            hub.response_rollerhealth(build_health_response(123))
            hub.rec_message(b"")

        mock_transport.send = MagicMock(side_effect=flaky_send)

        status1 = await roller.get_health()
        assert status1 is HealthStatus.FAILED
        assert not hub.command_lock.locked()

        status2 = await roller.get_health()
        assert status2 is HealthStatus.OK
        assert not hub.command_lock.locked()

    @pytest.mark.asyncio
    async def test_get_health_parallel_checks(self, hub, mock_transport):
        """Two concurrent health checks both send and both succeed (barrier).

        The stub acks each send after 20ms and withholds both
        response_rollerhealth emissions until BOTH sends are received. If the
        second check is skipped (the old behavior), only one send ever
        happens, the barrier never releases, and this test fails.
        """
        roller1 = Roller(hub, 123)
        roller2 = Roller(hub, 456)
        hub.rollers[roller1.id] = roller1
        hub.rollers[roller2.id] = roller2
        hub.running = True
        hub.handshake.set()

        sends_seen = {"n": 0}
        loop = asyncio.get_running_loop()

        def on_send(buffer: bytes) -> None:
            sends_seen["n"] += 1

            def ack_and_maybe_respond() -> None:
                hub.rec_message(b"")
                if sends_seen["n"] == 2:
                    hub.response_rollerhealth(build_health_response(123))
                    hub.response_rollerhealth(build_health_response(456))

            loop.call_later(0.02, ack_and_maybe_respond)

        mock_transport.send = MagicMock(side_effect=on_send)

        with patch("aiopulse.roller.HEALTH_RESPONSE_TIMEOUT", 0.5):
            results = await asyncio.wait_for(
                asyncio.gather(roller1.get_health(), roller2.get_health()),
                timeout=5.0,
            )
        assert results == [HealthStatus.OK, HealthStatus.OK]
        assert sends_seen["n"] == 2


class TestRollerHealthUpdater:
    @pytest.fixture
    def roller(self):
        hub_mock = MagicMock()
        hub_mock.host = "192.168.1.100"
        hub_mock.command_lock = asyncio.Lock()
        hub_mock._schedule_callback = MagicMock(return_value=MagicMock())
        r = Roller(hub_mock, 123)
        r.health_task = MagicMock()
        yield r

    @pytest.mark.asyncio
    async def test_backoff_progression(self, roller):
        delays = []
        call = {"n": 0}

        async def fake_get_health():
            call["n"] += 1
            if call["n"] >= 4:
                raise asyncio.CancelledError
            return HealthStatus.FAILED

        async def fake_sleep(delay):
            delays.append(delay)

        roller.get_health = fake_get_health
        with patch("asyncio.sleep", new=fake_sleep):
            with pytest.raises(asyncio.CancelledError):
                await roller.health_updater()
        assert delays == [30, 60, 120]

    @pytest.mark.asyncio
    async def test_interval_resets_on_ok(self, roller):
        delays = []
        statuses = [
            HealthStatus.FAILED,
            HealthStatus.FAILED,
            HealthStatus.OK,
            HealthStatus.FAILED,
            asyncio.CancelledError,
        ]

        async def fake_get_health():
            result = statuses.pop(0)
            if isinstance(result, type) and issubclass(result, BaseException):
                raise result()
            return result

        async def fake_sleep(delay):
            delays.append(delay)

        roller.get_health = fake_get_health
        with patch("asyncio.sleep", new=fake_sleep):
            with pytest.raises(asyncio.CancelledError):
                await roller.health_updater()
        assert delays == [30, 60, 3600, 30]

    @pytest.mark.asyncio
    async def test_cancel_propagates(self, roller):
        async def block_forever():
            await asyncio.Event().wait()

        roller.get_health = block_forever
        task = asyncio.create_task(roller.health_updater())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()

    @pytest.mark.asyncio
    async def test_logs_stopped(self, roller, caplog):
        import logging

        async def fake_get_health():
            raise asyncio.CancelledError

        roller.get_health = fake_get_health
        with caplog.at_level(logging.INFO):
            with pytest.raises(asyncio.CancelledError):
                await roller.health_updater()
        assert any("health updater stopped" in r.message for r in caplog.records)


class TestPackageExports:
    def test_health_status_exported_from_package_root(self):
        import aiopulse

        assert aiopulse.HealthStatus is HealthStatus
        assert "HealthStatus" in aiopulse.__all__
