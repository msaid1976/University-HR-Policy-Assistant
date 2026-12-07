"""``LOG_TO_CONSOLE`` / ``LOG_TO_FILE`` / ``LOG_TO_LOGFIRE`` choose where log lines go."""

from __future__ import annotations

import logging

import pytest

from hr_assistant.observability.logfire_setup import ObservabilityManager
from hr_assistant.observability.logger import DailySessionFileHandler, configure_logging


def _ours():
    return [h for h in logging.getLogger().handlers if getattr(h, "_hr_assistant", False)]


@pytest.fixture(autouse=True)
def _restore_logging():
    yield
    configure_logging()


@pytest.mark.parametrize(
    ("to_console", "to_file", "expected"),
    [
        (True, True, [DailySessionFileHandler, logging.StreamHandler]),
        (True, False, [logging.StreamHandler]),
        (False, True, [DailySessionFileHandler]),
        (False, False, [logging.NullHandler]),
    ],
)
def test_handlers_follow_the_switches(tmp_path, to_console, to_file, expected):
    configure_logging("INFO", tmp_path, to_console=to_console, to_file=to_file)
    assert [type(h) for h in _ours()] == expected


def test_file_off_writes_no_file(tmp_path):
    configure_logging("INFO", tmp_path, to_file=False)
    logging.getLogger("t").warning("hello")
    assert list(tmp_path.iterdir()) == []


def test_logs_must_go_somewhere(make_settings):
    with pytest.raises(ValueError, match="go nowhere"):
        make_settings(log_to_console=False, log_to_file=False)
    only_logfire = make_settings(log_to_console=False, log_to_file=False, logfire_token="test-token")
    assert only_logfire.log_destinations == {"to_console": False, "to_file": False}


@pytest.mark.parametrize("enabled", [True, False])
def test_logfire_log_bridge_follows_the_switch(make_settings, monkeypatch, enabled):
    bridged = []
    monkeypatch.setattr(ObservabilityManager, "_configured", False)
    monkeypatch.setattr(ObservabilityManager, "_bridge_std_logging", staticmethod(lambda: bridged.append(1)))
    monkeypatch.setattr("logfire.configure", lambda **kwargs: None)
    monkeypatch.setattr("logfire.instrument_httpx", lambda: None)
    ObservabilityManager(make_settings(log_to_logfire=enabled)).configure()
    assert bool(bridged) is enabled
