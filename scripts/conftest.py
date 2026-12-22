"""Shared test settings for the standup.

Unit tests never compose the unsent shadow standup; its own tests enable it.
Tests written before the 10:30 Moscow deadline exercise composition at
arbitrary hours, so by default the whole Moscow day is open for a full
composition; the deadline tests set the installed hours themselves
(`installed_hours`).
"""
import os
from datetime import time

import pytest

os.environ.setdefault("PRODUCT_OWNER_STANDUP_SHADOW", "0")


@pytest.fixture(autouse=True)
def whole_day_open(request, monkeypatch):
    if request.node.get_closest_marker("installed_hours"):
        return
    import daily_standup
    monkeypatch.setattr(daily_standup, "COLLECT_AT", time(0, 0))
    monkeypatch.setattr(daily_standup, "DEADLINE", time(23, 59))


@pytest.fixture(autouse=True)
def no_real_sweep(request, monkeypatch):
    """A tick under test never sweeps the real machines of the installation.

    `thread_tick.main` for `process` runs the weekly sweep when the
    installation configures one; outside its own tests that would remove real
    files with the test's fakes in place.
    """
    if request.module.__name__ == "test_server_sweep":
        return
    import server_sweep
    monkeypatch.setattr(server_sweep, "maybe_run", lambda moment, previous, letter: previous or {})


def pytest_configure(config):
    config.addinivalue_line("markers", "installed_hours: keep the installed 08:00/10:30 Moscow hours")
