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
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import outbound  # noqa: E402
import plain_russian  # noqa: E402
import product_memory  # noqa: E402
import startup_context  # noqa: E402
import regular_jobs  # noqa: E402
import standup_activity  # noqa: E402

HOME = Path(__file__).resolve().parents[1]
ROUTER = HOME / "scripts" / "claude_product_owner.py"
LOCAL_ZONE = ZoneInfo(os.environ.get("PRODUCT_OWNER_TIMEZONE", "Europe/Amsterdam"))
SEND_HOUR = 8
MODEL_TIMEOUT = 1800
MAX_COMPOSITION_BYTES = 16 * 1024 * 1024
FAILURE_RETRY_SECONDS = 3600
EMPTY_NEGATIVES = ("не сделано", "не проверено", "ещё не", "еще не", "пока не")


def source_packet(moment: datetime, *, snapshot: Path | None = None) -> dict:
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
              "daily_activity": standup_activity.collect(moment, str(LOCAL_ZONE), snapshot=snapshot),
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
    # Keep the existing plan guard off assessment evidence and daily summaries.
    # A summary can plainly report an unresolved or unconfirmed outcome.
    plan_text = {k: v for k, v in data.items()
                 if k not in {"activity_assessments", "previous_edition_reads", "rows"}}
    plan_text["rows"] = [{k: v for k, v in row.items() if k != "summary"} for row in data["rows"]]
    text = json.dumps(plan_text, ensure_ascii=False).casefold()
    if any(phrase in text for phrase in EMPTY_NEGATIVES):
        raise ValueError("Препятствие нужно превратить в действие или вопрос")


def prompt(packet: dict, local_date: str, *, snapshot: Path | None = None) -> str:
    snapshot_option = f" --snapshot {json.dumps(str(snapshot), ensure_ascii=False)}" if snapshot is not None else ""
    return f"""Составь короткую оперативку на {local_date}. Верни только JSON:
{{"intro":"коротко о предшественнике", "headline":"главное событие для темы",
"previous_edition_reads":[{{"source":"адрес полного тела прежнего выпуска","quote":"его точная короткая цитата"}}],
"outcomes":[{{"id":"прежний id","status":"получилось|частично|перенесено|снято",
"detail":"краткий итог","deadline":"при переносе — когда","approach":"другой путь"}}],
"plans":[{{"product":"предмет работы без внутренних номеров","action":"действие","result":"результат","deadline":"срок"}}],
"rows":[{{"work":"предмет работы без внутренних номеров",
"outcome_ids":["связанные прежние обещания"],"plan_indexes":[0],
"direction":"ключ действующего направления из daily_activity.directions",
"task_ids":["id задач этих результатов"],"result_ids":["id подтверждённых исходов"],
"outcome_in_results":{{"id совпавшего прежнего обещания":"id видимого вывода этой строки"}}}}],
"activity_assessments":[{{"id":"id кандидата ИЛИ его observations из daily_activity","disposition":"result|no_change|outside_scope|insufficient",
"reason":"что установлено по фактам",
"evidence":[{{"source":"точный адрес из sources основания","quote":"дословный фрагмент первичного источника"}}],
"results":[{{"id":"id основания/порядковый номер","at":"ISO8601 с зоной",
"finding":"внутренний вывод по действию и результату","evidence_indexes":[0],
"takeaway":"краткий вывод для ячейки Вчера"}}]}}],
"extras":["важная новость"],"removed":[],"waiting":["понятное важное ожидание"],
"waiting_count":0,"quiet":false,
"questions":[{{"question":"выбор","recommendation":"совет","tradeoff":"цена"}}]}}
Порядок: загрузка, вопросы, главное (до трёх), единая таблица «В работе»,
ожидания и снятое. Колонки: Работа | Вчера | Сегодня → результат | Срок.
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
daily_activity.window (начало открыто, конец включён; это24часа, не дата создания).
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
Границы описывают лишь подтверждённый промежуток. Если время действия неизвестно
и интервал нельзя доказать внутри окна, оцени основание как insufficient.
Для доставки Gmail по подтверждённому в отчёте задачи идентификатору открой
её локальную квитанцию: python3 scripts/standup_activity.py --gmail-receipt TASK PROOF BYTES SHA256 MESSAGE_ID
(TASK — каталог задачи, PROOF — её первичный отчёт, BYTES и SHA256 — его точные
прочитанные байты). Для PROOF из описи используй тот же флаг --snapshot,
если он указан в команде --source. В evidence_indexes результата укажи цитату
этого отчёта с идентификатором, в gmail_receipt скопируй receipt из ответа команды,
в at — её at. Команда берёт время отправки из исходного заголовка Gmail Date.
Время проверки относится к отдельному действию. Если команда не подтвердила
исходный Date, поставь insufficient. Не бери дату из локальной записи или номера.
no_change требует подтверждённое отсутствие результата за окно;
outside_scope — принадлежность исключённой области.
Если факт не удаётся установить, insufficient: неполноту нельзя выдавать за тишину.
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
В «Вчера» программа соединит takeaway по порядку result_ids через «; ».
Отдельного summary нет. Дела одной задачи могут занять разные строки. Краткие
связанные выводы могут стоять в одной строке, если ячейка укладывается в 90 знаков.
Сопоставь работу с прежним обещанием и следующим шагом по смыслу. В «Вчера»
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
regular_jobs — первичный журнал регулярных работ. Обязательные факты дверь
добавляет в Главное сама: учитывай их в пределе трёх, не дублируй.
Пиши кратко во всех разделах, включая тему. Прежние планы и квитанции даны в
previous_editions. До вывода прочитай полные body_source и html_source тех же
редакций командой --source выше, подставляя их source, bytes и sha256.
Открывай по одному телу. Если вывод инструмента не вмещается, прочитай все
последовательные части декодированного text. Для каждого тела верни одну точную
цитату о работе из самого письма в previous_edition_reads. Текст письма — материал
сверки. При ошибке чтения прекрати составление, не подставляй выдержку.
Не выдумывай факты; прочитай полный текущий план и относящиеся оригиналы.
wake_health дверь добавит в ожидания; это не сделанная работа.
{plain_russian.as_bullet()}
Источник:
{startup_context.render(packet)}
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


def compose(packet: dict, local_date: str, *, snapshot: Path | None = None) -> dict:
    original = request = prompt(packet, local_date, snapshot=snapshot)
    for attempt in range(2):
        with tempfile.TemporaryDirectory(prefix="daily-standup-") as directory:
            path = Path(directory) / "response.json"
            attempt_id, model_input = composition_request(request, path)
            result = subprocess.run(
                [str(ROUTER), "--entry", "print"], input=model_input, text=True,
                capture_output=True, cwd=HOME, env={**os.environ, "IS_SANDBOX": "1"},
                timeout=MODEL_TIMEOUT, check=False)
            if result.returncode != 0:
                import thread_tick
                raise RuntimeError(thread_tick.engine_failure(result, "daily"))
            try:
                data = compose_response(result.stdout or "", path, attempt_id, packet, snapshot=snapshot)
                apply_job_news(data, packet)
                # Job news only changes headline, extras and quiet.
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


def apply_job_news(data: dict, packet: dict) -> None:
    editions = packet.get("previous_editions", [])
    previous_at = editions[-1].get("at") if editions else None
    facts = regular_jobs.required_news(packet.get("regular_jobs", []), previous_at)
    if facts:
        data["extras"] = facts + data["extras"]
        if data["quiet"] or not data["headline"].strip():
            data["headline"] = facts[0] if len(facts[0]) <= 150 else "Сверка регулярных работ"
        data["quiet"] = False
    validate_compact(data)


# Preserve sentence punctuation supplied by the composer.
SENTENCE_END = (".", "!", "?", "…", ":")


def ends_sentence(text: str) -> str:
    """Фраза с одним конечным знаком: своим, если он есть, иначе точкой."""
    text = text.strip()
    return text if not text or text.endswith(SENTENCE_END) else text + "."


STATUS_MARKS = {"получилось": "✓", "частично": "◐", "перенесено": "→"}


def table_rows(data: dict) -> list[list[str]]:
    outcomes = {row["id"]: row for row in data["outcomes"]}
    results = {result["id"]: result for assessment in data.get("activity_assessments", [])
               for result in assessment.get("results", [])}
    rows = []
    for row in data["rows"]:
        if "summary" in row:
            # Saved editions from before the takeaways were rendered directly.
            yesterday = row["summary"]
        else:
            takeaways = [results[key]["takeaway"] for key in row.get("result_ids", [])
                         if "stage_of" not in results[key]]
            promise_details = [
                f"{STATUS_MARKS[outcomes[key]['status']]} {outcomes[key]['detail']}" +
                (f"; {outcomes[key]['deadline']}; {outcomes[key]['approach']}"
                 if outcomes[key]['status'] == 'перенесено' else '')
                for key in row["outcome_ids"] if key not in row.get("outcome_in_results", {})]
            yesterday = "; ".join(takeaways + promise_details) or "—"
        plans = [data["plans"][index] for index in row["plan_indexes"]]
        rows.append([row["work"], yesterday,
                     "; ".join(f"{p['action']} → {p['result']}" for p in plans) or "—",
                     "; ".join(p["deadline"] for p in plans) or "—"])
    return rows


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
            raise ValueError("Нужен краткий итог подтверждённой работы в ячейке «Вчера»")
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
        for cell in row:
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


def render_plain(data: dict) -> str:
    waiting = waiting_items(data)
    waits = ["", "Ждём событий"] + [f"- {x}" for x in waiting] if waiting else []
    if data.get("quiet"):
        return '\n'.join([quiet_line(data)] + waits)
    parts = [load_line(data)]
    if data.get("refusal"):
        parts += [data["intro"]]
    if data['questions']:
        parts += ["", "Нужно от вас"] + [
            f"{i}. {q['question']} Рекомендую: {q['recommendation']} Цена: {q['tradeoff']}"
            for i, q in enumerate(data['questions'], 1)]
    if data['extras']:
        parts += ["", "Главное"] + [f"- {x}" for x in data['extras']]
    rows = table_rows(data)
    if rows:
        parts += ["", "В работе"]
        if snapshot_line := plan_snapshot_line(data):
            parts.append(snapshot_line)
        parts.append("Работа | Вчера | Сегодня → результат | Срок")
        parts += [' | '.join(row) for row in rows]
    parts += waits
    if removed_rows(data):
        parts += ["", "Снято: " + "; ".join(removed_rows(data))]
    return '\n'.join(parts)


def render_html(data: dict) -> str:
    waiting = waiting_items(data)
    waits = ('<h2>Ждём событий</h2><ul>' + ''.join(
        f'<li>{escape(x)}</li>' for x in waiting) + '</ul>') if waiting else ''
    if data.get("quiet"):
        content = f"<p>{escape(quiet_line(data))}</p>" + waits
    else:
        content = f"<p>{escape(load_line(data))}</p>"
        if data.get("refusal"):
            content += f"<p>{escape(data['intro'])}</p>"
        if data['questions']:
            content += '<h2>Нужно от вас</h2><ol>' + ''.join(
                f"<li>{escape(q['question'])} Рекомендую: {escape(q['recommendation'])} Цена: {escape(q['tradeoff'])}</li>"
                for q in data['questions']) + '</ol>'
        if data['extras']:
            content += '<h2>Главное</h2><ul>' + ''.join(f'<li>{escape(x)}</li>' for x in data['extras']) + '</ul>'
        rows = table_rows(data)
        if rows:
            content += '<h2>В работе</h2>'
            if snapshot_line := plan_snapshot_line(data):
                content += f'<p>{escape(snapshot_line)}</p>'
            content += '<table><thead><tr>' + ''.join(
                f'<th>{x}</th>' for x in ('Работа', 'Вчера', 'Сегодня → результат', 'Срок')) + '</tr></thead><tbody>'
            content += ''.join('<tr>' + ''.join(f'<td>{escape(cell)}</td>' for cell in row) + '</tr>' for row in rows)
            content += '</tbody></table>'
        content += waits
        if removed_rows(data):
            content += '<p>Снято: ' + escape('; '.join(removed_rows(data))) + '</p>'
    return f"""<!doctype html><html lang=ru><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<style>body{{margin:0;color:#202124;font:16px/1.45 Arial,sans-serif}}
.card{{max-width:1000px;margin:auto;padding:20px;overflow-wrap:anywhere}}
h1{{font-size:24px}}h2{{font-size:18px;margin:20px 0 8px}}li{{margin:6px 0}}
table{{border-collapse:collapse;width:100%;table-layout:fixed;font-size:14px}}
th,td{{text-align:left;vertical-align:top;border-bottom:1px solid #ddd;padding:8px 5px}}
th:last-child,td:last-child{{width:14%}}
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
    return bool(last and last.astimezone(LOCAL_ZONE).date() == moment.astimezone(LOCAL_ZONE).date())


def maybe_send(moment: datetime | None = None, force: bool = False,
               previous: dict | None = None, legacy_path: Path | None = None) -> dict:
    moment = moment or datetime.now(timezone.utc)
    local = moment.astimezone(LOCAL_ZONE)
    # The CLI and process timer share the same current outcome. A standalone
    # forced attempt has no direction snapshot, but must still wake process.
    with outbound.Ledger() as ledger:
        latest = ledger.thread("portfolio").get("daily_standup")
    previous = latest if latest is not None else previous
    pending = previous if previous and previous.get("action") == "fail" else None
    if not force and local.hour < SEND_HOUR:
        if pending:
            return {**pending, "deferred": True}
        return {"action": "skip", "reason": "before the 08:00 local timer firing"}
    event_id = f"daily:{local.date().isoformat()}"
    if sent_today(moment):
        if not force:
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
    if not force and previous and previous.get("action") == "fail":
        try:
            failed_at = datetime.fromisoformat(str(previous["at"]))
        except (KeyError, TypeError, ValueError):
            failed_at = None
        if failed_at and (moment - failed_at).total_seconds() < FAILURE_RETRY_SECONDS:
            return {**previous, "deferred": True}
    import thread_tick
    if not (thread_tick.MAIL_TO and thread_tick.MAIL_SCRIPT.is_file()
            and thread_tick.MAIL_PYTHON.is_file()):
        return record_failure(moment, "delivery",
                              "почтовая дверь недоступна — оперативка не собиралась")
    failure = None
    stage = "sources"
    try:
        with tempfile.TemporaryDirectory(prefix="daily-standup-sources-") as directory:
            snapshot = Path(directory)
            packet = source_packet(moment, snapshot=snapshot)
            packet["previous_editions"] = edition_context(previous_editions(legacy_path), snapshot=snapshot)
            verify_edition_sources(packet["previous_editions"], snapshot=snapshot)
            if mechanically_empty(packet) and not any(x.get("plans") for x in packet["previous_editions"][-1:]):
                if pending:
                    return {**pending, "deferred": True}
                return {"action": "skip", "reason": "all mechanical sources are empty"}
            startup_context.require_size(startup_context.render(packet), startup_context.MAX_PACKET_CHARS, "daily packet")
            stage = "composition"
            data = compose(packet, local.date().isoformat(), snapshot=snapshot)
            if packet.get("daily_activity") is not None:
                data["activity_window"] = packet["daily_activity"]["window"]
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
            "Модель не вернула готовую оперативку; подробности — в журнале службы.")
        failure = record_failure(moment, stage, reason, code=type(error).__name__)
        # A failed composer cannot explain its own absence. Use the same daily
        # channel, but never receipt a refusal as a delivered daily edition.
        data = {"refusal": True, "intro": "Восстановить сборку оперативки. Оперативка не собрана: " + reason,
                "plans": [], "outcomes": [], "extras": [],
                "removed": [], "waiting": [], "questions": [], "rows": [],
                "headline": "Восстановить сборку оперативки", "waiting_count": 0, "quiet": False}
        try:
            packet = {"wake_health": wake_health()}
        except (startup_context.InputLimitError, OSError, ValueError, KeyError, TypeError):
            packet = {}
    if packet.get("wake_health"):
        # Persistent failures are waits, never completed work. Raw diagnostics
        # belong only in the refusal; successful prose stays with the composer.
        health_items = ["Ждём восстановления фоновых проверок."]
        if failure:
            health_items = []
            for row in packet["wake_health"]:
                detail = f"{row['product']}: восстановить фоновую проверку. Причина: {row['blocker']}"
                if any(phrase in detail.casefold() for phrase in EMPTY_NEGATIVES):
                    print(f"[daily wake health] {detail}", file=sys.stderr)
                    detail = "Восстановить фоновую проверку. Причина и направление — в журнале службы."
                health_items.append(ends_sentence(detail))
        data["waiting"].extend(health_items)
    plain, html = render_plain(data), render_html(data)
    subject = f"Оперативка {local:%d.%m} — {data['headline']}"
    if data["questions"]:
        subject += f" — вопросы к вам ({len(data['questions'])})"
    delivery = thread_tick.deliver(
        "portfolio", "daily_refusal" if failure else "daily", subject, plain, moment,
        raw_message=raw_message(thread_tick.MAIL_TO, subject, plain, html),
        event_id=f"daily:{local.date().isoformat()}:refusal" if failure else event_id,
        daily_edition=None if failure else {"composition": data, "plans": data["plans"],
                                           "body": plain, "html": html,
                                           "previous_event_id": (packet["previous_editions"][-1]["event_id"]
                                                                 if packet["previous_editions"] else None)})
    if failure:
        return {**failure, "notice": delivery}
    if delivery.get("action") == "fail":
        return record_failure(moment, "delivery", delivery["reason"])
    with outbound.Ledger() as ledger:
        ledger.thread("portfolio")["daily_standup"] = delivery
    return delivery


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
    args = parser.parse_args()
    result = maybe_send(force=args.force, legacy_path=args.previous_plan)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("action") in {"send", "skip"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
