#!/usr/bin/env python3
"""Compose and deliver one human-readable morning product standup."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from email import policy
from email.message import EmailMessage
from pathlib import Path
from time import monotonic
from typing import Callable
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import outbound  # noqa: E402
import product_memory  # noqa: E402
import startup_context  # noqa: E402
import regular_jobs  # noqa: E402
import standup_activity  # noqa: E402
import standup_letter  # noqa: E402
from standup_letter import render_html, render_plain  # noqa: E402,F401

HOME = Path(__file__).resolve().parents[1]
ROUTER = HOME / "scripts" / "claude_product_owner.py"
LOCAL_ZONE = ZoneInfo(os.environ.get("PRODUCT_OWNER_TIMEZONE", "Europe/Amsterdam"))
# The owner reads the standup by Moscow time and asked for it by 10:30 by the
# letter's own time. Collection starts at 08:00; that instant is also the end of
# the day's window for every attempt of that date, and the window starts where
# the last complete edition ended, so neither a retry nor a partial edition
# loses hours (19.12.2026 lost 14:20–18:40 to a window that moved with the retry).
DAY_ZONE = ZoneInfo("Europe/Moscow")
COLLECT_AT = time(8, 0)
DEADLINE = time(10, 30)
# Kept free before the deadline for the partial edition: one letter from the
# model (thread_tick.LETTER_TIMEOUT is 600 s) and the send.
PARTIAL_RESERVE = timedelta(minutes=12)
# A full composition is not started with less time than this before the reserve.
MIN_COMPOSE = timedelta(minutes=10)
# systemd stops a tick after TimeoutStartSec=1900 (the installed
# product-thread@.service; 16.12.2026 lost a whole attempt that way). The
# standup's model calls end within this budget; the next tick, 20 minutes
# later, retries, and the partial edition still fits in the tick that writes it.
# Measured on 22.12.2026: sources took 1.4 minutes before the model, the letter
# and the rest of the tick 17 s after it; the letter by direction needs 20-23
# minutes of model time, so 200 s stay free below the systemd limit.
TICK_BUDGET = timedelta(seconds=1700)
# product-thread@.timer starts a tick every 20 minutes.
TICK_INTERVAL = timedelta(minutes=20)
TICK_LIMIT = timedelta(seconds=1840)
MODEL_TIMEOUT = 1800
MAX_COMPOSITION_BYTES = 16 * 1024 * 1024
# The backlog changes of the window go to the model inline up to this size; a
# longer diff is named by address and the model reads it itself.
MAX_BACKLOG_CHANGES = 30_000
# Questions of earlier editions the backlog cleanup must not ask again.
ASKED_BEFORE_EDITIONS = 14
# The backlog cleanup is its own model pass on a tick after the letter has gone,
# so it never delays the letter (23.5 minutes in one pass on 22.12.2026). A day
# gives it this many attempts; what it finds goes in the next letter.
CLEANUP_ATTEMPTS = 3
EMPTY_CLEANUP = {"closed": [], "ask": [], "contradictions": []}
# The owner's standing rule for both the full and the partial edition (his
# answer of 17.12.2026, recorded among the product's decisions): the standup is
# about work; the trades themselves reach him in the robot's own report. The
# partial composer saw task statuses verbatim and repeated a trade (23.12.2026).
TRADES_STAY_OUT = ("Оперативка — о работах, а не о сделках: позиции, объёмы, цены, цели, стопы, "
                   "суммы сделок и прибыль торгового робота не пиши ни в теле, ни во вложении — владелец "
                   "получает их в отчёте робота. Результат работы робота называй словами: что проверено, "
                   "что изменилось, что мешает.")
JOB_NEWS_GUIDANCE = (
    "Для темы и текста про регулярную работу сохраняй дату запуска, известный исход и "
    "неопределённость. Время с последнего отказа не равно длительности простоя. "
    "Серию повторных отказов описывай только по подтверждённым запускам. "
    "Отказ проверки копий сам по себе не доказывает потерю кода."
)
SCHEDULED_STEPS = (
    "Во всём тексте для владельца, включая тему и вложение, пиши о назначенных шагах так, "
    "чтобы фраза была верна и до, и после назначенного времени. Назови, что и на когда "
    "назначено по источникам, сохрани причину и условия. Подтверждённый итог назови явно; "
    "если итог неизвестен, скажи, что известно на момент среза. Истечение срока само по себе "
    "не подтверждает ни исход, ни перенос. Новый срок называй только по подтверждённой "
    "договорённости. Сроки из плана программа отметит по часам отправки."
)


def now() -> datetime:
    return datetime.now(timezone.utc)


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """The fixed end of the day's window (and first attempt) and the letter deadline."""
    return (datetime.combine(day, COLLECT_AT, DAY_ZONE).astimezone(timezone.utc),
            datetime.combine(day, DEADLINE, DAY_ZONE).astimezone(timezone.utc))


def edition_day(edition: dict) -> date | None:
    try:
        return date.fromisoformat(str(edition.get("event_id", "")).split(":")[1])
    except (IndexError, ValueError):
        return None


def window_start(day: date, cut: datetime) -> datetime:
    """Where the last complete edition before this date stopped reading.

    A partial edition carries the start it could not cover, so the next
    complete edition reads from there.
    """
    with outbound.Ledger() as ledger:
        editions = ledger.thread("portfolio").get("daily_editions", [])
    for edition in reversed(editions):
        known = edition_day(edition)
        if known is not None and known >= day:
            continue  # a correction of this same date
        composition = edition.get("composition") or {}
        bound = ((composition.get("activity_window") or {}).get("end")
                 or composition.get("uncovered_since"))
        if bound:
            start = standup_activity.instant(bound)
            if start < cut:
                return start
        break
    return cut - timedelta(hours=24)


def carried_tasks(day: date, cut: datetime) -> dict[str, str]:
    """Tasks the last edition before this date could not reconcile.

    Each comes back with the start of the window it was first missed in. A
    complete edition that still cannot reconcile it names it again and keeps that
    start (`carried`); a partial edition carries it on, so none is dropped unseen.
    """
    with outbound.Ledger() as ledger:
        editions = ledger.thread("portfolio").get("daily_editions", [])
    for edition in reversed(editions):
        known = edition_day(edition)
        if known is not None and known >= day:
            continue
        composition = edition.get("composition") or {}
        result = dict(composition.get("carried") or {})
        since = (composition.get("activity_window") or {}).get("start")
        for key in composition.get("insufficient") or []:
            if since:
                result[str(key)] = min(result.get(str(key), since), since,
                                       key=standup_activity.instant)
        return result
    return {}


def backlog_directory() -> Path:
    """The per-product backlog files (skill `backlog`); a copy for a dry run."""
    told = os.environ.get("PRODUCT_OWNER_BACKLOG_DIR")
    return Path(told) if told else product_memory.tasks_repo() / "backlog"


def backlog_packet(start: datetime, end: datetime) -> dict:
    """Where the backlog is, what changed in it during the window and what was asked before.

    The model reads the files and closes entries itself through the skill
    `backlog`; the standup only shows it the changes and its earlier questions.
    """
    directory = backlog_directory()
    files = sorted(path.name for path in directory.glob("*.md")) if directory.is_dir() else []
    argv = ["git", "-C", str(directory), "log", "-p", "--no-merges", f"--since={start.isoformat()}",
            f"--until={end.isoformat()}", "--format=%h %cI %s", "--", "."]
    try:
        run = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
        changes = run.stdout if run.returncode == 0 else f"git log не прочитан: {run.stderr.strip()[-200:]}"
    except (OSError, subprocess.TimeoutExpired) as error:
        changes = f"git log не прочитан: {type(error).__name__}"
    if len(changes) > MAX_BACKLOG_CHANGES:
        changes = {"source": " ".join(argv), "chars": len(changes), "read_before_decision": True}
    with outbound.Ledger() as ledger:
        editions = ledger.thread("portfolio").get("daily_editions", [])[-ASKED_BEFORE_EDITIONS:]
    asked = [{"edition": edition.get("event_id"), **row} for edition in editions
             for row in ((edition.get("composition") or {}).get("cleanup") or {}).get("ask", [])]
    return {"directory": str(directory), "files": files, "changes": changes, "asked_before": asked}


def cleanup_snapshot(entry: dict) -> dict:
    items = entry.get("daily_cleanup_pending") or EMPTY_CLEANUP
    last = entry.get("daily_cleanup") or {}
    at = entry.get("daily_cleanup_pending_at") or (last.get("at") if last.get("done") else None)
    return {"items": items, "at": (standup_activity.instant(at).astimezone(DAY_ZONE).isoformat()
                                  if at and any(items.values()) else None)}


def source_packet(moment: datetime, *, snapshot: Path | None = None,
                  start: datetime | None = None, carried: dict[str, str] | None = None) -> dict:
    value = startup_context.packet()
    with outbound.Ledger() as ledger:
        recent = [letter for entry in ledger.data.get("threads", {}).values()
                  for letter in outbound.already_said(entry)]
    recent = sorted(recent, key=lambda item: item["at"])[-12:]
    plan = value.pop("portfolio_plan")
    if not value["contract"].get("plan_available", True):
        plan = ""
    result = {"plan": plan,
              "snapshots": value.pop("product_snapshots"),
              "threads": value.pop("thread_states"), **value,
              "wake_health": wake_health(),
              "regular_jobs": regular_jobs.collect(moment),
              "daily_activity": standup_activity.collect(moment, str(DAY_ZONE), snapshot=snapshot,
                                                         start=start, carried=carried),
              "directions": product_memory.directions(),
              "backlog_changes": backlog_packet(start or moment - timedelta(hours=24), moment)["changes"],
              "recent_letters": startup_context.fit(
                  recent, startup_context.reference(recent, str(outbound.LEDGER)),
                  20_000, "daily recent letters")}
    startup_context.require_size(startup_context.render(result),
                                 startup_context.MAX_PACKET_CHARS, "daily packet")
    return result


def wake_health() -> list[dict]:
    """Read the same state a tick writes; no second registry or notifications."""
    import thread_tick
    result = []
    for name, config in product_memory.installation().get("threads", {}).items():
        path = thread_tick.STATE_DIR / f"{name}.json"
        try:
            failure = json.loads(path.read_text()).get("wake_failure")
        except FileNotFoundError:
            continue
        if failure:
            result.append({"product": config.get("title", name),
                           "today": "Восстановить фоновую проверку",
                           "state": "Пробуждение не состоялось",
                           "blocker": failure["reason"], "source": str(path)})
    startup_context.require_size(startup_context.render(result), 20_000, "wake health")
    return result


def mechanically_empty(packet: dict) -> bool:
    plan = packet["plan"]
    return not ((plan.strip() if isinstance(plan, str) else plan)
                or any(value.strip() if isinstance(value, str) else value
                       for value in packet["snapshots"].values())
                or packet.get("daily_activity", {}).get("candidates")
                or packet.get("regular_jobs") or packet.get("wake_health") or packet.get("active_goals") or any(
        any(report.get(key) for key in report if key not in {"thread", "title"})
        for report in packet["threads"].values()))


def previous_editions(legacy_path: Path | None = None) -> list[dict]:
    """Read bounded successful editions; migration is explicit, never prose parsing."""
    with outbound.Ledger() as ledger:
        entry = ledger.thread("portfolio")
        editions = entry.get("daily_editions", [])
        letters = [x for x in entry.get("letters", []) if x.get("kind") == "daily"]
    if not letters:
        if entry.get("delivered_events") and any(x.get("kind") == "daily" for x in entry["delivered_events"].values()):
            raise ValueError("Последнее письмо отсутствует в ограниченном журнале квитанций")
        return []
    latest = letters[-1]
    if editions and editions[-1]["event_id"] == latest["event_id"]:
        return editions
    if legacy_path is None:
        raise ValueError("Последний выпуск старого формата требует --previous-plan с полным письмом и разбором плана")
    extraction = json.loads(legacy_path.read_text(encoding="utf-8"))
    if extraction.get("source_message_id") != latest.get("message_id"):
        raise ValueError("Разбор старого плана относится к другому выпуску")
    body_path = Path(extraction["source_path"])
    body = standup_activity.source_text(body_path, standup_activity.read_source(body_path))
    legacy_text = body.replace("\r\n", "\n").replace("\r", "\n")
    plans = extraction.get("items")
    if not body.strip() or not isinstance(plans, list) or not all(
            isinstance(row, dict) and all(isinstance(row.get(k), str) and row[k].strip()
                                         for k in ("id", "product", "action", "source_text"))
            and row["source_text"] in legacy_text for row in plans):
        raise ValueError("Нужен сохранённый разбор с точными строками полного письма")
    if len({row["id"] for row in plans}) != len(plans):
        raise ValueError("Повторный id прежнего плана")
    if not legacy_text.strip().startswith(latest.get("excerpt", "")):
        raise ValueError("Исходное письмо отличается от квитанции")
    return [{**latest, "body": body, "body_path": str(body_path), "plans": plans}]


def edition_context(editions: list[dict], *, snapshot: Path) -> list[dict]:
    """Keep promises inline and address the exact previous bodies in the source snapshot."""
    projected = []
    for index, edition in enumerate(editions):
        value = dict(edition)
        origin = f"{outbound.LEDGER}#/threads/portfolio/daily_editions/{index}"
        legacy_path = value.pop("body_path", None)
        if "body" not in value:
            raise standup_activity.SourceUnavailable("Отсутствует полный текст предыдущего выпуска")
        for field in ("body", "html"):
            if field not in value:  # Older editions may have only plain text.
                continue
            body = value.pop(field)
            if not isinstance(body, str) or not body.strip():
                raise standup_activity.SourceUnavailable("Повреждено тело предыдущего выпуска")
            source = legacy_path if field == "body" and legacy_path else f"{origin}/{field}"
            value[field + "_source"] = standup_activity.inventory_source(
                Path(source), body.encode("utf-8"), snapshot=snapshot)
        if "composition" in edition:
            value["composition_source"] = startup_context.reference(
                value.pop("composition"), f"{origin}/composition",
                read_before_decision=False, historical=True)
        projected.append(value)
    return projected


def verify_edition_sources(editions: list[dict], *, snapshot: Path | None,
                           reads: list[dict] | None = None) -> None:
    sources = {}
    for edition in editions:
        for field in ("body_source", "html_source"):
            if field in edition:
                ref = edition[field]
                sources[ref["source"]] = ref
    if sources and snapshot is None:
        raise standup_activity.SourceUnavailable("Требуется снимок предыдущего выпуска")
    quotes = {}
    if reads is not None:
        if not isinstance(reads, list) or not all(
                isinstance(row, dict) and isinstance(row.get("source"), str)
                and isinstance(row.get("quote"), str) and row["quote"].strip()
                and len(row["quote"]) <= 2000 for row in reads):
            raise ValueError("Нужны точные цитаты предыдущих выпусков")
        quotes = {row["source"]: row["quote"] for row in reads}
        if len(quotes) != len(reads) or quotes.keys() != sources.keys():
            raise ValueError("Нужна одна цитата каждого полного тела предыдущих выпусков")
    for source, ref in sources.items():
        try:
            body = standup_activity.read_inventory_source(
                Path(source), ref["bytes"], ref["sha256"], snapshot=snapshot)
        except startup_context.InputLimitError as error:
            raise standup_activity.SourceUnavailable(str(error)) from error
        if quotes and quotes[source] not in body:
            raise ValueError("Цитата предыдущего выпуска не совпадает с исходным телом")



def validate_plans(plans) -> None:
    keys = {"product", "action", "result", "deadline"}
    if not isinstance(plans, list) or not all(
            isinstance(row, dict) and all(isinstance(row.get(k), str) and row[k].strip()
                                         for k in keys) for row in plans):
        raise ValueError("Каждый шаг требует действие, результат и срок")


def validate_composition(data: dict, editions: list[dict], activity: dict | None = None,
                         *, snapshot: Path | None = None, directions: list[dict] | None = None) -> None:
    validate_plans(data["plans"])
    previous = editions[-1].get("plans", []) if editions else []
    ids = [row["id"] for row in previous]
    outcomes = data["outcomes"]
    if sorted(row["id"] for row in outcomes) != sorted(ids):
        raise ValueError("Итоги должны покрывать каждый прежний пункт ровно один раз")
    for row in outcomes:
        if row["status"] not in {"получилось", "частично", "перенесено", "снято"} or not row["detail"].strip():
            raise ValueError("Нужен конкретный итог прежнего пункта")
        if row["status"] == "перенесено" and not all(
                isinstance(row.get(k), str) and row[k].strip() for k in ("deadline", "approach")):
            raise ValueError("Перенос требует срок и другой путь")
    if data.get("quiet"):
        keys = ("product", "action", "result", "deadline")
        if [tuple(p.get(k) for k in keys) for p in data["plans"]] != [tuple(p.get(k) for k in keys) for p in previous]:
            raise ValueError("Тихий день должен сохранять прежний план без новых шагов")
    for row in data["plans"]:
        if not data.get("quiet") and any((row["action"].strip().casefold(), row["result"].strip().casefold()) ==
               (old["action"].strip().casefold(), old.get("result", row["result"]).strip().casefold()) for old in previous):
            raise ValueError("Повтор плана требует другого подхода или вопроса владельцу")
    if activity is not None:
        standup_activity.validate(data, activity, snapshot=snapshot)
    validate_letter(data, directions or [], activity)


def prompt(packet: dict, local_date: str, *, snapshot: Path | None = None,
           packet_path: Path | None = None) -> str:
    snapshot_option = f" --snapshot {json.dumps(str(snapshot), ensure_ascii=False)}" if snapshot is not None else ""
    workspace = ""
    if packet_path is not None:
        packet_arg = json.dumps(str(packet_path), ensure_ascii=False)
        workspace = f"""
Пакет этой попытки сохранён по адресу {packet_arg}. Если в нём есть daily_activity, команда
python3 scripts/standup_activity.py{snapshot_option} --packet {packet_arg}
выдаёт полную опись, проверив и соединив все страницы. Сохрани этот вывод в файл
и выбирай из него целые записи нужными группами, включая конец описи. Та же
команда с повторяемым --source-id ID читает обычные зафиксированные тексты по
идентификаторам каталога. Если у источника есть parts, прочитай каждую часть
от 1 до длины parts этой же командой с одним --source-id ID и --part НОМЕР.
Для длинного вывода направь ответ в рабочий файл и дочитай text целиком
небольшими фрагментами, включая конец каждой части. Опись parts содержит
только адресные данные. Для цитат из частей сохраняй исходный source из ответа,
а соседние text идут подряд без разделителя. Прочитанные части одного id
используй во всех связанных оценках.
Сначала записывай сверенные оценки группами в файл ответа, чтобы после сжатия
вернуться с первой несверенной группы. Структурные проверки выполняет команда
python3 scripts/daily_standup.py{snapshot_option} --check-response {packet_arg} ФАЙЛ_ОТВЕТА
Она проверяет черновик по тем же правилам, что при приёмке, и ничего не отправляет.
Исправь указанную ошибку в черновике. Для этого не нужно читать код проверок.
"""
    return f"""Составь оперативку на {local_date}: письмо по направлениям. Верни только JSON:
{{"intro":"коротко о предшественнике", "headline":"главное событие для темы",
"previous_edition_reads":[{{"source":"адрес полного тела прежнего выпуска","quote":"его точная короткая цитата"}}],
"outcomes":[{{"id":"прежний id","status":"получилось|частично|перенесено|снято",
"detail":"краткий итог","deadline":"при переносе — когда","due_at":null,"approach":"другой путь"}}],
"plans":[{{"product":"предмет работы без внутренних номеров","action":"действие","result":"результат","deadline":"срок","due_at":null}}],
"directions":[{{"key":"ключ направления","state":"broken|waiting_owner|stalled|in_progress|done",
"status":"одна-две фразы: что верхнеуровнево происходит в направлении",
"progress":{{"done":0,"total":0,"counts":"что считается","source":"адрес перечня шагов"}}}}],
"new_directions":[{{"key":"латиница-через-дефис","title":"имя для владельца","basis":"по каким связям выделено"}}],
"rows":[{{"work":"предмет работы без внутренних номеров","direction":"ключ направления",
"priority":"asked|breakage|other",
"origin":{{"kind":"owner_request|product_breakage|product_proposal|followup|unknown","recorded":false,"basis":"откуда видно"}},
"state":"broken|waiting_owner|stalled|in_progress|done","attention":true,
"line":"фраза для письма: что произошло и что это значит",
"progress":{{"done":0,"total":0,"counts":"что считается","source":"адрес перечня шагов"}},
"outcome_ids":["связанные прежние обещания"],"plan_indexes":[0],
"thread":"ключ из daily_activity.threads",
"task_ids":["id задач этих результатов"],"result_ids":["id подтверждённых исходов"],
"outcome_in_results":{{"id совпавшего прежнего обещания":"id видимого вывода этой строки"}}}}],
"activity_assessments":[{{"id":"id кандидата ИЛИ его observations из daily_activity","disposition":"result|no_change|outside_scope|insufficient",
"reason":"что установлено по фактам",
"evidence":[{{"source":"точный адрес из sources основания","quote":"дословный фрагмент первичного источника"}}],
"results":[{{"id":"id основания/порядковый номер","at":"ISO8601 с зоной",
"finding":"внутренний вывод по действию и результату","evidence_indexes":[0],
"takeaway":"краткий вывод о действии и итоге"}}]}}],
"questions":[{{"question":"выбор","recommendation":"совет без вводного «Рекомендую» (его ставит программа)","tradeoff":"цена","task_ids":["задачи, которых касается"]}}],
"actions":[{{"text":"что владельцу нужно сделать самому","task_ids":[]}}],
"decided":[{{"text":"что ты решил и делаешь сам — одна фраза","task_ids":[]}}],
"deviations":[{{"text":"что случилось, что это значит, что делаешь","rows":[0]}}],
"removed":[],"quiet":false,
"cleanup_review":{{"closed":[],"ask":[],"contradictions":[]}},
"gap":"строка пробела при insufficient, иначе пусто"}}
Порядок письма: нужно от владельца (questions, actions), решил сам (decided), по направлениям
(у каждого состояние, фраза status и работы), отклонения и уборка бэклога.
pending_cleanup содержит итог отдельной уборки, а at — время последней уборки.
Сверь каждую запись с текущим планом и более поздними подтверждёнными фактами, которые
используешь для строк письма. Для каждого массива items верни в cleanup_review столько же
записей в том же порядке. У каждой записи поля index (позиция исходной записи в её
массиве, начиная с нуля) и text. В closed напиши, что закрыла уборка и что известно
сейчас, особенно при частичном изменении или новом результате. В contradictions напиши,
в чём тогда было расхождение и действует ли оно сейчас. Исторический факт сохраняй один раз,
с актуальными оговорками. Если закрытие и противоречие относятся к одной записи, назови в
закрытии действие и его итог, а в противоречии — исходное расхождение, не повторяя итог.
Если новых подтверждений нет, обозначь, на какой момент известен факт.
Для ask добавь к index и text поле resolved.
resolved=true только когда решение подтверждено и вопрос больше не нужен; в text кратко
назови это решение. Иначе сохрани выбор и уточни остающуюся часть вопроса. Активный вопрос
уборки показывается в её блоке, не повторяй его в questions или actions.
Уборка уже состоялась: её результат сверяй, а бэклог и план не редактируй.
backlog_changes — правки бэклога за сутки: материал строк, не повод
править бэклог. Письмо читают с телефона: все работы суток программа положит во вложение, по вкладке на направление, а в
теле оставит у направления только открытые работы, которые владелец просил, поломки и
достойное внимания; сделанное тело считает числом, названия — во вложении. Значимое сделанное
назови во фразе status направления. Массивы могут быть пустыми.
Для каждого нового обещания plans и перенесённого outcomes дай deadline словами и
due_at как ISO 8601 с явным часовым поясом, если источник задаёт определимый момент.
Сохраняй исходный срок и назови дату явно, если она известна. Для условного срока без даты
или срока с недостаточной точностью дай due_at=null и передай условие или известную часть в deadline. Не выводи час или новый срок
из времени сборки. Тихий выпуск сохраняет прежний срок, включая уже записанный due_at.
{SCHEDULED_STEPS}
Направления. Перечень — directions источника: ключ и имя хранит продакт, и по нему письмо
группируется изо дня в день одинаково. Отнеси каждую строку rows к существующему направлению
по явной связи (цель, проект задачи, родительская задача, строка плана), а не по похожему
слову. Новое направление предлагай в new_directions, только если работа не относится ни к
одному существующему: оно сохранится в перечне. Пока перечень пуст, выведи его из данных:
направление — продукт или крупная программа, о которых владелец думает отдельно; столько,
сколько он удержит в голове, а мелочь — к ближайшему по связи. В directions ответа — по одной
записи на каждое направление, у которого есть строки; state — по его строкам. Фраза status —
общее положение направления; событие, вынесенное в отклонения, она не пересказывает.
Приоритет строки. asked — владелец сам попросил. Если у кандидата daily_activity есть origin
(поле шапки задачи, его ставит создатель задачи), возьми kind оттуда и поставь recorded=true:
owner_request — это asked, product_breakage — breakage. Без поля выведи происхождение из
дословных входов задачи (Inputs, user-verbatim.json, ответ владельца в письме), поставь
recorded=false и назови основание в basis; не установить — kind unknown. Работа, которую
продакт начал сам ради цели владельца, — не asked. breakage — поломка работающего сервиса,
данных или регулярной работы, найденная продактом или его проверками, и её починка. other —
остальное: улучшения, предложенные продактом, хвосты прежних задач. attention: у asked и
breakage всегда true; у other true, только если работа актуальна, реально движется за сутки
и влияет на то, что владелец получает или решает.
Состояние: done — сделано и проверено; in_progress — идёт; stalled — стоит или ждёт события;
waiting_owner — ждёт ответа или действия владельца из questions или actions;
broken — сломано и ещё не починено.
progress «сколько из скольки» — только там, где есть настоящий перечень шагов: родительская
задача с перечнем дочерних, серия задач одной цели, перечень этапов в постановке. Посчитай
по первичным записям, назови в counts, что считается, в source — адрес перечня. Где перечня
нет — progress опусти; знаменатель и проценты не выдумывай.
Вопросы. Прежде чем вынести вопрос, проверь его по разделу «Как принимать решения» в
AGENTS.md: мог бы владелец ответить иначе? Если из фактов, цели, ограничений и прежних
решений следует один разумный вариант, это decided, а не вопрос; ручное действие владельца —
actions. Решение одно во всём письме: работа и направление, по которым ты решил сам, не стоят
waiting_owner, а отклонение не говорит, что ждёт его решения. Прежний неотвеченный вопрос
допустим; не придумывай вопросы.
Отклонения (deviations) — обязательные новости required_job_news (все) и только те другие
отклонения от обычного хода, что важны владельцу сейчас. Если отклонение — то же событие, что
строка rows, укажи её индекс в rows: письмо покажет событие один раз.
Каждый прежний id получает один outcomes. Каждый неснятый итог привяжи один раз
в rows.outcome_ids, каждый шаг — в rows.plan_indexes.
У строки без подтверждённых исходов опусти thread, task_ids и result_ids.
outcome_in_results опусти, если совпадений нет.
daily_activity перечисляет кандидатов. Если candidates и source_catalog.directories
заданы объектами pages, восстанови их командой чтения пакета, если она дана.
Иначе открой каждую страницу через ту же команду --source ниже:
text каждой страницы — полный JSON-массив. Соедини массивы по порядку отдельно для
candidates и source_catalog.directories. Для больших страниц перенаправь JSON-ответ
команды в рабочий файл и разбери его локально; вывод инструмента может его обрезать.
Сверь все записи, включая события и observations, и прочитай названные в них
первичные источники. При недоступной странице остановись и сообщи об ошибке.
Для каждого кандидата открой полные findings/verification
при наличии и датированные основания. В product_records адреса свежих материалов
продакта заданы как directory/files. Читай проверки, установку и доставку, в том числе
без прогона и квитанции task_news. Свежесть даёт повод читать.
Дай по одной оценке кандидату и каждому observations.id. Это действующие и закрытые цели,
датированные события их журнала, прямые решения проверок и квитанции проверки,
установки и доставки. В checks указаны время и checkpoint. Один первичный адрес
оценивается один раз. В решении проверки отдельно установи дату действия и вывод.
Дата записи решения сама по себе не датирует более раннее действие.
При дополнении файла квитанция привязана к адресу с #bytes=0,длина. Для этой
проверки цитируй именно подтверждённый префикс. Полный адрес открывает отдельное
основание с последующими дополнениями. Уточни время и границы каждого вывода
по его материалу. Один и тот же вывод в нескольких версиях учитывай как повтор.
Новый итог отрази с его собственной датой и областью применимости.
sources и primary_source — id в source_catalog, адрес directory/name.
Открывай зафиксированные байты описи:
python3 scripts/standup_activity.py{snapshot_option} --source 'точный адрес' BYTES SHA256
Подставь bytes и sha256 из описи. Повторяй --source небольшой группой без
обрезки вывода. Цитируй text из JSON-строки ответа с исходным адресом, включая #bytes=смещение,длина.
Процитируй findings/verification кандидата и все sources каждого observations.
Другие источники нужны для недостающих дат и итогов. Ссылку в record.src разреши
по контексту оригинала. Прежнюю версию цели читай адресно в goal_history_root/observations.history.
Сверь хронологию: более раннее основание не заменяет позднее.
Цитируй кратчайшие достаточные фрагменты до2000 знаков. Каждую цитату запиши
один раз в evidence оценки. evidence_indexes — её индексы с нуля в этом списке.
Если для датировки или результата
нужно открыть первичное основание по ссылке из отчёта внутри той же задачи,
читай адресно (md/json/jsonl/txt), добавь в evidence source/quote и sha256 полных
прочитанных байтов. Копии репозиториев, test-runtime, .runner и транскрипты детей
не читать. Ошибка чтения обязательного основания означает insufficient.
Не делай вывод
о работе по названию, status, дате создания, mtime, правке плана, пустому шаблону,
рутинной отметке или прежнему неизменному ожиданию. Выбор по смыслу — твоя работа
по полному контексту. Учитывай все направления установки; исключённые не возвращай.
Явная проектная связь и первичные источники важнее похожего названия.
Сначала выдели из прочитанных первичных материалов все самостоятельные выводы
о датированных действиях и результатах. Один отчёт может содержать несколько.
Запиши каждый в results со своим id основания/номер, временем, finding и ссылками на
датировку и конкретный вывод. result требует непустой results, даже если
каждый найденный исход повторяется. У остальных dispositions results:[].
Для каждого результата нужно датированное действие И его конкретный итог в общем окне
daily_activity.window (начало открыто, конец включён; это сутки выпуска от конца
прошлого полного выпуска до 08:00 МСК, не дата создания); у кандидата с
window_start окно начинается с window_start.
Отрицательный опыт, частичный результат, проверка/установка продакта, доставка,
давняя или дочерняя задача, остановка после работы и работа без прогона тоже могут
дать результат. Событие прогона само по себе этого не доказывает. at — точное время
действия по источнику. Процитируй датировку и результат.
Если точного времени нет, используй адресную JSON-справку из product_records
кандидата, когда она подтверждает принадлежность именно этого действия суткам.
Прочитай её целиком. В справке task связывает дело, after_or_at и by — доказанные
границы действия с часовыми поясами, result — вывод, sources — адреса и SHA256
первичных отчётов. Сверь по контексту, к какому действию относится каждая граница,
и прочитай совпадающий по SHA256 первичный отчёт. Интервал должен целиком входить
в окно: начало окна строго раньше after_or_at, by может совпасть с концом окна.
Укажи вместо at: "interval": {{"after_or_at":0,"by":1,"result":2}}. Это три разных
индекса дословных цитат одной справки, каждая включает полное значение поля.
Добавь их и цитату связанного первичного отчёта в evidence_indexes того же результата.
Для справки в evidence укажи source, quote и sha256 полных прочитанных байтов.
Границы описывают лишь подтверждённый промежуток. Если время действия неизвестно,
интервал нельзя доказать внутри окна и следующее окно этого не изменит, но действие
и итог по источникам видны и прежде владельцу не названы, это всё же result:
вместо at и interval укажи "undated":"почему время не подтверждается".
Программа допишет к его takeaway «(время не подтверждено)», с пробелом это 24 знака из 90.
Для доставки Gmail по подтверждённому в отчёте задачи идентификатору открой
её локальную квитанцию: python3 scripts/standup_activity.py --gmail-receipt TASK PROOF BYTES SHA256 MESSAGE_ID
(TASK — каталог задачи, PROOF — её первичный отчёт, BYTES и SHA256 — его точные
прочитанные байты). Для PROOF из описи используй тот же флаг --snapshot,
если он указан в команде --source. Для PROOF с parts или #bytes= добавь --packet
с адресом пакета и используй BYTES и SHA256 целого источника.
В evidence_indexes результата укажи цитату отчёта с идентификатором,
в gmail_receipt скопируй receipt из ответа команды,
в at — её at. Команда берёт время отправки из исходного заголовка Gmail Date.
Время проверки относится к отдельному действию. Если команда не подтвердила
исходный Date и повтор этого не изменит, это undated, если отправка видна по отчёту;
если источник просто не ответил — insufficient.
Не бери дату из локальной записи или номера.
no_change требует подтверждённое отсутствие результата за окно;
outside_scope — принадлежность исключённой области.
insufficient — только временная причина: источник не ответил или не дочитан,
и повтор сборки может это исправить. Неполноту нельзя выдавать за тишину. Пока до
срока есть время, программа повторит сборку; на последней попытке работа не входит
в итоги, а в gap одной строкой до 300 знаков назови, по каким работам сверка не
сложилась и что это меняет; программа добавит, что они вернутся в следующую
оперативку. Без insufficient gap пуст. Постоянная причина — не insufficient.
Кандидат с window_start прошёл прежнюю оперативку пробелом: его окно начинается там.
Сверяй его так же, как остальные; если его источник снова не ответил — это снова
insufficient, и в gap назови его как перенесённый повторно; программа допишет, с
какого времени он не сверен.
Потом сравни отдельные исходы с первичным текстом. Если два источника подтверждают
одно и то же действие, вывод и существенные оговорки, свяжи с обзором один исход.
У второго в results укажи duplicate_of с id именно этого результата и
same_outcome с коротким объяснением, какой вывод совпал. Совпадение работы или темы
не закрывает другие наблюдения, замеры, проверки или установку. При частичном
пересечении свяжи только совпавшее, сохрани остальные отдельные выводы. Перед
выдачей сверь каждый пропуск с прочитанным первичным текстом: что именно уже
показано, что осталось существенным, и чем обоснованы no_change и outside_scope.
Свяжи каждый результат без duplicate_of ровно с одной строкой через result_ids.
task_ids — точно задачи этих результатов. Для каждого неповторяющегося вывода
выбери одно поле в results. takeaway — короткий готовый текст для владельца
об изменении и существенной остановке или оговорке. stage_of — id вывода с
takeaway в той же строке, если исход лишь этап того же дела и не добавляет
самостоятельного ответа. У дубля оставь только duplicate_of и same_outcome
для описания связи. Ссылка stage_of не заменяет отдельный вывод о другом вопросе.
Проверь отдельность по finding и цитатам. Отличай опыт от внедрения, подготовку
от запуска, задержку данных от нуля и ожидание от сделанного. Детали оставь
в finding и evidence. Если вывод относится к промежуточному состоянию, обозначь
время или этап. takeaway не содержит внутренних номеров, путей и служебных деталей.
Во вложении под фразой line строки программа соединит takeaway по порядку result_ids
через «; »: итог, указанный в outcome_in_results, пойдёт в «Из плана», остальные — в
«Сверх плана». line пишешь ты: одна фраза до 200 знаков для владельца — что произошло
и что это значит, без номеров задач, путей и хешей; оговорку договаривай.
Отдельного summary нет. Дела одной задачи могут занять разные строки. Краткие
связанные выводы могут стоять в одной строке, если поле укладывается в 90 знаков.
Сопоставь работу с прежним обещанием и следующим шагом по смыслу. В «Из плана»
добавляются исходы связанных обещаний из outcomes со знаками ✓, ◐, →.
Если весь существенный итог обещания, включая срок и подход при переносе,
уже выражен в одном takeaway этой строки, укажи эту пару в outcome_in_results.
Иначе оставь итог обещания отдельным текстом в outcomes. При нехватке места
раздели строки. Снятое с ✗ отдельно.
Завершённое, остановленное и внеплановое оставь строкой с итогом. Если продолжения
нет, plan_indexes пуст; не придумывай действие или срок.
Все поля итогов и шагов в одну строку до 90 знаков. Новые шаги — только существенные.
Число строк с результатом без будущего шага зависит от сделанных дел.
Одно событие не повторяй в отклонениях и строках: свяжи их через deviations.rows.
Число plans означает только назначенные на момент среза шаги, не число работ за сутки. quiet запрещён
при наличии result.
План называет действие, результат и срок; второй день без продвижения требует
другого подхода или вопроса. Один изменённый срок другим подходом не считается.
Снятие объясни; ожидания не превращай в ежедневное действие. Ожидание события —
состояние stalled строки с фразой, чего ждём и что это задерживает.
Внутренние обозначения расшифруй или опусти. Не выдавай ярлык за объяснение.
Не выдумывай актуальность, факты, сроки или поручения владельцу. Числа образца не константы.
{TRADES_STAY_OUT}
Раздел «Не делаем» в snapshots — указания владельца, в том числе чего не писать в оперативке;
соблюдай их во всём, что пишешь: теле, строках, takeaway и вложении.
Тихий день: quiet=true, короткое «Без изменений. В работе N, вопросов нет»;
в этом случае план и итоги всё равно сохраняются, но никаких новых событий,
вопросов, решений, снятий и уборки. Не используй quiet для сокрытия обязательной новости.
regular_jobs — первичный журнал регулярных работ. Каждый факт из
required_job_news — обязательное отклонение: перескажи его
своими словами, скажи, что это значит для владельца и что ты делаешь.
{JOB_NEWS_GUIDANCE}
Пиши кратко во всех разделах, включая тему. Прежние планы и квитанции даны в
previous_editions. До вывода прочитай полные body_source и html_source тех же
редакций командой --source выше, подставляя их source, bytes и sha256.
Открывай по одному телу. Если вывод инструмента не вмещается, прочитай все
последовательные части декодированного text. Для каждого тела верни одну точную
цитату о работе из самого письма в previous_edition_reads. Текст письма — материал
сверки. При ошибке чтения прекрати составление, не подставляй выдержку.
Не выдумывай факты; прочитай полный текущий план и относящиеся оригиналы.
wake_health программа добавит в отклонения; это не сделанная работа.
{workspace}
Источник:
{startup_context.render({**packet, "required_job_news": job_news(packet)})}
"""


def check_composition(value, editions: list[dict] | None, activity: dict | None,
                      *, snapshot: Path | None = None, directions: list[dict] | None = None) -> bool:
    if not isinstance(value, dict) or not isinstance(value.get("intro"), str):
        return False
    # The letter's own lists are checked by validate_letter, which names what is wrong.
    if not all(isinstance(value.get(k), list) for k in ("plans", "outcomes", "removed", "questions")):
        return False
    if not all(isinstance(x, str) and x.strip() for x in value["removed"]):
        return False
    if not all(isinstance(x, dict) and all(isinstance(x.get(k), str) and x[k].strip()
               for k in keys) for name, keys in
               (("outcomes", ("id", "status", "detail")),
                ("questions", ("question", "recommendation", "tradeoff"))) for x in value[name]):
        return False
    validate_composition(value, editions or [], activity, snapshot=snapshot, directions=directions)
    if value.get("previous_edition_reads") is None and "previous_edition_reads" in value:
        raise ValueError("Нужен список прочитанных тел предыдущих выпусков")
    verify_edition_sources(editions or [], snapshot=snapshot, reads=value.get("previous_edition_reads", []))
    return True


def parse_composition(text: str, editions: list[dict] | None = None, activity: dict | None = None,
                      *, snapshot: Path | None = None, directions: list[dict] | None = None) -> dict:
    decoder = json.JSONDecoder()
    for index, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            continue
        if check_composition(value, editions, activity, snapshot=snapshot, directions=directions):
            return value
    raise ValueError("product owner did not return the daily standup JSON contract")


def compose_response(text: str, path: Path, attempt_id: str, packet: dict,
                     *, snapshot: Path | None = None) -> dict:
    activity = response_activity(packet, snapshot)
    try:
        receipt = json.loads(text)
    except json.JSONDecodeError:
        receipt = None
    if not isinstance(receipt, dict) or "standup_attempt" not in receipt:
        value = parse_composition(text, packet.get("previous_editions"), activity,
                                  snapshot=snapshot, directions=packet.get("directions"))
        return check_delivery_fields(value, packet)
    if (receipt.keys() != {"standup_attempt", "sha256"} or receipt["standup_attempt"] != attempt_id
            or not isinstance(receipt["sha256"], str)):
        raise ValueError("Квитанция ответа не принадлежит этой попытке оперативки")
    return file_composition(path, packet, activity, snapshot=snapshot, expected_sha=receipt["sha256"])


def response_activity(packet: dict, snapshot: Path | None) -> dict | None:
    context = packet.get("daily_activity")
    return standup_activity.read_activity(context, snapshot) if context is not None else None


def file_composition(path: Path, packet: dict, activity: dict | None, *, snapshot: Path | None = None,
                     expected_sha: str | None = None) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Ответ оперативки требует собственный обычный файл")
            raw = handle.read(MAX_COMPOSITION_BYTES + 1)
    except OSError as error:
        raise ValueError("Недоступен полный файл ответа этой попытки оперативки") from error
    if len(raw) > MAX_COMPOSITION_BYTES:
        raise ValueError(f"Ответ оперативки больше {MAX_COMPOSITION_BYTES} байт")
    if expected_sha is not None and hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ValueError("SHA256 полного ответа оперативки не совпадает с квитанцией")
    value = json.loads(raw.decode("utf-8"))
    if not check_composition(value, packet.get("previous_editions"), activity,
                             snapshot=snapshot, directions=packet.get("directions")):
        raise ValueError("Полный файл ответа не содержит контракт оперативки")
    return check_delivery_fields(value, packet)


def check_delivery_fields(value: dict, packet: dict) -> dict:
    basis = packet.get("pending_cleanup")
    if basis is None:  # Callers reading a previously composed answer.
        return value
    items = basis["items"]
    review = value.get("cleanup_review", EMPTY_CLEANUP)
    if not isinstance(review, dict) or review.keys() != items.keys():
        raise ValueError("Сверка уборки требует closed, ask и contradictions")
    for key, rows in review.items():
        if not isinstance(rows, list) or len(rows) != len(items[key]):
            raise ValueError(f"Сверка уборки должна покрыть все записи {key} по порядку")
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] != index:
                raise ValueError(f"В сверке уборки {key} требуется исходная позиция index={index}")
            if key == "ask" and type(row.get("resolved")) is not bool:
                raise ValueError("Для вопроса уборки нужен признак resolved")
            bounded(row.get("text"), 300)

    prior = (packet.get("previous_editions") or [{}])[-1].get("plans", [])
    timed = value["plans"] + [row for row in value["outcomes"] if row["status"] == "перенесено"]
    for row in timed:
        if "due_at" not in row:
            raise ValueError("Каждый срок требует due_at: ISO 8601 с часовым поясом или null")
        if row["due_at"] is not None:
            standup_activity.instant(row["due_at"])
    if value["quiet"] and any(old.get("due_at") is not None
            and (new["due_at"] is None
                 or standup_activity.instant(new["due_at"]) != standup_activity.instant(old["due_at"]))
            for old, new in zip(prior, value["plans"])):
        raise ValueError("Тихий выпуск сохраняет точное время прежнего срока")
    return value


def composition_request(request: str, path: Path) -> tuple[str, str]:
    attempt_id = hashlib.sha256(f"{path}\0{request}".encode()).hexdigest()
    receipt = json.dumps({"standup_attempt": attempt_id, "sha256": "<SHA256 файла>"}, ensure_ascii=False)
    handoff = (
        "Короткий ответ верни полным JSON сразу. Если он велик, запиши весь JSON UTF-8 "
        f"в {json.dumps(str(path), ensure_ascii=False)} (до {MAX_COMPOSITION_BYTES} байт). "
        "Допиши все поля, закрой файл, вычисли SHA256 полных байтов. В обычном ответе верни "
        f"строго {receipt}, подставив вычисленный SHA256. Простая ссылка не принимается.\n\n"
    )
    return attempt_id, startup_context.checked_prompt(handoff + request)


def tick_clock(moment: datetime) -> Callable[[], datetime]:
    """The tick's moment plus the time spent since, for every deadline check."""
    began = monotonic()
    return lambda: moment + timedelta(seconds=monotonic() - began)


def model_timeout(until: datetime | None, clock: Callable[[], datetime] = now) -> float:
    """Never let one model call run past the time kept for the partial edition."""
    if until is None:
        return MODEL_TIMEOUT
    left = (until - clock()).total_seconds()
    if left < 60:
        raise subprocess.TimeoutExpired("daily standup", 0)
    return min(MODEL_TIMEOUT, left)


def correction_request(original: Path, previous: Path, error: Exception) -> str:
    """Fix the answer this attempt already wrote instead of composing it again.

    A rebuild from scratch takes as long as the first pass (20-25 minutes on
    23.12.2026) and never fit in what was left of the tick; the model then
    started over on the next tick. The rejected answer stays on disk and only
    the named defect is corrected.
    """
    return ("Исправь JSON утренней оперативки. Исходное задание, пакет и команда проверки "
            f"сохранены в {json.dumps(str(original), ensure_ascii=False)}. "
            "Открой нужные для исправления части. Твой ответ уже составлен и лежит в "
            f"{json.dumps(str(previous), ensure_ascii=False)}. Программа его отклонила: {error}\n"
            "Не составляй письмо заново и не перечитывай источники ради уже готового: исправь в этом "
            "ответе только названное (при необходимости дочитай то, что нужно для исправления), "
            "остальное оставь как есть, и верни исправленный ответ полностью, как сказано выше.")


def compose(packet: dict, local_date: str, *, snapshot: Path | None = None,
            until: datetime | None = None, clock: Callable[[], datetime] = now) -> dict:
    with tempfile.TemporaryDirectory(prefix="daily-standup-") as directory:
        workspace = Path(directory)
        packet_path = workspace / "packet.json"
        packet_path.write_text(startup_context.render(packet), encoding="utf-8")
        request = prompt(packet, local_date, snapshot=snapshot, packet_path=packet_path)
        original = workspace / "request.txt"
        original.write_text(request, encoding="utf-8")
        for attempt in range(2):
            path = workspace / f"response-{attempt}.json"
            attempt_id, model_input = composition_request(request, path)
            result = subprocess.run(
                [str(ROUTER), "--entry", "print"], input=model_input, text=True,
                capture_output=True, cwd=HOME, env={**os.environ, "IS_SANDBOX": "1"},
                timeout=model_timeout(until, clock), check=False)
            if result.returncode != 0:
                import thread_tick
                raise RuntimeError(thread_tick.engine_failure(result, "daily"))
            try:
                data = compose_response(result.stdout or "", path, attempt_id, packet, snapshot=snapshot)
                # compose_response already ran validate_composition with the
                # day's activity; a second pass without it rejected recorded origins.
                check_job_news(data, packet)
                return data
            except standup_activity.SourceUnavailable:
                # Rewriting the answer cannot restore the verified source bytes.
                raise
            except (ValueError, KeyError, TypeError) as error:
                if attempt:
                    raise
                previous = path
                if not path.is_file():
                    # The answer came inline; keep it where the correction can read it.
                    previous = Path(directory) / "rejected-answer.txt"
                    previous.write_text(result.stdout or "", encoding="utf-8")
                request = correction_request(original, previous, error)
    raise AssertionError("unreachable")


def job_news(packet: dict) -> list[str]:
    """Regular-job failures the owner must hear about, as facts for the model.

    Until 21.12.2026 the door pasted these facts into the headline itself, and
    the owner read lines such as «Копия кода 88: состояние неизвестно, журнал
    недоступен» that nobody had explained. Now the composer gets them and says
    in its own words what they mean; the door only checks they were not hidden.
    """
    editions = packet.get("previous_editions", [])
    previous_at = editions[-1].get("at") if editions else None
    return regular_jobs.required_news(packet.get("regular_jobs", []), previous_at)


def check_job_news(data: dict, packet: dict) -> None:
    if job_news(packet) and (data["quiet"] or not data["deviations"]):
        raise ValueError("Сбой регулярной работы из required_job_news — обязательное "
                         "отклонение; тихий выпуск его скрывает")


LIST_FIELDS = ("plans", "outcomes", "removed", "questions", "actions", "decided", "deviations",
               "rows", "directions", "new_directions")
ORIGIN_PRIORITY = {"owner_request": "asked", "product_breakage": "breakage"}


def bounded(text, limit: int) -> None:
    if not isinstance(text, str) or not text.strip() or len(text) > limit or text != "".join(text.splitlines()):
        raise ValueError(f"Короткое поле пусто, длиннее {limit} знаков или не в одну строку: {str(text)[:90]}")


def check_progress(progress) -> None:
    """«N из M» only over a named list of steps; no list, no number."""
    if progress is None:
        return
    if (not isinstance(progress, dict) or type(progress.get("done")) is not int
            or type(progress.get("total")) is not int or not 0 <= progress["done"] <= progress["total"]
            or progress["total"] < 1):
        raise ValueError("«Сколько из скольки» требует целые done ≤ total и total ≥ 1")
    bounded(progress.get("counts"), 120)
    bounded(progress.get("source"), 300)


def task_ids(value) -> set[str]:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ValueError("task_ids — список номеров задач строками")
    return set(value)


def validate_letter(data: dict, stored_directions: list[dict], activity: dict | None) -> None:
    """The letter's own structure: directions, priorities, states, decisions and cleanup.

    Meaning is the model's; this checks only what the letter would otherwise
    contradict: a direction outside the stored list, a recorded origin read
    differently, a decided question still shown as waiting for the owner, a
    deviation pointing at no work, a promise or a step shown twice or never.
    """
    for key in LIST_FIELDS:
        if not isinstance(data.get(key), list):
            raise ValueError(f"Нужен список {key}")
    if type(data.get("quiet")) is not bool:
        raise ValueError("Нужен признак тихого дня")
    for key in ("intro", "headline"):
        if data.get(key) or key == "headline":
            bounded(data.get(key), 150)
    if data.get("gap"):
        bounded(data["gap"], 300)
    for question in data["questions"]:
        for key in ("question", "recommendation", "tradeoff"):
            bounded(question.get(key), 300)
        task_ids(question.get("task_ids", []))
    decided = set()
    for row in data["actions"] + data["decided"]:
        bounded(row.get("text") if isinstance(row, dict) else None, 300)
    for row in data["decided"]:
        decided |= task_ids(row.get("task_ids", []))
    stored = {row["key"]: row["title"] for row in stored_directions}
    new = {}
    for row in data["new_directions"]:
        if (not isinstance(row, dict) or not isinstance(row.get("key"), str)
                or not product_memory.DIRECTION_KEY.fullmatch(row["key"]) or row["key"] in stored
                or row["key"] in new):
            raise ValueError("Новое направление требует новый ключ латиницей через дефис")
        bounded(row.get("title"), 60)
        bounded(row.get("basis"), 300)
        new[row["key"]] = row["title"]
    known = {**stored, **new}
    origins = {candidate["id"]: candidate["origin"]["kind"]
               for candidate in (activity or {}).get("candidates", [])
               if candidate.get("origin")}
    expected = [row["id"] for row in data["outcomes"] if row["status"] != "снято"]
    actual, indexes, used = [], [], {}
    for row in data["rows"]:
        if not isinstance(row, dict) or not isinstance(row.get("outcome_ids"), list) \
                or not isinstance(row.get("plan_indexes"), list):
            raise ValueError("Строка требует связи с итогами и планом")
        result_ids = row.get("result_ids", [])
        if not isinstance(result_ids, list):
            raise ValueError("Нужен список подтверждённых результатов строки")
        if not (result_ids or row["outcome_ids"] or row["plan_indexes"]):
            raise ValueError("Пустая строка работы")
        if not result_ids and any(key in row for key in ("summary", "thread", "task_ids", "outcome_in_results")):
            raise ValueError("Связь с задачами требует подтверждённые результаты строки")
        bounded(row.get("work"), 90)
        bounded(row.get("line"), 200)
        if row.get("direction") not in known:
            raise ValueError(f"Строка относится к направлению вне перечня: {row.get('direction')}")
        if row.get("priority") not in standup_letter.PRIORITIES:
            raise ValueError("Приоритет строки: asked, breakage или other")
        if row.get("state") not in standup_letter.STATES:
            raise ValueError("Состояние строки: broken, waiting_owner, stalled, in_progress или done")
        if type(row.get("attention")) is not bool or (row["priority"] != "other" and not row["attention"]):
            raise ValueError("attention — да или нет; у asked и breakage всегда да")
        origin = row.get("origin")
        if (not isinstance(origin, dict) or origin.get("kind") not in standup_letter.ORIGINS
                or type(origin.get("recorded")) is not bool):
            raise ValueError("Строка требует происхождение: kind и recorded")
        bounded(origin.get("basis"), 300)
        mine = task_ids(row.get("task_ids", []))
        recorded = {origins[key] for key in mine if key in origins}
        if recorded:
            if not origin["recorded"] or origin["kind"] not in recorded:
                raise ValueError("Происхождение записано в шапке задачи; строка должна взять его оттуда")
            if origin["kind"] in ORIGIN_PRIORITY and row["priority"] != ORIGIN_PRIORITY[origin["kind"]]:
                raise ValueError("Записанное происхождение задаёт приоритет строки")
        elif origin["recorded"]:
            raise ValueError("Записью считается только поле origin в шапке задачи")
        if mine & decided and row["state"] == "waiting_owner":
            raise ValueError("Работа, по которой продакт решил сам, не ждёт владельца")
        check_progress(row.get("progress"))
        used.setdefault(row["direction"], []).append(row["state"])
        actual += row["outcome_ids"]
        indexes += row["plan_indexes"]
    if sorted(actual) != sorted(expected) or any(type(x) is not int for x in indexes) \
            or sorted(indexes) != list(range(len(data["plans"]))):
        raise ValueError("Каждый итог и новый шаг должны быть видимы ровно один раз")
    for row in data["rows"]:
        for value in standup_letter.row_facts(data, row):
            if value:
                bounded(value, 90)
    if set(new) - set(used):
        raise ValueError("Новое направление без работ не заводится")
    reported = [row.get("key") for row in data["directions"] if isinstance(row, dict)]
    if sorted(reported) != sorted(used):
        raise ValueError("Нужна ровно одна запись directions на каждое направление со строками")
    for row in data["directions"]:
        if row.get("state") not in standup_letter.STATES:
            raise ValueError("Состояние направления: broken, waiting_owner, stalled, in_progress или done")
        if row["state"] not in used[row["key"]]:
            raise ValueError("Состояние направления берётся из его строк")
        bounded(row.get("status"), 300)
        check_progress(row.get("progress"))
    for deviation in data["deviations"]:
        bounded(deviation.get("text") if isinstance(deviation, dict) else None, 400)
        linked = deviation.get("rows", [])
        if (not isinstance(linked, list) or len(set(linked)) != len(linked)
                or any(type(x) is not int or not 0 <= x < len(data["rows"]) for x in linked)):
            raise ValueError("Отклонение ссылается на строки rows по индексу")
    if data["quiet"] and (data["questions"] or data["actions"] or data["decided"] or data["deviations"]
                          or standup_letter.removed_rows(data)
                          or any(x["status"] != "перенесено" for x in data["outcomes"])):
        raise ValueError("Тихий день содержит события")


def validate_cleanup(cleanup) -> dict:
    if not isinstance(cleanup, dict) or set(cleanup) != {"closed", "ask", "contradictions"} \
            or not all(isinstance(value, list) for value in cleanup.values()):
        raise ValueError("Уборка бэклога: closed, ask и contradictions")
    for key, fields in (("closed", ("what", "why")), ("ask", ("what", "question")),
                        ("contradictions", ("what",))):
        for row in cleanup[key]:
            for field in fields:
                bounded(row.get(field) if isinstance(row, dict) else None, 300)
    if any(type(row.get("already_recorded")) is not bool for row in cleanup["contradictions"]):
        raise ValueError("Противоречие требует already_recorded")
    return cleanup


def cleanup_prompt(packet: dict) -> str:
    return f"""Уборка бэклога после утренней оперативки. Верни только JSON:
{{"closed":[{{"what":"что закрыл","why":"сделано или потеряло актуальность — почему","product":"файл бэклога"}}],
"ask":[{{"what":"что","question":"вопрос владельцу","product":"файл бэклога"}}],
"contradictions":[{{"what":"что с чем расходится","already_recorded":false}}]}}
Бэклог — файлы backlog.directory (по одному на продукт, навык backlog), его изменения
с начала суток оперативки — backlog.changes. Что сделано и в каком состоянии работы, — в
edition: письмо, которое ушло владельцу сегодня (строки по направлениям, решения, вопросы).
Сверь очередь, паузы и ожидания бэклога и плана (plan: now, next, paused, contradictions) с
этими фактами: что сделано, но не закрыто; что потеряло актуальность; что противоречит другой
строке или фактам. Где владелец не ответил бы иначе (раздел «Как принимать решения» в
AGENTS.md), закрой сам по навыку backlog: правка файла, коммит «Backlog <продукт>: …» и push,
и назови в closed. Закрытое этой уборкой в прежней попытке (видно в backlog.changes) не
закрывай второй раз, а назови в closed. Где нужен его выбор (его пауза, запрет, продуктовое
решение), — ask с вопросом; вопрос из backlog.asked_before не задавай повторно. Противоречие —
в contradictions, already_recorded=true, если оно уже есть в plan. Только настоящие находки с
основанием; не нашёл — пустые массивы. Пиши по-русски, без внутренних номеров, до 300 знаков.
{TRADES_STAY_OUT}
Источник:
{startup_context.render(packet)}
"""


def parse_cleanup(text: str) -> dict:
    decoder = json.JSONDecoder()
    for index, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and set(value) == set(EMPTY_CLEANUP):
            return validate_cleanup(value)
    raise ValueError("уборка бэклога не вернула closed, ask и contradictions")


def maybe_cleanup(moment: datetime, clock: Callable[[], datetime]) -> dict | None:
    """The backlog cleanup of a day whose letter has gone; its result waits for the next letter."""
    day = moment.astimezone(DAY_ZONE).date()
    with outbound.Ledger() as ledger:
        thread = ledger.thread("portfolio")
        state = thread.get("daily_cleanup") or {}
        editions = thread.get("daily_editions", [])
        waiting = thread.get("daily_cleanup_pending") or EMPTY_CLEANUP
    if state.get("day") == day.isoformat() and (state.get("done") or state.get("attempts", 0) >= CLEANUP_ATTEMPTS):
        return None
    if not editions or edition_day(editions[-1]) != day:
        return None
    composition = editions[-1].get("composition") or {}
    start = (composition.get("activity_window") or {}).get("start")
    start = datetime.fromisoformat(start) if start else moment - timedelta(hours=24)
    backlog = backlog_packet(start, moment)
    backlog["asked_before"] += [{"edition": "следующее письмо", **row} for row in waiting["ask"]]
    packet = {"backlog": backlog, "plan": product_memory.plan_text(product_memory.current_plan()),
              "edition": {key: composition.get(key) for key in
                          ("directions", "rows", "questions", "actions", "decided", "deviations")}}
    attempts = (state.get("attempts", 0) if state.get("day") == day.isoformat() else 0) + 1
    try:
        result = subprocess.run(
            [str(ROUTER), "--entry", "print"], input=startup_context.checked_prompt(cleanup_prompt(packet)),
            text=True, capture_output=True, cwd=HOME, env={**os.environ, "IS_SANDBOX": "1"},
            timeout=model_timeout(moment + TICK_BUDGET, clock), check=False)
        if result.returncode != 0:
            import thread_tick
            raise RuntimeError(thread_tick.engine_failure(result, "daily"))
        found = parse_cleanup(result.stdout or "")
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired,
            startup_context.InputLimitError, product_memory.ContentError) as error:
        print(f"[daily cleanup] попытка {attempts}: {type(error).__name__}: {error}", file=sys.stderr)
        with outbound.Ledger() as ledger:
            ledger.thread("portfolio")["daily_cleanup"] = {"day": day.isoformat(), "attempts": attempts,
                                                          "at": moment.isoformat(), "error": type(error).__name__}
        return None
    with outbound.Ledger() as ledger:
        thread = ledger.thread("portfolio")
        pending = thread.get("daily_cleanup_pending") or {key: [] for key in EMPTY_CLEANUP}
        thread["daily_cleanup_pending"] = {key: pending[key] + found[key] for key in EMPTY_CLEANUP}
        if any(found.values()):
            thread["daily_cleanup_pending_at"] = clock().isoformat()
        thread["daily_cleanup"] = {"day": day.isoformat(), "attempts": attempts, "done": True,
                                   "at": moment.isoformat()}
    return found


def place_directions(data: dict, stored: list[dict]) -> None:
    """Titles for every direction of the letter and the stored ones that did not move."""
    titles = {row["key"]: row["title"] for row in stored}
    titles.update({row["key"]: row["title"].strip() for row in data["new_directions"]})
    moved = {row["direction"] for row in data["rows"]}
    data["direction_titles"] = titles
    data["idle_directions"] = [title for key, title in titles.items() if key not in moved]


def gap_line(data: dict) -> str:
    """Work the edition could not reconcile; it returns in the next edition."""
    if not isinstance(data.get("gap"), str) or not data["gap"].strip():
        return ""
    line = f"Не сверено: {data['gap'].strip()}"
    again = [standup_activity.instant(since) for key, since in (data.get("carried") or {}).items()
             if key in {str(task) for task in data.get("insufficient") or []}]
    if again:
        count = len(again)
        noun = ("работа" if count % 10 == 1 and count % 100 != 11 else
                "работы" if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14 else "работ")
        line += (f" Повторно, не сверены с {min(again).astimezone(DAY_ZONE):%d.%m %H:%M} МСК:"
                 f" {count} {noun}.")
    return line + " Вернётся в следующую оперативку."


def window_text(data: dict) -> str:
    window = data.get("activity_window")
    if not window:
        return ""
    zone = ZoneInfo(window["timezone"])
    start, end = (standup_activity.instant(window[key]).astimezone(zone) for key in ("start", "end"))
    return f"Сутки: {start:%d.%m %H:%M} — {end:%d.%m %H:%M} {end:%Z}."


def raw_message(to: str, subject: str, plain: str, html: str,
                attachment: tuple[str, str] | None = None) -> bytes:
    """Plain and HTML alternatives, and the day's works as one HTML file attached."""
    message = EmailMessage(policy=policy.default.clone(refold_source="none"))
    message["To"] = to
    message["Subject"] = subject
    message.set_content(plain)
    message.add_alternative(html, subtype="html")
    if attachment:
        name, content = attachment
        message.make_mixed()
        message.add_attachment(content, subtype="html", charset="utf-8", filename=name)
    return message.as_bytes()


def sent_today(moment: datetime) -> bool:
    with outbound.Ledger() as ledger:
        last = outbound.last_of_kind(ledger.thread("portfolio"), "daily")
    return bool(last and last.astimezone(DAY_ZONE).date() == moment.astimezone(DAY_ZONE).date())


def maybe_send(moment: datetime | None = None, force: bool = False,
               previous: dict | None = None, legacy_path: Path | None = None) -> dict:
    moment = moment or now()
    clock = tick_clock(moment)
    local = moment.astimezone(DAY_ZONE)
    day = local.date()
    cut, deadline = day_bounds(day)
    compose_until = deadline - PARTIAL_RESERVE
    # The CLI and process timer share the same current outcome. A standalone
    # forced attempt has no direction snapshot, but must still wake process.
    with outbound.Ledger() as ledger:
        latest = ledger.thread("portfolio").get("daily_standup")
    previous = latest if latest is not None else previous
    pending = previous if previous and previous.get("action") == "fail" else None
    if not force and moment < cut:
        if pending:
            return {**pending, "deferred": True}
        return {"action": "skip", "reason": "before the 08:00 Moscow collection"}
    event_id = f"daily:{day.isoformat()}"
    if sent_today(moment):
        if not force:
            if pending:
                return {**pending, "deferred": True}
            found = maybe_cleanup(moment, clock)
            if found is not None:
                print(f"[daily cleanup] закрыто {len(found['closed'])}, вопросов {len(found['ask'])}, "
                      f"противоречий {len(found['contradictions'])}", file=sys.stderr)
            return {"action": "skip", "reason": "daily standup already sent today",
                    "daily_delivered": True}
        # Explicit correction of a legacy refusal receipt (or an intentionally
        # corrected edition). One fixed identity per date, never a random retry.
        event_id += ":correction"
        with outbound.Ledger() as ledger:
            if outbound.event_delivered_anywhere(ledger.data, event_id):
                return {"action": "skip", "reason": "daily correction already sent today",
                        "daily_delivered": True}
    import thread_tick
    if not (thread_tick.MAIL_TO and thread_tick.MAIL_SCRIPT.is_file()
            and thread_tick.MAIL_PYTHON.is_file()):
        return record_failure(moment, "delivery",
                              "почтовая дверь недоступна — оперативка не собиралась")
    start = window_start(day, cut) if moment >= cut else None
    carried = carried_tasks(day, cut)
    if not force and clock() >= compose_until - MIN_COMPOSE:
        # No time left for a full composition: the available part goes now.
        return send_held_or_partial(moment, day, event_id, start, pending, carried, clock=clock)
    stage = "sources"
    try:
        with tempfile.TemporaryDirectory(prefix="daily-standup-sources-") as directory:
            snapshot = Path(directory)
            # A forced run before 08:00 reads up to its own moment.
            packet = source_packet(cut if start else moment, snapshot=snapshot, start=start,
                                   carried=carried)
            packet["previous_editions"] = edition_context(previous_editions(legacy_path), snapshot=snapshot)
            with outbound.Ledger() as ledger:
                packet["pending_cleanup"] = cleanup_snapshot(ledger.thread("portfolio"))
            verify_edition_sources(packet["previous_editions"], snapshot=snapshot)
            if (mechanically_empty(packet) and not any(packet["pending_cleanup"]["items"].values())
                    and not any(x.get("plans") for x in packet["previous_editions"][-1:])):
                if pending:
                    return {**pending, "deferred": True}
                return {"action": "skip", "reason": "all mechanical sources are empty"}
            startup_context.require_size(startup_context.render(packet), startup_context.MAX_PACKET_CHARS, "daily packet")
            stage = "composition"
            data = compose(packet, day.isoformat(), snapshot=snapshot, clock=clock,
                           until=None if force else min(compose_until, moment + TICK_BUDGET))
            if packet.get("daily_activity") is not None:
                data["activity_window"] = packet["daily_activity"]["window"]
            place_directions(data, packet.get("directions") or [])
            data["cleanup"] = packet["pending_cleanup"]["items"]
            data["cleanup_at"] = packet["pending_cleanup"]["at"]
            if any(data["cleanup"].values()):
                data["quiet"] = False
            labels = {x["id"]: x["product"] for x in
                      (packet["previous_editions"][-1]["plans"] if packet["previous_editions"] else [])}
            for row in data["outcomes"]:
                row["label"] = labels[row["id"]]
            for index, row in enumerate(data["plans"], 1):
                row["id"] = f"{event_id}:{index}"
    except (startup_context.InputLimitError, product_memory.ContentError,
            RuntimeError, ValueError, KeyError, TypeError, OSError, ImportError, subprocess.TimeoutExpired) as error:
        print(f"[daily {stage}] {type(error).__name__}: {error}", file=sys.stderr)
        reason = str(error) if isinstance(error, (startup_context.InputLimitError, RuntimeError)) else (
            "Не удалось прочитать источники; подробности — в журнале службы."
            if stage == "sources" or isinstance(error, standup_activity.SourceUnavailable) else
            "Время сборки вышло к сроку." if isinstance(error, subprocess.TimeoutExpired) else
            "Модель не вернула готовую оперативку; подробности — в журнале службы.")
        failure = record_failure(moment, stage, reason, code=type(error).__name__)
        # Before the deadline the next tick tries again and nothing is mailed:
        # the letter «Восстановить сборку оперативки» is gone (owner, 21.12.2026).
        # When no full attempt fits any more, the available part goes instead.
        if (force or clock() < compose_until - MIN_COMPOSE
                or clock() + timedelta(seconds=thread_tick.LETTER_TIMEOUT) > moment + TICK_LIMIT):
            return failure
        return send_held_or_partial(moment, day, event_id, start, failure, carried, clock=clock)
    if packet.get("wake_health"):
        # Persistent failures are a deviation, never completed work.
        data["deviations"].append({"text": "Фоновые проверки не проснулись; жду их восстановления.",
                                   "rows": []})
    data["gap_line"] = gap_line(data)
    data["window_text"] = window_text(data)
    subject = f"Оперативка {local:%d.%m} — {data['headline']}"
    if data["questions"]:
        subject += f" — вопросы к вам ({len(data['questions'])})"
    edition = {"event_id": event_id, "subject": subject, "new_directions": data["new_directions"],
               "daily_edition": {"composition": data, "plans": data["plans"],
                                 "previous_event_id": (packet["previous_editions"][-1]["event_id"]
                                                       if packet["previous_editions"] else None)}}
    if (data.get("insufficient") and not force
            and clock() + TICK_INTERVAL + (clock() - moment) <= compose_until):
        # A temporary cause and time for another full attempt: retry instead of
        # mailing the gap. The edition is held, so if the retry cannot finish,
        # this one goes with its gap line rather than a partial edition.
        with outbound.Ledger() as ledger:
            ledger.thread("portfolio")["daily_held"] = edition
        return record_failure(moment, "composition",
                              "Временная причина: не сверены работы " + ", ".join(data["insufficient"])
                              + "; повтор до срока", code="TemporaryGap")
    delivery = deliver_edition(moment, edition, clock=clock)
    if (delivery.get("code") == "CleanupChanged" and not force and clock() >= compose_until - MIN_COMPOSE
            and clock() + timedelta(seconds=thread_tick.LETTER_TIMEOUT) <= moment + TICK_LIMIT):
        return send_partial(moment, day, event_id, start, delivery, carried, clock=clock)
    return delivery


def deliver_edition(moment: datetime, edition: dict, *, clock: Callable[[], datetime] | None = None) -> dict:
    import thread_tick
    clock = clock or tick_clock(moment)

    def prepare(entry: dict, _body: str):
        saved = edition["daily_edition"]
        data = saved["composition"]
        basis = cleanup_snapshot(entry)
        if basis != {"items": data["cleanup"], "at": data.get("cleanup_at")}:
            return None
        if any(data["cleanup"].values()) and "cleanup_review" not in data:
            return None  # An edition held before cleanup reconciliation was introduced.
        at = clock()
        day = edition_day(edition)
        plain, html = render_plain(data, at=at), render_html(data, at=at)
        attachment = (f"operativka-{day.isoformat()}.html",
                      standup_letter.render_attachment(data, f"{day:%d.%m.%Y}", at=at))
        return plain, raw_message(thread_tick.MAIL_TO, edition["subject"], plain, html, attachment), {
            **saved, "body": plain, "html": html,
        }

    delivery = thread_tick.deliver(
        "portfolio", "daily", edition["subject"], "", moment, prepare_daily=prepare,
        event_id=edition["event_id"], daily_edition=edition["daily_edition"])
    if delivery.get("action") == "fail":
        return record_failure(moment, "delivery", delivery["reason"], code=delivery.get("code"))
    if delivery.get("action") != "send":
        return delivery
    if edition.get("new_directions"):
        # Kept once the letter that introduced them has gone, so tomorrow groups the same way.
        try:
            product_memory.add_directions(edition["new_directions"])
        except product_memory.ContentError as error:
            print(f"[daily] новые направления не сохранены: {error}", file=sys.stderr)
    with outbound.Ledger() as ledger:
        thread = ledger.thread("portfolio")
        thread["daily_standup"] = delivery
        thread.pop("daily_held", None)
    return delivery


def send_held_or_partial(moment: datetime, day: date, event_id: str, start: datetime | None,
                         failure: dict | None, carried: dict[str, str],
                         *, clock: Callable[[], datetime]) -> dict:
    """At the deadline: the edition held for a temporary gap, else the partial one."""
    with outbound.Ledger() as ledger:
        held = ledger.thread("portfolio").get("daily_held")
    if held and held.get("event_id") == event_id:
        delivery = deliver_edition(moment, held, clock=clock)
        if delivery.get("code") != "CleanupChanged":
            return delivery
        failure = delivery
    return send_partial(moment, day, event_id, start, failure, carried, clock=clock)


def owner_exclusions() -> dict[str, str]:
    """Each product's «Не делаем», verbatim: what the owner keeps out, the standup included."""
    rules = {}
    for slug in product_memory.slugs():
        text = product_memory.section_text(product_memory.read_snapshot(slug), "Не делаем").strip()
        if text:
            rules[slug] = text
    return rules


GAP_CAUSES = {
    "sources": "не прочитались исходные материалы суток",
    "composition": "модель не собрала сверку суток",
    "delivery": "письмо не ушло",
}


def send_partial(moment: datetime, day: date, event_id: str, start: datetime | None,
                 failure: dict | None, carried_tasks: dict[str, str] | None = None,
                 *, clock: Callable[[], datetime]) -> dict:
    """The available part of the edition by the deadline, with the gap named.

    The model writes it from these facts under the common style text
    (thread_tick.written_letter); when it cannot, the owner gets the one daily
    model_failure_notice and the next tick asks again. Yesterday's plan is
    carried unchanged so tomorrow's edition reconciles it, and the edition keeps
    the start it could not cover, so tomorrow's window reads these hours too.
    """
    import thread_tick
    try:
        editions = previous_editions()
    except ValueError:
        editions = []
    carried = editions[-1].get("plans", []) if editions else []
    if failure and failure.get("code") == "TimeoutExpired":
        cause = "сверка не успела собраться к сроку"
    elif failure:
        cause = GAP_CAUSES.get(failure.get("stage"), "сборка не удалась")
    else:
        cause = "сборка не успела начаться до срока"
    next_day = day + timedelta(days=1)
    facts = {
        "оперативка_за": f"{day:%d.%m.%Y}",
        "тема_начинается_с": f"Оперативка {day:%d.%m} — ",
        "чего_не_хватает": "сверки результатов за сутки: что из вчерашнего плана получилось и что сделано сверх него",
        "почему": cause,
        "что_это_меняет": ("итоги вчерашнего плана сегодня не подтверждены, его обещания остаются на сверку; "
                           "следы суток (коммиты и изменившиеся задачи) ниже даны без сверки по отчётам задач"),
        "когда_продакт_вернётся": (f"итоги этих суток войдут в оперативку {next_day:%d.%m}: её сверка начнётся с "
                                   f"{start.astimezone(DAY_ZONE):%d.%m %H:%M} МСК" if start else
                                   f"итоги этих суток войдут в оперативку {next_day:%d.%m}"),
        "обещания_прежнего_выпуска": [{key: row.get(key) for key in ("product", "action", "result", "deadline")}
                                     for row in carried],
    }
    try:
        # The owner's standing exclusions live in each product's «Не делаем»;
        # the full composer reads them in the snapshots, so this one gets them too.
        if rules := owner_exclusions():
            facts["не_делаем_по_продуктам"] = rules
    except product_memory.ContentError as error:
        print(f"[daily partial] указания «Не делаем» не прочитаны: {error}", file=sys.stderr)
    try:
        if stored := product_memory.directions():
            facts["направления"] = [row["title"] for row in stored]
    except product_memory.ContentError as error:
        print(f"[daily partial] направления не прочитаны: {error}", file=sys.stderr)
    if start:
        # The day's traces without the model, unreconciled.
        try:
            end = day_bounds(day)[0]
            facts["следы_суток_без_сверки"] = {
                "окно": f"{start.astimezone(DAY_ZONE):%d.%m %H:%M} – {end.astimezone(DAY_ZONE):%d.%m %H:%M} МСК",
                "коммиты": repository_commits(start, end),
                "изменившиеся_задачи": changed_tasks(start, end)}
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, ImportError,
                subprocess.SubprocessError) as error:
            print(f"[daily partial] следы суток не прочитаны: {error}", file=sys.stderr)
    try:
        news = job_news({"previous_editions": editions,
                         "regular_jobs": regular_jobs.collect(moment)})
        if news:
            facts["сбои_регулярных_работ"] = news
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"[daily partial] регулярные работы не прочитаны: {error}", file=sys.stderr)
    try:
        if health := wake_health():
            facts["фоновые_проверки_не_проснулись"] = [
                f"{row['product']}: {row['blocker']}" for row in health]
    except (startup_context.InputLimitError, OSError, ValueError, KeyError, TypeError):
        pass
    composition = {"partial": True, "gap": facts, "plans": carried,
                   "carried": carried_tasks or {},
                   "uncovered_since": start.isoformat() if start else None}
    edition = {"composition": composition, "plans": carried,
               "previous_event_id": editions[-1]["event_id"] if editions else None}

    def prepare(_entry: dict, body: str):
        if overdue := standup_letter.overdue_promises(composition, clock()):
            body += "\n\nСроки прошли к отправке\n" + "\n".join(f"- {item}" for item in overdue)
        return body, None, {**edition, "body": body}

    delivery = thread_tick.written_letter(
        "portfolio", "daily",
        f"оперативка за {day:%d.%m} к сроку 10:30 собрана не целиком; это выпуск с тем, "
        "что есть, и строкой о том, чего не хватает, что это меняет и когда продакт вернётся с остальным; "
        "обещания_прежнего_выпуска остаются на сверку: сохрани их сроки без выводов об исполнении. "
        f"{SCHEDULED_STEPS} "
        "следы суток — по направлениям, если они даны; не_делаем_по_продуктам — указания владельца, "
        "чего не писать в оперативке: соблюдай их и в пересказе следов. "
        f"{JOB_NEWS_GUIDANCE} {TRADES_STAY_OUT}",
        facts, moment, event_id=event_id, selected_by="daily_partial",
        daily_edition=edition, prepare_daily=prepare)
    if delivery.get("action") != "send":
        return record_failure(moment, "partial", delivery.get("reason", "неполный выпуск не ушёл"))
    delivery = {**delivery, "partial": True}
    with outbound.Ledger() as ledger:
        ledger.thread("portfolio")["daily_standup"] = delivery
    return delivery


# ---------------------------------------------------------------------------
# Traces of the day without the model, for the partial edition
# ---------------------------------------------------------------------------

MAX_COMMITS_PER_REPOSITORY = 200


def repository_commits(start: datetime, end: datetime) -> list[dict]:
    """Commits of the window in every product repository and direction repository."""
    import shlex
    import socket
    try:
        table = json.loads((product_memory.tasks_repo() / "products.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        table = {"products": [], "hosts": {}}
    here = socket.gethostname()
    targets = {}
    for item in table.get("products", []):
        host = table.get("hosts", {}).get(item.get("host"), {})
        ssh = None if here in host.get("hostnames", []) else host.get("ssh")
        targets.setdefault((ssh, item["path"]), item["name"])
    for name, config in product_memory.installation().get("threads", {}).items():
        for path in config.get("repositories", []):
            targets.setdefault((None, path), config.get("title", name))
    argv = ["git", "-C", "", "log", "--all", "--no-merges", f"--since={start.isoformat()}",
            f"--until={end.isoformat()}", f"--max-count={MAX_COMMITS_PER_REPOSITORY}",
            "--format=%h%x09%cI%x09%s"]
    result = []
    for (ssh, path), label in sorted(targets.items(), key=lambda item: (item[0][0] or "", item[0][1])):
        command = argv[:2] + [path] + argv[3:]
        if ssh:
            command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ssh,
                       " ".join(shlex.quote(part) for part in command)]
        try:
            run = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            result.append({"repository": path, "product": label, "host": ssh or "mini-tv",
                           "error": type(error).__name__})
            continue
        if run.returncode:
            result.append({"repository": path, "product": label, "host": ssh or "mini-tv",
                           "error": (run.stderr or "").strip()[-200:]})
            continue
        commits = [dict(zip(("sha", "at", "subject"), line.split("\t", 2)))
                   for line in run.stdout.splitlines() if line.count("\t") >= 2]
        if commits:
            result.append({"repository": path, "product": label, "host": ssh or "mini-tv",
                           "commits": commits})
    return result


def changed_tasks(start: datetime, end: datetime) -> list[dict]:
    """Tasks whose task.md or status.json changed in the window: closed and open."""
    import process_map_state
    root = product_memory.tasks_repo()
    result = []
    for task in process_map_state.query_tasks(["--status", "all"], limit=None, strict=True):
        directory = root / task["path"]
        stamps = []
        for name in ("task.md", "status.json"):
            try:
                stamps.append((directory / name).stat().st_mtime)
            except OSError:
                pass
        if any(start.timestamp() < stamp <= end.timestamp() for stamp in stamps):
            result.append({key: task.get(key) for key in
                           ("id", "title", "status", "status_detail", "date", "projects")})
    return result


def record_failure(moment: datetime, stage: str, reason: str, *, code: str | None = None) -> dict:
    """Reuse the delivery journal for history and process state for current health."""
    failure = {"action": "fail", "at": moment.isoformat(), "stage": stage,
               "reason": reason, "code": code or stage,
               "thread": "portfolio", "kind": "daily"}
    with outbound.Ledger() as ledger:
        ledger.thread("portfolio")["daily_standup"] = failure
        ledger.record(failure)
    return failure


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--previous-plan", type=Path, help="Saved product-owned extraction of latest legacy daily")
    parser.add_argument("--check-response", nargs=2, type=Path, metavar=("PACKET", "RESPONSE"))
    parser.add_argument("--snapshot", type=Path, help="Snapshot to use with --check-response")
    args = parser.parse_args()
    if args.check_response:
        packet_path, response = args.check_response
        packet = json.loads(packet_path.read_text(encoding="utf-8"))
        activity = response_activity(packet, args.snapshot)
        data = file_composition(response, packet, activity, snapshot=args.snapshot)
        check_job_news(data, packet)
        print("OK")
        return 0
    if args.snapshot is not None:
        parser.error("--snapshot requires --check-response")
    result = maybe_send(force=args.force, legacy_path=args.previous_plan)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("action") in {"send", "skip"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
