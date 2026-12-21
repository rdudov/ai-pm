"""Теневой журнал пишется рядом с настоящим тиком и ничего в нём не решает."""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import subprocess
import sys
from unittest import mock

import pytest

import outbound
import product_goal as goals
import product_memory as memory
import startup_context
import thread_tick as tick
import wake_shadow


AT = datetime(2030, 1, 2, 9, tzinfo=timezone.utc)
LATER = "2030-02-01T09:00:00+00:00"
SILENT = subprocess.CompletedProcess([], 0, "SILENT", "")


@pytest.fixture
def direction(tmp_path, monkeypatch):
    """Направление с одной целью в явном ожидании и тиком на подставном движке."""
    monkeypatch.setenv("PRODUCT_OWNER_GOALS", str(tmp_path / "goals"))
    monkeypatch.setattr(goals, "TASKS_REPO", tmp_path / "tasks-repo")
    monkeypatch.setattr(memory, "ROOT", tmp_path / "content")
    monkeypatch.setattr(memory, "current_plan", lambda: None)
    source = tmp_path / "check-1.md"
    source.write_text("Проверено: препятствие на месте")
    goal = goals.open_goal("alpha", "Installed user result", ["Actual acceptance"], 100)
    goals.wait(goal["id"], "External dependency", "Review the dependency", str(source),
               review_at=LATER)

    states = tmp_path / "threads"
    states.mkdir()
    report = {"thread": "alpha", "title": "Example", "live_runs": [], "needs_attention": [],
              "repos": [], "ready_to_start": [], "decided_not_done": [], "can_pick_up": [],
              "undelivered": [], "waiting_user": [], "worktrees": [], "owners_awake": []}
    monkeypatch.setattr(tick, "STATE_DIR", states)
    monkeypatch.setattr(outbound, "LEDGER", tmp_path / "outbound.json")
    monkeypatch.setattr(tick, "build", lambda _: report)
    monkeypatch.setattr(tick, "runner_contract_alarm", lambda *a, **kw: ([], None))
    monkeypatch.setattr(tick, "codex_window", lambda: None)
    monkeypatch.setattr(tick, "persisted_process_inventory", lambda *a: {})
    monkeypatch.setattr(tick.goal_session, "watchdog", lambda *a, **kw: {"mode": "none"})
    monkeypatch.setattr(outbound, "instruction_letter", lambda *a: None)
    monkeypatch.setattr(tick, "deliver_undelivered", lambda *a: [])
    monkeypatch.setattr(tick, "prompt", lambda *a: "Existing tick decision")
    monkeypatch.setattr(startup_context, "packet", lambda *a: {})
    engine = mock.Mock(return_value=SILENT)
    monkeypatch.setattr(tick.subprocess, "run", engine)
    monkeypatch.setattr(tick, "send_mail", mock.Mock(side_effect=AssertionError("no mail")))
    clock = mock.Mock(wraps=datetime)
    monkeypatch.setattr(tick, "datetime", clock)
    state_path = states / "alpha.json"
    state_path.write_text(json.dumps({"snapshot": tick.snapshot(report),
                                      "goals": goals.panel("alpha")}))

    def run(minutes, *flags):
        clock.now.return_value = AT + timedelta(minutes=minutes)
        with mock.patch.object(sys, "argv", ["thread_tick.py", "alpha", *flags]), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            code = tick.main()
        return code, json.loads(state_path.read_text())

    def journal():
        path = wake_shadow.directory(states) / "alpha.jsonl"
        lines = path.read_text().splitlines() if path.is_file() else []
        return [json.loads(line) for line in lines]

    def recheck(name):
        """Что делает модель на типичном ходу: новый файл решения и новый срок."""
        def turn(*args, **kwargs):
            checked = tmp_path / name
            checked.write_text("Проверено ещё раз: препятствие на месте")
            goals.wait(goal["id"], "External dependency", "Review the dependency",
                       str(checked), review_at=LATER)
            return SILENT
        return turn

    return run, engine, journal, recheck, source


def test_the_models_own_wait_update_is_told_apart_from_news(direction):
    run, engine, journal, recheck, _ = direction
    engine.side_effect = recheck("check-2.md")
    run(0, "--force")
    engine.side_effect = None
    _, state = run(20)

    # Тик ведёт себя как прежде: собственное продление модели её будит.
    assert state["check"]["woke_owner"] and engine.call_count == 2
    first, first_outcome, second, second_outcome = journal()
    assert [first["record"], first_outcome["record"]] == ["wake", "outcome"]
    assert first["forced"] and first["causes"] == []
    assert first_outcome["wake_id"] == first["wake_id"]
    assert first_outcome["did"] == ["goal_update"] and first_outcome["reply"] == "silent"
    assert first_outcome["goals_changed"][0]["changed"] == [
        "waiting.src", "waiting.source_sha256", "waiting.current_source_sha256"]

    assert [cause["text"] for cause in second["causes"]] == state["last_events"]
    assert all("обновлено явное ожидание цели" in cause["text"] for cause in second["causes"])
    assert all(cause["arose_during_previous_turn"] and not cause["in_previous_prompt"]
               for cause in second["causes"])
    assert second["previous_tick"]["state_after_turn_known"]
    assert second["fixed_logic"]["would_wake"] is False
    assert second["goals_changed_in_previous_turn"] == first_outcome["goals_changed"]
    assert second["goals_changed_since"] == []
    assert second_outcome["did"] == [] and second_outcome["failed"] is None


def test_a_change_after_the_turn_stays_a_reason_to_wake(direction):
    run, engine, journal, recheck, _ = direction
    engine.side_effect = recheck("check-2.md")
    run(0, "--force")
    engine.side_effect = None
    (wake_shadow.directory(tick.STATE_DIR).parent / "check-2.md").write_text("Препятствие снято")
    run(20)

    wake = [row for row in journal() if row["record"] == "wake"][-1]
    assert wake["causes"] and not any(cause["arose_during_previous_turn"]
                                      for cause in wake["causes"])
    assert wake["fixed_logic"]["would_wake"] is True
    assert wake["goals_changed_since"][0]["changed"] == ["waiting.current_source_sha256"]


def test_without_a_model_turn_before_nothing_is_attributed_to_the_model(direction):
    run, engine, journal, _, source = direction
    run(0)
    assert engine.call_count == 0 and journal() == []
    source.write_text("Препятствие снято")
    run(20)

    wake = journal()[0]
    assert wake["previous_tick"] == {**wake["previous_tick"], "woke": False,
                                     "state_after_turn_known": False}
    assert [cause["arose_during_previous_turn"] for cause in wake["causes"]] == [
        False] * len(wake["causes"])
    assert wake["fixed_logic"]["would_wake"] is True


def test_a_failed_turn_leaves_the_answer_unknown_not_guessed(direction):
    run, engine, journal, _, _ = direction
    engine.return_value = subprocess.CompletedProcess([], 1, "", "Engine failed")
    assert run(0, "--force")[0] == 1
    assert not (wake_shadow.directory(tick.STATE_DIR) / "alpha.json").exists()
    engine.return_value = SILENT
    run(20, "--force")

    first, failed, second, _ = journal()
    assert failed["failed"] == "engine" and failed["wake_id"] == first["wake_id"]
    assert second["previous_tick"]["woke"] and not second["previous_tick"]["state_after_turn_known"]
    assert second["fixed_logic"] is None


def test_a_broken_journal_changes_nothing_in_the_tick(direction, monkeypatch):
    run, engine, journal, recheck, _ = direction
    monkeypatch.setattr(wake_shadow, "append", mock.Mock(side_effect=OSError("disk full")))
    engine.side_effect = recheck("check-2.md")
    code, _ = run(0, "--force")
    engine.side_effect = None
    _, state = run(20)

    assert code == 0 and engine.call_count == 2
    assert state["check"]["woke_owner"] and state["check"]["outcome"].startswith("запускать нечего")
    assert journal() == []


def test_goal_changes_name_the_fields_that_moved():
    before = [{"id": "0001", "state": "active", "waiting": {"review_at": "a", "src": "x"}},
              {"id": "0002", "state": "active"}]
    after = [{"id": "0001", "state": "paused", "waiting": {"review_at": "b", "src": "x"}},
             {"id": "0003", "state": "active"}]
    assert wake_shadow.goal_changes(before, after) == [
        {"goal": "0001", "changed": ["state", "waiting.review_at"]},
        {"goal": "0002", "changed": ["closed"]},
        {"goal": "0003", "changed": ["opened"]},
    ]
