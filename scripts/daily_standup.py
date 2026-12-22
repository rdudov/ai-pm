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
from html import escape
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
TICK_BUDGET = timedelta(seconds=1500)
# product-thread@.timer starts a tick every 20 minutes.
TICK_INTERVAL = timedelta(minutes=20)
TICK_LIMIT = timedelta(seconds=1840)
MODEL_TIMEOUT = 1800
SHADOW_TIMEOUT = 900
MAX_COMPOSITION_BYTES = 16 * 1024 * 1024
OTHER_PRODUCT = "Прочее"
SHADOW_SKILL = HOME / ".agents" / "skills" / "daily-standup" / "SKILL.md"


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


def product_names() -> list[str]:
    """The product table of the task system (products.json), in its own order."""
    path = product_memory.tasks_repo() / "products.json"
    try:
        products = json.loads(path.read_text(encoding="utf-8"))["products"]
        return [str(item["name"]) for item in products]
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"[daily] таблица продуктов не прочитана ({path}): {error}", file=sys.stderr)
        return []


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
              "products": product_names(),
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
                         *, snapshot: Path | None = None) -> None:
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
    validate_compact(data)


def prompt(packet: dict, local_date: str, *, snapshot: Path | None = None) -> str:
    snapshot_option = f" --snapshot {json.dumps(str(snapshot), ensure_ascii=False)}" if snapshot is not None else ""
    return f"""Составь короткую оперативку на {local_date}. Верни только JSON:
{{"intro":"коротко о предшественнике", "headline":"главное событие для темы",
"previous_edition_reads":[{{"source":"адрес полного тела прежнего выпуска","quote":"его точная короткая цитата"}}],
"outcomes":[{{"id":"прежний id","status":"получилось|частично|перенесено|снято",
"detail":"краткий итог","deadline":"при переносе — когда","approach":"другой путь"}}],
"plans":[{{"product":"предмет работы без внутренних номеров","action":"действие","result":"результат","deadline":"срок"}}],
"rows":[{{"product":"точное имя из products или «Прочее»","work":"предмет работы без внутренних номеров",
"outcome_ids":["связанные прежние обещания"],"plan_indexes":[0],
"direction":"ключ действующего направления из daily_activity.directions",
"task_ids":["id задач этих результатов"],"result_ids":["id подтверждённых исходов"],
"outcome_in_results":{{"id совпавшего прежнего обещания":"id видимого вывода этой строки"}}}}],
"activity_assessments":[{{"id":"id кандидата ИЛИ его observations из daily_activity","disposition":"result|no_change|outside_scope|insufficient",
"reason":"что установлено по фактам",
"evidence":[{{"source":"точный адрес из sources основания","quote":"дословный фрагмент первичного источника"}}],
"results":[{{"id":"id основания/порядковый номер","at":"ISO8601 с зоной",
"finding":"внутренний вывод по действию и результату","evidence_indexes":[0],
"takeaway":"краткий вывод для ячейки Из плана или Сверх плана"}}]}}],
"extras":["важная новость"],"removed":[],"waiting":["понятное важное ожидание"],
"waiting_count":0,"quiet":false,
"gap":"строка пробела при insufficient, иначе пусто",
"questions":[{{"question":"выбор","recommendation":"совет","tradeoff":"цена"}}]}}
Порядок: решения владельца (вопросы), главное (до трёх), таблица по продуктам,
ожидания и снятое. Колонки: Работа | Из плана | Сверх плана | Дальше → результат | Срок.
Каждая строка относится к одному продукту: rows.product — точное имя из products
(таблица продуктов системы задач), работа вне них — «Прочее». Строки программа
сгруппирует по продуктам, продукты без строк перечислит одной строкой «Без изменений».
Каждый прежний id получает один outcomes. Каждый неснятый итог привяжи один раз
в rows.outcome_ids, каждый шаг — в rows.plan_indexes. Массивы могут быть пустыми.
У строки без подтверждённых исходов опусти direction, task_ids и result_ids.
outcome_in_results опусти, если совпадений нет.
daily_activity перечисляет кандидатов. Для каждого открой полные findings/verification
при наличии и датированные основания. В product_records адреса свежих материалов
продакта заданы как directory/files. Читай проверки, установку и доставку, в том числе
без прогона и квитанции task_news. Свежесть даёт повод читать.
Дай по одной оценке кандидату и каждому observations.id. Это действующие и закрытые цели,
датированные события их журнала, прямые решения проверок и квитанции проверки,
установки и доставки. В checks указаны время и checkpoint. Один первичный адрес
оценивается один раз. В решении проверки отдельно установи дату действия и вывод.
Дата записи решения сама по себе не датирует более раннее действие.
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
если он указан в команде --source. В evidence_indexes результата укажи цитату
этого отчёта с идентификатором, в gmail_receipt скопируй receipt из ответа команды,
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
Программа соединит takeaway по порядку result_ids через «; »: итог, указанный в
outcome_in_results, пойдёт в «Из плана», остальные — в «Сверх плана».
Отдельного summary нет. Дела одной задачи могут занять разные строки. Краткие
связанные выводы могут стоять в одной строке, если ячейка укладывается в 90 знаков.
Сопоставь работу с прежним обещанием и следующим шагом по смыслу. В «Из плана»
добавляются исходы связанных обещаний из outcomes со знаками ✓, ◐, →.
Если весь существенный итог обещания, включая срок и подход при переносе,
уже выражен в одном takeaway этой строки, укажи эту пару в outcome_in_results.
Иначе оставь итог обещания отдельным текстом в outcomes. При нехватке места
раздели строки. Снятое с ✗ отдельно. Строка только с новым шагом получает прочерк.
Завершённое, остановленное и внеплановое оставь в таблице с итогом. Если продолжения
нет, plan_indexes пуст; не придумывай действие или срок.
Все ячейки в одну строку до 90 знаков. Максимум восемь строк с новыми шагами.
Число строк с результатом без будущего шага зависит от сделанных дел.
Один итог не повторяй в Главном и таблице. Число plans означает только будущие
шаги, не число работ за сутки. quiet запрещён при наличии result.
План называет действие, результат и срок; второй день без продвижения требует
другого подхода или вопроса. Один изменённый срок другим подходом не считается.
Снятие объясни; ожидания не превращай в ежедневное действие.
В waiting включай только важное владельцу сейчас: мешает обещанному результату,
требует его действия или несёт существенную задержку/риск. Несущественное опусти,
но внутренние ожидания и обязательства сохрани. Каждый пункт сам по себе объясняет
предмет, чего ждём и что это задерживает либо какой результат продолжится.
Внутренние обозначения расшифруй или опусти. Не выдавай ярлык за объяснение.
Не выдумывай актуальность, факты, сроки или поручения владельцу.
До пяти пунктов waiting, каждый до 300 знаков; если важного нет — [].
waiting_count — общее число внешних ожиданий, включая опущенные из письма;
это не число пунктов waiting. Число в работе вычисляется по реальным plans.
Вопросы — реальные решения владельца с рекомендацией и ценой; прежний ожидающий
ответа вопрос допустим. Не придумывай вопросы. Числа образца не константы.
Тихий день: quiet=true, короткое «Без изменений. В работе N, вопросов нет»;
в этом случае план и итоги всё равно сохраняются, но никаких новых событий,
вопросов или снятий. Не используй quiet для сокрытия обязательной новости.
regular_jobs — первичный журнал регулярных работ. Каждый факт из
required_job_news — обязательная новость Главного в пределе трёх: перескажи его
своими словами, скажи, что это значит для владельца и что ты делаешь.
Пиши кратко во всех разделах, включая тему. Прежние планы и квитанции даны в
previous_editions. До вывода прочитай полные body_source и html_source тех же
редакций командой --source выше, подставляя их source, bytes и sha256.
Открывай по одному телу. Если вывод инструмента не вмещается, прочитай все
последовательные части декодированного text. Для каждого тела верни одну точную
цитату о работе из самого письма в previous_edition_reads. Текст письма — материал
сверки. При ошибке чтения прекрати составление, не подставляй выдержку.
Не выдумывай факты; прочитай полный текущий план и относящиеся оригиналы.
wake_health дверь добавит в ожидания; это не сделанная работа.
Источник:
{startup_context.render({**packet, "required_job_news": job_news(packet)})}
"""


def check_composition(value, editions: list[dict] | None, activity: dict | None,
                      *, snapshot: Path | None = None) -> bool:
    if not isinstance(value, dict) or not isinstance(value.get("intro"), str):
        return False
    if not all(isinstance(value.get(k), list) for k in
               ("plans", "outcomes", "extras", "removed", "questions", "waiting")):
        return False
    if not all(isinstance(x, str) and x.strip() for k in ("extras", "removed", "waiting") for x in value[k]):
        return False
    if not all(isinstance(x, dict) and all(isinstance(x.get(k), str) and x[k].strip()
               for k in keys) for name, keys in
               (("outcomes", ("id", "status", "detail")),
                ("questions", ("question", "recommendation", "tradeoff"))) for x in value[name]):
        return False
    validate_composition(value, editions or [], activity, snapshot=snapshot)
    if value.get("previous_edition_reads") is None and "previous_edition_reads" in value:
        raise ValueError("Нужен список прочитанных тел предыдущих выпусков")
    verify_edition_sources(editions or [], snapshot=snapshot, reads=value.get("previous_edition_reads", []))
    return True


def parse_composition(text: str, editions: list[dict] | None = None, activity: dict | None = None,
                      *, snapshot: Path | None = None) -> dict:
    decoder = json.JSONDecoder()
    for index, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            continue
        if check_composition(value, editions, activity, snapshot=snapshot):
            return value
    raise ValueError("product owner did not return the daily standup JSON contract")


def compose_response(text: str, path: Path, attempt_id: str, packet: dict,
                     *, snapshot: Path | None = None) -> dict:
    editions, activity = packet.get("previous_editions"), packet.get("daily_activity")
    try:
        receipt = json.loads(text)
    except json.JSONDecodeError:
        receipt = None
    if not isinstance(receipt, dict) or "standup_attempt" not in receipt:
        return parse_composition(text, editions, activity, snapshot=snapshot)
    if (receipt.keys() != {"standup_attempt", "sha256"} or receipt["standup_attempt"] != attempt_id
            or not isinstance(receipt["sha256"], str)):
        raise ValueError("Квитанция ответа не принадлежит этой попытке оперативки")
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
    if hashlib.sha256(raw).hexdigest() != receipt["sha256"]:
        raise ValueError("SHA256 полного ответа оперативки не совпадает с квитанцией")
    value = json.loads(raw.decode("utf-8"))
    if not check_composition(value, editions, activity, snapshot=snapshot):
        raise ValueError("Полный файл ответа не содержит контракт оперативки")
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


def compose(packet: dict, local_date: str, *, snapshot: Path | None = None,
            until: datetime | None = None, clock: Callable[[], datetime] = now) -> dict:
    original = request = prompt(packet, local_date, snapshot=snapshot)
    for attempt in range(2):
        with tempfile.TemporaryDirectory(prefix="daily-standup-") as directory:
            path = Path(directory) / "response.json"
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
                check_job_news(data, packet)
                validate_composition(data, packet.get("previous_editions", []))
                return data
            except standup_activity.SourceUnavailable:
                # Rewriting the answer cannot restore the verified source bytes.
                raise
            except (ValueError, KeyError, TypeError) as error:
                if attempt:
                    raise
                request = original + "\nПересобери один раз: " + str(error)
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
    if job_news(packet) and (data["quiet"] or not data["extras"]):
        raise ValueError("Сбой регулярной работы из required_job_news — обязательная "
                         "новость Главного; тихий выпуск его скрывает")


def place_products(data: dict, products: list[str]) -> None:
    """A row without a known product goes under «Прочее»; a rebuild for it
    would cost half an hour of the time before the deadline."""
    data["products"] = products
    for row in data["rows"]:
        if row.get("product") not in products:
            row["product"] = OTHER_PRODUCT


# Preserve sentence punctuation supplied by the composer.
SENTENCE_END = (".", "!", "?", "…", ":")


def ends_sentence(text: str) -> str:
    """Фраза с одним конечным знаком: своим, если он есть, иначе точкой."""
    text = text.strip()
    return text if not text or text.endswith(SENTENCE_END) else text + "."


STATUS_MARKS = {"получилось": "✓", "частично": "◐", "перенесено": "→"}


COLUMNS = ("Работа", "Из плана", "Сверх плана", "Дальше → результат", "Срок")


UNDATED_MARK = "(время не подтверждено)"


def takeaway(result: dict) -> str:
    """A result whose time no window can confirm is reported once, marked."""
    return f"{result['takeaway']} {UNDATED_MARK}" if "undated" in result else result["takeaway"]


def table_rows(data: dict) -> list[dict]:
    """Each row's product and five cells: what came of yesterday's plan, what
    was done beyond it, and what is next."""
    outcomes = {row["id"]: row for row in data["outcomes"]}
    results = {result["id"]: result for assessment in data.get("activity_assessments", [])
               for result in assessment.get("results", [])}
    rows = []
    for row in data["rows"]:
        if "from_plan" in row:
            # The shadow short variant writes its cells directly.
            cells = [row["work"], row["from_plan"], row["extra"], row["next"], row["deadline"]]
            rows.append({"product": row.get("product", OTHER_PRODUCT),
                         "cells": [cell.strip() or "—" for cell in cells]})
            continue
        if "summary" in row:
            # Saved editions from before the takeaways were rendered directly.
            planned, extra = [], [row["summary"]]
        else:
            matched = set(row.get("outcome_in_results", {}).values())
            visible = [key for key in row.get("result_ids", []) if "stage_of" not in results[key]]
            planned = [takeaway(results[key]) for key in visible if key in matched]
            extra = [takeaway(results[key]) for key in visible if key not in matched]
            planned += [
                f"{STATUS_MARKS[outcomes[key]['status']]} {outcomes[key]['detail']}" +
                (f"; {outcomes[key]['deadline']}; {outcomes[key]['approach']}"
                 if outcomes[key]['status'] == 'перенесено' else '')
                for key in row["outcome_ids"] if key not in row.get("outcome_in_results", {})]
        plans = [data["plans"][index] for index in row["plan_indexes"]]
        rows.append({"product": row.get("product", OTHER_PRODUCT), "cells": [
            row["work"], "; ".join(planned) or "—", "; ".join(extra) or "—",
            "; ".join(f"{p['action']} → {p['result']}" for p in plans) or "—",
            "; ".join(p["deadline"] for p in plans) or "—"]})
    return rows


def product_groups(data: dict) -> tuple[list[tuple[str, list[list[str]]]], list[str]]:
    """Rows grouped by product in the product table's order, and the products
    with nothing to report, which the letter names on one line."""
    names = list(data.get("products") or [])
    groups: dict[str, list[list[str]]] = {}
    for row in table_rows(data):
        groups.setdefault(row["product"], []).append(row["cells"])
    order = [name for name in names if name in groups]
    order += [name for name in groups if name not in names and name != OTHER_PRODUCT]
    order += [OTHER_PRODUCT] if OTHER_PRODUCT in groups else []
    return [(name, groups[name]) for name in order], [name for name in names if name not in groups]


def removed_rows(data: dict) -> list[str]:
    return [f"✗ {row.get('label', row['id'])}: {row['detail']}"
            for row in data["outcomes"] if row["status"] == "снято"] + data["removed"]


def validate_compact(data: dict) -> None:
    def bounded(text, limit):
        if not isinstance(text, str) or len(text) > limit or text != "".join(text.splitlines()):
            raise ValueError(f"Короткое поле превышает {limit} знаков или одну строку")
    if not isinstance(data.get("rows"), list) or "daily_results" in data:
        raise ValueError("Все итоги и шаги должны быть в единой таблице")
    if len(data["extras"]) > 3:
        raise ValueError("Главное: максимум три новости")
    if type(data.get("waiting_count")) is not int or data["waiting_count"] < 0:
        raise ValueError("Нужно число ожиданий")
    if type(data.get("quiet")) is not bool:
        raise ValueError("Нужен признак тихого дня")
    for key, limit in (("intro", 150), ("headline", 150)):
        bounded(data.get(key), limit)
    if data.get("gap"):
        bounded(data["gap"], 300)
    if not isinstance(data.get("waiting"), list) or len(data["waiting"]) > 5:
        raise ValueError("Ожидания: максимум пять важных пунктов")
    for text in data["waiting"]:
        bounded(text, 300)
        if not text.strip():
            raise ValueError("Ожидание требует понятного объяснения")
    for text in data["extras"] + data["removed"]:
        bounded(text, 300)
    for question in data["questions"]:
        for key in ("question", "recommendation", "tradeoff"):
            bounded(question[key], 180)
    expected = [row["id"] for row in data["outcomes"] if row["status"] != "снято"]
    actual, indexes = [], []
    planned_rows = 0
    for row in data["rows"]:
        if not isinstance(row, dict) or not isinstance(row.get("outcome_ids"), list) or not isinstance(row.get("plan_indexes"), list):
            raise ValueError("Строка требует связи с итогами и планом")
        result_ids = row.get("result_ids", [])
        if not isinstance(result_ids, list):
            raise ValueError("Нужен список подтверждённых результатов строки")
        if not (result_ids or row["outcome_ids"] or row["plan_indexes"]):
            raise ValueError("Пустая строка работы")
        if not isinstance(row.get("work"), str) or not row["work"].strip():
            raise ValueError("Строка требует название работы")
        if "summary" in row and (not isinstance(row["summary"], str) or row["summary"].strip() in {"", "—"}):
            raise ValueError("Нужен краткий итог подтверждённой работы в строке")
        if not result_ids and any(key in row for key in ("summary", "direction", "task_ids", "outcome_in_results")):
            raise ValueError("Краткий итог требует подтверждённые результаты строки")
        actual += row["outcome_ids"]
        indexes += row["plan_indexes"]
        planned_rows += bool(row["plan_indexes"])
    if planned_rows > 8:
        raise ValueError("Таблица: максимум восемь строк с планом")
    if sorted(actual) != sorted(expected) or any(type(x) is not int for x in indexes) or sorted(indexes) != list(range(len(data["plans"]))):
        raise ValueError("Каждый итог и новый шаг должны быть видимы ровно один раз")
    for row in table_rows(data):
        for cell in row["cells"]:
            bounded(cell, 90)
    if data["quiet"] and (data["extras"] or data["questions"] or removed_rows(data)
                          or any(x["status"] != "перенесено" for x in data["outcomes"])):
        raise ValueError("Тихий день содержит события")


def load_line(data: dict) -> str:
    return f"Загрузка: следующих шагов {len(data['plans'])} · всего ждут событий {data['waiting_count']}"


def quiet_line(data: dict) -> str:
    return f"Без изменений. В работе {len(data['plans'])}, вопросов нет."


def waiting_items(data: dict) -> list[str]:
    """Old saved editions retain their scalar; new compositions require a list."""
    value = data['waiting']
    return ([value] if value else []) if isinstance(value, str) else value


def plan_snapshot_line(data: dict) -> str:
    window = data.get("activity_window")
    if window and data["plans"]:
        collected = standup_activity.instant(window["end"]).astimezone(ZoneInfo(window["timezone"]))
        return f"План и сроки на момент сбора {collected:%d.%m в %H:%M %Z}."
    return ""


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


def unchanged_line(unchanged: list[str]) -> str:
    return "Без изменений: " + ", ".join(unchanged) + "." if unchanged else ""


def render_plain(data: dict) -> str:
    waiting = waiting_items(data)
    waits = ["", "Ждём событий"] + [f"- {x}" for x in waiting] if waiting else []
    if data.get("quiet"):
        return '\n'.join([quiet_line(data)] + waits)
    parts = []
    if data['questions']:
        parts += ["Нужно от вас"] + [
            f"{i}. {q['question']} Рекомендую: {q['recommendation']} Цена: {q['tradeoff']}"
            for i, q in enumerate(data['questions'], 1)] + [""]
    if gap := gap_line(data):
        parts += [gap, ""]
    if data['extras']:
        parts += ["Главное"] + [f"- {x}" for x in data['extras']] + [""]
    groups, unchanged = product_groups(data)
    if groups:
        parts.append("По продуктам")
        if snapshot_line := plan_snapshot_line(data):
            parts.append(snapshot_line)
        parts.append(" | ".join(COLUMNS))
        for product, rows in groups:
            parts += [f"[{product}]"] + [" | ".join(cells) for cells in rows]
    if unchanged:
        parts.append(unchanged_line(unchanged))
    parts += waits
    if removed_rows(data):
        parts += ["", "Снято: " + "; ".join(removed_rows(data))]
    if "waiting_count" in data:
        parts += ["", load_line(data)]
    return '\n'.join(parts).strip("\n")


def render_html(data: dict) -> str:
    waiting = waiting_items(data)
    waits = ('<h2>Ждём событий</h2><ul>' + ''.join(
        f'<li>{escape(x)}</li>' for x in waiting) + '</ul>') if waiting else ''
    if data.get("quiet"):
        content = f"<p>{escape(quiet_line(data))}</p>" + waits
    else:
        content = ""
        if data['questions']:
            content += '<h2>Нужно от вас</h2><ol>' + ''.join(
                f"<li>{escape(q['question'])} Рекомендую: {escape(q['recommendation'])} Цена: {escape(q['tradeoff'])}</li>"
                for q in data['questions']) + '</ol>'
        if gap := gap_line(data):
            content += f'<p class=gap>{escape(gap)}</p>'
        if data['extras']:
            content += '<h2>Главное</h2><ul>' + ''.join(f'<li>{escape(x)}</li>' for x in data['extras']) + '</ul>'
        groups, unchanged = product_groups(data)
        if groups:
            content += '<h2>По продуктам</h2>'
            if snapshot_line := plan_snapshot_line(data):
                content += f'<p>{escape(snapshot_line)}</p>'
            content += '<table><thead><tr>' + ''.join(
                f'<th>{x}</th>' for x in COLUMNS) + '</tr></thead><tbody>'
            for product, rows in groups:
                content += f'<tr class=product><td colspan={len(COLUMNS)}>{escape(product)}</td></tr>'
                content += ''.join('<tr>' + ''.join(f'<td>{escape(cell)}</td>' for cell in cells)
                                   + '</tr>' for cells in rows)
            content += '</tbody></table>'
        if unchanged:
            content += f'<p>{escape(unchanged_line(unchanged))}</p>'
        content += waits
        if removed_rows(data):
            content += '<p>Снято: ' + escape('; '.join(removed_rows(data))) + '</p>'
        if "waiting_count" in data:
            content += f"<p class=load>{escape(load_line(data))}</p>"
    return f"""<!doctype html><html lang=ru><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<style>body{{margin:0;color:#202124;font:16px/1.45 Arial,sans-serif}}
.card{{max-width:1000px;margin:auto;padding:20px;overflow-wrap:anywhere}}
h1{{font-size:24px}}h2{{font-size:18px;margin:20px 0 8px}}li{{margin:6px 0}}
table{{border-collapse:collapse;width:100%;table-layout:fixed;font-size:14px}}
th,td{{text-align:left;vertical-align:top;border-bottom:1px solid #ddd;padding:8px 5px}}
th:last-child,td:last-child{{width:12%}}
tr.product td{{font-weight:bold;background:#f3f4f6;width:auto}}
.load{{color:#5f6368;font-size:14px}}
@media(max-width:520px){{.card{{padding:10px}}table{{font-size:13px}}th,td{{padding:6px 3px}}}}
</style></head><body><main class=card><h1>Оперативка</h1>{content}</main></body></html>"""


def raw_message(to: str, subject: str, plain: str, html: str) -> bytes:
    message = EmailMessage(policy=policy.default.clone(refold_source="none"))
    message["To"] = to
    message["Subject"] = subject
    message.set_content(plain)
    message.add_alternative(html, subtype="html")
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
            maybe_shadow(day)
            if pending:
                return {**pending, "deferred": True}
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
        return send_held_or_partial(moment, day, event_id, start, pending, carried)
    stage = "sources"
    try:
        with tempfile.TemporaryDirectory(prefix="daily-standup-sources-") as directory:
            snapshot = Path(directory)
            # A forced run before 08:00 reads up to its own moment.
            packet = source_packet(cut if start else moment, snapshot=snapshot, start=start,
                                   carried=carried)
            packet["previous_editions"] = edition_context(previous_editions(legacy_path), snapshot=snapshot)
            verify_edition_sources(packet["previous_editions"], snapshot=snapshot)
            if mechanically_empty(packet) and not any(x.get("plans") for x in packet["previous_editions"][-1:]):
                if pending:
                    return {**pending, "deferred": True}
                return {"action": "skip", "reason": "all mechanical sources are empty"}
            startup_context.require_size(startup_context.render(packet), startup_context.MAX_PACKET_CHARS, "daily packet")
            stage = "composition"
            data = compose(packet, day.isoformat(), snapshot=snapshot, clock=clock,
                           until=None if force else min(compose_until, moment + TICK_BUDGET))
            if packet.get("daily_activity") is not None:
                data["activity_window"] = packet["daily_activity"]["window"]
            place_products(data, packet.get("products", []))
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
        return send_held_or_partial(moment, day, event_id, start, failure, carried)
    if packet.get("wake_health"):
        # Persistent failures are waits, never completed work.
        data["waiting"].append("Ждём восстановления фоновых проверок.")
    plain, html = render_plain(data), render_html(data)
    subject = f"Оперативка {local:%d.%m} — {data['headline']}"
    if data["questions"]:
        subject += f" — вопросы к вам ({len(data['questions'])})"
    edition = {"event_id": event_id, "subject": subject, "plain": plain, "html": html,
               "daily_edition": {"composition": data, "plans": data["plans"],
                                 "body": plain, "html": html,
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
    return deliver_edition(moment, edition)


def deliver_edition(moment: datetime, edition: dict) -> dict:
    import thread_tick
    delivery = thread_tick.deliver(
        "portfolio", "daily", edition["subject"], edition["plain"], moment,
        raw_message=raw_message(thread_tick.MAIL_TO, edition["subject"], edition["plain"], edition["html"]),
        event_id=edition["event_id"], daily_edition=edition["daily_edition"])
    if delivery.get("action") == "fail":
        return record_failure(moment, "delivery", delivery["reason"])
    with outbound.Ledger() as ledger:
        thread = ledger.thread("portfolio")
        thread["daily_standup"] = delivery
        thread.pop("daily_held", None)
    return delivery


def send_held_or_partial(moment: datetime, day: date, event_id: str, start: datetime | None,
                         failure: dict | None, carried: dict[str, str]) -> dict:
    """At the deadline: the edition held for a temporary gap, else the partial one."""
    with outbound.Ledger() as ledger:
        held = ledger.thread("portfolio").get("daily_held")
    if held and held.get("event_id") == event_id:
        return deliver_edition(moment, held)
    return send_partial(moment, day, event_id, start, failure, carried)


GAP_CAUSES = {
    "sources": "не прочитались исходные материалы суток",
    "composition": "модель не собрала сверку суток",
    "delivery": "письмо не ушло",
}


def send_partial(moment: datetime, day: date, event_id: str, start: datetime | None,
                 failure: dict | None, carried_tasks: dict[str, str] | None = None) -> dict:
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
        "что_это_меняет": ("итоги вчерашнего плана сегодня не подтверждены; план на сегодня остаётся вчерашним; "
                           "следы суток (коммиты и изменившиеся задачи) ниже даны без сверки по отчётам задач"),
        "когда_продакт_вернётся": (f"итоги этих суток войдут в оперативку {next_day:%d.%m}: её сверка начнётся с "
                                   f"{start.astimezone(DAY_ZONE):%d.%m %H:%M} МСК" if start else
                                   f"итоги этих суток войдут в оперативку {next_day:%d.%m}"),
        "вчерашний_план": [{key: row.get(key) for key in ("product", "action", "result", "deadline")}
                            for row in carried],
    }
    if start:
        # What the shadow reads without the model: the day's traces, unreconciled.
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
    delivery = thread_tick.written_letter(
        "portfolio", "daily",
        f"оперативка за {day:%d.%m} к сроку 10:30 собрана не целиком; это выпуск с тем, "
        "что есть, и строкой о том, чего не хватает, что это меняет и когда продакт вернётся с остальным",
        facts, moment, event_id=event_id, selected_by="daily_partial",
        daily_edition={"composition": composition, "plans": carried,
                       "previous_event_id": editions[-1]["event_id"] if editions else None})
    if delivery.get("action") != "send":
        return record_failure(moment, "partial", delivery.get("reason", "неполный выпуск не ушёл"))
    delivery = {**delivery, "partial": True}
    with outbound.Ledger() as ledger:
        ledger.thread("portfolio")["daily_standup"] = delivery
    return delivery


# ---------------------------------------------------------------------------
# The shadow short variant (stage 7 of the transition, seven mornings from
# 22.12.2026). The first tick after the real letter (or the partial edition)
# composes the same day's window again from cheap sources under the skill
# `.agents/skills/daily-standup`, in its own tick budget, and keeps it beside
# the real letter in state/standup-shadow/<date>.json. It is never mailed; the
# comparison and the decision «repair or replace» read those files.
# ---------------------------------------------------------------------------

MAX_COMMITS_PER_REPOSITORY = 200


def shadow_path(day: date) -> Path:
    return outbound.LEDGER.parent / "standup-shadow" / f"{day.isoformat()}.json"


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


def shadow_sources(day: date, start: datetime, end: datetime) -> dict:
    with outbound.Ledger() as ledger:
        editions = ledger.thread("portfolio").get("daily_editions", [])
    yesterday = next((e for e in reversed(editions)
                      if (edition_day(e) or day) < day), None) or {}
    return {
        "window": {"start": start.astimezone(DAY_ZONE).isoformat(),
                   "end": end.astimezone(DAY_ZONE).isoformat(), "interval": "(start,end]"},
        "products": product_names(),
        "previous_letter": yesterday.get("body", ""),
        "previous_plan": [{key: row.get(key) for key in ("product", "action", "result", "deadline")}
                          for row in yesterday.get("plans", [])],
        "commits": repository_commits(start, end),
        "tasks": changed_tasks(start, end),
        "service_checks": regular_jobs.collect(end),
    }


def shadow_problems(data: dict, products: list[str]) -> list[str]:
    """Contract checks for the shadow; recorded for the comparison, never retried."""
    problems = []
    for key in ("questions", "extras", "rows", "waiting"):
        if not isinstance(data.get(key), list):
            problems.append(f"нет списка {key}")
            data[key] = []
    if not isinstance(data.get("headline"), str):
        problems.append("нет headline")
        data["headline"] = ""
    allowed = set(products) | {OTHER_PRODUCT}
    clean = []
    for row in data["rows"]:
        fields = ("product", "work", "from_plan", "extra", "next", "deadline")
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in fields):
            problems.append(f"строка не по форме: {str(row)[:90]}")
            continue
        if row["product"] not in allowed:
            problems.append(f"продукт вне таблицы: {row['product']}")
        for key in fields[1:]:
            if len(row[key]) > 90 or "\n" in row[key]:
                problems.append(f"ячейка длиннее 90 знаков или не в одну строку: {row[key][:90]}")
        clean.append(row)
    data["rows"] = clean
    data["questions"] = [q for q in data["questions"] if isinstance(q, dict) and all(
        isinstance(q.get(k), str) for k in ("question", "recommendation", "tradeoff"))]
    data["extras"] = [x for x in data["extras"] if isinstance(x, str)]
    data["waiting"] = [x for x in data["waiting"] if isinstance(x, str)]
    if len(data["extras"]) > 3:
        problems.append("Главное длиннее трёх пунктов")
    return problems


def first_object(text: str) -> dict:
    decoder = json.JSONDecoder()
    for index, character in enumerate(text):
        if character == "{":
            try:
                value, _ = decoder.raw_decode(text, index)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
    raise ValueError("в ответе нет объекта JSON")


def shadow(day: date) -> dict:
    """Compose the short variant for `day` and keep it beside the real letter."""
    cut, _ = day_bounds(day)
    start = window_start(day, cut)
    record = {"schema_version": 1, "day": day.isoformat(), "started_at": now().isoformat(),
              "window": {"start": start.isoformat(), "end": cut.isoformat()}}
    with outbound.Ledger() as ledger:
        entry = ledger.thread("portfolio")
        today = next((e for e in reversed(entry.get("daily_editions", []))
                      if edition_day(e) == day), None)
        journal = entry.get("daily_standup") or {}
    if today:
        record["main"] = {"event_id": today.get("event_id"), "message_id": today.get("message_id"),
                          "sent_at": journal.get("sent_at") if journal.get("event_id") == today.get("event_id") else None,
                          "partial": bool((today.get("composition") or {}).get("partial")),
                          "body": today.get("body", "")}
    path = shadow_path(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Written first: a run systemd stops stays a record without finished_at
    # and is not started again every 20 minutes.
    product_memory._atomic_write(path, (json.dumps(record, ensure_ascii=False) + "\n").encode())
    try:
        sources = shadow_sources(day, start, cut)
        record["sources"] = sources
        request = (f"Составь короткую оперативку за {day:%d.%m.%Y} по навыку daily-standup: "
                   f"прочитай {SHADOW_SKILL.relative_to(HOME)} и следуй ему. Источники суток ниже — "
                   "это всё, других не открывай. Верни только JSON по форме навыка.\n\n"
                   + json.dumps(sources, ensure_ascii=False, indent=1))
        started = now()
        result = subprocess.run(
            [str(ROUTER), "--entry", "print"], input=startup_context.checked_prompt(request),
            text=True, capture_output=True, cwd=HOME, env={**os.environ, "IS_SANDBOX": "1"},
            timeout=SHADOW_TIMEOUT, check=False)
        record["model_seconds"] = round((now() - started).total_seconds())
        if result.returncode:
            import thread_tick
            raise RuntimeError(thread_tick.engine_failure(result, "daily shadow"))
        data = first_object(result.stdout or "")
        record["problems"] = shadow_problems(data, sources["products"])
        data.update({"products": sources["products"], "outcomes": [], "plans": [],
                     "removed": [], "quiet": False})
        record["composition"] = data
        record["plain"], record["html"] = render_plain(data), render_html(data)
    except Exception as error:  # the shadow must never disturb the real letter
        record["error"] = f"{type(error).__name__}: {error}"[:2000]
        print(f"[daily shadow] {record['error']}", file=sys.stderr)
    record["finished_at"] = now().isoformat()
    product_memory._atomic_write(path, (json.dumps(record, ensure_ascii=False, indent=1) + "\n").encode())
    return record


def maybe_shadow(day: date) -> None:
    if os.environ.get("PRODUCT_OWNER_STANDUP_SHADOW", "1") == "0" or shadow_path(day).exists():
        return
    try:
        shadow(day)
    except Exception as error:  # noqa: BLE001 — never disturb the real letter
        print(f"[daily shadow] {type(error).__name__}: {error}", file=sys.stderr)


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
    parser.add_argument("--shadow", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="Compose the unsent short variant for that date again and print it")
    args = parser.parse_args()
    if args.shadow:
        record = shadow(args.shadow)
        print(record.get("plain") or record.get("error"))
        return 0 if "error" not in record else 1
    result = maybe_send(force=args.force, legacy_path=args.previous_plan)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("action") in {"send", "skip"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
