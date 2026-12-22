from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import spend_watch

CONF = {**spend_watch.DEFAULTS, "products": {"alpha": "/srv/alpha", "beta": "/srv/beta"},
        "balance_product": "alpha"}


def logs(path: Path, costs: list[tuple[str, float | None, float | None]]) -> Path:
    today = datetime.now(timezone.utc).date().isoformat()
    with sqlite3.connect(path) as db:
        db.execute("create table llm_calls (provider text, started_at text, raw_usage_json text, cost_usd real)")
        for provider, raw, estimate in costs:
            db.execute("insert into llm_calls values (?, ?, ?, ?)",
                       (provider, today + "T10:00:00+00:00", json.dumps({"cost": raw}) if raw is not None else None,
                        estimate))
        db.execute("insert into llm_calls values ('OpenRouter', '2000-01-01T00:00:00', ?, null)",
                   (json.dumps({"cost": 100}),))
    return path


def local_read(tmp_path: Path, meter: dict) -> dict:
    """The real remote reader, run here on copies of the logs and a substituted meter."""
    overrides = {"db": {"alpha": str(logs(tmp_path / "alpha.db", [("OpenRouter", 0.5, None), ("Gemini", None, 3.0)])),
                        "beta": str(logs(tmp_path / "beta.db", [("OpenRouter", None, 0.25)]))},
                 "meter": meter}
    return spend_watch.read({**CONF, "ssh": []}, overrides)


def test_reader_sums_only_todays_openrouter_cost_from_the_logs(tmp_path: Path) -> None:
    reading = local_read(tmp_path, {"alpha": {"usage_daily": 0.5}, "beta": {"usage_daily": 0.25},
                                    "balance": 40})
    assert reading["products"] == {"alpha": {"charged": 0.5, "logged": 0.5},
                                   "beta": {"charged": 0.25, "logged": 0.25}}


def test_substituted_difference_wakes_and_no_difference_stays_silent(tmp_path: Path) -> None:
    quiet = spend_watch.assess(local_read(tmp_path, {"alpha": {"usage_daily": 0.5},
                                                     "beta": {"usage_daily": 0.25}, "balance": 40}), CONF)
    assert quiet["findings"] == {"unlogged": None, "low_balance": None}
    (tmp_path / "alpha.db").unlink()
    (tmp_path / "beta.db").unlink()
    loud = spend_watch.assess(local_read(tmp_path, {"alpha": {"usage_daily": 34.27},
                                                    "beta": {"usage_daily": 0.25}, "balance": 2.67}), CONF)
    assert "разница $33.77" in loud["findings"]["unlogged"]
    assert "$2.67" in loud["findings"]["low_balance"]


def test_each_kind_wakes_once_a_day_and_failures_are_said_once() -> None:
    moment = datetime(2026, 12, 22, 14, 0, tzinfo=timezone.utc)
    loud = {"day": "2026-12-22", "balance": 40,
            "products": {"alpha": {"charged": 40.0, "logged": 10.0}}}
    with mock.patch.object(spend_watch, "config", return_value=CONF), \
            mock.patch.object(spend_watch, "read", return_value=loud):
        first = spend_watch.maybe_check(moment, None)
        assert first["event"] and "Расход вне рабочих журналов" in first["event"]
        assert spend_watch.maybe_check(moment + timedelta(minutes=20), first) is first
        second = spend_watch.maybe_check(moment + timedelta(hours=1), first)
        assert second["event"] is None and second["unlogged"] == 30.0
        next_day = spend_watch.maybe_check(moment + timedelta(days=1), second)
        assert next_day["event"]
    with mock.patch.object(spend_watch, "config", return_value=CONF), \
            mock.patch.object(spend_watch, "read", side_effect=RuntimeError("ssh: timeout")):
        failed = spend_watch.maybe_check(moment, None)
        assert "не прочитал" in failed["event"]
        assert spend_watch.maybe_check(moment + timedelta(hours=1), failed)["event"] is None


def test_without_installation_settings_the_watch_skips() -> None:
    with mock.patch.object(spend_watch.product_memory, "installation", return_value={}):
        record = spend_watch.maybe_check(datetime.now(timezone.utc), {"at": "x"})
    assert record["action"] == "skip" and record["event"] is None
