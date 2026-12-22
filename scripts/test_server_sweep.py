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
    removed, listed = sweep.environments(tasks, high - timedelta(days=7), high, {3}, act=True, here="dev")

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
    assert letters[0][2].startswith(f"server-sweep:{sweep._week(MONDAY_NOON)}:")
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


def test_a_broken_sweep_wakes_once_with_its_reason_and_tells_the_owner_once(monkeypatch, quiet_machine):
    letters, letter = quiet_machine
    unit = sweep.item("unit", "83", "юнит x в состоянии failed", key="x")
    monkeypatch.setattr(sweep, "sweep", fake_sweep([unit]))
    last_week = sweep.maybe_run(MONDAY_NOON - timedelta(days=7), None, letter)
    assert last_week["event"].startswith("Недельный обход: новых пунктов 1")

    def broken(*args, **kwargs):
        raise RuntimeError("tasks_index query failed")
    monkeypatch.setattr(sweep, "sweep", broken)
    failed = sweep.maybe_run(MONDAY_NOON, last_week, letter)
    # The event names the failure and its reason, and nothing of last week.
    assert failed["event"].startswith(f"Недельный обход за {sweep._week(MONDAY_NOON)} не прошёл")
    assert "tasks_index query failed" in failed["event"]
    assert last_week["report"] not in failed["event"]
    assert not {"new", "listed", "report", "cleaned"} & set(failed)
    assert failed["reported_keys"] == last_week["reported_keys"]
    # The owner hears of it in a letter the model writes from the failure.
    assert letters[-1][2] == f"server-sweep-failed:{sweep._week(MONDAY_NOON)}"
    assert letters[-1][1]["причина"] == "RuntimeError: tasks_index query failed"
    told = len(letters)
    # The hourly retry fails again: no second wake-up, no second letter.
    again = sweep.maybe_run(MONDAY_NOON + timedelta(hours=1), failed, letter)
    assert again["action"] == "fail" and again["event"] is None and len(letters) == told
    # It passes later that week: the items are not new, so nothing wakes again.
    monkeypatch.setattr(sweep, "sweep", fake_sweep([unit]))
    passed = sweep.maybe_run(MONDAY_NOON + timedelta(hours=2), again, letter)
    assert passed["action"] == "quiet" and passed["event"] is None


def test_a_second_sweep_of_the_week_with_other_news_is_a_new_letter(monkeypatch, quiet_machine):
    letters, letter = quiet_machine
    first_unit = sweep.item("unit", "83", "юнит x в состоянии failed", key="x")
    monkeypatch.setattr(sweep, "sweep", fake_sweep([first_unit]))
    first = sweep.maybe_run(MONDAY_NOON, None, letter)
    # Rerun in the same week after new checks found something else.
    second_unit = sweep.item("copies", "dev", "/srv/archive/x: только на dev", key="/srv/archive/x")
    monkeypatch.setattr(sweep, "sweep", fake_sweep([first_unit, second_unit]))
    second = sweep.maybe_run(MONDAY_NOON + timedelta(hours=1), {**first, "week": None}, letter)
    assert second["action"] == "sent" and letters[0][2] != letters[1][2]
    # The same letter again (a crash before the record was saved) keeps its id.
    again = sweep.maybe_run(MONDAY_NOON + timedelta(hours=2), {**first, "week": None}, letter)
    assert letters[2][2] == letters[1][2] and again["action"] == "sent"


def test_an_undelivered_letter_does_not_wake_every_hour(monkeypatch, quiet_machine):
    unit = sweep.item("unit", "83", "юнит x в состоянии failed", key="x")
    monkeypatch.setattr(sweep, "sweep", fake_sweep([unit]))
    undelivered = lambda *a: {"delivered": None, "action": "fail", "reason": "модель не ответила"}
    first = sweep.maybe_run(MONDAY_NOON, None, undelivered)
    assert first["event"] and first["action"] == "fail"
    retry = sweep.maybe_run(MONDAY_NOON + timedelta(hours=1), first, undelivered)
    assert retry["event"] is None and retry["new"] == 1


# --- the machine's own name --------------------------------------------------------

def test_the_local_machine_is_named_by_the_configuration():
    assert sweep.local_name({"88": {"ssh": ["88"]}, "dev-box": {"tmux": True}}) == "dev-box"


# --- important data outside the copies ---------------------------------------------

BORG_SCRIPT = """#!/bin/bash
set -euo pipefail
export BORG_REPO=/srv/backup/borg
borg create --stats --one-file-system --compression zstd,3 \\
  --exclude "sh:**/.venv" --exclude "sh:/opt/projects/work/tasks/**/test-env*" \\
  "::minitv-{now:%Y%m%d_%H%M%S}" /srv/archive /opt/projects /etc || rc=$?
borg prune --keep-daily 14
"""


def test_borg_sources_and_excludes_come_from_the_backup_script():
    sources, excludes = sweep._borg_sources(BORG_SCRIPT)
    assert sources == ["/srv/archive", "/opt/projects", "/etc"]
    assert excludes == ["sh:**/.venv", "sh:/opt/projects/work/tasks/**/test-env*"]


def fake_remote(answers):
    """A stand-in transport: the first answer whose marker is in the command."""
    def run(host, argv, timeout=60):
        command = " ".join(argv)
        for marker, stdout in answers:
            if marker in command:
                return type("R", (), {"stdout": stdout, "returncode": 0, "stderr": ""})()
        return type("R", (), {"stdout": "", "returncode": 1, "stderr": "no answer"})()
    return run


def test_important_data_is_judged_against_both_copies(monkeypatch):
    preserved = "/opt/projects/work/tasks/1738-x/product-owner/preserved-remote-backups"
    monkeypatch.setattr(sweep, "run", fake_remote([
        ("cat /usr/local/sbin/minitv-borg", BORG_SCRIPT),
        ("stat -c %d \"$p\" 2>/dev/null", "/srv/backup/borg\t66306\n/srv/archive\t66306\n"
                                            "/opt/projects\t66306\n/etc\t66306\n"),
        ("c['roots']", "/opt/projects/bots/alpha/bot_data\n"),
        ("preserved-remote-*", f"{preserved}\t66306\t4100000000\n/srv/archive/83\t66306\t11000000000\n"),
        ("*/bot_data", "/opt/projects/bots/alpha/bot_data\t2049\t58000000\n/root/notes\t2049\t10\n"),
    ]))
    conf = {"borg": {"host": "mini-tv", "repo": "/srv/backup/borg", "script": "/usr/local/sbin/minitv-borg"},
            "policy": "/p.json", "policy_hosts": ["88"],
            "important": {"mini-tv": ["/opt/projects/work/tasks/*/product-owner/preserved-remote-*",
                                      "/srv/archive/*"],
                          "88": ["/opt/projects/bots/*/bot_data", "/root/notes"]}}
    facts, listed = sweep.outside_copies(conf, {"mini-tv": {}, "88": {"ssh": ["88"]}})
    copies = {entry["path"]: entry["copy"] for entry in facts["paths"]}
    assert copies[preserved] == "same_disk" and copies["/srv/archive/83"] == "same_disk"
    assert copies["/opt/projects/bots/alpha/bot_data"] == "off_machine"
    assert copies["/root/notes"] == "none"
    whats = [entry["what"] for entry in listed]
    assert any(what.startswith("ночная копия mini-tv (/srv/backup/borg) лежит на том же диске") for what in whats)
    assert f"{preserved}: только на mini-tv, копия на том же диске" in whats
    assert "/root/notes: вне ночных копий" in whats
    assert not any("bot_data" in what for what in whats)


def test_an_excluded_path_has_no_local_copy():
    assert sweep._excluded("/opt/projects/x/.venv", ["sh:**/.venv"])
    assert not sweep._excluded("/opt/projects/x/data", ["sh:**/.venv"])


def test_an_old_restore_on_the_backup_host_is_listed(monkeypatch):
    fresh = datetime.now(timezone.utc).timestamp()
    monkeypatch.setattr(sweep, "run", fake_remote([("for d in", (
        f"dir\t/opt/backups/88\t{fresh:.0f}\n"
        "receipt\t/root/task1740-restore-receipt-x.json\t2026-12-02T18:46:00Z\tTrue\n"))]))
    conf = {"host": "155", "directories": ["/opt/backups/88"], "receipts": "/root/r*.json", "restore_max_days": 14}
    facts, listed = sweep._store(conf, {"ssh": ["88", "root@155"]})
    assert facts["last_restore"]["at"].startswith("2026-12-02")
    assert [entry["key"] for entry in listed] == ["backup:155:restore-age"]
    assert "02.12.2026" in listed[0]["what"]


# --- the robot: signals against orders ------------------------------------------------

def robot_letter(day, bets, halted=False, unfilled=None):
    lines = [f"@@ /logs/daily-report-{day}.txt", "КОРОТКО",
             "Работа контура: " + ("остановлен — нет связи" if halted else "в порядке — без остановов."),
             "ПОЧЕМУ НЕ ИСПОЛНИЛОСЬ"]
    lines += [f"  {text}" for text in unfilled or []] or ["  Неожиданно неисполненных заявок нет."]
    lines += ["РЕШЕНИЯ РОБОТА", f"  Решений стратегий: 900; сигналов на вход: {len(bets)}."]
    for bet, action, reason in bets:
        lines.append(f"  PD · {bet} · channel_minute: 19 решений · 1 сигнал на вход; {action}")
        if reason:
            lines.append(f"    задержки и отказы: {reason}")
    return "\n".join(lines) + "\n"


def test_the_robot_is_healthy_only_when_signals_became_orders(monkeypatch):
    now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
    text = (robot_letter("2026-12-20", [("N7-PD", "Дала сигнал на вход и вошла в позицию", "")])
            + robot_letter("2026-12-21", [("N7-Si", "Дала сигнал на вход; заявка не отправлена", ""),
                                          ("N7-GD", "Дала сигнал на вход; заявка не отправлена",
                                           "с 11:08 до 15:00 МСК: new_five_money_incomplete")]))
    monkeypatch.setattr(sweep, "run", fake_remote([("python3", text)]))
    facts, listed = sweep.robot_letters({"host": "83", "glob": "/logs/daily-report-*.txt"}, {"ssh": ["83"]}, now)
    assert facts["healthy"] is False and facts["newest_letter"] == "2026-12-21"
    assert [day["signals_without_order"] for day in facts["letters"]] == [0, 2]
    whats = [entry["what"] for entry in listed]
    assert any("N7-Si" in what and "причина робота: не названа" in what for what in whats)
    assert any("N7-GD" in what and "new_five_money_incomplete" in what for what in whats)


def test_only_a_bet_whose_entry_the_running_composition_switches_off_is_not_a_failure(monkeypatch):
    # 05.12: five N7-Si signals, no order, the robot named
    # new_five_money_incomplete -- the owner called that a failure. The ED bet's
    # entry is switched off in the composition the robot runs.
    now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
    ed = ("t661:ED:vol_router", "Дала сигнал на вход; заявка не отправлена",
          "в 06:10 МСК: entry_disabled (причина не переведена)")
    si = ("N7-Si", "Дала сигнал на вход; заявка не отправлена",
          "с 09:04 до 14:16 МСК: new_five_money_incomplete (причина не переведена)")
    composition = json.dumps({"version": "portfolio20-v", "entry": {"t661:ED:vol_router": False, "N7-Si": True}})
    conf = {"host": "83", "glob": "/x/*.txt",
            "composition": {"unit": "robot.service", "python": "/robot/python", "pythonpath": "/robot/src",
                            "parser": "robot.cli:build_parser", "loader": "robot.portfolio:load_composition"}}

    def letters(*bets, answer=composition):
        monkeypatch.setattr(sweep, "run", fake_remote([("load_composition", answer),
                                                       ("python3", robot_letter("2026-12-21", list(bets)))]))
        return sweep.robot_letters(conf, {"ssh": ["83"]}, now)

    facts, listed = letters(si, ed)
    assert facts["healthy"] is False and facts["composition"] == "portfolio20-v"
    assert [entry["what"] for entry in listed if "N7-Si" in entry["what"]]
    assert not [entry for entry in listed if "vol_router" in entry["what"]]
    assert facts["letters"][0]["entry_switched_off"] == ["t661:ED:vol_router"]

    facts, listed = letters(ed)
    assert facts["healthy"] is True and listed == []
    # The reason's words decide nothing: entry_disabled on a bet the
    # composition lets enter is a failure.
    facts, _ = letters(("N7-Si", *ed[1:]))
    assert facts["healthy"] is False
    # Without a readable composition nothing is switched off.
    facts, listed = letters(ed, answer="")
    assert facts["healthy"] is False
    assert {entry["key"] for entry in listed} >= {"robot:83:composition-unreadable"}
    facts, _ = sweep.robot_letters({**conf, "composition": None}, {"ssh": ["83"]}, now)
    assert facts["healthy"] is False


def test_a_missing_letter_or_a_halt_is_not_health(monkeypatch):
    now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(sweep, "run", fake_remote([("python3", robot_letter("2026-12-18", [], halted=True))]))
    facts, listed = sweep.robot_letters({"host": "83", "glob": "/x/*.txt"}, {"ssh": ["83"]}, now)
    assert facts["healthy"] is False
    assert {entry["key"] for entry in listed} == {"robot:83:letter-missing", "robot:83:2026-12-18:halt"}


def test_a_day_where_every_signal_was_sent_is_healthy(monkeypatch):
    now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(sweep, "run", fake_remote([("python3", robot_letter(
        "2026-12-21", [("N7-PD", "Дала сигнал на вход и отправила заявку", "")]))]))
    facts, listed = sweep.robot_letters({"host": "83", "glob": "/x/*.txt"}, {"ssh": ["83"]}, now)
    assert facts["healthy"] is True and listed == []


# --- units left behind ---------------------------------------------------------------

def test_product_units_away_from_their_installation_are_listed(monkeypatch):
    table = {"products": [
        {"name": "robot", "host": "83", "path": "/opt/projects/engine", "branch": "deploy/x until y, then master",
         "services": ["engine.service"]},
        {"name": "bot", "host": "88", "path": "/opt/projects/bot", "branch": "master", "services": ["bot.service"]}]}

    def run(host, argv, timeout=60):
        name = host["ssh"][0]
        command = " ".join(argv)
        if "symbolic-ref" in command:
            out = {"83": "detached 2ca5420", "88": "feature"}[name]
        elif name == "88":
            out = ("Id=bot.service\nLoadState=loaded\nActiveState=active\nUnitFileState=enabled\n"
                   "WorkingDirectory=/opt/projects/bot\nMainPID=7\nCwd=/opt/projects/bot\n\n"
                   "Id=engine.service\nLoadState=loaded\nActiveState=inactive\nUnitFileState=disabled\n"
                   "WorkingDirectory=/opt/projects/engine\nMainPID=0\n\n")
        else:
            out = ("Id=bot.service\nLoadState=not-found\nActiveState=inactive\n\n"
                   "Id=engine.service\nLoadState=loaded\nActiveState=active\nUnitFileState=enabled\n"
                   "WorkingDirectory=/opt/projects/engine\nMainPID=9\nCwd=/opt/old-engine\n\n")
        return type("R", (), {"stdout": out, "returncode": 0, "stderr": ""})()
    monkeypatch.setattr(sweep, "run", run)
    facts, listed = sweep.orphan_units(table, {"83": {"ssh": ["83"]}, "88": {"ssh": ["88"]},
                                               "155": {"ssh": ["155"], "read_only": True}})
    whats = sorted(entry["what"] for entry in listed)
    assert whats == [
        "bot: /opt/projects/bot на ветке feature, а выпускается master",
        "robot: юнит engine.service остался (inactive/disabled) на 88, а продукт установлен на 83",
        "robot: юнит engine.service работает из /opt/old-engine, а продукт установлен в /opt/projects/engine",
    ]
    assert {"host": "83", "product": "robot", "checkout": "detached 2ca5420", "released": "deploy/x"} in facts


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
