"""One morning's evidence inventory and coverage, not another task lifecycle.

The full task index supplies addresses. File freshness only selects candidates;
the existing standup composer reads originals and decides meaning. Its complete
assessment is bound to source bytes and to the visible results before delivery.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

import product_memory
import startup_context

# Current primary reports only. Never recurse through evidence, repository
# copies, archives or child transcripts. Other primary proof is reached through
# a product checkpoint receipt or addressable product records, not a filename guess.
REPORTS = ("task.md", "findings.md", "verification.md", "sources.md", "trace.md",
           "status.json", "progress.json", "review-findings.json")
# Paths of the public facts owner's append-only streams; only stat them here.
# Interpretation and paging remain task_engine.facts, via task_news.
FACT_PATHS = (".runner/runner.json", ".runner/terminal-runs.jsonl", "reviews/rounds.jsonl",
              "reviews/admissions.jsonl", "reviews/infrastructure-obligations.jsonl", "phases.json")
MAX_SOURCE_BYTES = 2_000_000
MAX_FACT_PAGES = 32


def instant(value: str) -> datetime:
    value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        raise ValueError("Время результата требует явный часовой пояс")
    return value


def source(path: Path, *, quote: str | None = None) -> dict:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_SOURCE_BYTES + 1)
        if len(raw) > MAX_SOURCE_BYTES:
            raise ValueError("источник превышает предел чтения 2000000 байт")
        text = raw.decode("utf-8")
    except (OSError, UnicodeError, ValueError) as error:
        raise startup_context.InputLimitError(f"не прочитан источник суток {path}: {error}") from error
    if quote is not None and quote not in text:
        raise ValueError(f"Цитата отсутствует в источнике {path}")
    return {"source": str(path), "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw), "chars": len(text)}


def collect(moment: datetime, zone: str) -> dict:
    import process_map_state as observer
    import task_news
    import thread_tick

    if moment.tzinfo is None:
        raise ValueError("Сбор результатов требует время с часовым поясом")
    end = moment.astimezone(timezone.utc)
    start = end - timedelta(hours=24)
    config = product_memory.installation().get("threads", {})
    catalogue = observer.query_tasks(["--status", "all"], limit=None, strict=True)
    tasks = {}
    for task in catalogue:
        key = str(task["id"])
        if key in tasks:
            raise ValueError("Повторный id в полном каталоге задач")
        path = (product_memory.tasks_repo() / task["path"]).resolve(strict=True)
        if not path.is_relative_to((product_memory.tasks_repo() / "tasks").resolve()):
            raise ValueError("Каталог содержит путь вне системы задач")
        tasks[key] = (task, path)

    # A product check/install/delivery can leave the task's root untouched.
    # Its existing checkpoint carries both task identity and primary proof.
    receipts: dict[str, list[dict]] = {}
    for name in config:
        path = thread_tick.STATE_DIR / f"{name}.json"
        if not path.exists():
            continue
        state = json.loads(path.read_text(encoding="utf-8"))
        for key, record in state.get("task_news", {}).get("tasks", {}).items():
            handled = [record.get("last_outcome")] + list(record.get("handled_pending", {}).values())
            for item in handled:
                outcome = (item or {}).get("outcome", {})
                stamp = outcome.get("checked_at")
                if stamp and start < instant(stamp) <= end:
                    if key not in tasks:
                        raise ValueError(f"Квитанция ссылается на отсутствующую задачу {key}")
                    proof = source(Path(outcome["source"]))
                    if proof["sha256"] != outcome["sha256"]:
                        raise ValueError(f"Источник квитанции изменился: {proof['source']}")
                    receipts.setdefault(key, []).append({"at": stamp, "checkpoint": str(path),
                                                         "direction": name, "proof": proof})

    candidates = []
    for key, (task, directory) in tasks.items():
        paths = [directory / name for name in REPORTS if (directory / name).exists()]
        # Manual product checks also have task-local records without a run or
        # a task_news receipt. List at most two directory levels by address;
        # never walk archived trees or read unknown bodies here.
        product_records = []
        product_dir = directory / "product-owner"
        if product_dir.is_dir():
            entries = list(product_dir.iterdir())
            for entry in list(entries):
                if (entry.is_dir() and not entry.is_symlink()
                        and entry.stat().st_mtime > start.timestamp()):
                    entries.extend(entry.iterdir())
            product_records = [{"source": str(entry)}
                               for entry in entries if entry.is_file()
                               and entry.suffix in {".md", ".json", ".jsonl", ".txt"}
                               and entry.stat().st_mtime > start.timestamp()]
        # Candidate freshness is deliberately broader than an action's date.
        # A concurrent/future write cannot hide an earlier action in its body.
        probes = paths + [directory / name for name in FACT_PATHS if (directory / name).exists()]
        fresh = any(path.stat().st_mtime > start.timestamp() for path in probes)
        if not fresh and key not in receipts and not product_records:
            continue
        originals = {str(path): source(path) for path in paths}
        if str(directory / "task.md") not in originals:
            raise ValueError(f"Нет первичной постановки {directory / 'task.md'}")
        for receipt in receipts.get(key, []):
            originals[receipt["proof"]["source"]] = receipt["proof"]
        events, cursors = [], {}
        for _ in range(MAX_FACT_PAGES):
            page = task_news.engine_facts(directory, cursors)
            # Protocol timestamps only; an event is context, never proof that
            # the task achieved a result. The composer must read the reports.
            for event in page["events"]:
                stamps = [event["fact"].get(field) for field in
                          ("recorded_at", "finished_at", "started_at", "child_started_at")]
                if any(start < instant(stamp) <= end for stamp in stamps if stamp):
                    events.append(event)
            startup_context.require_size(startup_context.render(events),
                                         startup_context.MAX_PACKET_CHARS, "daily task facts")
            if not page["more"]:
                break
            if page["cursors"] == cursors:
                raise ValueError(f"Неполная страница событий задачи {key}")
            cursors = page["cursors"]
        else:
            raise startup_context.InputLimitError(f"События задачи {key} не помещаются; охват суток неполон")
        candidates.append({"id": key, "title": task["title"], "projects": task.get("projects", []),
                           "sources": list(originals.values()), "events": events,
                           "product_records": startup_context.compact_records(product_records) if product_records else {},
                           "receipts": receipts.get(key, [])})
    result = {"window": {"start": start.isoformat(), "end": end.isoformat(),
                         "timezone": zone, "interval": "(start,end]"},
              "directions": {name: {field: value.get(field, []) for field in
                                    ("title", "projects", "products")}
                             for name, value in config.items()},
              "catalogue_count": len(tasks), "candidates": candidates}
    startup_context.require_size(startup_context.render(result),
                                 startup_context.MAX_PACKET_CHARS, "daily activity inventory")
    return result


def validate(data: dict, inventory: dict) -> None:
    """Check identities, dated citations and visible coverage; never infer meaning."""
    candidates = {row["id"]: row for row in inventory["candidates"]}
    decisions = data.get("activity_assessments")
    results = data.get("daily_results")
    if not isinstance(decisions, list) or not isinstance(results, list):
        raise ValueError("Нужна оценка всей выборки и видимые итоги суток")
    ids = [row["id"] for row in decisions]
    if sorted(ids) != sorted(candidates):
        raise ValueError("Каждый кандидат суток требует ровно одну оценку; чужие id запрещены")
    start, end = (instant(inventory["window"][key]) for key in ("start", "end"))
    confirmed, duplicates = set(), []
    for row in decisions:
        disposition = row["disposition"]
        if disposition not in {"result", "no_change", "outside_scope", "duplicate", "insufficient"}:
            raise ValueError("Неизвестный исход проверки работы за сутки")
        if not isinstance(row.get("reason"), str) or not row["reason"].strip():
            raise ValueError("Каждая оценка требует объяснение по первичным фактам")
        if disposition == "insufficient":
            raise ValueError(f"Неполные источники задачи {row['id']}: {row['reason']}")
        if disposition == "result":
            confirmed.add(row["id"])
            if not start < instant(row["at"]) <= end:
                raise ValueError("Действие вне общего окна суток")
        if disposition == "duplicate":
            duplicates.append(row.get("duplicate_of"))
        # Even a 'no change' decision has to cite what was actually checked.
        originals = {item["source"]: item for item in candidates[row["id"]]["sources"]}
        if not isinstance(row.get("evidence"), list) or not row["evidence"]:
            raise ValueError("Оценка без прочитанного первичного источника")
        required = {path for path, ref in originals.items()
                    if Path(path).name in {"findings.md", "verification.md"} and ref["chars"]}
        if not required.issubset({citation["source"] for citation in row["evidence"]}):
            raise ValueError("Оценка требует чтение и цитаты полных findings/verification при наличии")
        for citation in row["evidence"]:
            path, quote = citation["source"], citation["quote"]
            if not isinstance(quote, str) or not quote.strip() or len(quote) > 2000:
                raise ValueError("Нужна точная цитата до2000 знаков")
            if path not in originals:
                # Addressable follow-up proof, not recursive discovery. A
                # returned digest binds the exact bytes opened by the model.
                root = Path(candidates[row["id"]]["sources"][0]["source"]).parent
                resolved = Path(path).resolve(strict=True)
                if (not resolved.is_relative_to(root)
                        or any(part in {".runner", "test-runtime", "source", ".git"}
                               for part in resolved.relative_to(root).parts)
                        or resolved.suffix not in {".md", ".json", ".jsonl", ".txt"}):
                    raise ValueError("Дополнительное основание требует адрес внутри задачи и точный SHA256")
                observed = source(resolved, quote=quote)
                if citation.get("sha256") != observed["sha256"]:
                    raise ValueError("Дополнительное основание изменилось или SHA256 неверен")
            elif source(Path(path), quote=quote) != originals[path]:
                raise ValueError(f"Источник суток изменился во время сборки: {path}")
    if any(key not in confirmed for key in duplicates):
        raise ValueError("Повтор требует ссылку на подтверждённую работу этой выборки")
    visible = []
    for row in results:
        if row.get("direction") not in inventory["directions"]:
            raise ValueError("Итог относится к исключённому или чужому направлению")
        if not isinstance(row.get("task_ids"), list) or not row["task_ids"]:
            raise ValueError("Итог суток требует подтверждённые работы")
        for key, bound in (("work", 90), ("detail", 600)):
            value = row.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > bound or len(value.splitlines()) != 1:
                raise ValueError(f"Итог суток требует короткое поле {key} до {bound} знаков")
        if not isinstance(row.get("outcome_ids"), list):
            raise ValueError("Итог суток требует явную связь с прежними обещаниями")
        visible.extend(row["task_ids"])
    if sorted(visible) != sorted(confirmed):
        raise ValueError("Каждая подтверждённая работа суток должна быть видна ровно один раз")
    if confirmed and data.get("quiet"):
        raise ValueError("Тихий день скрывает подтверждённые результаты")
