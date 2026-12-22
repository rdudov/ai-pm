#!/usr/bin/env python3
"""Regressions for channel selection before product-message composition."""
from __future__ import annotations

import contextlib
from email import policy
from email.parser import BytesParser
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import outbound
import daily_standup as daily
import process_map_state as pms
import product_goal
import thread_state
import thread_tick as tick

AT = datetime(2026, 8, 24, 12, 0, tzinfo=timezone.utc)
REAL_GOAL_WATCH = tick.goal_watch


def composed(**changes) -> str:
    value = {"channel": "gmail", "kind": "report",
             "event_id": "report:task-1280:accepted", "subject": "Готово",
             "body": "Пользователь получил результат.", "attachments": []}
    value.update(changes)
    return json.dumps(value, ensure_ascii=False)


class FailedWakeStaysInTheServiceJournal(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name)
        self.goals = home / "goals"
        self.state_dir = home / "threads"
        self.ledger = home / "outbound.json"
        self.report = {
            "title": "Companion", "live_runs": [], "needs_attention": [],
            "repos": [], "ready_to_start": [], "decided_not_done": [],
            "can_pick_up": [], "undelivered": [], "waiting_user": [],
            "worktrees": [], "owners_awake": [],
        }
        patches = [
            mock.patch.dict(os.environ, {"PRODUCT_OWNER_GOALS": str(self.goals)}),
            mock.patch.object(tick, "STATE_DIR", self.state_dir),
            mock.patch.object(outbound, "LEDGER", self.ledger),
            mock.patch.object(tick, "build", return_value=self.report),
            mock.patch.object(tick, "runner_contract_alarm", return_value=([], None)),
            mock.patch.object(tick, "goal_watch", return_value={
                "objects": [], "panel": [], "reminder": None,
                "transitions": [], "standing": []}),
            mock.patch.object(tick.goal_session, "watchdog", return_value={"mode": "none"}),
            mock.patch.object(outbound, "instruction_letter", return_value=None),
            mock.patch.object(tick, "deliver_undelivered", return_value=[]),
            mock.patch.object(tick.startup_context, "packet", return_value={}),
            mock.patch.object(tick.startup_context, "render", return_value="startup context"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.mail = self.enterContext(mock.patch.object(tick, "send_mail", return_value="gmail-test"))
        self.engine = self.enterContext(mock.patch.object(tick.subprocess, "run"))

    def run_tick(self, result, *flags):
        self.engine.return_value = result
        stdout, journal = io.StringIO(), io.StringIO()
        with (mock.patch.object(sys, "argv", ["thread_tick.py", "companion", *flags]),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(journal)):
            code = tick.main()
        return code, stdout.getvalue(), journal.getvalue()

    def test_nonzero_exit_keeps_both_full_streams_without_a_send_or_receipt(self):
        banner = "OpenAI Codex v0.162.1\n" + "runtime header\n" * 40
        stderr = banner + "Error: engine refusal after the banner\nlast diagnostic"
        stdout = "partial output\n" * 40 + "last output"
        for engine_code, out, err in [(1, stdout, stderr), (75, "", ""), (2, stdout, "")]:
            with self.subTest(engine_code=engine_code):
                code, printed, journal = self.run_tick(
                    subprocess.CompletedProcess([], engine_code, out, err), "--force")
                self.assertEqual(code, 1)
                self.assertEqual(printed, "")
                self.assertIn(f"код {engine_code}", journal)
                self.assertIn("stderr:\n" + err, journal)
                self.assertIn("stdout:\n" + out, journal)
                failure = json.loads((self.state_dir / "companion.json").read_text())["wake_failure"]
                self.assertIn(f"код {engine_code}", failure["reason"])
                self.assertIn("причина не установлена", failure["reason"])
                self.assertIn("в журнале службы", failure["reason"])
                self.assertNotIn("runtime header", failure["reason"])
                self.assertNotIn("partial output", failure["reason"])
                self.mail.assert_not_called()
                data = json.loads(self.ledger.read_text())
                self.assertEqual(data["threads"]["companion"]["letters"], [])
                self.assertEqual(data["threads"]["companion"]["delivered_events"], {})
                self.assertFalse(self.ledger.with_name("outbound-journal.jsonl").exists())

    def test_failed_engine_state_reaches_daily_without_transcript_fragments(self):
        banner = "runtime header /private/runtime/path\n" * 200
        for out, err, known_limit in [
            ("partial answer", banner + "Input exceeds the maximum length of 1048576 characters", True),
            ("input_too_large\n" + banner, "other diagnostic", True),
            (banner + "partial answer", "", False),
        ]:
            with self.subTest(known_limit=known_limit, stdout_only=not err):
                code, _, journal = self.run_tick(
                    subprocess.CompletedProcess([], 1, out, err), "--force")
                self.assertEqual(code, 1)
                self.assertIn("stderr:\n" + err, journal)
                self.assertIn("stdout:\n" + out, journal)
                self.mail.assert_not_called()
                self.assertEqual(self.engine.call_count, 1)
                state = json.loads((self.state_dir / "companion.json").read_text())
                reason = state["wake_failure"]["reason"]
                self.assertIn("превысил допустимый размер" if known_limit
                              else "причина не установлена", reason)
                with mock.patch.object(daily.product_memory, "installation", return_value={
                        "threads": {"companion": {"title": "Demo"}}}), \
                        mock.patch.object(daily, "sent_today", return_value=False), \
                        mock.patch.object(daily, "source_packet", return_value={
                            "plan": "plan", "wake_health": daily.wake_health()}), \
                        mock.patch.object(daily, "compose", return_value={
                            "intro": "Планы дня", "plans": [], "questions": [], "outcomes": [], "extras": [], "removed": [], "waiting": [], "rows": [], "headline": "Восстановление", "quiet": False, "waiting_count": 0}), \
                        mock.patch.object(tick, "MAIL_TO", "user@example.test"), \
                        mock.patch.object(tick, "MAIL_SCRIPT", Path(__file__)), \
                        mock.patch.object(tick, "MAIL_PYTHON", Path(__file__)), \
                        mock.patch.object(tick, "deliver", return_value={"action": "send"}) as deliver:
                    self.assertEqual(daily.maybe_send(AT, force=True)["action"], "send")
                message = BytesParser(policy=policy.default).parsebytes(
                    deliver.call_args.kwargs["raw_message"])
                for kind in ("plain", "html"):
                    body = message.get_body(preferencelist=(kind,)).get_content()
                    self.assertIn("Ждём восстановления фоновых проверок", body)
                    self.assertNotIn(reason, body)
                    for fragment in ("runtime header", "/private/runtime/path", "partial answer",
                                     "input_too_large", "other diagnostic"):
                        self.assertNotIn(fragment, body)
                self.engine.reset_mock()

    def test_a_later_success_keeps_silence_routes_and_normal_composed_delivery(self):
        self.run_tick(subprocess.CompletedProcess([], 1, "", "failed"), "--force")
        route = "product-owner: route selected; Codex (test)"
        code, printed, journal = self.run_tick(
            subprocess.CompletedProcess([], 0, "SILENT\n", route + "\nmodel transcript"), "--force")
        self.assertEqual((code, printed, journal), (0, "SILENT\n", route + "\n"))
        self.assertNotIn("wake_failure", json.loads((self.state_dir / "companion.json").read_text()))
        self.mail.assert_not_called()
        code, _, _ = self.run_tick(subprocess.CompletedProcess([], 0, composed(), ""), "--force")
        self.assertEqual(code, 0)
        self.mail.assert_called_once()
        letters = json.loads(self.ledger.read_text())["threads"]["companion"]["letters"]
        self.assertEqual([letter["kind"] for letter in letters], ["report"])
        self.assertEqual(letters[0]["event_id"], "report:task-1280:accepted")

    def test_too_small_complete_input_refuses_before_model_and_retains_retry_state(self):
        self.state_dir.mkdir()
        previous = tick.snapshot(self.report)
        (self.state_dir / "companion.json").write_text(json.dumps({"snapshot": previous}))
        with mock.patch.object(tick.startup_context, "MAX_PROMPT_CHARS", 1):
            code, _, journal = self.run_tick(None, "--force")
        self.assertEqual(code, 1)
        self.engine.assert_not_called()
        self.mail.assert_not_called()
        state = json.loads((self.state_dir / "companion.json").read_text())
        self.assertEqual(state["snapshot"], previous)
        self.assertIn("complete prompt", state["wake_failure"]["reason"])
        self.assertIn("не состоялось", state["check"]["outcome"])
        self.assertIn("модель не вызвана", journal)

    def test_source_manifest_overflow_is_durable_and_costs_no_model_call(self):
        with mock.patch.object(tick.startup_context, "packet", side_effect=
                               tick.startup_context.InputLimitError("post_cursor_records manifest too large")):
            code, _, _ = self.run_tick(None, "--force")
        self.assertEqual(code, 1)
        self.engine.assert_not_called()
        self.mail.assert_not_called()
        state = json.loads((self.state_dir / "companion.json").read_text())
        self.assertIn("post_cursor_records", state["wake_failure"]["reason"])

    def test_quiet_and_dry_run_ticks_do_not_call_the_engine_or_send_mail(self):
        self.state_dir.mkdir()
        (self.state_dir / "companion.json").write_text(json.dumps({
            "snapshot": tick.snapshot(self.report)}))
        for flags in [(), ("--dry-run", "--force")]:
            with self.subTest(flags=flags):
                code, _, _ = self.run_tick(None, *flags)
                self.assertEqual(code, 0)
                self.engine.assert_not_called()
                self.mail.assert_not_called()

    def standing_goal(self, gap=None, next_transition=None):
        opened = product_goal.open_goal(
            "companion", "Recover the missing original snapshot", ["Compare original values"],
            100, gap=gap, next_transition=next_transition)
        projected = product_goal.projection(opened)
        tick.goal_watch.return_value = {
            "objects": [projected], "panel": [projected], "reminder": None,
            "transitions": [], "standing": []}
        return opened

    def test_recorded_wait_and_silent_complete_without_a_letter(self):
        opened = self.standing_goal(
            "The original snapshot is unavailable; another run cannot reconstruct it.",
            "Wait for the archive, then compare the original values.")
        source = self.goals.parent / "observation.md"
        source.write_text("The original snapshot is unavailable.")
        product_goal.wait(opened["id"], opened["gap"], opened["next_transition"],
                          str(source))
        code, printed, journal = self.run_tick(
            subprocess.CompletedProcess([], 0, "SILENT", ""), "--force")
        self.assertEqual((code, printed, journal), (0, "SILENT\n", ""))
        checked = json.loads((self.state_dir / "companion.json").read_text())["goal_post_check"]
        self.assertTrue(checked["resolved"])
        self.assertEqual(checked["waiting"][0]["reason"], opened["gap"])
        self.assertEqual(checked["waiting"][0]["next_transition"], opened["next_transition"])
        self.mail.assert_not_called()
        self.assertFalse(self.ledger.with_name("outbound-journal.jsonl").exists())
        product_goal.set_fields(opened["id"], next_transition="Compare the received archive.")
        code, _, journal = self.run_tick(
            subprocess.CompletedProcess([], 0, "SILENT", ""), "--force")
        self.assertEqual(code, 1)
        self.assertIn("ни живого прогона", journal)
        self.mail.assert_not_called()

    def test_three_ordinary_wait_ticks_write_nothing_and_file_changes_wake(self):
        """Real tick/goal paths; only the external model and transports are fixtures."""
        from datetime import timedelta
        source = self.goals.parent / "return.json"
        observation = self.goals.parent / "observation.md"
        observation.write_text("The named return file has not arrived.")
        opened = product_goal.open_goal("companion", "Compare the old values",
                                       ["Original values compared"], 100)
        product_goal.wait(opened["id"], "Waiting for the named file", "Compare on return",
                          str(observation), watch_paths=[str(source)])
        tick.goal_watch.side_effect = REAL_GOAL_WATCH
        self.state_dir.mkdir(parents=True, exist_ok=True)
        initial_panel = product_goal.panel("companion")
        (self.state_dir / "companion.json").write_text(json.dumps({
            "snapshot": tick.snapshot(self.report), "goals": initial_panel}))

        def agent(*args, **kwargs):
            product_goal.wait(opened["id"], "Waiting for the named file", "Compare on return",
                              str(observation), watch_paths=[str(source)])
            return subprocess.CompletedProcess([], 0, "SILENT", "")

        def goal_bytes():
            return {str(p.relative_to(self.goals)): p.read_bytes()
                    for p in self.goals.rglob("*") if p.is_file() and p.name != product_goal.LOCK}

        self.engine.side_effect = agent
        before = goal_bytes()
        with mock.patch.object(product_goal, "observe", return_value=[]), \
                mock.patch.object(tick, "datetime", wraps=datetime) as clock:
            for number in range(3):
                clock.now.return_value = AT + timedelta(minutes=20 * number)
                code, _, journal = self.run_tick(None)
                self.assertEqual((code, journal), (0, ""))
                self.assertEqual(goal_bytes(), before)
            for number, body in enumerate(("original file", "changed bytes"), 3):
                source.write_text(body)
                clock.now.return_value = AT + timedelta(minutes=20 * number)
                code, _, journal = self.run_tick(None)
                self.assertEqual((code, journal), (0, ""))
                state = json.loads((self.state_dir / "companion.json").read_text())
                self.assertIn("изменился источник ожидания", " ".join(state["last_events"]))
                self.assertEqual(product_goal.load(opened["id"])["waiting"]["source_sha256"],
                                 product_goal.wait_source_sha256(str(observation), [str(source)]))
        self.mail.assert_not_called()

    def test_wait_bound_queue_keeps_window_checks_without_idle_letters_or_history(self):
        from datetime import timedelta
        source = self.goals.parent / "window.txt"
        source.write_text("Owner agreed a future installation window")
        opened = product_goal.open_goal("companion", "Installed result", ["Real path"], 100)
        product_goal.wait(opened["id"], "Waiting for the installation window",
                          "Install in that window", str(source))
        self.report["can_pick_up"] = [{"id": 101}]
        tick.goal_watch.side_effect = REAL_GOAL_WATCH
        self.engine.return_value = subprocess.CompletedProcess([], 0, "SILENT", "")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "companion.json").write_text(json.dumps({
            "snapshot": tick.snapshot(self.report), "goals": product_goal.panel("companion")}))
        before = {str(p): p.read_bytes() for p in self.goals.rglob("*")
                  if p.is_file() and p.name != product_goal.LOCK}
        plan = {"outcome_links": [{"tasks": [100, 101], "goals": [opened["id"]]}]}
        with mock.patch.object(product_goal, "observe", return_value=[]), \
                mock.patch.object(tick.product_memory, "current_plan", return_value=plan), \
                mock.patch.object(tick, "datetime", wraps=datetime) as clock:
            for minutes in (0, 20, 40, 61):
                clock.now.return_value = AT + timedelta(minutes=minutes)
                code, _, journal = self.run_tick(subprocess.CompletedProcess([], 0, "SILENT", ""))
                self.assertEqual((code, journal), (0, ""))
                current = json.loads((self.state_dir / "companion.json").read_text())
                self.assertEqual(current["check"]["reasons"][0]["code"], "goal_wait")
                self.assertNotIn("стоит без живой работы", " ".join(current["last_events"]))
                self.assertEqual({str(p): p.read_bytes() for p in self.goals.rglob("*")
                                  if p.is_file() and p.name != product_goal.LOCK}, before)
        self.assertEqual(self.engine.call_count, 2)
        self.mail.assert_not_called()

    def test_observation_report_watches_explicit_return_paths_through_ordinary_ticks(self):
        from datetime import timedelta
        for shape, file_names in (("return_directories", ["review.md"]),
                                  ("directories", ["first/statistics.pkl", "second/statistics.pkl"])):
            with self.subTest(shape=shape):
                source = self.goals.parent / f"{shape}.json"
                returns = self.goals.parent / shape
                returns.mkdir()
                entry = {"directory" if shape == "return_directories" else "path": str(returns)}
                source.write_text(json.dumps({shape: [entry], "limits": "Local files only; no archive extraction."}))
                report_bytes = source.read_bytes()
                opened = product_goal.open_goal("companion", "Compare returned evidence",
                                               ["Evidence compared by owner"], 100)
                watch_paths = [str(returns / name) for name in file_names]
                product_goal.wait(opened["id"], "Waiting for original evidence", "Compare on return",
                                  str(source), watch_paths=watch_paths)
                tick.goal_watch.side_effect = REAL_GOAL_WATCH
                self.state_dir.mkdir(parents=True, exist_ok=True)
                (self.state_dir / "companion.json").write_text(json.dumps({
                    "snapshot": tick.snapshot(self.report), "goals": product_goal.panel("companion")}))

                def agent(*args, **kwargs):
                    # Existing owner records its continuing decision; no automatic closure.
                    product_goal.wait(opened["id"], "Waiting for original evidence", "Compare on return", str(source))
                    return subprocess.CompletedProcess([], 0, "SILENT", "")

                def goal_bytes():
                    return {str(p.relative_to(self.goals)): p.read_bytes()
                            for p in self.goals.rglob("*") if p.is_file() and p.name != product_goal.LOCK}

                self.engine.side_effect = agent
                before = goal_bytes()
                with mock.patch.object(product_goal, "observe", return_value=[]), \
                        mock.patch.object(tick.daily_standup, "maybe_send", return_value={"action": "skip"}), \
                        mock.patch.object(tick, "datetime", wraps=datetime) as clock:
                    for number in range(3):
                        # Shared attachments are not the owner's named return files.
                        (returns / "unrelated.bin").write_bytes(bytes([number]))
                        clock.now.return_value = AT + timedelta(minutes=20 * number)
                        self.assertEqual(self.run_tick(None)[0], 0)
                        self.assertEqual(goal_bytes(), before)
                        state = json.loads((self.state_dir / "companion.json").read_text())
                        self.assertNotIn("изменился источник ожидания", " ".join(state.get("last_events", [])))
                    number = 3
                    for name in watch_paths:
                        for body in (b"original file", b"changed bytes", None):
                            calls = self.engine.call_count
                            path = Path(name)
                            path.parent.mkdir(parents=True, exist_ok=True)
                            if body is None:
                                path.unlink()
                            else:
                                path.write_bytes(body)
                            clock.now.return_value = AT + timedelta(minutes=20 * number)
                            number += 1
                            self.assertEqual(self.run_tick(None)[0], 0)
                            state = json.loads((self.state_dir / "companion.json").read_text())
                            self.assertIn("изменился источник ожидания", " ".join(state["last_events"]))
                            self.assertEqual(self.engine.call_count, calls + 1)
                            current = product_goal.load(opened["id"])
                            self.assertEqual(current["waiting"]["watch_paths"], watch_paths)
                            self.assertEqual(current["state"], "active")
                            self.assertEqual(current["waiting"]["src"], str(source))
                            self.assertEqual(source.read_bytes(), report_bytes)
                product_goal.pause(opened["id"], "Fixture finished", str(source))
        self.mail.assert_not_called()

    def test_unexplained_silence_fails_and_a_useful_linked_run_succeeds(self):
        opened = self.standing_goal("Repair is not installed.", "Start the available author task.")
        result = subprocess.CompletedProcess([], 0, "SILENT", "")
        code, _, journal = self.run_tick(result, "--force")
        self.assertEqual(code, 1)
        self.assertIn("ни живого прогона", journal)
        self.mail.assert_not_called()
        # The run starts during the engine turn; it must be linked to this goal.
        self.engine.side_effect = lambda *args, **kwargs: (
            self.report["live_runs"].append({"id": opened["main_task"],
                                              "run": {"stale_running": False}}) or result)
        code, _, journal = self.run_tick(result, "--force")
        self.assertEqual((code, journal), (0, ""))
        checked = json.loads((self.state_dir / "companion.json").read_text())["goal_post_check"]
        self.assertEqual(checked["how"], "по задаче цели пошёл живой прогон")
        self.mail.assert_not_called()

    def test_recorded_wait_does_not_mask_an_engine_failure(self):
        opened = self.standing_goal("Original snapshot is missing.", "Wait for the archive.")
        product_goal.wait(opened["id"], opened["gap"], opened["next_transition"],
                          "Archive inspection")
        with mock.patch.object(tick.goal_session, "post_check") as check:
            code, _, journal = self.run_tick(
                subprocess.CompletedProcess([], 2, "partial", "actual refusal"), "--force")
        self.assertEqual(code, 1)
        self.assertIn("код 2", journal)
        self.assertIn("actual refusal", journal)
        check.assert_not_called()
        self.mail.assert_not_called()


class ComposerSelectsBeforeText(unittest.TestCase):
    def test_silent_creates_no_message(self):
        self.assertIsNone(tick.parse_composed_message("SILENT"))

    def test_paired_bold_markers_do_not_destroy_silence(self):
        self.assertIsNone(tick.parse_composed_message(" **SILENT**\n"))

    def test_an_outer_markdown_fence_does_not_destroy_composed_json(self):
        message = tick.parse_composed_message(f"```json\n{composed()}\n```")
        self.assertEqual(message["event_id"], "report:task-1280:accepted")

    def test_one_unambiguous_fenced_envelope_after_prose_is_parsed(self):
        message = tick.parse_composed_message(
            f"Составитель записал служебный итог.\n```json\n{composed()}\n```")
        self.assertEqual(message["channel"], "gmail")
        self.assertEqual(message["event_id"], "report:task-1280:accepted")

    def test_different_fenced_blocks_are_an_explicit_failure(self):
        first = f"```json\n{composed()}\n```"
        second = f"```json\n{composed(body='Другой текст')}\n```"
        response = f"{first}\n{second}"
        with self.assertRaisesRegex(ValueError, "multiple different fenced blocks"):
            tick.parse_composed_message(response)

    def test_identical_fenced_blocks_have_one_unambiguous_envelope(self):
        block = f"```json\n{composed()}\n```"
        message = tick.parse_composed_message(f"{block}\nповтор\n{block}")
        self.assertEqual(message["event_id"], "report:task-1280:accepted")

    def test_malformed_fenced_json_is_refused(self):
        with self.assertRaisesRegex(ValueError, "neither SILENT nor JSON"):
            tick.parse_composed_message("пояснение\n```json\n{not-json}\n```")

    def test_prose_and_punctuation_are_not_interpreted_as_the_envelope(self):
        for response in ("SILENT.", f"Письмо:\n{composed()}"):
            with self.subTest(response=response), self.assertRaises(ValueError):
                tick.parse_composed_message(response)

    def test_channel_and_identity_precede_text(self):
        message = tick.parse_composed_message(composed())
        self.assertEqual(message["channel"], "gmail")
        self.assertEqual(message["event_id"], "report:task-1280:accepted")

    def test_key_order_does_not_destroy_an_already_composed_message(self):
        value = json.loads(composed())
        reordered = {"body": value.pop("body"), **value}
        message = tick.parse_composed_message(
            json.dumps(reordered, ensure_ascii=False))
        self.assertEqual(message["event_id"], "report:task-1280:accepted")
        self.assertEqual(message["body"], "Пользователь получил результат.")

    def test_background_composer_cannot_select_telegram(self):
        with self.assertRaisesRegex(ValueError, "only gmail"):
            tick.parse_composed_message(composed(channel="telegram"))

    def test_question_is_an_explicit_kind_not_a_guess_from_prose(self):
        message = tick.parse_composed_message(composed(
            kind="question", event_id="question:task-1280:choose-path",
            body="Выберите один из двух вариантов."))
        self.assertEqual(message["kind"], "question")

    def test_attachments_are_absolute_or_refused(self):
        with self.assertRaisesRegex(ValueError, "absolute"):
            tick.parse_composed_message(composed(attachments=["report.html"]))

    def test_malformed_composer_response_stays_in_the_existing_thread_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory, "process.json")
            ledger_path = Path(directory, "outbound.json")
            with mock.patch.object(outbound, "LEDGER", ledger_path):
                tick.persist_composer_failure(
                    state_path,
                    {"thread": "process", "updated_at": AT.isoformat(),
                     "snapshot": {"ready": [1286]},
                     "check": {"woke_owner": True}},
                    "Готовый текст без конверта", ValueError("expected JSON"),
                    retry_snapshot={"ready": []})
            saved = json.loads(state_path.read_text())
            journal = json.loads(Path(directory, "outbound-journal.jsonl").read_text())
        self.assertEqual(saved["composer_failure"]["raw_response"],
                         "Готовый текст без конверта")
        self.assertEqual(saved["composer_failure"]["error"], "expected JSON")
        self.assertTrue(saved["check"]["woke_owner"])
        self.assertIn("без допустимого конверта", saved["check"]["outcome"])
        self.assertEqual(saved["snapshot"], {"ready": []})
        self.assertEqual(journal["kind"], "composer_failure")
        self.assertEqual(journal["raw_response"], "Готовый текст без конверта")

    def test_prompt_selects_or_stays_silent_before_writing(self):
        text = tick.prompt({"title": "Контур", "live_runs": [],
                            "ready_to_start": [], "decided_not_done": [],
                            "can_pick_up": []}, ["событие"], [], [])
        self.assertIn("сначала выбери канал", text)
        self.assertIn('"channel":"gmail"', text)
        self.assertIn("CLI-диалоге не", text)
        self.assertNotIn("ПОВОД: вопрос", text)
        self.assertNotIn("ВОПРОС: да|нет", text)

    def test_late_russian_text_rules_are_gone(self):
        source = Path(outbound.__file__).read_text(encoding="utf-8")
        for old_owner in ("def asks_user", "def already_heard", "def same_question",
                          "def same_matter", "def warrant", "def decide",
                          "MACHINE_PREAMBLES", "CHOICE_REQUEST", "REASON_LINE"):
            with self.subTest(old_owner=old_owner):
                self.assertNotIn(old_owner, source)


class DirectDelivery(unittest.TestCase):
    def send(self, ledger: Path, *, event_id: str = "report:task-1280:accepted",
             body: str = "Готово", result: str | bool | None = "gmail-1",
             selected_by: str = "composer", thread: str = "process"):
        with mock.patch.object(outbound, "LEDGER", ledger), \
                mock.patch.object(tick, "send_mail", return_value=result) as mailed:
            record = tick.deliver(thread, "report", "Продакт: результат", body,
                                  AT, event_id=event_id, selected_by=selected_by)
        return record, mailed

    def test_composer_selected_message_goes_directly_to_gmail(self):
        with tempfile.TemporaryDirectory() as home:
            record, mailed = self.send(Path(home) / "outbound.json")
        mailed.assert_called_once_with("Продакт: результат", "Готово",
                                       reply_to_message_id=None, attachments=None)
        self.assertEqual(record["action"], "send")
        self.assertEqual(record["channel"], "gmail")
        self.assertTrue(record["composer_selected"])
        self.assertEqual(record["decision_owner"], "composer")

    def test_every_successful_composer_attachment_is_remembered_by_its_bytes(self):
        with tempfile.TemporaryDirectory() as home:
            attachments = [Path(home) / "report.html", Path(home) / "appendix.html"]
            attachments[0].write_text("<html>ready</html>\n", encoding="utf-8")
            attachments[1].write_text("<html>appendix</html>\n", encoding="utf-8")
            digests = [hashlib.sha256(path.read_bytes()).hexdigest()
                       for path in attachments]
            ledger = Path(home) / "outbound.json"
            with mock.patch.object(outbound, "LEDGER", ledger), \
                    mock.patch.object(tick, "send_mail", return_value="gmail-report"):
                record = tick.deliver(
                    "process", "report", "Продакт: результат", "Готово", AT,
                    attachments=[str(path) for path in attachments],
                    event_id="report:task-1394:attachment", selected_by="composer")
            data = json.loads(ledger.read_text(encoding="utf-8"))
        attachment_ids = [outbound.attachment_event_id(digest) for digest in digests]
        self.assertEqual(record["attachment_event_ids"], attachment_ids)
        self.assertTrue(all(outbound.event_delivered_anywhere(data, event_id)
                            for event_id in attachment_ids))

    def test_mechanical_door_does_not_claim_a_composer_selected_its_message(self):
        with tempfile.TemporaryDirectory() as home:
            record, _mailed = self.send(
                Path(home) / "outbound.json", selected_by="instruction_door")
        self.assertFalse(record["composer_selected"])
        self.assertEqual(record["decision_owner"], "instruction_door")

    def test_the_same_event_is_not_sent_twice(self):
        with tempfile.TemporaryDirectory() as home:
            ledger = Path(home) / "outbound.json"
            first, first_mail = self.send(ledger)
            second, second_mail = self.send(ledger, body="Та же новость другими словами")
        self.assertEqual(first["action"], "send")
        self.assertEqual(first_mail.call_count, 1)
        self.assertEqual(second["action"], "drop")
        self.assertEqual(second_mail.call_count, 0)

    def test_the_same_event_is_not_sent_by_a_second_direction(self):
        with tempfile.TemporaryDirectory() as home:
            ledger = Path(home) / "outbound.json"
            event_id = "report:task-1272:analysis-approved-round16"
            first, first_mail = self.send(
                ledger, event_id=event_id, thread="deep-research")
            second, second_mail = self.send(
                ledger, event_id=event_id, thread="process")
        self.assertEqual(first["action"], "send")
        self.assertEqual(first_mail.call_count, 1)
        self.assertEqual(second["action"], "drop")
        self.assertEqual(second["reason"], "это событие уже доставлено")
        self.assertEqual(second_mail.call_count, 0)

    def test_different_events_with_the_same_text_both_go(self):
        with tempfile.TemporaryDirectory() as home:
            ledger = Path(home) / "outbound.json"
            first, _ = self.send(ledger, event_id="report:task-1280:reviewed")
            second, second_mail = self.send(ledger, event_id="report:task-1280:installed")
        self.assertEqual(first["action"], "send")
        self.assertEqual(second["action"], "send")
        self.assertEqual(second_mail.call_count, 1)

    def test_event_identity_outlives_the_short_prompt_history(self):
        with tempfile.TemporaryDirectory() as home:
            ledger = Path(home) / "outbound.json"
            self.send(ledger, event_id="report:task-1280:first")
            for number in range(outbound.KEEP_LETTERS + 5):
                self.send(ledger, event_id=f"report:task-1280:later-{number}")
            repeated, repeated_mail = self.send(
                ledger, event_id="report:task-1280:first", body="Перефразировано")
        self.assertEqual(repeated["action"], "drop")
        self.assertEqual(repeated_mail.call_count, 0)

    def test_a_failed_send_does_not_consume_the_event(self):
        with tempfile.TemporaryDirectory() as home:
            ledger = Path(home) / "outbound.json"
            failed, _ = self.send(ledger, result=None)
            retried, retried_mail = self.send(ledger, result="gmail-2")
        self.assertEqual(failed["action"], "fail")
        self.assertEqual(retried["action"], "send")
        self.assertEqual(retried_mail.call_count, 1)

    def test_incoming_reply_uses_its_gmail_id_as_the_event(self):
        with tempfile.TemporaryDirectory() as home:
            with mock.patch.object(outbound, "LEDGER", Path(home) / "outbound.json"), \
                    mock.patch.object(tick, "send_mail", return_value="gmail-reply") as mailed:
                record = tick.deliver(
                    "process", "reply", "Re: вопрос", "Принял, делаю.", AT,
                    reply_to_message_id="gmail-incoming")
        mailed.assert_called_once_with("Re: вопрос", "Принял, делаю.",
                                       reply_to_message_id="gmail-incoming",
                                       attachments=None)
        self.assertEqual(record["event_id"], "reply:gmail-incoming")
        self.assertEqual(record["message_id"], "gmail-reply")

    def test_product_message_uses_only_the_selected_gmail_channel(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.object(outbound, "LEDGER", Path(home) / "outbound.json"), \
                mock.patch.object(tick, "send_mail", return_value="gmail-only") as mailed:
            record = tick.deliver(
                "process", "report", "Продакт: результат", "Готово", AT,
                event_id="report:task-1280:gmail-only")
        mailed.assert_called_once()
        self.assertEqual(record["channel"], "gmail")
        self.assertNotIn("telegram", record)

    def test_journal_records_event_identity_and_channel(self):
        with tempfile.TemporaryDirectory() as home:
            ledger = Path(home) / "outbound.json"
            self.send(ledger)
            row = json.loads(Path(home, "outbound-journal.jsonl").read_text())
        self.assertEqual(row["event_id"], "report:task-1280:accepted")
        self.assertEqual(row["channel"], "gmail")


class LedgerRecovery(unittest.TestCase):
    def remember(self, path: Path) -> None:
        with outbound.Ledger(path) as ledger:
            outbound.remember_delivery(
                ledger.thread("process"), event_id="report:task-1280:accepted",
                subject="Готово", body="Готово", kind="report", now=AT,
                message_id="gmail-1")

    def test_a_corrupt_ledger_is_rebuilt_rather_than_fatal(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "outbound.json"
            path.write_text("{не json", encoding="utf-8")
            with outbound.Ledger(path) as ledger:
                self.assertEqual(ledger.thread("process")["letters"], [])
            self.assertEqual(json.loads(path.read_text())["version"], 1)

    def test_a_deleted_ledger_comes_back_from_the_copy(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "outbound.json"
            self.remember(path)
            path.unlink()
            with outbound.Ledger(path) as ledger:
                self.assertTrue(outbound.event_delivered(
                    ledger.thread("process"), "report:task-1280:accepted"))

    def test_a_corrupt_ledger_prefers_the_copy_over_starting_empty(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "outbound.json"
            self.remember(path)
            path.write_text("{не json", encoding="utf-8")
            with outbound.Ledger(path) as ledger:
                self.assertTrue(outbound.event_delivered(
                    ledger.thread("process"), "report:task-1280:accepted"))


class ExternalInstruction(unittest.TestCase):
    def a_deliverable(self, home: str, number: int, name: str, text: str,
                      *, registered: bool = True) -> Path:
        box = Path(home) / "tasks" / f"{number}-external" / "deliverables"
        box.mkdir(parents=True, exist_ok=True)
        path = box / name
        path.write_text(text, encoding="utf-8")
        if registered:
            (box / "manifest.json").write_text(
                json.dumps({"deliverables": [name]}), encoding="utf-8")
        self.readiness(home, number, "approved", "completed")
        return path

    def readiness(self, home: str, number: int, decision: str, state: str,
                  recorded_at: datetime | None = None) -> None:
        task = Path(home) / "tasks" / f"{number}-external"
        (task / "status.json").write_text(
            json.dumps({"state": state}), encoding="utf-8")
        reviews = task / "reviews"
        reviews.mkdir(exist_ok=True)
        recorded_at = recorded_at or datetime.now(timezone.utc)
        (reviews / "rounds.jsonl").write_text(
            json.dumps({"round": 1, "decision": decision,
                        "recorded_at": recorded_at.isoformat()}) + "\n",
            encoding="utf-8")

    def direction(self, home: str, *tasks: tuple[int, str]):
        rows = [{"id": number, "path": f"tasks/{number}-external", "status": status,
                 "title": f"Цель внешней задачи {number}"}
                for number, status in tasks]
        return (mock.patch.object(pms, "REPO", Path(home)),
                mock.patch.object(thread_state, "load_thread", return_value={}),
                mock.patch.object(pms, "thread_tasks", return_value=rows))

    def letter(self, home: str, tasks: tuple[tuple[int, str], ...], entry=None):
        repo, direction, listing = self.direction(home, *tasks)
        with repo, direction, listing:
            return outbound.instruction_letter("deep-research", entry)

    def test_approved_registered_file_without_a_return_is_ready(self):
        with tempfile.TemporaryDirectory() as home:
            path = self.a_deliverable(home, 1272, "a100-run-instruction.md", "run\n")
            letter = self.letter(home, ((1272, "blocked"),))
        digest = hashlib.sha256(b"run\n").hexdigest()
        facts = json.dumps(letter["facts"], ensure_ascii=False)
        self.assertIn(str(path), facts)
        self.assertIn("Цель внешней задачи 1272", facts)
        self.assertIn("результат внешнего выполнения ещё не вернулся", facts)
        self.assertIn("передать ему путь", facts)
        # The digest tells editions apart in the receipt; the owner never reads it.
        self.assertNotIn(digest, facts)
        self.assertEqual(letter["event_id"], f"instruction:deep-research:1272:{digest}")

    def test_rework_rounds_emit_nothing_until_the_latest_round_is_approved(self):
        with tempfile.TemporaryDirectory() as home:
            self.a_deliverable(home, 1286, "instruction.md", "v5\n")
            self.readiness(home, 1286, "rework", "blocked")
            self.assertIsNone(self.letter(home, ((1286, "blocked"),)))
            self.readiness(home, 1286, "approved", "completed")
            letter = self.letter(home, ((1286, "completed"),))
        self.assertIsNotNone(letter)

    def test_approved_round_emits_nothing_while_its_child_is_running(self):
        with tempfile.TemporaryDirectory() as home:
            self.a_deliverable(home, 1286, "instruction.md", "ready soon\n")
            self.readiness(home, 1286, "approved", "running")
            self.assertIsNone(self.letter(home, ((1286, "completed"),)))

    def test_file_rewritten_after_approval_waits_for_the_next_approval(self):
        with tempfile.TemporaryDirectory() as home:
            path = self.a_deliverable(home, 1286, "instruction.md", "approved v1\n")
            approved_at = datetime.now(timezone.utc)
            self.readiness(home, 1286, "approved", "completed", approved_at)
            os.utime(path, (approved_at.timestamp() - 1,) * 2)
            first = self.letter(home, ((1286, "completed"),))
            path.write_text("unreviewed v2\n", encoding="utf-8")
            os.utime(path, (approved_at.timestamp() + 1,) * 2)
            self.assertIsNone(self.letter(home, ((1286, "blocked"),)))
            self.readiness(home, 1286, "approved", "completed",
                           approved_at + timedelta(seconds=2))
            second = self.letter(home, ((1286, "completed"),))
        self.assertNotEqual(first["event_id"], second["event_id"])

    def test_rewrite_during_hashing_is_not_sent_under_the_old_approval(self):
        with tempfile.TemporaryDirectory() as home:
            path = self.a_deliverable(home, 1286, "instruction.md", "approved\n")
            approved_at = datetime.now(timezone.utc)
            self.readiness(home, 1286, "approved", "completed", approved_at)
            os.utime(path, (approved_at.timestamp() - 1,) * 2)

            def rewrite_while_hashing(candidate: Path) -> str:
                digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
                candidate.write_text("rewritten during hash\n", encoding="utf-8")
                os.utime(candidate, (approved_at.timestamp() + 1,) * 2)
                return digest

            repo, direction, listing = self.direction(home, (1286, "completed"))
            with repo, direction, listing, \
                    mock.patch.object(pms, "_file_sha256", side_effect=rewrite_while_hashing):
                letter = outbound.instruction_letter("deep-research")
        self.assertIsNone(letter)

    def test_task_1272_returned_result_suppresses_its_registered_instruction(self):
        with tempfile.TemporaryDirectory() as home:
            self.a_deliverable(home, 1272, "a100-run-instruction.md", "run\n")
            returned = Path(home, "tasks", "1272-external", "from-external-agent")
            returned.mkdir()
            (returned / "aggregation-pro.json").write_text("{}\n", encoding="utf-8")
            self.assertIsNone(self.letter(home, ((1272, "blocked"),)))

    def test_unregistered_file_is_not_ready(self):
        with tempfile.TemporaryDirectory() as home:
            self.a_deliverable(home, 1272, "a100-run-instruction.md", "draft\n",
                               registered=False)
            self.assertIsNone(self.letter(home, ((1272, "completed"),)))

    def test_newest_ready_registered_instruction_wins_regardless_of_catalogue_status(self):
        with tempfile.TemporaryDirectory() as home:
            new = self.a_deliverable(home, 1272, "instruction.md", "new\n")
            old = self.a_deliverable(home, 1233, "instruction.md", "old\n")
            letter = self.letter(home, ((1272, "blocked"), (1233, "completed")))
        facts = json.dumps(letter["facts"], ensure_ascii=False)
        self.assertIn(str(new), facts)
        self.assertNotIn(str(old), facts)

    def test_already_named_bytes_do_not_get_a_message_built(self):
        with tempfile.TemporaryDirectory() as home:
            path = self.a_deliverable(home, 1272, "instruction.md", "same\n")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            entry = {"letters": [], "instructions": [{"sha256": digest}]}
            self.assertIsNone(self.letter(home, ((1272, "blocked"),), entry))

    def test_changed_approved_bytes_are_a_new_event(self):
        with tempfile.TemporaryDirectory() as home:
            path = self.a_deliverable(home, 1272, "instruction.md", "v1\n")
            first = self.letter(home, ((1272, "blocked"),))
            path.write_text("v2\n", encoding="utf-8")
            self.readiness(home, 1272, "approved", "completed")
            second = self.letter(home, ((1272, "blocked"),))
        self.assertNotEqual(first["event_id"], second["event_id"])

    def test_unreadable_digest_builds_no_partial_letter(self):
        noise = io.StringIO()
        with tempfile.TemporaryDirectory() as home:
            self.a_deliverable(home, 1272, "instruction.md", "run\n")
            repo, direction, listing = self.direction(home, (1272, "blocked"))
            with repo, direction, listing, \
                    mock.patch.object(pms, "_file_sha256", return_value=None), \
                    contextlib.redirect_stderr(noise):
                letter = outbound.instruction_letter("deep-research")
        self.assertIsNone(letter)
        self.assertIn("не читается", noise.getvalue())


def model_writes(request: str) -> subprocess.CompletedProcess:
    """A stand-in for the model that writes the letter: it echoes its facts."""
    return subprocess.CompletedProcess(
        [], 0, stdout=json.dumps({"subject": "Письмо", "body": request},
                                 ensure_ascii=False), stderr="")


class HeldDocumentDoor(unittest.TestCase):
    def setUp(self):
        self.model = self.enterContext(
            mock.patch.object(tick, "ask_for_letter", side_effect=model_writes))

    def report(self, home: str, *, registered: bool = True) -> tuple[dict, Path, str]:
        task = Path(home) / "tasks" / "1316-ready-document"
        box = task / "deliverables"
        box.mkdir(parents=True)
        document = box / "fanera.html"
        document.write_text("<html>готовый ответ</html>\n", encoding="utf-8")
        names = [document.name] if registered else []
        (box / "manifest.json").write_text(
            json.dumps({"deliverables": names}), encoding="utf-8")
        digest = hashlib.sha256(document.read_bytes()).hexdigest()
        return ({
            "title": "Процессный контур",
            "undelivered": [{
                "id": 1316, "title": "Ответ про фанеру",
                "path": "tasks/1316-ready-document",
                "age_seconds": tick.UNDELIVERED_SECONDS + 1,
                "missing": ["deliverables/fanera.html"],
                "src": "квитанции нет",
            }],
        }, document, digest)

    def test_silent_composer_cannot_suppress_the_mechanical_document_letter(self):
        with tempfile.TemporaryDirectory() as home:
            report, document, digest = self.report(home)
            ledger = Path(home) / "outbound.json"
            with mock.patch.object(tick, "REPO", Path(home)), \
                    mock.patch.object(outbound, "LEDGER", ledger), \
                    mock.patch.object(tick, "send_mail", return_value="gmail-document") as send:
                receipts = tick.deliver_undelivered(
                    "process", report["title"], report, AT)
                composed_message = tick.parse_composed_message("SILENT")
        self.assertIsNone(composed_message)
        self.assertEqual(receipts[0]["action"], "send")
        self.assertEqual(receipts[0]["event_id"], f"document:1316:{digest}")
        self.assertIn(document.name, send.call_args.args[1])
        self.assertIn("Ответ про фанеру", send.call_args.args[1])
        # The model is told what the owner needs: no task number, no sha256.
        self.assertNotIn(digest, send.call_args.args[1])
        self.assertNotIn("1316", send.call_args.args[1])
        self.assertEqual(send.call_args.kwargs["attachments"], [str(document.resolve())])

    def test_a_model_that_writes_nothing_leaves_the_document_owed(self):
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="engine down")
        with tempfile.TemporaryDirectory() as home:
            report, _document, digest = self.report(home)
            ledger = Path(home) / "outbound.json"
            with mock.patch.object(tick, "REPO", Path(home)), \
                    mock.patch.object(outbound, "LEDGER", ledger), \
                    mock.patch.object(tick, "ask_for_letter", return_value=failed), \
                    mock.patch.object(tick, "send_mail", return_value="gmail-notice") as send, \
                    contextlib.redirect_stderr(io.StringIO()):
                first = tick.deliver_undelivered("process", report["title"], report, AT)
                second = tick.deliver_undelivered(
                    "process", report["title"], report, AT + timedelta(minutes=20))
                data = json.loads(ledger.read_text(encoding="utf-8"))
        self.assertEqual(first[0]["action"], "fail")
        self.assertEqual(second[0]["action"], "fail")
        # One notice a day, written by code; the document itself is still owed.
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[0], "Продакт: модель не смогла написать письмо")
        self.assertEqual(send.call_args.kwargs.get("attachments"), None)
        delivered = data["threads"]["process"]["delivered_events"]
        self.assertNotIn(f"document:1316:{digest}", delivered)
        self.assertTrue(any(key.startswith("model-failure:") for key in delivered))

    def test_the_same_document_revision_is_not_mailed_twice(self):
        with tempfile.TemporaryDirectory() as home:
            report, _document, _digest = self.report(home)
            ledger = Path(home) / "outbound.json"
            with mock.patch.object(tick, "REPO", Path(home)), \
                    mock.patch.object(outbound, "LEDGER", ledger), \
                    mock.patch.object(tick, "send_mail", return_value="gmail-document") as send:
                first = tick.deliver_undelivered("process", report["title"], report, AT)
                second = tick.deliver_undelivered(
                    "fictional-thread", report["title"], report,
                    AT + timedelta(minutes=20))
        self.assertEqual(first[0]["action"], "send")
        self.assertEqual(second, [])
        self.assertEqual(send.call_count, 1)

    def test_composer_attachment_suppresses_the_same_held_file_but_not_new_bytes(self):
        with tempfile.TemporaryDirectory() as home:
            report, document, digest = self.report(home)
            ledger = Path(home) / "outbound.json"
            with mock.patch.object(tick, "REPO", Path(home)), \
                    mock.patch.object(outbound, "LEDGER", ledger), \
                    mock.patch.object(tick, "send_mail", return_value="gmail-sent") as send:
                composer = tick.deliver(
                    "process", "report", "Продакт: результат", "Готово", AT,
                    attachments=[str(document.resolve())],
                    event_id="report:task-1316:accepted", selected_by="composer")
                repeated = tick.deliver_undelivered(
                    "process", report["title"], report, AT + timedelta(minutes=1))
                document.write_text("<html>новая редакция</html>\n", encoding="utf-8")
                changed = tick.deliver_undelivered(
                    "process", report["title"], report, AT + timedelta(minutes=2))
                journal = [json.loads(line) for line in
                           ledger.with_name("outbound-journal.jsonl").read_text().splitlines()]
        self.assertEqual(composer["action"], "send")
        self.assertEqual(repeated, [])
        self.assertEqual(changed[0]["action"], "send")
        self.assertEqual(send.call_count, 2)
        drops = [row for row in journal if row.get("action") == "drop"]
        self.assertEqual(drops[-1]["event_id"], f"document:1316:{digest}")
        self.assertIn("sha256 уже доставлен любым путём", drops[-1]["reason"])

    def test_multiple_registered_html_files_leave_the_choice_to_the_product_owner(self):
        with tempfile.TemporaryDirectory() as home:
            report, document, _digest = self.report(home)
            box = document.parent
            instruction = box / "a100-instruction-ru.md"
            patch = box / "candidate.patch"
            saved_mail = box / "saved-mail.html"
            markdown_twin = box / "fanera.md"
            instruction.write_text("run\n", encoding="utf-8")
            patch.write_text("diff\n", encoding="utf-8")
            saved_mail.write_text("<html>mail already received</html>\n", encoding="utf-8")
            markdown_twin.write_text("готовый ответ\n", encoding="utf-8")
            (box / "manifest.json").write_text(json.dumps({"deliverables": [
                instruction.name, document.name, saved_mail.name,
                markdown_twin.name, patch.name,
            ]}), encoding="utf-8")
            report["undelivered"][0]["missing"] = [
                f"deliverables/{document.name}",
                f"deliverables/{saved_mail.name}",
                f"deliverables/{markdown_twin.name}",
                f"deliverables/{instruction.name}",
                f"deliverables/{patch.name}",
            ]
            with mock.patch.object(tick, "REPO", Path(home)):
                selected = tick.registered_undelivered(report)
        self.assertEqual(selected, [])

    def test_multiple_tasks_leave_in_one_direction_letter(self):
        with tempfile.TemporaryDirectory() as home:
            report, first, first_digest = self.report(home)
            second_task = Path(home) / "tasks" / "1299-second"
            second_box = second_task / "deliverables"
            second_box.mkdir(parents=True)
            second = second_box / "second.html"
            second.write_text("<html>second</html>\n", encoding="utf-8")
            (second_box / "manifest.json").write_text(json.dumps({
                "deliverables": ["second.html", "second.md"],
            }), encoding="utf-8")
            second_digest = hashlib.sha256(second.read_bytes()).hexdigest()
            report["undelivered"].append({
                "id": 1299, "title": "Второй отчёт",
                "path": "tasks/1299-second",
                "age_seconds": tick.UNDELIVERED_SECONDS + 1,
                "missing": ["deliverables/second.html", "deliverables/second.md"],
                "src": "квитанции нет",
            })
            ledger = Path(home) / "outbound.json"
            with mock.patch.object(tick, "REPO", Path(home)), \
                    mock.patch.object(outbound, "LEDGER", ledger), \
                    mock.patch.object(tick, "send_mail", return_value="gmail-batch") as send:
                receipt = tick.deliver_undelivered("process", report["title"], report, AT)
                repeat = tick.deliver_undelivered(
                    "fictional-thread", report["title"], report,
                    AT + timedelta(minutes=20))
                data = json.loads(ledger.read_text(encoding="utf-8"))
        self.assertEqual(len(receipt), 1)
        self.assertEqual(receipt[0]["action"], "send")
        self.assertEqual(repeat, [])
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.kwargs["attachments"],
                         [str(first.resolve()), str(second.resolve())])
        self.assertIn(first.name, send.call_args.args[1])
        self.assertIn(second.name, send.call_args.args[1])
        delivered = data["threads"]["process"]["delivered_events"]
        self.assertIn(f"document:1316:{first_digest}", delivered)
        self.assertIn(f"document:1299:{second_digest}", delivered)

    def test_a_partial_prior_batch_sends_only_the_still_missing_file(self):
        with tempfile.TemporaryDirectory() as home:
            report, first, first_digest = self.report(home)
            second_task = Path(home) / "tasks" / "1299-second"
            second_box = second_task / "deliverables"
            second_box.mkdir(parents=True)
            second = second_box / "second.html"
            second.write_text("<html>second</html>\n", encoding="utf-8")
            (second_box / "manifest.json").write_text(
                json.dumps({"deliverables": [second.name]}), encoding="utf-8")
            report["undelivered"].append({
                "id": 1299, "title": "Второй отчёт", "path": "tasks/1299-second",
                "age_seconds": tick.UNDELIVERED_SECONDS + 1,
                "missing": ["deliverables/second.html"], "src": "квитанции нет",
            })
            ledger = Path(home) / "outbound.json"
            with outbound.Ledger(ledger) as state:
                outbound.remember_event_aliases(
                    state.thread("process"), [f"document:1316:{first_digest}"],
                    kind="document", now=AT, message_id="gmail-first")
            with mock.patch.object(tick, "REPO", Path(home)), \
                    mock.patch.object(outbound, "LEDGER", ledger), \
                    mock.patch.object(tick, "send_mail", return_value="gmail-second") as send:
                receipt = tick.deliver_undelivered(
                    "fictional-thread", report["title"], report,
                    AT + timedelta(minutes=20))
        self.assertEqual(receipt[0]["action"], "send")
        self.assertEqual(send.call_args.kwargs["attachments"], [str(second.resolve())])
        self.assertNotIn(first.name, send.call_args.args[1])
        self.assertIn(second.name, send.call_args.args[1])

    def test_an_unregistered_draft_does_not_leave(self):
        with tempfile.TemporaryDirectory() as home:
            report, _document, _digest = self.report(home, registered=False)
            with mock.patch.object(tick, "REPO", Path(home)):
                self.assertEqual(tick.registered_undelivered(report), [])

    def test_the_document_door_runs_before_the_composer(self):
        source = Path(tick.__file__).read_text(encoding="utf-8")
        main = source[source.index("def main("):]
        self.assertLess(
            main.index("mail.extend(deliver_undelivered"),
            main.index("[str(CLAUDE_PRODUCT_OWNER), \"--entry\", \"print\"]"))


class Sender(unittest.TestCase):
    def test_reply_mode_reaches_the_existing_gmail_client(self):
        completed = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout="Email sent. Message ID: gmail-sent\n", stderr="")
        installed = Path(__file__)
        with mock.patch.object(tick, "MAIL_TO", "user@example.com"), \
                mock.patch.object(tick, "MAIL_SCRIPT", installed), \
                mock.patch.object(tick, "MAIL_PYTHON", installed), \
                mock.patch.object(tick.subprocess, "run", return_value=completed) as run:
            receipt = tick.send_mail("Re: ignored", "Ответ",
                                     reply_to_message_id="gmail-incoming")
        command = run.call_args.args[0]
        self.assertEqual(receipt, "gmail-sent")
        self.assertIn("--reply-to-message-id", command)
        self.assertNotIn("--subject", command)


if __name__ == "__main__":
    unittest.main()


def test_task_delivery_counts_ledger_and_sent_store_receipts(tmp_path):
    import hashlib
    task = tmp_path / "task"
    (task / "deliverables").mkdir(parents=True)
    for name, body in (("a.html", b"a"), ("b.md", b"b"), ("c.xlsx", b"c")):
        (task / "deliverables" / name).write_bytes(body)
    (task / "deliverables" / "manifest.json").write_text(
        json.dumps({"deliverables": ["a.html", "b.md", "c.xlsx"]}), encoding="utf-8")
    sha = {name: hashlib.sha256(body).hexdigest() for name, body in
           (("a.html", b"a"), ("b.md", b"b"))}
    ledger = tmp_path / "outbound.json"
    ledger.write_text(json.dumps({"threads": {"process": {"delivered_events": {
        f"attachment:{sha['a.html']}": {"message_id": "m1"}}}}}), encoding="utf-8")
    sent = tmp_path / "sent" / "m2"
    sent.mkdir(parents=True)
    (sent / "metadata.json").write_text(json.dumps(
        {"attachments": [{"filename": "b.md", "sha256": sha["b.md"]}]}), encoding="utf-8")
    report = outbound.task_delivery(task, outbound.delivered_attachments(ledger, tmp_path / "sent"))
    assert report == {"delivered": ["a.html", "b.md"], "undelivered": ["c.xlsx"]}


def test_telegram_receipt_counts_only_its_runtime_and_file_kind(tmp_path):
    import hashlib
    task = tmp_path / "task"
    (task / "deliverables").mkdir(parents=True)
    files = {"app-3.0.apk": b"apk", "report.html": b"html", "other.apk": b"other",
             "mine.APK": b"case"}
    for name, body in files.items():
        (task / "deliverables" / name).write_bytes(body)
    (task / "deliverables" / "manifest.json").write_text(
        json.dumps({"deliverables": list(files)}), encoding="utf-8")
    sha = {name: hashlib.sha256(body).hexdigest() for name, body in files.items()}
    bot = "/bots/delivery/.env"
    journal = tmp_path / "sent-documents.jsonl"
    rows = [
        {"sha256": sha["app-3.0.apk"], "message_id": 1, "runtime": bot, "chat": "runtime_default"},
        {"sha256": sha["mine.APK"], "message_id": 2, "runtime": bot, "chat": "runtime_default"},
        # Sent by Telegram, but the file kind is not the channel's.
        {"sha256": sha["report.html"], "message_id": 3, "runtime": bot, "chat": "runtime_default"},
        # Another bot, an explicit recipient, a historical row and an unconfirmed one.
        {"sha256": sha["other.apk"], "message_id": 4, "runtime": "/other/.env", "chat": "runtime_default"},
        {"sha256": sha["other.apk"], "message_id": 5, "runtime": bot, "chat": "explicit"},
        {"sha256": sha["other.apk"], "message_id": 6},
        {"sha256": sha["other.apk"], "runtime": bot, "chat": "runtime_default"},
    ]
    journal.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
    telegram = outbound.telegram_documents(bot, journal)
    report = outbound.task_delivery(task, set(), telegram, (".apk",))
    assert report == {"delivered": ["app-3.0.apk", "mine.APK"],
                      "undelivered": ["report.html", "other.apk"]}
    # The same digests as mail receipts count for every file kind.
    assert outbound.task_delivery(task, telegram, set(), ())["undelivered"] == ["other.apk"]


def test_without_telegram_data_only_mail_counts(tmp_path):
    task = tmp_path / "task"
    (task / "deliverables").mkdir(parents=True)
    (task / "deliverables" / "app.apk").write_bytes(b"apk")
    (task / "deliverables" / "manifest.json").write_text(
        json.dumps({"deliverables": ["app.apk"]}), encoding="utf-8")
    assert outbound.task_delivery(task, set()) == {"delivered": [], "undelivered": ["app.apk"]}
