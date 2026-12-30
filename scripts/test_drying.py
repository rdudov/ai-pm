from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from unittest import mock

import drying
import product_memory
import server_sweep

CONF = {"weekday": 5, "hour": 10, "planned": {"2027-01-02": "memory"},
        "subsystems": [
            {"name": "memory", "lifetime": "long", "code": [{"host": "prod", "path": "/core", "paths": ["memory"]}]},
            {"name": "robot", "lifetime": "long", "code": [{"host": "prod", "path": "/robot"}]},
            {"name": "experiment", "lifetime": "short"}]}
INSTALLATION = {"drying": CONF, "server_sweep": {"hosts": {"prod": {"ssh": ["prod"]}}}}
COMMITS = {"/core": "a\nb\n", "/robot": "c\nd\ne\n"}


def git_log(host: dict, argv: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(argv, 0, COMMITS[argv[2]], "")


def wake(moment: datetime, previous: dict | None = None) -> dict:
    with mock.patch.object(product_memory, "installation", return_value=INSTALLATION), \
         mock.patch.object(server_sweep, "run", side_effect=git_log), \
         mock.patch.object(drying, "done", return_value={}):
        return drying.maybe_wake(moment, previous)


def test_first_drying_wakes_on_saturday_with_the_planned_subsystem_once() -> None:
    assert wake(datetime(2027, 1, 1, 12, tzinfo=timezone.utc)) == {}
    assert wake(datetime(2027, 1, 2, 8, 40, tzinfo=timezone.utc)) == {}
    saturday = datetime(2027, 1, 2, 9, 20, tzinfo=timezone.utc)  # 10:20 in the standup zone
    record = wake(saturday)
    assert record["proposal"] == "memory" and "drying" in record["event"]
    assert record["edits"] == {"memory": 2, "robot": 3}
    assert wake(datetime(2027, 1, 2, 11, tzinfo=timezone.utc), record) is record
    assert drying.next_run(saturday, CONF, record) == datetime(
        2027, 1, 9, 10, tzinfo=drying.daily_standup.LOCAL_ZONE)


def test_unplanned_drying_takes_the_overdue_subsystem_before_the_busiest() -> None:
    moment = datetime(2027, 1, 9, 8, tzinfo=timezone.utc)
    edits = {"memory": 2, "robot": 3}
    assert drying.propose(CONF, moment, {}, edits)[0] == "robot"
    assert drying.propose(CONF, moment, {"robot": "2027-01-02"}, edits)[0] == "memory"
    assert drying.propose(CONF, moment, {"robot": "2027-01-02", "memory": "2027-01-02"},
                          edits)[0] == "robot"
