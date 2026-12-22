"""Tests for demo.py command-line interface."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

import demo


class TestDemoLogCommand:
    def setup_method(self):
        self._saved = {
            name: logging.getLogger(name).level
            for name in ("aiopulse", "aiopulse.hub", "aiopulse.roller")
        }

    def teardown_method(self):
        for name, level in self._saved.items():
            logging.getLogger(name).setLevel(level)

    def test_log_info_covers_all_aiopulse_loggers(self):
        prompt = demo.HubPrompt(asyncio.new_event_loop())
        prompt.do_log("info")
        assert logging.getLogger("aiopulse.hub").getEffectiveLevel() == logging.INFO
        assert logging.getLogger("aiopulse.roller").getEffectiveLevel() == logging.INFO

    def test_log_warning_covers_all_aiopulse_loggers(self):
        prompt = demo.HubPrompt(asyncio.new_event_loop())
        prompt.do_log("warning")
        assert logging.getLogger("aiopulse.hub").getEffectiveLevel() == logging.WARNING
        assert (
            logging.getLogger("aiopulse.roller").getEffectiveLevel() == logging.WARNING
        )

    @pytest.mark.asyncio
    async def test_shutdown_stops_all_hubs(self):
        prompt = demo.HubPrompt(asyncio.new_event_loop())
        hub1 = MagicMock()
        hub1.stop = AsyncMock()
        hub2 = MagicMock()
        hub2.stop = AsyncMock()
        prompt.hubs = {"a": hub1, "b": hub2}
        await prompt.shutdown()
        hub1.stop.assert_awaited_once()
        hub2.stop.assert_awaited_once()
