"""Tests for demo.py command-line interface."""

import asyncio
import logging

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
