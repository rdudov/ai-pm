"""Shared test settings for the standup.

Tests written before the 10:30 Moscow deadline exercise composition at
arbitrary hours, so by default the whole Moscow day is open for a full
composition; the deadline tests set the installed hours themselves
(`installed_hours`).
"""
from datetime import time

import pytest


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


@pytest.fixture(autouse=True)
def no_real_drying(request, monkeypatch):
    """A tick under test never reads Git history on the installation's machines."""
    if request.module.__name__ == "test_drying":
        return
    import drying
    monkeypatch.setattr(drying, "maybe_wake", lambda moment, previous: previous or {})


@pytest.fixture(autouse=True)
def private_content(tmp_path, monkeypatch):
    """A test never writes the installation's own content.

    Run from the installed checkout, a standup test that delivers its sample
    letter stored the sample direction in the real list (22.12.2026). Tests that
    need content point `product_memory.ROOT` at their own directory anyway.
    """
    import product_memory
    monkeypatch.setattr(product_memory, "ROOT", tmp_path / "private-content")


def pytest_configure(config):
    config.addinivalue_line("markers", "installed_hours: keep the installed 08:00/10:30 Moscow hours")
