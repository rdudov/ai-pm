"""The weekly sweep: when it runs, what it removes, what it only lists, when it writes."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import daily_standup
import server_sweep as sweep


# Monday 2030-01-07 is the first day of ISO week 2030-W02.
MONDAY_NOON = datetime(2030, 1, 7, 12, tzinfo=daily_standup.LOCAL_ZONE).astimezone(timezone.utc)
CONF = {"weekday": 0, "hour": 11, "hosts": {"local": {"temporary_dirs": []}}}


def old(path: Path, days: int = 10) -> Path:
    stamp = time.time() - days * 86400
    for current in [path, *path.rglob("*")]:
        os.utime(current, (stamp, stamp), follow_symlinks=False)
    return path


# --- when -------------------------------------------------------------------

def test_due_from_the_configured_hour_once_a_week():
    before = MONDAY_NOON - timedelta(hours=2)
    assert not sweep.due(before, None, CONF)
    assert sweep.due(MONDAY_NOON, None, CONF)
    # Installed on a Tuesday, the week's sweep is still owed and runs at once.
    assert sweep.due(MONDAY_NOON + timedelta(days=1), None, CONF)
    done = {"week": sweep._week(MONDAY_NOON), "at": MONDAY_NOON.isoformat(), "action": "quiet"}
    assert not sweep.due(MONDAY_NOON + timedelta(days=3), done, CONF)
    assert sweep.due(MONDAY_NOON + timedelta(days=7), done, CONF)


def test_failed_sweep_is_retried_hourly_within_the_week():
    failed = {"week": sweep._week(MONDAY_NOON), "at": MONDAY_NOON.isoformat(), "action": "fail"}
    assert not sweep.due(MONDAY_NOON + timedelta(minutes=20), failed, CONF)
    assert sweep.due(MONDAY_NOON + timedelta(minutes=60), failed, CONF)


# --- temporary entries of closed tasks ----------------------------------------

@pytest.fixture
def scratch(tmp_path):
    tasks = {}
    for number in (1883, 1736, 1990):
        task = tmp_path / "tasks" / f"{number}-x"
        task.mkdir(parents=True)
        (task / "task.md").write_text("status: completed\n")
        tasks[number] = {"path": task, "status": "completed", "closed": MONDAY_NOON}
    (tasks[1990]["path"] / "trace.md").write_text("probe kept in /var/tmp/max-1990-probe\n")
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    return tasks, tmp


def test_temporary_entries_removed_only_with_provenance_and_quiet(scratch):
    tasks, tmp = scratch
    (tmp / "1883-prior.txt").write_text("x")
    (tmp / "max-1990-probe").mkdir()
    (tmp / "report-1990-12.txt").write_text("a year, not a task")
    (tmp / "1736-cases").mkdir()
    (tmp / "1883-fresh").mkdir()
    (tmp / "2001-open").mkdir()       # not a closed task
    (tmp / "po-20261209.json").write_text("{}")   # a date, not a task
    for name in ("1883-prior.txt", "max-1990-probe", "report-1990-12.txt", "1736-cases",
                 "2001-open", "po-20261209.json"):
        old(tmp / name)
    removed, listed = sweep.temporaries(
        "local", {"temporary_dirs": [str(tmp)]}, tasks, paused={1736}, act=True)

    assert sorted(Path(entry["path"]).name for entry in removed) == ["1883-prior.txt", "max-1990-probe"]
    assert not (tmp / "1883-prior.txt").exists() and not (tmp / "max-1990-probe").exists()
    reasons = {Path(entry["what"].split(":")[0]).name: entry["kind"] for entry in listed}
    assert reasons == {"report-1990-12.txt": "temporary", "1736-cases": "paused"}
    # Kept untouched: paused, without provenance, still changing, not closed, a date.
    for name in ("report-1990-12.txt", "1736-cases", "1883-fresh", "2001-open", "po-20261209.json"):
        assert (tmp / name).exists()


def test_task_words_user_ids_and_git_history(scratch):
    tasks, tmp = scratch
    uid = os.getuid()
    tasks[uid] = {"path": tasks[1883]["path"], "status": "completed", "closed": MONDAY_NOON}
    names = {"robot-1883-proof.51hVPDb8": "removed",      # mktemp suffix, number as a word
             "deploy-canary-0mch1883": None,             # digits inside a random suffix
             f"tmux-{uid}": None,                          # a user id, not a task
             "product-1883-companion.bundle": "listed",  # may be the only copy of commits
             "1883-clone": "listed"}
    for name in names:
        (tmp / name).mkdir() if not name.endswith(".bundle") else (tmp / name).write_text("x")
    (tmp / "1883-clone" / ".git").mkdir()
    for name in names:
        old(tmp / name)
    removed, listed = sweep.temporaries("local", {"temporary_dirs": [str(tmp)]}, tasks, set(), act=True)
    assert [Path(entry["path"]).name for entry in removed] == ["robot-1883-proof.51hVPDb8"]
    assert sorted(Path(entry["what"].split(":")[0]).name for entry in listed) == [
        "1883-clone", "deploy-canary-0mch1883", "product-1883-companion.bundle"]
    assert (tmp / f"tmux-{uid}").exists() and (tmp / "1883-clone").exists()


def test_temporary_entries_of_another_user_are_listed_not_removed(scratch):
    tasks, tmp = scratch
    (tmp / "1883-prior.txt").write_text("x")
    old(tmp / "1883-prior.txt")
    removed, listed = sweep.temporaries(
        "local", {"temporary_dirs": [str(tmp)], "remove_owner": "nobody-here"},
        tasks, paused=set(), act=True)
    assert removed == [] and (tmp / "1883-prior.txt").exists()
    assert [entry["kind"] for entry in listed] == ["temporary"]


def test_looking_removes_nothing(scratch):
    tasks, tmp = scratch
    (tmp / "1883-prior.txt").write_text("x")
    old(tmp / "1883-prior.txt")
    removed, _ = sweep.temporaries("local", {"temporary_dirs": [str(tmp)]}, tasks, set(), act=False)
    assert len(removed) == 1 and (tmp / "1883-prior.txt").exists()


# --- environments of tasks closed fourteen days ago -----------------------------

def test_environments_follow_the_fourteen_day_rule(tmp_path):
    def task(number, closed):
        path = tmp_path / f"{number}-t"
        (path / "app" / ".venv").mkdir(parents=True)
        (path / "app" / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
        (path / "web" / "node_modules" / "left-pad").mkdir(parents=True)
        (path / "evidence" / "run" / ".venv").mkdir(parents=True)
        (path / "evidence" / "run" / ".venv" / "pyvenv.cfg").write_text("")
        (path / "results").mkdir()
        (path / "results" / "report.html").write_text("<p>kept</p>")
        old(path)
        return {"path": path, "status": "completed", "closed": closed}

    high = MONDAY_NOON - timedelta(days=14)
    tasks = {1: task(1, high - timedelta(days=2)),      # due
             2: task(2, high + timedelta(days=1)),      # closed less than 14 days ago
             3: task(3, high - timedelta(days=3))}      # due, but paused in the plan
    removed, listed = sweep.environments(tasks, high - timedelta(days=7), high, {3}, act=True)

    assert sorted(Path(entry["path"]).relative_to(tmp_path).as_posix() for entry in removed) == [
        "1-t/app/.venv", "1-t/web/node_modules"]
    assert (tmp_path / "1-t" / "evidence" / "run" / ".venv").exists()
    assert (tmp_path / "1-t" / "results" / "report.html").exists()
    assert (tmp_path / "2-t" / "app" / ".venv").exists()
    assert (tmp_path / "3-t" / "app" / ".venv").exists()
    assert {entry["kind"] for entry in listed} == {"paused"}


# --- the code report of other machines -------------------------------------------

def test_preservation_findings_are_listed_per_repository(monkeypatch):
    report = {"servers": [{"host": "88", "repositories": [
        {"path": "/opt/projects/a", "findings": []},
        {"path": "/opt/projects/b", "findings": ["Ветка x: есть коммиты, не сохранённые на GitHub."]}]}]}
    journal = "Starting...\n" + json.dumps(report, ensure_ascii=False) + "\nFailed with result 'exit-code'.\n"
    monkeypatch.setattr(sweep, "run", lambda host, argv, timeout=60: type(
        "R", (), {"stdout": journal, "returncode": 0, "stderr": ""})())
    facts, listed = sweep.preservation_report(
        {"preservation": {"host": "88", "unit": "git-preservation@88.service"}}, {"88": {"ssh": ["88"]}})
    assert facts == {"found": True, "repositories": 2, "with_findings": 1}
    assert [(entry["host"], entry["what"]) for entry in listed] == [
        ("88", "/opt/projects/b: Ветка x: есть коммиты, не сохранённые на GitHub.")]


# --- when a letter goes out --------------------------------------------------------

def fake_sweep(listed, cleaned=None):
    def run(moment, previous, act, parts=("order", "backups", "health")):
        keys = [entry["key"] for entry in listed]
        reported = set((previous or {}).get("reported_keys", [])) & set(keys)
        return {"at": moment.isoformat(), "week": sweep._week(moment), "acted": act, "parts": list(parts),
                "facts": {"tasks_checked_up_to": moment.isoformat()}, "cleaned": cleaned or {},
                "listed": listed, "new_keys": sorted(set(keys) - reported),
                "reported_keys": sorted(reported)}
    return run


@pytest.fixture
def quiet_machine(monkeypatch, tmp_path):
    monkeypatch.setattr(sweep, "STATE", tmp_path / "state")
    monkeypatch.setattr(sweep, "config", lambda: CONF)
    letters = []
    return letters, lambda about, facts, event_id: letters.append((about, facts, event_id)) or {
        "delivered": True, "event_id": event_id, "action": "send"}


def test_nothing_to_clean_or_decide_sends_nothing(monkeypatch, quiet_machine):
    letters, letter = quiet_machine
    monkeypatch.setattr(sweep, "sweep", fake_sweep([]))
    record = sweep.maybe_run(MONDAY_NOON, None, letter)
    assert record["action"] == "quiet" and letters == []
    assert Path(record["report"]).is_file()


def test_new_items_are_written_once_and_not_repeated(monkeypatch, quiet_machine):
    letters, letter = quiet_machine
    unit = sweep.item("unit", "83", "юнит x в состоянии failed", key="x")
    monkeypatch.setattr(sweep, "sweep", fake_sweep([unit]))
    first = sweep.maybe_run(MONDAY_NOON, None, letter)
    assert first["action"] == "sent" and len(letters) == 1
    assert letters[0][2] == f"server-sweep:{sweep._week(MONDAY_NOON)}"
    second = sweep.maybe_run(MONDAY_NOON + timedelta(days=7), first, letter)
    assert second["action"] == "quiet" and len(letters) == 1
    # Gone and back again is new again.
    gone = sweep.maybe_run(MONDAY_NOON + timedelta(days=14), {**second, "reported_keys": []}, letter)
    assert gone["action"] == "sent" and len(letters) == 2


def test_something_removed_is_always_reported(monkeypatch, quiet_machine):
    letters, letter = quiet_machine
    monkeypatch.setattr(sweep, "sweep", fake_sweep([], cleaned={"temporary": [{"path": "/tmp/1883-x"}]}))
    assert sweep.maybe_run(MONDAY_NOON, None, letter)["action"] == "sent"
    assert letters[0][1]["убрано"] == {
        "temporary": {"сколько": 1, "байт": 0, "например": [{"path": "/tmp/1883-x"}]}}


def test_undelivered_letter_keeps_items_new(monkeypatch, quiet_machine):
    _, _ = quiet_machine
    unit = sweep.item("unit", "83", "юнит x в состоянии failed", key="x")
    monkeypatch.setattr(sweep, "sweep", fake_sweep([unit]))
    record = sweep.maybe_run(MONDAY_NOON, None, lambda *a: {"delivered": None, "action": "fail",
                                                              "reason": "модель не ответила"})
    assert record["action"] == "fail" and record["reported_keys"] == []
    # A failed week is retried within the hour, not next week.
    assert sweep.due(MONDAY_NOON + timedelta(hours=1), record, CONF)


def test_a_broken_sweep_does_not_break_the_tick(monkeypatch, quiet_machine):
    _, letter = quiet_machine

    def broken(*args, **kwargs):
        raise RuntimeError("tasks_index query failed")
    monkeypatch.setattr(sweep, "sweep", broken)
    record = sweep.maybe_run(MONDAY_NOON, {"tasks_checked_up_to": "x"}, letter)
    assert record["action"] == "fail" and record["tasks_checked_up_to"] == "x"


def test_remote_hops_nest_their_quoting(monkeypatch, tmp_path):
    # A stand-in ssh does what the remote side does: drop the options and the
    # destination, and hand the rest to a shell. Two hops must survive it.
    fake = tmp_path / "bin" / "ssh"
    fake.parent.mkdir()
    fake.write_text('#!/bin/sh\nwhile [ "$1" = -o ]; do shift 2; done\nshift\n[ "$1" = -- ] && shift\n'
                    'exec sh -c "$*"\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    result = sweep.shell({"ssh": ["88", "root@155"]}, 'printf "%s|" "$@"', "/opt/a b", "it's")
    assert result.returncode == 0 and result.stdout == "/opt/a b|it's|"
