"""The standup by 10:30 Moscow time: fixed day window, partial edition, product table, shadow."""
import contextlib
import io
import json
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

import daily_standup as daily
import outbound
import thread_tick as tick

pytestmark = pytest.mark.installed_hours

DAY = date(2026, 12, 22)
CUT = datetime(2026, 12, 22, 5, tzinfo=timezone.utc)          # 08:00 МСК
PREVIOUS_END = datetime(2026, 12, 21, 8, tzinfo=timezone.utc)  # 11:00 МСК, a late edition
PLAN = {"id": "daily:2026-12-21:1", "product": "Робот", "action": "Проверить стопы",
        "result": "Стопы срабатывают", "deadline": "22.12"}
LETTER = {"subject": "Оперативка 22.12 — собрана не целиком", "body": "Сверки за сутки нет."}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(outbound, "LEDGER", tmp_path / "outbound.json")
    monkeypatch.setattr(tick, "MAIL_TO", "owner@example.test")
    monkeypatch.setattr(tick, "MAIL_SCRIPT", Path(__file__))
    monkeypatch.setattr(tick, "MAIL_PYTHON", Path(__file__))
    monkeypatch.setattr(daily.regular_jobs, "collect", lambda moment: [])
    monkeypatch.setattr(daily, "wake_health", lambda: [])
    monkeypatch.setattr(daily, "repository_commits", lambda start, end: [])
    monkeypatch.setattr(daily, "changed_tasks", lambda start, end: [])
    with outbound.Ledger() as ledger:
        outbound.remember_delivery(
            ledger.thread("portfolio"), event_id="daily:2026-12-21", subject="Оперативка 21.12",
            body="Вчерашнее письмо", kind="daily", now=PREVIOUS_END, message_id="gmail-21",
            daily_edition={"composition": {"activity_window": {
                "start": (PREVIOUS_END - timedelta(hours=24)).isoformat(),
                "end": PREVIOUS_END.isoformat(), "timezone": "Europe/Moscow"}},
                "plans": [PLAN], "body": "Вчерашнее письмо"})
    return tmp_path


def quiet(call):
    with contextlib.redirect_stderr(io.StringIO()):
        return call()


def test_day_bounds_are_moscow_hours():
    cut, deadline = daily.day_bounds(DAY)
    assert cut == CUT
    assert deadline == datetime(2026, 12, 22, 7, 30, tzinfo=timezone.utc)


def test_every_attempt_of_a_date_reads_one_window_from_the_last_complete_edition(home):
    seen = []

    def packet(moment, *, snapshot, start, carried=None):
        seen.append((moment, start))
        raise ValueError("source unreadable")

    with mock.patch.object(daily, "source_packet", side_effect=packet):
        for at in (CUT, CUT + timedelta(minutes=40), CUT + timedelta(hours=1, minutes=20)):
            assert quiet(lambda: daily.maybe_send(at))["action"] == "fail"
    # The window ends at 08:00 for every retry and starts where 21.12 stopped,
    # so the hours between the late edition and 08:00 are not lost.
    assert seen == [(CUT, PREVIOUS_END)] * 3


def test_failure_before_the_deadline_mails_nothing(home):
    with mock.patch.object(daily, "source_packet", side_effect=ValueError("bad")), \
            mock.patch.object(tick, "send_mail") as mail:
        result = quiet(lambda: daily.maybe_send(CUT + timedelta(hours=2)))  # 10:00 МСК
    assert result["action"] == "fail"
    mail.assert_not_called()


def test_model_call_never_runs_into_the_partial_reserve():
    until = daily.day_bounds(DAY)[1] - daily.PARTIAL_RESERVE
    clock = lambda: CUT + timedelta(hours=2)  # noqa: E731 — 10:00 МСК
    assert daily.model_timeout(until, clock) == (until - clock()).total_seconds() == 18 * 60
    with pytest.raises(subprocess.TimeoutExpired):
        daily.model_timeout(until, lambda: until - timedelta(seconds=30))


def test_no_time_left_sends_the_partial_edition_with_the_gap(home):
    previous = {"action": "fail", "at": (CUT + timedelta(hours=2)).isoformat(),
                "stage": "composition", "code": "SourceUnavailable", "reason": "x"}
    with outbound.Ledger() as ledger:
        ledger.thread("portfolio")["daily_standup"] = previous
    with mock.patch.object(daily, "source_packet") as sources, \
            mock.patch.object(tick, "ask_for_letter", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(LETTER, ensure_ascii=False), "")) as model, \
            mock.patch.object(tick, "send_mail", return_value="gmail-22") as mail:
        result = quiet(lambda: daily.maybe_send(CUT + timedelta(hours=2, minutes=20)))  # 10:20
    sources.assert_not_called()
    assert result["action"] == "send" and result["partial"] is True
    request = model.call_args.args[0]
    facts = json.loads(request.split("\n\n", 1)[1])
    assert facts["почему"] == "модель не собрала сверку суток"
    assert facts["когда_продакт_вернётся"].startswith("итоги этих суток войдут в оперативку 23.12")
    assert "21.12 11:00 МСК" in facts["когда_продакт_вернётся"]
    assert facts["обещания_прежнего_выпуска"] == [{k: PLAN[k] for k in ("product", "action", "result", "deadline")}]
    mail.assert_called_once()
    assert mail.call_args.args[:2] == (LETTER["subject"], LETTER["body"])
    with outbound.Ledger() as ledger:
        entry = ledger.thread("portfolio")
    edition = entry["daily_editions"][-1]
    assert edition["event_id"] == "daily:2026-12-22"
    assert edition["body"] == LETTER["body"]
    assert edition["plans"] == [PLAN]  # carried, so the next edition reconciles it
    assert edition["composition"]["uncovered_since"] == PREVIOUS_END.isoformat()
    assert not any(x["kind"] == "daily_refusal" for x in entry["letters"])
    assert daily.sent_today(CUT + timedelta(hours=3))
    # The next complete edition reads from where 21.12 stopped, not from 22.12.
    assert daily.window_start(DAY + timedelta(days=1), daily.day_bounds(DAY + timedelta(days=1))[0]) == PREVIOUS_END


def stepping_clock(*instants):
    """The tick's clock: each call takes the next instant, the last one stays."""
    values = list(instants)
    return lambda: values.pop(0) if len(values) > 1 else values[0]


def test_late_failure_falls_through_to_the_partial_edition(home):
    clock = stepping_clock(CUT + timedelta(hours=2), CUT + timedelta(hours=2, minutes=15))
    with mock.patch.object(daily, "tick_clock", return_value=clock), \
            mock.patch.object(daily, "source_packet", side_effect=subprocess.TimeoutExpired("x", 1)), \
            mock.patch.object(tick, "ask_for_letter", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(LETTER, ensure_ascii=False), "")) as model, \
            mock.patch.object(tick, "send_mail", return_value="gmail-22"):
        result = quiet(lambda: daily.maybe_send(CUT + timedelta(hours=2)))
    assert result["action"] == "send" and result["partial"]
    assert "сверка не успела собраться к сроку" in model.call_args.args[0]


def test_partial_deadline_crossed_during_composition_is_visible_on_retry(home):
    moment = CUT + timedelta(hours=2, minutes=20)
    due = {**PLAN, "product": "Проверка инструкции", "action": "Проверить инструкцию",
           "result": "Получить заключение", "deadline": "В 10:21 МСК",
           "due_at": "2026-12-22T10:21:00+03:00"}
    future = {**due, "id": PLAN["id"] + "-2", "deadline": "В 10:40 МСК",
              "due_at": "2026-12-22T07:40:00Z"}
    conditional = {**due, "id": PLAN["id"] + "-3", "deadline": "После ответа", "due_at": None}
    plans = [due, future, conditional]
    with outbound.Ledger() as ledger:
        ledger.thread("portfolio")["daily_editions"][-1]["plans"] = plans
    current_time = [moment]
    letter = {**LETTER, "body": "Проверка инструкции назначена на 10:21 МСК. Итог остаётся на сверку."}

    def compose(request):
        assert request.count(daily.SCHEDULED_STEPS) == 1
        facts = json.loads(request.split("\n\n", 1)[1])
        assert [row["deadline"] for row in facts["обещания_прежнего_выпуска"]] == [
            row["deadline"] for row in plans]
        current_time[0] += timedelta(minutes=1)
        return subprocess.CompletedProcess([], 0, json.dumps(letter), "")

    with mock.patch.object(daily, "tick_clock", return_value=lambda: current_time[0]), \
            mock.patch.object(tick, "ask_for_letter", side_effect=compose) as model, \
            mock.patch.object(tick, "send_mail", side_effect=[None, "receipt-test"]) as mail:
        first = quiet(lambda: daily.maybe_send(moment))
        assert first["action"] == "fail" and first["stage"] == "partial"
        with outbound.Ledger() as ledger:
            assert not outbound.event_delivered(ledger.thread("portfolio"), f"daily:{DAY}")
        second = quiet(lambda: daily.maybe_send(moment))
    assert second["action"] == "send" and second["partial"]
    assert model.call_count == mail.call_count == 2
    for send in mail.call_args_list:
        body = send.args[1]
        text, overdue = body.split("\n\nСроки прошли к отправке\n")
        assert text == letter["body"]
        assert overdue == "- Проверка инструкции — В 10:21 МСК"
    assert second["daily_edition"]["body"] == mail.call_args.args[1]
    assert second["daily_edition"]["plans"] == plans


def test_model_silence_on_the_partial_edition_sends_one_notice_a_day(home):
    with mock.patch.object(tick, "ask_for_letter", return_value=subprocess.CompletedProcess(
                [], 1, "", "engine down")), \
            mock.patch.object(tick, "send_mail", return_value="gmail-notice") as mail:
        for minutes in (140, 160):
            result = quiet(lambda: daily.maybe_send(CUT + timedelta(minutes=minutes)))
            assert result["action"] == "fail" and result["stage"] == "partial"
    assert mail.call_count == 1
    assert mail.call_args.args[0] == "Продакт: модель не смогла написать письмо"
    assert not daily.sent_today(CUT + timedelta(hours=3))


def test_model_calls_end_within_the_tick_systemd_allows(home):
    seen = {}

    def compose(packet, day, *, snapshot, until, clock):
        seen["until"] = until
        raise subprocess.TimeoutExpired("model", 1)

    with mock.patch.object(daily, "source_packet", return_value={"plan": "work"}), \
            mock.patch.object(daily, "previous_editions", return_value=[]), \
            mock.patch.object(daily, "compose", side_effect=compose), \
            mock.patch.object(tick, "send_mail") as mail:
        result = quiet(lambda: daily.maybe_send(CUT + timedelta(minutes=40)))  # 08:40
    assert seen["until"] == CUT + timedelta(minutes=40) + daily.TICK_BUDGET
    assert result["action"] == "fail"  # the 09:20 tick tries again
    mail.assert_not_called()


def test_partial_edition_waits_for_the_next_tick_when_this_one_is_spent(home):
    moment = CUT + timedelta(hours=1, minutes=40)  # 09:40 tick
    clock = stepping_clock(moment, moment + timedelta(minutes=26))  # 10:06, too late in the tick
    with mock.patch.object(daily, "tick_clock", return_value=clock), \
            mock.patch.object(daily, "source_packet", side_effect=subprocess.TimeoutExpired("x", 1)), \
            mock.patch.object(daily, "MIN_COMPOSE", timedelta(minutes=20)), \
            mock.patch.object(tick, "ask_for_letter") as model:
        result = quiet(lambda: daily.maybe_send(moment))
    assert result["action"] == "fail"
    model.assert_not_called()


@pytest.mark.parametrize("health", [OSError("unreadable"), [{"product": "Demo", "blocker": "Вход велик."}]])
def test_partial_edition_carries_direction_health_and_survives_its_failure(home, monkeypatch, health):
    if isinstance(health, Exception):
        monkeypatch.setattr(daily, "wake_health", mock.Mock(side_effect=health))
    else:
        monkeypatch.setattr(daily, "wake_health", lambda: health)
    with mock.patch.object(tick, "ask_for_letter", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(LETTER, ensure_ascii=False), "")) as model, \
            mock.patch.object(tick, "send_mail", return_value="gmail-22"):
        result = quiet(lambda: daily.maybe_send(CUT + timedelta(hours=2, minutes=20)))
    assert result["action"] == "send"
    facts = json.loads(model.call_args.args[0].split("\n\n", 1)[1])
    if isinstance(health, Exception):
        assert "фоновые_проверки_не_проснулись" not in facts
    else:
        assert facts["фоновые_проверки_не_проснулись"] == ["Demo: Вход велик."]


def test_unreconciled_work_returns_in_the_next_edition_with_its_window(home):
    start = (PREVIOUS_END - timedelta(hours=24)).isoformat()
    with outbound.Ledger() as ledger:
        edition = ledger.thread("portfolio")["daily_editions"][-1]
        edition["composition"].update({"insufficient": ["7"],
                                       "carried": {"3": (CUT - timedelta(hours=80)).isoformat()}})
    # Task 7 comes back from the window it was missed in; task 3, carried on by a
    # partial edition, is not dropped however old it is.
    carried = {"7": start, "3": (CUT - timedelta(hours=80)).isoformat()}
    assert daily.carried_tasks(DAY, CUT) == carried
    seen = []

    def packet(moment, *, snapshot, start, carried=None):
        seen.append(carried)
        raise ValueError("source unreadable")

    with mock.patch.object(daily, "source_packet", side_effect=packet):
        quiet(lambda: daily.maybe_send(CUT))
    assert seen == [carried]


def test_gap_line_follows_the_owner_questions():
    data = {"questions": [{"question": "Выбрать?", "recommendation": "Да.", "tradeoff": "Час."}],
            "actions": [], "decided": [], "deviations": [{"text": "Новость", "rows": []}],
            "rows": [], "directions": [], "new_directions": [], "plans": [], "outcomes": [], "removed": [],
            "cleanup": {"closed": [], "ask": [], "contradictions": []}, "quiet": False,
            "gap": "Не подтверждена доставка письма по одной работе."}
    data["gap_line"] = daily.gap_line(data)
    plain = daily.render_plain(data).splitlines()
    assert plain[2].startswith("Не сверено: Не подтверждена доставка")
    assert plain[2].endswith("Вернётся в следующую оперативку.")
    assert plain[4] == "Отклонения"
    assert "class=gap" in daily.render_html(data)


def composed(gap: bool) -> dict:
    """A composition that passed validation, with or without a temporary gap."""
    data = {"intro": "", "headline": "Стопы", "questions": [], "actions": [], "decided": [],
            "deviations": [{"text": "Стопы проверены", "rows": []}],
            "rows": [], "directions": [], "new_directions": [], "plans": [], "outcomes": [], "removed": [],
            "cleanup": {"closed": [], "ask": [], "contradictions": []},
            "quiet": False, "gap": "", "activity_assessments": []}
    if gap:
        data.update(gap="Не дочитан отчёт одной работы.", insufficient=["7"])
    return data


def composing(data):
    def compose(packet, local_date, **options):
        return json.loads(json.dumps(data))
    packet = {"previous_editions": [], "daily_activity": None, "directions": [], "wake_health": []}
    return (mock.patch.object(daily, "source_packet", return_value=packet),
            mock.patch.object(daily, "edition_context",
                              return_value=[{"event_id": "daily:2026-12-21", "plans": []}]),
            mock.patch.object(daily, "verify_edition_sources"),
            mock.patch.object(daily, "mechanically_empty", return_value=False),
            mock.patch.object(daily, "compose", side_effect=compose))


def test_temporary_gap_retries_while_time_remains_and_mails_nothing(home):
    with contextlib.ExitStack() as stack:
        for patch in composing(composed(gap=True)):
            stack.enter_context(patch)
        mail = stack.enter_context(mock.patch.object(tick, "send_mail"))
        result = quiet(lambda: daily.maybe_send(CUT))  # 08:00 МСК
    assert result["action"] == "fail" and result["code"] == "TemporaryGap"
    mail.assert_not_called()
    with outbound.Ledger() as ledger:
        held = ledger.thread("portfolio")["daily_held"]
    assert held["event_id"] == "daily:2026-12-22"
    assert "Не сверено" in held["daily_edition"]["composition"]["gap_line"]


def test_retry_without_the_gap_sends_the_whole_edition(home):
    with contextlib.ExitStack() as stack:
        for patch in composing(composed(gap=True)):
            stack.enter_context(patch)
        stack.enter_context(mock.patch.object(tick, "send_mail"))
        quiet(lambda: daily.maybe_send(CUT))
    with contextlib.ExitStack() as stack:
        for patch in composing(composed(gap=False)):
            stack.enter_context(patch)
        mail = stack.enter_context(mock.patch.object(tick, "send_mail", return_value="gmail-22"))
        result = quiet(lambda: daily.maybe_send(CUT + timedelta(minutes=40)))
    assert result["action"] == "send"
    assert "Не сверено" not in mail.call_args.args[1]
    with outbound.Ledger() as ledger:
        assert "daily_held" not in ledger.thread("portfolio")


def test_last_attempt_sends_the_temporary_gap(home):
    moment = CUT + timedelta(hours=2)  # 10:00: no further full attempt fits
    with contextlib.ExitStack() as stack:
        for patch in composing(composed(gap=True)):
            stack.enter_context(patch)
        mail = stack.enter_context(mock.patch.object(tick, "send_mail", return_value="gmail-22"))
        result = quiet(lambda: daily.maybe_send(moment))
    assert result["action"] == "send" and not result.get("partial")
    assert "Не сверено: Не дочитан отчёт одной работы. Вернётся в следующую оперативку." in mail.call_args.args[1]
    with outbound.Ledger() as ledger:
        edition = ledger.thread("portfolio")["daily_editions"][-1]
    assert edition["composition"]["insufficient"] == ["7"]  # carried to the next edition


def test_carried_work_with_a_silent_source_retries_then_goes_as_a_named_gap(home):
    """Round 2, 22.12.2026: carried work whose source still does not answer."""
    first = (CUT - timedelta(hours=45)).isoformat()  # 20.12 11:00 МСК
    data = composed(gap=True)
    data.update(gap="Отчёт одной работы снова не дочитан, она перенесена повторно.",
                carried={"7": first}, deviations=[{"text": "Стопы проверены", "rows": []},
                                                  {"text": "Сборка обновлена", "rows": []}])
    with contextlib.ExitStack() as stack:
        for patch in composing(data):
            stack.enter_context(patch)
        mail = stack.enter_context(mock.patch.object(tick, "send_mail", return_value="gmail-22"))
        early = quiet(lambda: daily.maybe_send(CUT))
        assert early["code"] == "TemporaryGap"
        mail.assert_not_called()
        result = quiet(lambda: daily.maybe_send(CUT + timedelta(hours=2)))  # 10:00, last attempt
    assert result["action"] == "send" and not result.get("partial")
    body = mail.call_args.args[1]
    assert ("Не сверено: Отчёт одной работы снова не дочитан, она перенесена повторно. "
            "Повторно, не сверены с 20.12 11:00 МСК: 1 работа. "
            "Вернётся в следующую оперативку.") in body
    assert "Стопы проверены" in body and "Сборка обновлена" in body
    # The next edition reads it again from where it was first missed.
    assert daily.carried_tasks(DAY + timedelta(days=1), CUT + timedelta(days=1)) == {"7": first}


def test_held_edition_goes_at_the_deadline_instead_of_a_partial_one(home):
    with contextlib.ExitStack() as stack:
        for patch in composing(composed(gap=True)):
            stack.enter_context(patch)
        stack.enter_context(mock.patch.object(tick, "send_mail"))
        quiet(lambda: daily.maybe_send(CUT))
    with mock.patch.object(daily, "source_packet") as sources, \
            mock.patch.object(tick, "ask_for_letter") as model, \
            mock.patch.object(tick, "send_mail", return_value="gmail-22") as mail:
        result = quiet(lambda: daily.maybe_send(CUT + timedelta(hours=2, minutes=20)))  # 10:20
    sources.assert_not_called()
    model.assert_not_called()
    assert result["action"] == "send" and not result.get("partial")
    assert "Не сверено" in mail.call_args.args[1]


@pytest.mark.parametrize("change", ["new rows", "legacy timestamp", "none"])
def test_held_cleanup_is_compared_again_and_cleared_only_when_receipted(home, change):
    pending = {"closed": [{"what": "Индекс", "why": "Собран"}], "ask": [], "contradictions": []}
    old_stamp = (CUT - timedelta(days=1)).isoformat()
    with outbound.Ledger() as ledger:
        entry = ledger.thread("portfolio")
        entry.update(daily_cleanup_pending=pending, daily_cleanup={"at": old_stamp, "done": True})
    data = composed(gap=True)
    data["cleanup_review"] = {"closed": [{"index": 0, "text": "Индекс готов."}],
                              "ask": [], "contradictions": []}
    with contextlib.ExitStack() as stack:
        for patch in composing(data):
            stack.enter_context(patch)
        mail = stack.enter_context(mock.patch.object(tick, "send_mail"))
        assert quiet(lambda: daily.maybe_send(CUT))["code"] == "TemporaryGap"
        mail.assert_not_called()
    with outbound.Ledger() as ledger:
        entry = ledger.thread("portfolio")
        held = entry["daily_held"]["daily_edition"]["composition"]
        assert held["cleanup_at"] == "2026-12-21T08:00:00+03:00"
        assert "daily_cleanup_pending_at" not in entry
        if change == "new rows":
            pending = {**pending, "closed": pending["closed"] + [{"what": "Архив", "why": "Собран"}]}
            entry.update(daily_cleanup_pending=pending, daily_cleanup_pending_at=CUT.isoformat())
        elif change == "legacy timestamp":
            entry["daily_cleanup"] = {"at": CUT.isoformat(), "error": "SourceUnavailable"}
    moment = CUT + timedelta(hours=2, minutes=20)
    with mock.patch.object(tick, "ask_for_letter", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(LETTER), "")) as model, \
            mock.patch.object(tick, "send_mail", side_effect=[None, "receipt-test"]) as mail:
        assert quiet(lambda: daily.maybe_send(moment))["action"] == "fail"
        with outbound.Ledger() as ledger:
            entry = ledger.thread("portfolio")
            assert entry["daily_cleanup_pending"] == pending
            assert not outbound.event_delivered(entry, f"daily:{DAY}")
        result = quiet(lambda: daily.maybe_send(moment))
    assert result["action"] == "send"
    assert mail.call_count == 2
    with outbound.Ledger() as ledger:
        entry = ledger.thread("portfolio")
        if change == "none":
            model.assert_not_called()
            assert not result.get("partial")
            assert "Индекс готов." in mail.call_args.args[1]
            assert "daily_cleanup_pending" not in entry
        else:
            assert model.call_count == 2 and result["partial"]
            assert all("raw_message" not in send.kwargs for send in mail.call_args_list)
            attempts = [json.loads(line) for line in ledger.journal_path.read_text().splitlines()]
            assert [row["code"] for row in attempts
                    if row.get("event_id") == f"daily:{DAY}" and row.get("code") == "CleanupChanged"] == [
                "CleanupChanged", "CleanupChanged"]
            assert entry["daily_cleanup_pending"] == pending
            assert result["daily_edition"]["plans"] == [PLAN]


def test_full_edition_falls_back_when_cleanup_changes_during_the_last_attempt(home):
    moment = CUT + timedelta(hours=2)
    current_time = [moment]
    pending = {"closed": [{"what": "Индекс", "why": "Собран"}], "ask": [], "contradictions": []}

    def compose(packet, day, **options):
        assert packet["pending_cleanup"] == {"items": daily.EMPTY_CLEANUP, "at": None}
        with outbound.Ledger() as ledger:
            ledger.thread("portfolio").update(daily_cleanup_pending=pending,
                                              daily_cleanup_pending_at=moment.isoformat())
        current_time[0] += timedelta(minutes=15)
        return composed(gap=False)

    with contextlib.ExitStack() as stack:
        for patch in composing(composed(gap=False))[:-1]:
            stack.enter_context(patch)
        stack.enter_context(mock.patch.object(daily, "compose", side_effect=compose))
        stack.enter_context(mock.patch.object(daily, "tick_clock", return_value=lambda: current_time[0]))
        model = stack.enter_context(mock.patch.object(tick, "ask_for_letter", return_value=subprocess.CompletedProcess(
            [], 0, json.dumps(LETTER), "")))
        mail = stack.enter_context(mock.patch.object(tick, "send_mail", return_value="receipt-test"))
        result = quiet(lambda: daily.maybe_send(moment))
    assert result["action"] == "send" and result.get("partial") is True
    model.assert_called_once()
    mail.assert_called_once()
    assert mail.call_args.args[1] == LETTER["body"]
    with outbound.Ledger() as ledger:
        assert ledger.thread("portfolio")["daily_cleanup_pending"] == pending
        refusals = [json.loads(line) for line in ledger.journal_path.read_text().splitlines()]
    assert any(row.get("code") == "CleanupChanged" and row.get("delivered") is None for row in refusals)


def test_undated_result_is_marked_in_the_attachment():
    data = {"outcomes": [], "plans": [], "activity_assessments": [{"results": [
        {"id": "1/1", "takeaway": "Письмо Саше ушло", "undated": "нет даты Gmail"},
        {"id": "2/1", "takeaway": "Стопы проверены", "at": "2026-12-22T07:00:00+03:00"}]}],
        "rows": [{"product": "max", "work": "Почта", "outcome_ids": [], "plan_indexes": [],
                  "result_ids": ["1/1", "2/1"]}]}
    [row] = data["rows"]
    assert daily.standup_letter.row_facts(data, row)[1] == "Письмо Саше ушло (время не подтверждено); Стопы проверены"


def test_partial_edition_carries_the_day_traces_without_the_model(home):
    commits = [{"repository": "/r", "product": "max", "commits": [{"sha": "abc", "at": "x", "subject": "Fix"}]}]
    tasks = [{"id": "7", "title": "Стопы", "status": "done"}]
    with mock.patch.object(daily, "repository_commits", return_value=commits) as read_commits, \
            mock.patch.object(daily, "changed_tasks", return_value=tasks), \
            mock.patch.object(tick, "ask_for_letter", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(LETTER, ensure_ascii=False), "")) as model, \
            mock.patch.object(tick, "send_mail", return_value="gmail-22"):
        quiet(lambda: daily.maybe_send(CUT + timedelta(hours=2, minutes=20)))
    assert read_commits.call_args.args == (PREVIOUS_END, CUT)
    facts = json.loads(model.call_args.args[0].split("\n\n", 1)[1])
    traces = facts["следы_суток_без_сверки"]
    assert traces["коммиты"] == commits and traces["изменившиеся_задачи"] == tasks


def test_partial_edition_gets_the_owners_exclusions_the_full_one_reads(home):
    # The full composer reads each product's «Не делаем» in its snapshots; the
    # partial one wrote the day's traces without them and repeated what the
    # owner keeps out of the standup (23.12.2026).
    memory = daily.product_memory
    path = memory.start_product("robot")
    text = path.read_text(encoding="utf-8")
    rule = "- Оперативка без подробностей сделок робота."
    memory.replace_snapshot("robot", text.replace("## Не делаем\n", "## Не делаем\n" + rule + "\n"),
                            daily.hashlib.sha256(path.read_bytes()).hexdigest())
    with mock.patch.object(tick, "ask_for_letter", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(LETTER, ensure_ascii=False), "")) as model, \
            mock.patch.object(tick, "send_mail", return_value="gmail-22"):
        quiet(lambda: daily.maybe_send(CUT + timedelta(hours=2, minutes=20)))
    request = model.call_args.args[0]
    facts = json.loads(request.split("\n\n", 1)[1])
    assert rule in facts["не_делаем_по_продуктам"]["robot"]
    assert "не_делаем_по_продуктам" in request.split("\n\n", 1)[0]
    assert "«Не делаем»" in daily.prompt({}, "2026-12-22")
    # The owner's rule that trades stay in the robot's report reaches both composers.
    assert daily.TRADES_STAY_OUT in request.split("\n\n", 1)[0]
    assert daily.TRADES_STAY_OUT in daily.prompt({}, "2026-12-22")
