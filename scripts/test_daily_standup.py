from __future__ import annotations

from email import policy
from email.parser import BytesParser
from datetime import datetime, timedelta, timezone
import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import daily_standup as daily
import outbound
import pytest
import thread_tick


def letter(value: dict, direction: str = "work") -> dict:
    """Give a composition the letter's fields: each row in one new direction.

    Rows keep their reconciliation links; a row's background thread (the
    former `direction`) moves to `thread`. Owner-facing fields get neutral
    values a test can override.
    """
    value = dict(value)
    value.pop("waiting", None)
    value.pop("waiting_count", None)
    value["deviations"] = [{"text": x, "rows": []} for x in value.pop("extras", [])] + value.get("deviations", [])
    value.setdefault("removed", [])
    value["questions"] = [{"task_ids": [], **q} for q in value.get("questions", [])]
    for key in ("actions", "decided"):
        value.setdefault(key, [])
    value.setdefault("cleanup", {"closed": [], "ask": [], "contradictions": []})
    rows = []
    for row in value.get("rows", []):
        row = dict(row)
        if "direction" in row and "thread" not in row:
            row["thread"] = row.pop("direction")
        row["direction"] = direction
        row.setdefault("priority", "other")
        row.setdefault("origin", {"kind": "unknown", "recorded": False, "basis": "не записано"})
        row.setdefault("state", "in_progress")
        row.setdefault("attention", False)
        row.setdefault("line", row["work"])
        rows.append(row)
    value["rows"] = rows
    if "new_directions" not in value:
        value["new_directions"] = [{"key": direction, "title": "Работа", "basis": "тест"}] if rows else []
    if "directions" not in value:
        value["directions"] = [{"key": direction, "state": rows[0]["state"], "status": "Идёт работа."}] if rows else []
    return value


SAMPLE = letter({
    "headline": "Работа продолжается", "quiet": False, "waiting_count": 1,
    "rows": [{"work": "Companion", "outcome_ids": [], "plan_indexes": [0]}],
    "intro": "Доброе утро. Продолжаю прежний план.", "outcomes": [],
    "plans": [{"product": "Companion", "action": "Закончить выравнивание.",
               "result": "Один понятный отчёт.", "deadline": "Сегодня к 12:00 МСК", "due_at": None}],
    "extras": ["Получено дополнительное заключение."], "removed": [],
    "questions": [{"question": "Удалять архив?", "recommendation": "Сохранить копию.",
                   "tradeoff": "Место против обратимости."}],
})


@pytest.mark.parametrize("broken", ["missing", "reordered", "missing_resolved", "nonboolean_resolved"])
def test_cleanup_review_requires_every_item_in_order_and_a_boolean_resolution(broken):
    items = {"closed": [{"what": "Индекс"}, {"what": "Архив"}],
             "ask": [{"what": "Документация"}], "contradictions": []}
    review = {"closed": [{"index": 0, "text": "Индекс собран."},
                         {"index": 1, "text": "Архив собран."}],
              "ask": [{"index": 0, "text": "Выбрать формат?", "resolved": False}],
              "contradictions": []}
    value = {"cleanup_review": review, "plans": [], "outcomes": [], "quiet": False}
    packet = {"pending_cleanup": {"items": items}}
    assert daily.check_delivery_fields(value, packet) == value
    if broken == "missing":
        review["closed"].pop()
    elif broken == "reordered":
        review["closed"].reverse()
    elif broken == "missing_resolved":
        review["ask"][0].pop("resolved")
    else:
        review["ask"][0]["resolved"] = 1
    with pytest.raises(ValueError):
        daily.check_delivery_fields(value, packet)


class DailyStandupRendering(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.enterContext(mock.patch.object(outbound, "LEDGER", Path(temporary.name) / "outbound.json"))

    def test_background_composition_selects_print_entry_explicitly(self):
        completed = mock.Mock(returncode=0, stdout=__import__("json").dumps(SAMPLE), stderr="")
        with mock.patch.object(daily.subprocess, "run", return_value=completed) as run:
            daily.compose({"plan": "plan"}, "2026-08-15")
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][1:3], ["--entry", "print"])
        self.assertEqual(run.call_args.kwargs["input"].count(daily.SCHEDULED_STEPS), 1)

    def test_thread_dry_run_cannot_call_the_daily_sender(self):
        source = Path(thread_tick.__file__).read_text(encoding="utf-8")
        daily_block = source[source.index("daily_result = None"):
                             source.index("# Before anything is observed")]
        self.assertIn('if args.thread == "process" and not args.dry_run:', daily_block)
        self.assertIn('[str(CLAUDE_PRODUCT_OWNER), "--entry", "print"]', source)

    def test_one_source_makes_plain_and_html_by_direction(self):
        value = letter({**SAMPLE, "rows": [{**SAMPLE["rows"][0], "attention": True}]})
        plain = daily.render_plain(value)
        html = daily.render_html(value)
        self.assertIn("Работа — идёт. За сутки: идёт 1.", plain)
        self.assertIn("· Companion [идёт]", plain)
        self.assertEqual(html.count("<h2>"), 3)
        self.assertIn("Companion", html)
        self.assertNotIn("<table", html)
        self.assertNotIn("ПОВОД:", plain + html)
        self.assertNotIn("ВОПРОС:", plain + html)
        self.assertNotIn("мешает: нет", plain)
        self.assertNotIn('data-label="Что мешает">нет', html)

    def test_a_finished_phrase_does_not_get_a_second_punctuation_mark(self):
        """Ровно те поля, из которых 24 августа собралась оперативка пользователя.

        Модель пишет их законченными предложениями и ставит знак сама, а рендер
        добавлял свой поверх: пользователь получил «проверки API.; мешает» и
        «Первый шаг: … ..». Наблюдение — `live-evidence/round8-standup`
        задачи 1260.
        """
        plain = daily.render_plain(SAMPLE)
        for doubled in ("..", ".;", ",;", ".,", "?.", "!."):
            self.assertNotIn(doubled, plain)

    def test_mobile_scale_is_explicit_and_headings_are_bounded(self):
        html = daily.render_html(SAMPLE)
        self.assertIn('name=viewport content="width=device-width, initial-scale=1"', html)
        self.assertIn("h1{font-size:22px", html)
        self.assertIn("@media(max-width:520px)", html)
        self.assertIn("overflow-wrap:anywhere", html)

    def test_raw_message_contains_both_alternatives(self):
        raw = daily.raw_message("user@example.test", "Оперативка", "plain", "<b>html</b>")
        parsed = BytesParser(policy=policy.default).parsebytes(raw)
        parts = {part.get_content_type(): part.get_content() for part in parsed.walk()
                 if part.get_content_type() in {"text/plain", "text/html"}}
        self.assertEqual(parts["text/plain"].strip(), "plain")
        self.assertIn("<b>html</b>", parts["text/html"])

    def test_raw_message_attaches_the_works_of_the_day_as_one_html_file(self):
        raw = daily.raw_message("user@example.test", "Оперативка", "plain", "<b>html</b>",
                                ("operativka-2026-12-22.html", "<p>Все работы — Макс</p>"))
        parsed = BytesParser(policy=policy.default).parsebytes(raw)
        self.assertEqual(parsed.get_body(preferencelist=("plain",)).get_content().strip(), "plain")
        [attachment] = [part for part in parsed.walk() if part.get_filename()]
        self.assertEqual(attachment.get_filename(), "operativka-2026-12-22.html")
        self.assertEqual(attachment.get_content_type(), "text/html")
        self.assertIn("Все работы — Макс", attachment.get_content())

    def test_deadlines_in_delivered_mime_use_send_time_and_compare_offsets(self):
        ahead = "К 11:15 МСК"
        due = "К 11:00 МСК"
        data = letter({**SAMPLE, "rows": [{**SAMPLE["rows"][0], "plan_indexes": [0, 1]}],
                       "plans": [{**SAMPLE["plans"][0], "deadline": due, "due_at": "2026-03-06T11:00:00+03:00"},
                                 {**SAMPLE["plans"][0], "deadline": ahead, "due_at": "2026-03-06T07:15:00-01:00"}]})
        edition = {"event_id": "daily:2026-03-06", "subject": "Сводка",
                   "daily_edition": {"composition": data, "plans": data["plans"]}}
        at = datetime(2026, 3, 6, 8, tzinfo=timezone.utc)
        with mock.patch.object(thread_tick, "send_mail", side_effect=[None, "receipt-test"]) as mail:
            self.assertEqual(daily.deliver_edition(at - timedelta(seconds=1), edition,
                                                  clock=lambda: at - timedelta(seconds=1))["action"], "fail")
            self.assertNotIn("Сроки прошли к отправке", mail.call_args.args[1])
            self.assertEqual(daily.deliver_edition(at - timedelta(seconds=1), edition,
                                                  clock=lambda: at)["action"], "send")
        message = BytesParser(policy=policy.default).parsebytes(mail.call_args.kwargs["raw_message"])
        for kind in ("plain", "html"):
            body = message.get_body((kind,)).get_content()
            self.assertIn("Сроки прошли к отправке", body)
            self.assertIn(due, body)
            self.assertNotIn(ahead, body)
        [attachment] = message.iter_attachments()
        self.assertIn(f"{due} (срок прошёл)", attachment.get_content())
        self.assertIn(ahead, attachment.get_content())
        self.assertNotIn(f"{ahead} (срок прошёл)", attachment.get_content())

    def test_cleanup_questions_show_only_current_requests_in_all_mime_parts(self):
        data = letter({"quiet": False, "plans": [], "outcomes": [],
                       "cleanup": {"closed": [], "contradictions": [],
                                   "ask": [{"what": "Архив", "question": "Как хранить?"},
                                           {"what": "Справка", "question": "Как назвать?"}]},
                       "cleanup_at": "2026-03-05T10:00:00+03:00",
                       "cleanup_review": {"closed": [], "contradictions": [],
                                          "ask": [{"index": 0, "text": "Архив согласован.", "resolved": True},
                                                  {"index": 1, "text": "Как назвать справку?", "resolved": False}]}})
        with outbound.Ledger() as ledger:
            ledger.thread("portfolio").update(daily_cleanup_pending=data["cleanup"],
                                              daily_cleanup_pending_at=data["cleanup_at"])
        edition = {"event_id": "daily:2026-03-06", "subject": "Сводка",
                   "daily_edition": {"composition": data, "plans": []}}
        at = datetime(2026, 3, 6, 7, tzinfo=timezone.utc)
        with mock.patch.object(thread_tick, "send_mail", return_value="receipt-test") as mail:
            self.assertEqual(daily.deliver_edition(at, edition)["action"], "send")
        message = BytesParser(policy=policy.default).parsebytes(mail.call_args.kwargs["raw_message"])
        for part in (message.get_body(("plain",)), message.get_body(("html",)), *message.iter_attachments()):
            with self.subTest(part=part.get_content_type()):
                body = part.get_content()
                self.assertIn("Вопрос решён", body)
                self.assertIn("Нужен ваш ответ", body)
                self.assertEqual(body.count("Архив согласован."), 1)
                self.assertEqual(body.count("Как назвать справку?"), 1)
                self.assertIn("05.03.2026 в 10:00 МСК", body)
                self.assertNotIn("Как хранить?", body)

    def test_backlog_packet_shows_the_window_changes_and_earlier_questions(self):
        with tempfile.TemporaryDirectory() as home:
            backlog = Path(home) / "backlog"
            backlog.mkdir()
            git = ["git", "-C", str(backlog), "-c", "user.name=t", "-c", "user.email=t@example.test"]
            subprocess.run(git[:3] + ["init", "-q"], check=True)
            (backlog / "max.md").write_text("# Бэклог: max\n## В очереди\n- сверка маржи\n")
            subprocess.run(git + ["add", "."], check=True)
            subprocess.run(git + ["commit", "-q", "-m", "Backlog max: first"], check=True)
            with outbound.Ledger() as ledger:
                ledger.thread("portfolio")["daily_editions"] = [{"event_id": "daily:2026-12-21", "composition": {
                    "cleanup": {"ask": [{"what": "Музыка", "question": "Снять с очереди?"}]}}}]
            with mock.patch.dict(daily.os.environ, {"PRODUCT_OWNER_BACKLOG_DIR": str(backlog)}):
                packet = daily.backlog_packet(datetime(2000, 1, 1, tzinfo=timezone.utc),
                                              datetime(2099, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(packet["files"], ["max.md"])
        self.assertIn("Backlog max: first", packet["changes"])
        self.assertIn("+- сверка маржи", packet["changes"])
        self.assertEqual(packet["asked_before"], [{"edition": "daily:2026-12-21", "what": "Музыка",
                                                   "question": "Снять с очереди?"}])

    def test_new_directions_are_stored_only_once_the_letter_has_gone(self):
        edition = {"event_id": "daily:2026-12-22", "subject": "s", "plain": "p", "html": "h",
                   "new_directions": [{"key": "robot", "title": "Робот", "basis": "серия"}],
                   "daily_edition": {}}
        for action, stored in (("fail", False), ("send", True)):
            with self.subTest(action=action), \
                    mock.patch.object(thread_tick, "MAIL_TO", "user@example.test"), \
                    mock.patch.object(thread_tick, "deliver", return_value={"action": action, "reason": "x"}), \
                    mock.patch.object(daily.product_memory, "add_directions") as add:
                daily.deliver_edition(datetime(2026, 12, 22, 7, tzinfo=timezone.utc), edition)
            self.assertEqual(add.called, stored)

    def test_backlog_cleanup_runs_after_the_letter_once_a_day_and_goes_in_the_next_letter(self):
        json = __import__("json")
        found = {"closed": [{"what": "Сверка маржи", "why": "сделано", "product": "max.md"}],
                 "ask": [], "contradictions": []}
        with outbound.Ledger() as ledger:
            ledger.thread("portfolio")["daily_editions"] = [{"event_id": "daily:2026-12-22", "composition": {
                "activity_window": {"start": "2026-12-21T05:00:00+00:00"}, "rows": []}}]
        at = datetime(2026, 12, 22, 5, 40, tzinfo=timezone.utc)
        packet = {"directory": "b", "files": [], "changes": "", "asked_before": []}
        model = mock.Mock(return_value=mock.Mock(returncode=0, stdout="notice " + json.dumps(found), stderr=""))
        with mock.patch.object(daily, "backlog_packet", return_value=packet), \
                mock.patch.object(daily.product_memory, "current_plan", return_value=None), \
                mock.patch.object(daily.product_memory, "plan_text", return_value="plan"), \
                mock.patch.object(daily.subprocess, "run", model):
            self.assertEqual(daily.maybe_cleanup(at, lambda: at), found)
            self.assertIsNone(daily.maybe_cleanup(at, lambda: at))  # done for the day
        model.assert_called_once()
        self.assertEqual(model.call_args.args[0][1:3], ["--entry", "print"])
        with outbound.Ledger() as ledger:
            entry = ledger.thread("portfolio")
            self.assertEqual(entry["daily_cleanup_pending"], found)
            at_text = daily.cleanup_snapshot(entry)["at"]
        composition = letter({"quiet": False, "plans": [], "outcomes": []})
        composition.update(cleanup=found, cleanup_at=at_text, cleanup_review={
            "closed": [{"index": 0, "text": "Сверка маржи завершена."}], "ask": [], "contradictions": []})
        edition = {"event_id": "daily:2026-12-23", "subject": "s",
                   "daily_edition": {"composition": composition, "plans": [], "previous_event_id": None}}
        send_at = datetime(2026, 12, 23, 5, tzinfo=timezone.utc)
        with mock.patch.object(thread_tick, "send_mail", side_effect=[None, "mail-23"]) as mail:
            self.assertEqual(daily.deliver_edition(send_at, edition)["action"], "fail")
            with outbound.Ledger() as ledger:
                entry = ledger.thread("portfolio")
                self.assertEqual(daily.cleanup_snapshot(entry), {"items": found, "at": at_text})
                self.assertEqual(len(entry["daily_editions"]), 1)
                self.assertFalse(outbound.event_delivered(entry, edition["event_id"]))
            self.assertEqual(daily.deliver_edition(send_at, edition)["action"], "send")
            self.assertEqual(daily.deliver_edition(send_at, edition)["action"], "drop")
            self.assertEqual(mail.call_count, 2)
        with outbound.Ledger() as ledger:
            entry = ledger.thread("portfolio")
            self.assertNotIn("daily_cleanup_pending", entry)
            self.assertNotIn("daily_cleanup_pending_at", entry)
            self.assertEqual(entry["daily_editions"][-1]["composition"]["cleanup"], found)
            self.assertEqual(entry["daily_editions"][-1]["message_id"], "mail-23")

    def test_backlog_cleanup_failure_is_retried_a_bounded_number_of_times_and_never_mails(self):
        with outbound.Ledger() as ledger:
            ledger.thread("portfolio")["daily_editions"] = [{"event_id": "daily:2026-12-22", "composition": {}}]
        at = datetime(2026, 12, 22, 5, 40, tzinfo=timezone.utc)
        model = mock.Mock(return_value=mock.Mock(returncode=0, stdout="no json", stderr=""))
        with mock.patch.object(daily, "backlog_packet", return_value={"asked_before": []}), \
                mock.patch.object(daily.product_memory, "current_plan", return_value=None), \
                mock.patch.object(daily.product_memory, "plan_text", return_value="plan"), \
                mock.patch.object(daily.subprocess, "run", model), \
                contextlib.redirect_stderr(io.StringIO()):
            for _ in range(daily.CLEANUP_ATTEMPTS + 2):
                self.assertIsNone(daily.maybe_cleanup(at, lambda: at))
        self.assertEqual(model.call_count, daily.CLEANUP_ATTEMPTS)
        with outbound.Ledger() as ledger:
            self.assertNotIn("daily_cleanup_pending", ledger.thread("portfolio"))

    def test_composition_prompt_leaves_the_backlog_alone(self):
        text = daily.prompt({"plan": "plan", "backlog_changes": ""}, "2026-12-22")
        self.assertNotIn('"cleanup"', text)
        self.assertNotIn("push", text)

    def test_parser_ignores_router_notice_before_json(self):
        parsed = daily.parse_composition("route notice\n" + __import__("json").dumps(SAMPLE))
        self.assertEqual(parsed["intro"], SAMPLE["intro"])

    def test_empty_sources_cost_no_model_call(self):
        packet = {"plan": "", "snapshots": {"empty": ""},
                  "threads": {"process": {"thread": "process", "title": "p"}}}
        self.assertTrue(daily.mechanically_empty(packet))

    def test_first_tick_after_eight_catches_up(self):
        at = datetime(2026, 8, 15, 10, 20, tzinfo=timezone.utc)
        packet = {"plan": "plan", "snapshots": {}, "threads": {}}
        with mock.patch.object(daily, "sent_today", return_value=False), \
                mock.patch.object(daily, "source_packet", return_value=packet), \
                mock.patch.object(daily, "compose", return_value=SAMPLE), \
                mock.patch.object(thread_tick, "MAIL_TO", "user@example.test"), \
                mock.patch.object(thread_tick, "MAIL_SCRIPT", Path(__file__)), \
                mock.patch.object(thread_tick, "MAIL_PYTHON", Path(__file__)), \
                mock.patch.object(thread_tick, "deliver", return_value={"action": "send"}) as deliver:
            result = daily.maybe_send(at)
        self.assertEqual(result["action"], "send")
        deliver.assert_called_once()

    def test_missing_mail_door_costs_no_model_call(self):
        at = datetime(2026, 8, 15, 6, 0, tzinfo=timezone.utc)
        with mock.patch.object(daily, "sent_today", return_value=False), \
                mock.patch.object(thread_tick, "MAIL_TO", ""), \
                mock.patch.object(daily, "compose") as compose:
            result = daily.maybe_send(at)
        self.assertEqual(result["action"], "fail")
        compose.assert_not_called()

    def test_failed_attempt_is_retried_at_the_next_tick(self):
        # Until 21.12.2026 a failure waited an hour; with a 10:30 deadline the
        # next 20-minute tick tries again while a full attempt still fits.
        at = datetime(2026, 8, 15, 6, 20, tzinfo=timezone.utc)
        previous = {"action": "fail",
                    "at": datetime(2026, 8, 15, 6, 0,
                                   tzinfo=timezone.utc).isoformat(),
                    "reason": "gmail unavailable"}
        with mock.patch.object(daily, "sent_today", return_value=False), \
                mock.patch.object(daily, "source_packet", return_value={"plan": "plan"}), \
                mock.patch.object(daily, "compose", side_effect=ValueError("bad")) as compose, \
                mock.patch.object(thread_tick, "MAIL_TO", "user@example.test"), \
                mock.patch.object(thread_tick, "MAIL_SCRIPT", Path(__file__)), \
                mock.patch.object(thread_tick, "MAIL_PYTHON", Path(__file__)), \
                contextlib.redirect_stderr(io.StringIO()):
            result = daily.maybe_send(at, previous=previous)
        self.assertEqual(result["action"], "fail")
        self.assertNotIn("deferred", result)
        compose.assert_called_once()

    def test_daily_kind_bypasses_the_proactive_threshold_and_carries_raw_mime(self):
        at = datetime(2026, 8, 15, 6, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.object(outbound, "LEDGER", Path(home) / "outbound.json"), \
                mock.patch.object(thread_tick, "send_mail", return_value="gmail-daily") as send:
            record = thread_tick.deliver(
                "portfolio", "daily", "Оперативка", "Доброе утро", at,
                raw_message=b"To: user@example.test\n\nbody")
        self.assertEqual(record["action"], "send")
        self.assertEqual(record["message_id"], "gmail-daily")
        self.assertEqual(send.call_args.kwargs["raw_message"], b"To: user@example.test\n\nbody")

    def test_real_state_failure_survives_composer_silence_into_daily_mail(self):
        import copy
        at = datetime(2026, 8, 15, 10, 20, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as home:
            directory = Path(home)
            state_path = directory / "demo.json"
            reason = "Вход для модели превысил допустимый размер. Подробности — в журнале службы."
            thread_tick.persist_wake_failure(state_path, {
                "updated_at": at.isoformat(), "check": {}}, reason, {})
            value = {"portfolio_plan": "first then second", "product_snapshots": {},
                     "thread_states": {}, "contract": {}}
            with mock.patch.object(thread_tick, "STATE_DIR", directory), \
                    mock.patch.object(outbound, "LEDGER", directory / "outbound.json"), \
                    mock.patch.object(daily.product_memory, "installation", return_value={
                        "threads": {"demo": {"title": "Demo"}}}), \
                    mock.patch.object(daily.startup_context, "packet", return_value=value), \
                    mock.patch.object(daily.standup_activity, "collect", return_value=None), \
                    mock.patch.object(daily, "sent_today", return_value=False), \
                    mock.patch.object(daily, "compose", return_value=copy.deepcopy(SAMPLE)) as compose, \
                    mock.patch.object(thread_tick, "MAIL_TO", "user@example.test"), \
                    mock.patch.object(thread_tick, "MAIL_SCRIPT", Path(__file__)), \
                    mock.patch.object(thread_tick, "MAIL_PYTHON", Path(__file__)), \
                    mock.patch.object(thread_tick, "deliver", return_value={"action": "send"}) as deliver:
                self.assertEqual(daily.maybe_send(at)["action"], "send")
            plain, raw, _ = deliver.call_args.kwargs["prepare_daily"]({}, "")
            self.assertIn(reason, str(compose.call_args.args[0]["wake_health"]))
            self.assertNotIn(reason, plain)
            self.assertIn("Фоновые проверки не проснулись", plain.split("Отклонения")[1])
            message = BytesParser(policy=policy.default).parsebytes(raw)
            html = message.get_body(preferencelist=("html",)).get_content()
            self.assertNotIn(reason, html)
            self.assertIn("Фоновые проверки не проснулись", html)
            self.assertEqual(deliver.call_args.args[1], "daily")

    def test_forced_refusals_mail_nothing_and_keep_no_edition(self):
        import json
        at = datetime(2026, 11, 15, 10, tzinfo=timezone.utc)
        reason = "Вход для модели превысил допустимый размер."
        for stage in ("sources", "engine", "parse"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as home:
                directory = Path(home)
                (directory / "demo.json").write_text(json.dumps({"wake_failure": {"reason": reason}}))
                with contextlib.ExitStack() as stack:
                    for patch in (
                        mock.patch.object(outbound, "LEDGER", directory / "outbound.json"),
                        mock.patch.object(thread_tick, "STATE_DIR", directory),
                        mock.patch.object(daily.product_memory, "installation", return_value={
                            "threads": {"demo": {"title": "Demo"}}}),
                        mock.patch.object(daily, "source_packet", side_effect=
                            daily.startup_context.InputLimitError("source limit") if stage == "sources"
                            else lambda *args, **kwargs: {"plan": "work", "snapshots": {}, "threads": {}}),
                        mock.patch.object(daily.subprocess, "run", return_value=
                            subprocess.CompletedProcess([], 2 if stage == "engine" else 0,
                                                        "invalid JSON", "")),
                        mock.patch.object(thread_tick, "MAIL_TO", "user@example.test"),
                        mock.patch.object(thread_tick, "MAIL_SCRIPT", Path(__file__)),
                        mock.patch.object(thread_tick, "MAIL_PYTHON", Path(__file__)),
                    ):
                        stack.enter_context(patch)
                    send = stack.enter_context(mock.patch.object(thread_tick, "send_mail", return_value="refusal-id"))
                    journal = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                    self.assertEqual(daily.maybe_send(at, force=True)["action"], "fail")
                    self.assertEqual(daily.maybe_send(at, force=True)["action"], "fail")
                    # The refusal letter is gone; direction health reaches the
                    # owner in the edition or the partial edition by the deadline.
                    send.assert_not_called()
                    with outbound.Ledger() as ledger:
                        entry = ledger.thread("portfolio")
                        self.assertFalse(entry.get("daily_editions"))
                        self.assertFalse(outbound.event_delivered_anywhere(
                            ledger.data, "daily:2026-11-15:refusal"))
                        self.assertEqual(entry["daily_standup"]["action"], "fail")

    def test_persistent_unsafe_health_is_a_deviation_never_completed_work(self):
        import copy
        health = [{"product": "Demo", "blocker": "Пока не проверено соединение."}]
        for refusal in (False,):
            with self.subTest(refusal=refusal), \
                    mock.patch.object(daily, "source_packet", return_value={
                        "plan": "work", "snapshots": {}, "threads": {}, "wake_health": health}), \
                    mock.patch.object(daily, "wake_health", return_value=health), \
                    mock.patch.object(daily, "compose", side_effect=ValueError("parse") if refusal else
                                      lambda *args, **kwargs: copy.deepcopy(SAMPLE)), \
                    mock.patch.object(thread_tick, "MAIL_TO", "user@example.test"), \
                    mock.patch.object(thread_tick, "MAIL_SCRIPT", Path(__file__)), \
                    mock.patch.object(thread_tick, "MAIL_PYTHON", Path(__file__)), \
                    mock.patch.object(thread_tick, "deliver", return_value={"action": "send"}) as deliver:
                for day in (15, 16):
                    daily.maybe_send(datetime(2026, 11, day, 10, tzinfo=timezone.utc), force=True)
                    plain, _, _ = deliver.call_args.kwargs["prepare_daily"]({}, "")
                    self.assertNotIn("фонов", plain.split("Отклонения")[0])
                    self.assertIn("Фоновые проверки не проснулись", plain.split("Отклонения")[1])

    def test_quiet_delivery_keeps_wake_health_in_both_mime_alternatives(self):
        import copy
        warning = "Фоновые проверки не проснулись; жду их восстановления."
        for unhealthy in (False, True):
            for waiting in ([], ["Ответ <партнёра> нужен для завершения отчёта."]):
                with self.subTest(unhealthy=unhealthy, waiting=waiting):
                    value = copy.deepcopy(SAMPLE)
                    value.update(quiet=True, questions=[], deviations=[])
                    if waiting:
                        value["rows"][0].update(state="stalled", line=waiting[0])
                        value["directions"][0]["state"] = "stalled"
                    value['plans'][0].pop('id', None)
                    previous = [{'event_id': 'daily:2026-11-15', 'body': 'Предыдущий выпуск.',
                                 'plans': [{'id': 'old', **value['plans'][0]}]}]
                    value['outcomes'] = [{'id': 'old', 'status': 'перенесено',
                                          'detail': 'Ждём ответа', 'deadline': '16.11',
                                          'approach': 'Другой источник'}]
                    value['rows'][0]['outcome_ids'] = ['old']
                    packet = {"plan": "work", "snapshots": {}, "threads": {},
                              "wake_health": [{"product": "Demo", "blocker": "offline"}] if unhealthy else []}
                    with mock.patch.object(daily, "source_packet", return_value=packet), \
                            mock.patch.object(daily, "previous_editions", return_value=previous), \
                            mock.patch.object(daily, "compose", return_value=value), \
                            mock.patch.object(thread_tick, "MAIL_TO", "user@example.test"), \
                            mock.patch.object(thread_tick, "MAIL_SCRIPT", Path(__file__)), \
                            mock.patch.object(thread_tick, "MAIL_PYTHON", Path(__file__)), \
                            mock.patch.object(thread_tick, "deliver", return_value={"action": "send"}) as deliver:
                        self.assertEqual(daily.maybe_send(datetime(2026, 11, 16, 10, tzinfo=timezone.utc))["action"], "send")
                    deliver.assert_called_once()
                    body, raw, _ = deliver.call_args.kwargs["prepare_daily"]({}, "")
                    message = BytesParser(policy=policy.default).parsebytes(raw)
                    plain = message.get_body(preferencelist=("plain",)).get_content().strip()
                    html = message.get_body(preferencelist=("html",)).get_content()
                    self.assertEqual(plain, body)
                    for body in (plain, html):
                        self.assertIn("Без изменений. В работе 1, вопросов нет.", body)
                        self.assertEqual(body.count(warning), int(unhealthy))
                    # A quiet day names no work in the letter; the wait stays in the attachment.
                    attachment = next(part for part in message.walk()
                                      if part.get_filename()).get_content()
                    if waiting:
                        self.assertNotIn(waiting[0], plain)
                        self.assertIn("Ответ &lt;партнёра&gt; нужен для завершения отчёта.", attachment)
                    if not unhealthy:
                        self.assertEqual(plain, "Без изменений. В работе 1, вопросов нет.")
                    self.assertNotIn("<table", html)

    def test_failed_daily_engine_keeps_streams_in_journal_only(self):
        banner = "runtime header /private/runtime/path\n" * 200
        for out, err, known_limit in [
            ("partial answer", banner + "input_too_large", True),
            (banner + "Input exceeds the maximum length of 1048576 characters", "", True),
            (banner + "partial answer", "", False),
        ]:
            with self.subTest(known_limit=known_limit, stdout_only=not err):
                journal = io.StringIO()
                with contextlib.redirect_stderr(journal), \
                        mock.patch.object(daily, "sent_today", return_value=False), \
                        mock.patch.object(daily, "source_packet", return_value={"plan": "plan"}), \
                        mock.patch.object(daily, "wake_health", return_value=[]), \
                        mock.patch.object(daily.subprocess, "run", return_value=
                            subprocess.CompletedProcess([], 2, out, err)) as engine, \
                        mock.patch.object(thread_tick, "MAIL_TO", "user@example.test"), \
                        mock.patch.object(thread_tick, "MAIL_SCRIPT", Path(__file__)), \
                        mock.patch.object(thread_tick, "MAIL_PYTHON", Path(__file__)), \
                        mock.patch.object(thread_tick, "deliver", return_value={"action": "send"}) as deliver:
                    self.assertEqual(daily.maybe_send(force=True)["action"], "fail")
                engine.assert_called_once()
                self.assertIn("stderr:\n" + err, journal.getvalue())
                self.assertIn("stdout:\n" + out, journal.getvalue())
                # No refusal letter any more: the owner gets the edition by the
                # deadline, a partial one if need be (test_deadline_standup.py).
                deliver.assert_not_called()

    def test_daily_bound_refuses_model_and_sends_no_refusal_letter(self):
        at = datetime(2026, 8, 15, 10, 20, tzinfo=timezone.utc)
        with mock.patch.object(daily, "sent_today", return_value=False), \
                mock.patch.object(daily, "source_packet", return_value={
                    "plan": "x" * 1_100_000, "snapshots": {}, "threads": {}}), \
                mock.patch.object(daily, "wake_health", return_value=[]), \
                mock.patch.object(daily.subprocess, "run") as run, \
                mock.patch.object(thread_tick, "MAIL_TO", "user@example.test"), \
                mock.patch.object(thread_tick, "MAIL_SCRIPT", Path(__file__)), \
                mock.patch.object(thread_tick, "MAIL_PYTHON", Path(__file__)), \
                mock.patch.object(thread_tick, "deliver", return_value={"action": "send"}) as deliver:
            self.assertEqual(daily.maybe_send(at)["action"], "fail")
        run.assert_not_called()
        deliver.assert_not_called()


class PlanContinuity(unittest.TestCase):
    def setUp(self):
        import copy
        self.copy = copy.deepcopy
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.at = datetime(2026, 11, 15, 10, tzinfo=timezone.utc)
        for patch in [mock.patch.object(outbound, 'LEDGER', self.home / 'outbound.json'),
                      mock.patch.object(thread_tick, 'MAIL_TO', 'user@example.test'),
                      mock.patch.object(thread_tick, 'MAIL_SCRIPT', Path(__file__)),
                      mock.patch.object(thread_tick, 'MAIL_PYTHON', Path(__file__)),
                      mock.patch.object(daily, 'source_packet', side_effect=lambda *args, **kwargs:
                          {'plan': 'work', 'snapshots': {}, 'threads': {}})]:
            self.enterContext(patch)
        self.mail = self.enterContext(mock.patch.object(thread_tick, 'send_mail', return_value='gmail-test'))

    def edition(self):
        with outbound.Ledger() as ledger:
            return self.copy(ledger.thread('portfolio').get('daily_editions', []))

    def compose(self, packet, date, *, snapshot=None, **_deadline):
        value = self.copy(SAMPLE)
        old = packet.get('previous_editions', [])
        value['plans'][0]['action'] = 'Подготовить итог ' + date + str(len(old))
        value['outcomes'] = [{'id': x['id'], 'status': 'частично', 'detail': 'Получена опись файлов.'}
                             for x in (old[-1]['plans'] if old else [])]
        value['rows'][0]['outcome_ids'] = [x['id'] for x in value['outcomes']]
        return value

    def send(self, at=None, **kwargs):
        with mock.patch.object(daily, 'compose', side_effect=self.compose):
            return daily.maybe_send(at or self.at, **kwargs)

    def test_day_correction_next_day_keep_full_chain_and_drop_changes_nothing(self):
        from datetime import timedelta
        self.assertEqual(self.send()['action'], 'send')
        first = self.edition()[-1]
        self.assertIn('Цена:', first['body'])
        self.assertIn('<html', first['html'])
        self.assertEqual(self.send(force=True)['action'], 'send')
        second = self.edition()[-1]
        self.assertEqual(second['previous_event_id'], first['event_id'])
        self.assertEqual(second['composition']['outcomes'][0]['id'], first['plans'][0]['id'])
        before = self.edition()
        self.assertEqual(self.send(force=True)['action'], 'skip')
        self.assertEqual(self.edition(), before)
        self.assertEqual(self.send(self.at + timedelta(days=1))['action'], 'send')
        third = self.edition()[-1]
        self.assertEqual(third['previous_event_id'], second['event_id'])
        self.assertEqual(len(self.edition()), 2)
        self.assertIn('daily_edition', (self.home / 'outbound-journal.jsonl').read_text())

    def test_missing_duplicate_unknown_and_repeated_plan_refuse(self):
        self.send()
        old = self.edition()
        valid = self.compose({'previous_editions': old}, 'tomorrow')
        for outcomes in ([], valid['outcomes'] * 2, [{**valid['outcomes'][0], 'id': 'unknown'}]):
            value = {**valid, 'outcomes': outcomes}
            with self.subTest(outcomes=outcomes), self.assertRaises(ValueError):
                daily.parse_composition(__import__('json').dumps(value), old)
        repeated = {**valid, 'plans': self.copy(old[-1]['plans'])}
        repeated['plans'][0]['deadline'] = 'Следующая неделя'
        with self.assertRaisesRegex(ValueError, 'Повтор плана'):
            daily.validate_composition(repeated, old)

    def test_all_statuses_transfer_fields_and_removed_reason(self):
        self.send()
        old = self.edition()
        value = self.compose({'previous_editions': old}, 'tomorrow')
        for status in ('получилось', 'частично', 'перенесено', 'снято'):
            row = value['outcomes'][0]
            row.update(status=status, deadline='16 ноября 12:00 МСК', approach='Другой сервер')
            value['rows'][0]['outcome_ids'] = [] if status == 'снято' else [row['id']]
            value['removed'] = ['Снята старая проверка: источник закрыт.'] if status == 'снято' else []
            self.assertEqual(daily.parse_composition(__import__('json').dumps(value), old), value)
        value['outcomes'][0].update(status='перенесено', approach='')
        with self.assertRaises(ValueError):
            daily.validate_composition(value, old)

    def test_compose_parse_and_mail_failures_preserve_previous_success(self):
        self.send()
        before = self.edition()
        for failure in (ValueError('invalid parse'), RuntimeError('engine failed')):
            with mock.patch.object(daily, 'compose', side_effect=failure):
                self.assertEqual(daily.maybe_send(self.at, force=True)['action'], 'fail')
            self.assertEqual(before, self.edition())
        with mock.patch.object(thread_tick, 'send_mail', return_value=False):
            self.assertEqual(self.send(force=True)['action'], 'fail')
        self.assertEqual(before, self.edition())
        self.assertEqual(self.send(force=True)['action'], 'send')
        self.assertEqual(len(self.edition()), 2)

    def test_old_format_requires_bound_extraction_and_survives_retry(self):
        import json
        thread_tick.deliver('portfolio', 'daily', 'Old', 'Full original plan', self.at, event_id='legacy')
        self.assertEqual(self.send(force=True)['action'], 'fail')
        self.assertEqual(self.edition(), [])
        body = self.home / 'body.txt'; body.write_bytes(b'Full original plan\r\nSecond line.\r\n')
        extraction = {'source_message_id': 'gmail-test', 'source_path': str(body),
                      'items': [{'id': 'legacy-1', 'product': 'Demo', 'action': 'Read sources',
                                 'source_text': 'Full original plan'}]}
        path = self.home / 'legacy.json'; path.write_text(json.dumps(extraction))
        captured, = daily.previous_editions(path)
        self.assertEqual(captured['body'].encode(), body.read_bytes())
        with mock.patch.object(thread_tick, 'send_mail', return_value=False):
            self.assertEqual(self.send(force=True, legacy_path=path)['action'], 'fail')
        self.assertEqual(self.edition(), [])
        self.assertEqual(self.send(force=True, legacy_path=path)['action'], 'send')
        self.assertEqual(self.edition()[-1]['composition']['outcomes'][0]['id'], 'legacy-1')
        self.assertEqual(self.send(force=True)['action'], 'skip')

    def test_unavailable_previous_body_refuses_before_composition(self):
        from datetime import timedelta
        self.send()
        previous = self.edition()
        save_source = daily.standup_activity.inventory_source

        def lose_body(path, raw, *, snapshot, **kwargs):
            ref = save_source(path, raw, snapshot=snapshot, **kwargs)
            daily.standup_activity.snapshot_address(snapshot, path, ref['bytes'], ref['sha256']).unlink()
            return ref

        at = self.at + timedelta(days=1)
        with mock.patch.object(daily.standup_activity, 'inventory_source', side_effect=lose_body), \
                mock.patch.object(daily, 'compose') as composer:
            result = daily.maybe_send(at)
        composer.assert_not_called()
        self.assertEqual((result['action'], result['stage']), ('fail', 'sources'))
        self.assertEqual(previous, self.edition())
        self.assertFalse(daily.sent_today(at))

    def test_stale_composition_is_refused_under_delivery_lock(self):
        self.send()
        count = self.mail.call_count
        result = thread_tick.deliver('portfolio', 'daily', 'Stale', 'Stale', self.at,
                 event_id='other', daily_edition={'previous_event_id': None})
        self.assertEqual(result['action'], 'fail')
        self.assertEqual(self.mail.call_count, count)

    def test_old_scalar_edition_survives_next_list_edition_and_full_plan_link(self):
        import json
        from datetime import timedelta
        legacy = self.copy(SAMPLE)
        legacy['plans'][0]['id'] = 'legacy-plan'
        old = {'composition': legacy, 'plans': legacy['plans'],
               'body': daily.render_plain(legacy), 'html': daily.render_html(legacy),
               'previous_event_id': None}
        delivered = thread_tick.deliver('portfolio', 'daily', 'Old', old['body'], self.at,
                                        event_id='daily:2026-11-15', daily_edition=old)
        self.assertEqual(delivered['action'], 'send')
        original = self.edition()[-1]
        new = self.compose({'previous_editions': [original]}, '2026-11-16')
        new['deviations'] = [{'text': 'Отчёт: ждём ответ партнёра, чтобы завершить выводы.', 'rows': []},
                             {'text': 'Архив: ждём новые котировки для обновления недельного отчёта.', 'rows': []}]
        def compose_with_sources(*args, input, **kwargs):
            context, = json.loads(input.split('Источник:\n', 1)[1])['previous_editions']
            new['previous_edition_reads'] = [
                {'source': context['body_source']['source'], 'quote': 'По направлениям'},
                {'source': context['html_source']['source'], 'quote': '<h2>По направлениям</h2>'},
            ]
            return subprocess.CompletedProcess([], 0, json.dumps(new), '')

        with mock.patch.object(daily.subprocess, 'run', side_effect=compose_with_sources) as provider:
            result = daily.maybe_send(self.at + timedelta(days=1))
        self.assertEqual(result['action'], 'send')
        editions = self.edition()
        self.assertEqual(len(editions), 2)
        self.assertEqual(editions[0], original)
        self.assertEqual(editions[1]['previous_event_id'], original['event_id'])
        self.assertEqual(editions[1]['composition']['outcomes'][0]['id'], 'legacy-plan')
        sent_packet = json.loads(provider.call_args.kwargs['input'].split('Источник:\n', 1)[1])
        context = sent_packet['previous_editions'][0]
        for key in ('plans', 'at', 'event_id', 'message_id', 'previous_event_id'):
            self.assertEqual(context[key], original[key])
        for field in ('body', 'html'):
            self.assertNotIn(field, context)
            ref = context[field + '_source']
            self.assertEqual(ref['sha256'], daily.startup_context.digest_text(original[field]))
            self.assertEqual(ref['bytes'], len(original[field].encode()))
        self.assertNotIn('composition', context)
        self.assertEqual(context['composition_source']['projection_sha256'],
                         daily.startup_context.digest_text(daily.startup_context.render(original['composition'])))
        message = BytesParser(policy=policy.default).parsebytes(self.mail.call_args.kwargs['raw_message'])
        for kind in ('plain', 'html'):
            body = message.get_body(preferencelist=(kind,)).get_content()
            for item in new['deviations']:
                self.assertIn(item['text'], body)
        self.assertEqual(daily.previous_editions(), editions)

    def test_empty_sections_waiting_questions_and_escaping(self):
        value = {**self.copy(SAMPLE), 'plans': [], 'outcomes': [], 'deviations': [], 'removed': [],
                 'rows': [], 'directions': [], 'new_directions': []}
        self.assertEqual(daily.render_html(value).count('<h2>'), 1)
        self.assertNotIn('Нет.', daily.render_plain(value))
        for key in ('recommendation', 'tradeoff'):
            broken = self.copy(value); broken['questions'][0][key] = ''
            with self.assertRaises(ValueError):
                daily.parse_composition(__import__('json').dumps(broken))
        value['deviations'] = [{'text': '<Все внешние события>', 'rows': []}]
        self.assertIn('&lt;Все внешние события&gt;', daily.render_html(value))


if __name__ == "__main__":
    unittest.main()
