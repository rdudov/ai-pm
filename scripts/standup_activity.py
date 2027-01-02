"""One morning's evidence inventory and coverage, not another task lifecycle.

The full task index supplies addresses. File freshness only selects candidates;
the existing standup composer reads originals and decides meaning. Its complete
assessment is bound to source bytes and to the visible results before delivery.
"""
from __future__ import annotations

import argparse
import codecs
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat

import product_memory
import product_goal
import startup_context

# Current primary reports only. Never recurse through evidence, repository
# copies, archives or child transcripts. Other primary proof is reached through
# fixed product record addresses, goal links and checkpoint receipts.
REPORTS = ("task.md", "findings.md", "verification.md", "sources.md", "trace.md",
           "status.json", "progress.json", "review-findings.json")
# Paths of the public facts owner's append-only streams; only stat them here.
# Interpretation and paging remain task_engine.facts, via task_news.
FACT_PATHS = (".runner/runner.json", ".runner/terminal-runs.jsonl", "reviews/rounds.jsonl",
              "reviews/admissions.jsonl", "reviews/infrastructure-obligations.jsonl", "phases.json")
MAX_SOURCE_BYTES = 2_000_000
SOURCE_PART_BYTES = 240_000
MAX_FACT_PAGES = 32
# Keep small days inline. Larger lists use whole JSON records in the source
# snapshot; a record larger than the page target still keeps the hard cap.
INLINE_ACTIVITY_CHARS = 80_000
ACTIVITY_PAGE_CHARS = 24_000


class SourceUnavailable(ValueError):
    """This inventory cannot support the assessment."""


def instant(value: str) -> datetime:
    value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        raise ValueError("Время результата требует явный часовой пояс")
    return value


def read_source(path: Path, *, prefix_bytes: int | None = None) -> bytes:
    """Read a whole bounded file or an exact byte range."""
    filename, marker, span = str(path).partition("#bytes=")
    try:
        offset, length = (map(int, span.split(",")) if marker else (0, prefix_bytes))
        if offset < 0 or (marker and (prefix_bytes is not None or length == 0)):
            raise ValueError("неверный байтовый адрес источника")
        if length is not None and not 0 <= length <= MAX_SOURCE_BYTES:
            raise ValueError("неверная длина диапазона источника")
        with Path(filename).open("rb") as handle:
            handle.seek(offset)
            raw = handle.read(MAX_SOURCE_BYTES if length is None else length)
            if length is None and len(raw) == MAX_SOURCE_BYTES and handle.read(1):
                raise ValueError("источник превышает предел чтения 2000000 байт")
        if length is not None and len(raw) != length:
            raise ValueError("неполная запись источника")
        return raw
    except (OSError, ValueError) as error:
        raise startup_context.InputLimitError(f"не прочитан источник суток {path}: {error}") from error


def snapshot_address(snapshot: Path, path: Path, size: int, sha256: str) -> Path:
    identity = f"{path}\0{size}\0{sha256}".encode()
    return snapshot / hashlib.sha256(identity).hexdigest()


def source(path: Path, *, quote: str | None = None, snapshot: Path | None = None) -> dict:
    if snapshot is not None and "#bytes=" not in str(path):
        try:
            if path.stat().st_size > MAX_SOURCE_BYTES:
                return freeze_large_source(path, snapshot, quote=quote)
        except (OSError, UnicodeError) as error:
            raise startup_context.InputLimitError(f"не прочитан источник суток {path}: {error}") from error
    return inventory_source(path, read_source(path), quote=quote, snapshot=snapshot)


def file_version(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def freeze_large_source(path: Path, snapshot: Path, *, quote: str | None) -> dict:
    """Freeze a single file version in UTF-8 ranges with a whole-file identity."""
    digest = hashlib.sha256()
    parts, offset, chars = [], 0, 0
    with path.open("rb") as handle:
        info = os.fstat(handle.fileno())
        size = info.st_size
        if not stat.S_ISREG(info.st_mode):
            raise startup_context.InputLimitError(f"Требуется обычный источник суток: {path}")
        if size <= MAX_SOURCE_BYTES:
            return inventory_source(path, read_source(path), quote=quote, snapshot=snapshot)
        while offset < size:
            requested = min(SOURCE_PART_BYTES, MAX_SOURCE_BYTES, size - offset)
            raw = handle.read(requested)
            if len(raw) != requested:
                raise startup_context.InputLimitError(f"Неполная запись источника суток: {path}")
            # A range must decode independently. Leave at most three bytes of a
            # split code point for the next range.
            text, length = codecs.utf_8_decode(raw, "strict", offset + requested == size)
            if length == 0:
                raise startup_context.InputLimitError(f"Не помещается символ источника суток: {path}")
            if length < requested:
                raw = raw[:length]
                handle.seek(length - requested, os.SEEK_CUR)
            ref = inventory_source(Path(f"{path}#bytes={offset},{length}"), raw, snapshot=snapshot)
            parts.append({key: ref[key] for key in ("bytes", "sha256")})
            digest.update(raw)
            offset += length
            chars += len(text)
        if file_version(os.fstat(handle.fileno())) != file_version(info):
            raise startup_context.InputLimitError(f"Источник изменился во время сбора: {path}")
    ref = {"source": str(path), "sha256": digest.hexdigest(), "bytes": size, "chars": chars, "parts": parts}
    if quote is not None:
        verify_large_citations(ref, {quote}, snapshot, require_reads=False)
    return ref


def inventory_source(path: Path, raw: bytes, *, snapshot: Path | None, quote: str | None = None) -> dict:
    if len(raw) > MAX_SOURCE_BYTES:
        raise startup_context.InputLimitError(f"Источник суток превышает предел чтения: {path}")
    text = source_text(path, raw)
    if quote is not None and quote not in text:
        raise ValueError(f"Цитата отсутствует в источнике {path}")
    digest = hashlib.sha256(raw).hexdigest()
    if snapshot is not None:
        address = snapshot_address(snapshot, path, len(raw), digest)
        if not address.exists():
            address.write_bytes(raw)
    return {"source": str(path), "sha256": digest,
            "bytes": len(raw), "chars": len(text)}


def source_text(path: Path, raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeError as error:
        raise startup_context.InputLimitError(f"не прочитан источник суток {path}: {error}") from error


def read_inventory_source(path: Path, size: int, sha256: str, *, snapshot: Path | None = None) -> str:
    """Open the inventoried bytes for both composition and citation checks."""
    if not 0 <= size <= MAX_SOURCE_BYTES or re.fullmatch(r"[a-f0-9]{64}", sha256) is None:
        raise startup_context.InputLimitError(f"Неверный размер или SHA256 источника суток: {path}")
    if snapshot is not None:
        address = snapshot_address(snapshot, path, size, sha256)
        try:
            fd = os.open(address, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size:
                    raise ValueError("снимок требует полный собственный обычный файл")
                raw = handle.read(size)
                if handle.read(1):
                    raise ValueError("снимок вышел за указанный размер")
        except (OSError, ValueError) as error:
            raise startup_context.InputLimitError(f"Не прочитан снимок источника суток {path}: {error}") from error
    elif "#bytes=" in str(path):
        raw = read_source(path)
    elif path.suffix == ".json" and path.parent.resolve() == product_goal.root().resolve():
        raw = read_source(path)
        if hashlib.sha256(raw).hexdigest() != sha256:
            # The owner archives a complete predecessor before publishing its
            # replacement. Require a readable current record of the same goal.
            try:
                current = json.loads(source_text(path, raw))
                if not isinstance(current, dict) or current.get("id") != path.stem:
                    raise ValueError("адрес цели не совпадает с записью")
            except ValueError as error:
                raise startup_context.InputLimitError(f"Повреждена текущая цель {path}: {error}") from error
            history = product_goal.root() / "history" / path.stem
            raw = read_source(product_memory.archive_address(path, history, sha256))
    else:
        raw = read_source(path, prefix_bytes=size)
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha256:
        raise startup_context.InputLimitError(f"Не совпадают байты описи суток: {path}")
    return source_text(path, raw)


def source_parts(ref: dict):
    filename = ref["source"].partition("#bytes=")[0]
    offset = 0
    for part in ref["parts"]:
        length = part["bytes"]
        yield {**part, "source": f"{filename}#bytes={offset},{length}"}
        offset += length


def receipt_versions(path: Path, checksums: set[str], *, snapshot: Path | None) -> tuple[dict, dict]:
    """Resolve legacy checksums against exact prefixes of the current inventory."""
    current = source(path, snapshot=snapshot)
    versions = {current["sha256"]: current}
    pending = checksums - versions.keys()
    if not pending:
        return current, versions

    # Legacy receipts have no length. Advance one hash state through the
    # inventoried bytes, checking all outstanding receipts at each byte boundary.
    digest = hashlib.sha256()
    offset = chars = 0
    parts = []
    split = "parts" in current
    for part in source_parts(current) if split else [current]:
        text = read_inventory_source(Path(part["source"]), part["bytes"], part["sha256"], snapshot=snapshot)
        raw = text.encode("utf-8")
        for end in range(1, len(raw) + 1):
            digest.update(raw[end - 1:end])
            checksum = digest.hexdigest()
            if checksum not in pending:
                continue
            length = offset + end
            address = Path(f"{path}#bytes=0,{length}")
            if split:
                last = inventory_source(Path(f"{path}#bytes={offset},{end}"), raw[:end], snapshot=snapshot)
                version = {"source": str(address), "bytes": length, "sha256": checksum,
                           "chars": chars + last["chars"],
                           "parts": [*parts, {"bytes": end, "sha256": last["sha256"]}]}
            else:
                version = inventory_source(address, raw[:end], snapshot=snapshot)
            versions[checksum] = version
            pending.remove(checksum)
            if not pending:
                return current, versions
        parts.append({"bytes": part["bytes"], "sha256": part["sha256"]})
        offset += len(raw)
        chars += len(text)
    raise ValueError(f"Источник квитанции изменился: {path}")


def part_read_marker(snapshot: Path, part: dict) -> Path:
    return snapshot_address(snapshot, Path(part["source"]), part["bytes"], part["sha256"]).with_suffix(".read")


def large_source_chunks(ref: dict, snapshot: Path | None, *, require_reads: bool = False):
    if snapshot is None:
        raise startup_context.InputLimitError(f"Для большого источника нужен снимок: {ref['source']}")
    digest = hashlib.sha256()
    size = chars = 0
    unread = []
    for index, part in enumerate(source_parts(ref), start=1):
        text = read_inventory_source(Path(part["source"]), part["bytes"], part["sha256"], snapshot=snapshot)
        raw = text.encode("utf-8")
        digest.update(raw)
        size += len(raw)
        chars += len(text)
        if require_reads and not part_read_marker(snapshot, part).is_file():
            unread.append(index)
        yield text
    if (size, chars, digest.hexdigest()) != (ref["bytes"], ref["chars"], ref["sha256"]):
        raise startup_context.InputLimitError(f"Не совпадают полные байты описи суток: {ref['source']}")
    if unread:
        raise ValueError(f"Дочитай части {unread} источника {ref['source']} через --source-id и --part")


def verify_large_citations(ref: dict, quotes: set[str], snapshot: Path | None, *, require_reads: bool) -> None:
    overlap = max(map(len, quotes)) - 1
    tail = ""
    for text in large_source_chunks(ref, snapshot, require_reads=require_reads):
        window = tail + text
        quotes = {quote for quote in quotes if quote not in window}
        tail = window[-overlap:] if overlap and quotes else ""
    if quotes:
        raise ValueError(f"Цитата отсутствует в байтах описи суток: {ref['source']}")


def additional_source(path: Path, roots: list[Path]) -> Path:
    resolved = path.resolve(strict=True)
    allowed = next((base for base in roots if resolved.is_relative_to(base)), None)
    if (allowed is None
            or any(part in {".runner", "test-runtime", "source", ".git"}
                   for part in resolved.relative_to(allowed).parts)
            or resolved.suffix not in {".md", ".json", ".jsonl", ".txt"}):
        raise ValueError("Дополнительное основание требует адрес внутри задачи и точный SHA256")
    return resolved


def cites_gmail_id(text: str, message_id: str) -> bool:
    # Match the formal identifier whole, rather than a prefix of another id.
    return bool(re.search(rf"(?<![A-Za-z0-9_-]){re.escape(message_id)}(?![A-Za-z0-9_-])", text))


def cites_gmail_id_in_parts(ref: dict, snapshot: Path | None, message_id: str) -> bool:
    # Preserve the formal token's neighbours across ranges. An underscore at
    # an artificial edge prevents it being mistaken for a token boundary.
    tail = ""
    found = False
    for text in large_source_chunks(ref, snapshot):
        window = tail + text
        found = found or cites_gmail_id(window + "_", message_id)
        tail = "_" + window[-(len(message_id) + 1):]
    return found or cites_gmail_id(tail, message_id)


def gmail_receipt(message_id: str) -> dict:
    import thread_tick

    if not isinstance(message_id, str) or re.fullmatch(r"[A-Za-z0-9_-]+", message_id) is None:
        raise ValueError("Неверный идентификатор квитанции Gmail")
    fallback = product_memory.tasks_repo() / ".state/gmail/product-owner/sent"
    store = Path(os.environ.get("GMAIL_SENT_DIR") or fallback).expanduser().resolve()
    path = store / message_id / "metadata.json"
    primary = thread_tick.STATE_DIR.parent.resolve() / "standup-gmail-headers" / f"{message_id}.json"
    try:
        if any(p.resolve(strict=True) != p or not p.is_file() for p in (path, primary)):
            raise ValueError("Неверный адрес квитанции Gmail")
        raw = read_source(path)
        metadata = json.loads(raw)
        primary_raw = read_source(primary)
        message = json.loads(primary_raw)
        if (not isinstance(metadata, dict) or metadata.get("message_id") != message_id
                or not all(isinstance(metadata.get(key), str) and metadata[key].strip()
                           for key in ("thread_id", "rfc_message_id", "from"))
                or message["id"] != message_id or message["threadId"] != metadata["thread_id"]
                or not isinstance(message["labelIds"], list) or "SENT" not in message["labelIds"]):
            raise ValueError("Не подтверждена идентичность отправленного письма")
        # The local mirror may contain a fallback or a retained Date. Only the
        # product owner's addressed Gmail metadata response can date this send.
        headers = message["payload"]["headers"]
        if not isinstance(headers, list):
            raise ValueError("Нет исходных заголовков отправленного письма")
        identity = {"message-id": metadata["rfc_message_id"], "from": metadata["from"]}
        for name, value in identity.items():
            if [h["value"] for h in headers if h["name"].lower() == name] != [value]:
                raise ValueError("Не совпадают исходные заголовки отправленного письма")
        date_header, = [h["value"] for h in headers if h["name"].lower() == "date"]
        date = parsedate_to_datetime(date_header)
        if date.tzinfo is None:
            raise ValueError("Дата Gmail требует явный часовой пояс")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RuntimeError) as error:
        raise SourceUnavailable(f"Нет подтверждённого исходного Date отправленного письма Gmail {message_id}") from error
    return {"receipt": {"message_id": message_id, "source": str(path),
                        "sha256": hashlib.sha256(raw).hexdigest(),
                        "date_source": str(primary), "date_sha256": hashlib.sha256(primary_raw).hexdigest()},
            "at": date.astimezone(timezone.utc).isoformat()}


def validate_gmail_delivery(result: dict, evidence: list[dict], root: Path) -> None:
    reported = result["gmail_receipt"]
    message_id = reported.get("message_id") if isinstance(reported, dict) else None
    if not isinstance(message_id, str) or not message_id:
        raise ValueError("Квитанция Gmail требует цитату подтверждения этой доставки из задачи")
    proof = next((Path(item["source"]) for item in evidence
                  if Path(item["source"]).is_relative_to(root) and cites_gmail_id(item["quote"], message_id)), None)
    if proof is None:
        raise ValueError("Квитанция Gmail требует цитату подтверждения этой доставки из задачи")
    additional_source(Path(str(proof).partition("#bytes=")[0]), [root])
    actual = gmail_receipt(message_id)
    if reported != actual["receipt"] or instant(result["at"]) != instant(actual["at"]):
        raise ValueError("Дата или байты квитанции Gmail не совпадают с доставкой")


def goal_journal(start: datetime, *, snapshot: Path | None = None):
    """Recent append-ordered owner records; seek past years of earlier history.

    product_goal._save writes aware UTC `at` under the goal lock. The suffix is
    read backwards in blocks; no second journal, cursor or retention policy.
    """
    path = product_goal.root() / product_goal.JOURNAL
    if not path.exists():
        return
    with path.open("rb") as handle:
        cursor = handle.seek(0, 2)
        buffer = b""
        while cursor:
            lower = max(0, cursor - 65536)
            handle.seek(lower)
            buffer = handle.read(cursor - lower) + buffer
            cursor = lower
            lines = buffer.splitlines(keepends=True)
            buffer = lines.pop(0) if cursor else b""
            position = cursor + len(buffer) + sum(map(len, lines))
            if len(buffer) > MAX_SOURCE_BYTES:
                raise startup_context.InputLimitError("Запись журнала целей превышает предел чтения")
            for raw in reversed(lines):
                position -= len(raw)
                record = json.loads(raw)
                if instant(record["at"]) <= start:
                    return
                ref = source(Path(f"{path}#bytes={position},{len(raw)}"), snapshot=snapshot)
                yield record, ref


def goal_observations(start: datetime, tasks: dict, directions: dict, *, snapshot: Path | None = None) -> dict:
    """Current/closed sources and each dated transition in the existing journal."""
    goals = {}
    for goal in product_goal.load_all():
        if goal.get("unreadable"):
            raise ValueError(f"Не прочитана цель {goal['id']}; охват суток неполон")
        goals[str(goal["id"])] = goal
    # The tolerant general panel reader can ignore non-object JSON. A morning's
    # coverage cannot silently lose such a current record.
    if {path.stem for path in product_goal.root().glob("*.json")} != set(goals):
        raise ValueError("Неполный каталог целей; охват суток неизвестен")
    records = [(goal, source(product_goal.root() / f"{goal['id']}.json", snapshot=snapshot))
               for goal in goals.values() if goal.get("thread") in directions]
    for record, ref in goal_journal(start, snapshot=snapshot):
        goal = goals.get(str(record["goal"]))
        if goal is None:
            raise ValueError(f"Нет цели из журнала {record['goal']}")
        if goal.get("thread") in directions:
            records.append(({**record, "main_task": record.get("task", goal.get("main_task")),
                             "id": goal["id"]}, ref))
    observations: dict[str, dict] = {}
    proofs: dict[Path, tuple[tuple, dict]] = {}
    for record, ref in records:
        fresh = "#bytes=" in ref["source"] or Path(ref["source"]).stat().st_mtime > start.timestamp()
        links = [(record.get("main_task"), record)]
        links.extend((item["task"], item) for item in record.get("correctives", []))
        for ids in record.get("settled_correctives", {}).values():
            for key in ids:
                version = record.get("corrective_versions", {}).get(str(key), 1)
                archived = product_goal.corrective_history(str(record["id"]), key, version)
                if archived.stat().st_mtime > start.timestamp():
                    links.append((key, {"src": str(archived)}))
        for key, linked in links:
            if key is None:
                continue
            key = str(key)
            # src is a structured address field, never a phrase to classify.
            pending, addresses = [linked], set()
            while pending:
                value = pending.pop()
                if isinstance(value, dict):
                    if isinstance(value.get("src"), str):
                        addresses.add(value["src"])
                    pending.extend(item for name, item in value.items()
                                   if name != "correctives" and isinstance(item, (dict, list)))
                elif isinstance(value, list):
                    pending.extend(value)
            paths = {}
            for address in sorted(addresses):
                target = Path(address.partition("#")[0])
                if not target.is_absolute():
                    target = (product_memory.root().joinpath(*target.parts[1:])
                              if target.parts and target.parts[0] == "content" else
                              product_goal.root() / target if target.parts and target.parts[0] == "history"
                              else product_memory.HOME / target)
                try:
                    available = target.is_file()
                except OSError as error:
                    # src also permits an owner's prose reference. Keep it
                    # verbatim on a fresh decision for contextual resolution;
                    # a failed path probe is never evidence of a result.
                    if fresh:
                        raise startup_context.InputLimitError(
                            f"Не прочитан источник свежей цели {target}: {error}") from error
                    available = False
                if available and target.suffix in {".md", ".json", ".jsonl", ".txt"}:
                    target = target.resolve(strict=True)
                    boundary = (product_memory.tasks_repo() / "tasks").resolve()
                    parts = (target.relative_to(boundary).parts if target.is_relative_to(boundary)
                             else target.relative_to(product_goal.root().resolve()).parts
                             if target.is_relative_to(product_goal.root().resolve()) else target.parts)
                    if any(part in {".runner", "test-runtime", "source", ".git"} for part in parts):
                        raise ValueError(f"Основание цели указывает на недопустимый источник: {target}")
                    paths[target] = target.stat()
            if not fresh and not any(info.st_mtime > start.timestamp() for info in paths.values()):
                continue
            if key not in tasks:
                raise ValueError(f"Цель ссылается на отсутствующую задачу {key}")
            units = observations.setdefault(key, {})
            for path, info in paths.items():
                version = file_version(info)
                if path not in proofs:
                    proofs[path] = (version, source(path, snapshot=snapshot))
                elif proofs[path][0] != version:
                    raise startup_context.InputLimitError(f"Источник изменился во время сбора: {path}")
            for proof in [proofs[path][1] for path in paths] or [ref]:
                # Journal transitions without a separate file share one goal's
                # chronological reading. Every exact record remains mandatory.
                identity = proof["source"] if paths or "#bytes=" not in ref["source"] else "goal:" + str(record["id"])
                unit = units.setdefault(identity, {
                    "id": key + ":" + hashlib.sha256(identity.encode()).hexdigest()[:16],
                    **({"primary_source": identity} if not identity.startswith("goal:") else {}), "sources": {},
                    "history": str(product_goal.root() / "history" / str(record["id"]))})
                unit["sources"][ref["source"]] = ref
                unit["sources"][proof["source"]] = proof
    return {key: [{**unit, "sources": list(unit["sources"].values())}
                  for unit in units.values()] for key, units in observations.items()}


def source_references(inventory: dict) -> dict:
    return {item["id"]: {**{key: value for key, value in item.items() if key not in {"id", "name"}},
                         "source": str(Path(group["directory"]) / item["name"])}
            for group in inventory.get("source_catalog", {}).get("directories", [])
            for item in group["files"]}


def assessment_units(inventory: dict) -> dict:
    """One root reading plus every distinct goal/checkpoint primary source."""
    result = {}
    references = source_references(inventory)
    for candidate in inventory["candidates"]:
        root_ref = candidate["sources"][0]
        root = str(Path((references[root_ref] if isinstance(root_ref, str) else root_ref)["source"]).parent)
        for original in [candidate, *candidate.get("observations", [])]:
            unit = {**original, "sources": [references[key] if isinstance(key, str) else key
                                            for key in original["sources"]]}
            if "primary_source" in unit and references:
                unit["primary_source"] = references[unit["primary_source"]]["source"]
            if "history" in unit and "goal_history_root" in inventory:
                unit["history"] = str(Path(inventory["goal_history_root"]) / unit["history"])
            if unit["id"] in result:
                raise ValueError("Повторный id первичного основания суток")
            result[unit["id"]] = {**unit, "task_id": candidate["id"], "root": root,
                                  "window_start": candidate.get("window_start"),
                                  "required_sources": ([x["source"] for x in unit["sources"]]
                                                       if original is not candidate else
                                                       [x["source"] for x in unit["sources"]
                                                        if Path(x["source"]).name in {"findings.md", "verification.md"}
                                                        and x["chars"]])}
    return result


ORIGIN_FIELDS = ("origin", "origin_ref")


def recorded_origin(path: Path) -> dict | None:
    """Where the task came from, as its creator recorded it in the header.

    `tasks_index.py add --origin` writes both fields JSON-quoted. Tasks created
    before the field existed have none; the standup then infers the origin from
    the task's verbatim inputs and says the record is missing.
    """
    try:
        with path.open(encoding="utf-8") as handle:
            if handle.readline().strip() != "---":
                return None
            fields = {}
            for line in handle:
                if line.strip() == "---":
                    break
                key, _, value = line.partition(":")
                if key in ORIGIN_FIELDS:
                    try:
                        fields[key] = json.loads(value.strip())
                    except ValueError:
                        fields[key] = value.strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not isinstance(fields.get("origin"), str) or not fields["origin"]:
        return None
    return {"kind": fields["origin"], "ref": str(fields.get("origin_ref") or "")}


def compact_sources(inventory: dict) -> None:
    """Lossless shared source identities, using the existing directory manifest."""
    refs, ids = {}, {}
    for candidate in inventory["candidates"]:
        for unit in [candidate, *candidate.get("observations", [])]:
            if "history" in unit:
                directory = Path(unit["history"])
                parent = str(directory.parent)
                if inventory.setdefault("goal_history_root", parent) != parent:
                    raise ValueError("Несовместимые адреса истории целей")
                unit["history"] = directory.name
            for ref in unit["sources"]:
                path = ref["source"]
                if path in refs and refs[path] != ref:
                    raise ValueError(f"Источник целей изменился во время сбора: {path}")
                refs[path] = ref
                ids.setdefault(path, str(len(ids)))
            unit["sources"] = [ids[ref["source"]] for ref in unit["sources"]]
            if "primary_source" in unit:
                unit["primary_source"] = ids[unit["primary_source"]]
    inventory["source_catalog"] = startup_context.compact_records(
        [{**ref, "id": ids[path]} for path, ref in refs.items()]) if refs else {}


def proof_observation(units: list[dict], task_id: str, proof: dict) -> dict:
    """Use one assessment for the same primary address in a task."""
    address = proof["source"]
    unit = next((item for item in units if item.get("primary_source") == address), None)
    if unit is None:
        unit = {"id": task_id + ":" + hashlib.sha256(address.encode()).hexdigest()[:16],
                "primary_source": address, "sources": [proof]}
        units.append(unit)
    elif proof not in unit["sources"]:
        unit["sources"].append(proof)  # compact_sources rejects conflicting bytes
    return unit


def receipt_observations(observations: dict, receipts: dict) -> None:
    for key, checks in receipts.items():
        units = observations.setdefault(key, [])
        for check in checks:
            unit = proof_observation(units, key, check["proof"])
            receipt = {field: check[field] for field in ("at", "checkpoint", "direction")}
            if receipt not in unit.setdefault("checks", []):
                unit["checks"].append(receipt)
            if check["current"] != check["proof"]:
                proof_observation(units, key, check["current"])


def evidence_decisions(directory: Path, task_id: str, start: datetime, end: datetime,
                       *, snapshot: Path | None) -> list[dict]:
    """Read the fixed decision address in immediate evidence packages."""
    evidence = directory / "evidence"
    if evidence.is_symlink():
        return []
    try:
        children = list(evidence.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    proofs = []
    for child in sorted(children):
        if child.name in {"test-runtime", "source", ".runner", ".git"} or child.is_symlink() or not child.is_dir():
            continue
        path = child / "decision.json"
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if info.st_mtime <= start.timestamp():
            continue
        if not stat.S_ISREG(info.st_mode):
            raise startup_context.InputLimitError(f"Решение проверки требует обычный файл: {path}")
        raw = read_source(path)
        try:
            record = json.loads(source_text(path, raw))
            if not isinstance(record, dict) or not all(
                    isinstance(record.get(field), str) for field in ("at", "owner", "reason")):
                continue
            if (not record["owner"].strip() or str(record.get("task", task_id)) != task_id
                    or not start < instant(record["at"]) <= end):
                continue
        except ValueError as error:
            raise startup_context.InputLimitError(f"Не прочитано решение проверки {path}: {error}") from error
        proofs.append(inventory_source(path, raw, snapshot=snapshot))
    return proofs


def installation_copy(directory: Path) -> bool:
    """Verify the existing worker deployment artifact protocol before descent.

    A matching name alone grants no exclusion. The adjacent approved package
    binds the full revision and the exact bundle; direct proof links bypass
    discovery and remain mandatory even inside a verified installation copy.
    """
    prefix = "worker-backup-"
    if not directory.name.startswith(prefix):
        return False
    revision = directory.name[len(prefix):]
    if re.fullmatch(r"[0-9a-f]{7,40}", revision) is None:
        return False
    package_dir = directory.parent / ("deployment-" + revision)
    package_path = package_dir / "package.json"
    if not package_path.exists():
        return False
    package = json.loads(read_source(package_path))
    head = package.get("head", "")
    approval = package.get("independent_approval", {})
    if (re.fullmatch(r"[0-9a-f]{40}", head) is None
            or not head.startswith(revision) or approval.get("head") != head
            or approval.get("decision") != "approved"):
        raise ValueError(f"Не подтверждено происхождение установочной копии {directory}")
    bundle = Path(package["bundle"])
    if bundle.is_absolute() or len(bundle.parts) != 1 or bundle.name in {".", ".."}:
        raise ValueError(f"Неверный адрес установочного пакета {package_path}")
    if hashlib.sha256(read_source(package_dir / bundle)).hexdigest() != package["bundle_sha256"]:
        raise ValueError(f"Изменён установочный пакет {package_path}")
    return True


def manual_records(directory: Path, start: datetime) -> list[dict]:
    """Fixed two-level report discovery; unknown or working errors propagate."""
    product_dir = directory / "product-owner"
    if not product_dir.is_dir():
        return []
    entries = list(product_dir.iterdir())
    for entry in list(entries):
        if entry.is_dir() and not entry.is_symlink() and not installation_copy(entry):
            entries.extend(entry.iterdir())
    return [{"source": str(entry)} for entry in entries if entry.is_file()
            and entry.suffix in {".md", ".json", ".jsonl", ".txt"}
            and entry.stat().st_mtime > start.timestamp()]


def manual_record_manifest(records: list[dict]) -> list[dict]:
    """Keep ordered full addresses for the path-only manual records."""
    groups = startup_context.compact_records(records)["directories"]
    return [{"directory": group["directory"], "files": [item["name"] for item in group["files"]]}
            for group in groups]


def window_facts(directory: Path, start: datetime, end: datetime, position: dict) -> tuple[list, dict]:
    """Reuse a fully read prefix, retaining the earliest possibly relevant page.

    Positions are opaque public-owner values. No timestamp ordering is assumed:
    all pages from the boundary are read, including late finishes and future
    timestamps. Earlier windows rebuild; overlapping/later windows reread the
    retained suffix. Initial preparation and daily suffix keep the same cap.
    """
    import task_news

    cursors = position["cursors"] if position and instant(position["start"]) <= start else {}
    events, boundary = [], None
    for _ in range(MAX_FACT_PAGES):
        page = task_news.engine_facts(directory, cursors)
        for event in page["events"]:
            stamps = [instant(event["fact"][field]) for field in
                      ("recorded_at", "finished_at", "started_at", "child_started_at")
                      if event["fact"].get(field)]
            if boundary is None and any(stamp > start for stamp in stamps):
                boundary = cursors
            if any(start < stamp <= end for stamp in stamps):
                events.append(event)
        startup_context.require_size(startup_context.render(events),
                                     startup_context.MAX_PACKET_CHARS, "daily task facts")
        if not page["more"]:
            return events, {"start": start.isoformat(),
                            "cursors": page["cursors"] if boundary is None else boundary}
        if page["cursors"] == cursors:
            raise ValueError(f"Неполная страница событий задачи {directory}")
        cursors = page["cursors"]
    raise startup_context.InputLimitError(f"События задачи {directory} не помещаются; охват суток неполон")


def _activity_pages(records: list[dict], section: str, snapshot: Path) -> list[dict]:
    """Freeze ordered arrays of whole records using the existing source reader."""
    pages = []
    records_on_page = []
    chars = 2  # JSON array brackets

    def save():
        text = "[" + ",".join(records_on_page) + "]"
        startup_context.require_size(text, startup_context.MAX_PACKET_CHARS, "daily activity page")
        path = snapshot / f"{section}-{len(pages) + 1}.json"
        pages.append(inventory_source(path, text.encode("utf-8"), snapshot=snapshot))

    for record in records:
        text = startup_context.render(record)
        if records_on_page and chars + 1 + len(text) > ACTIVITY_PAGE_CHARS:
            save()
            records_on_page = []
            chars = 2
        chars += len(text) + bool(records_on_page)
        records_on_page.append(text)
    if records_on_page:
        save()
    return pages


def activity_context(inventory: dict, snapshot: Path | None) -> dict:
    """Represent the complete inventory inline or by exact snapshot pages."""
    text = startup_context.render(inventory)
    if snapshot is None or len(text) <= INLINE_ACTIVITY_CHARS:
        startup_context.require_size(text, startup_context.MAX_PACKET_CHARS, "daily activity inventory")
        return inventory
    catalog = inventory["source_catalog"]
    context = {
        **inventory,
        "candidates": {"pages": _activity_pages(inventory["candidates"], "candidates", snapshot)},
        "source_catalog": {
            **catalog,
            "directories": {"pages": _activity_pages(catalog["directories"], "source-catalog", snapshot)},
        },
        "inventory_sha256": startup_context.digest_text(text),
    }
    startup_context.require_size(startup_context.render(context),
                                 startup_context.MAX_PACKET_CHARS, "daily activity manifest")
    return context


def read_activity(context: dict, snapshot: Path | None) -> dict:
    """Recover every candidate and original source identity for validation."""
    if "inventory_sha256" not in context:
        return context
    if snapshot is None:
        raise SourceUnavailable("Требуется снимок описи суток")

    def records(section):
        complete = []
        for ref in section["pages"]:
            text = read_inventory_source(Path(ref["source"]), ref["bytes"], ref["sha256"],
                                         snapshot=snapshot)
            complete.extend(json.loads(text))
        return complete

    result = dict(context)
    expected = result.pop("inventory_sha256")
    catalog = result["source_catalog"]
    try:
        result["candidates"] = records(result["candidates"])
        result["source_catalog"] = {**catalog, "directories": records(catalog["directories"])}
    except startup_context.InputLimitError as error:
        raise SourceUnavailable(str(error)) from error
    if startup_context.digest_text(startup_context.render(result)) != expected:
        raise SourceUnavailable("Опись суток из снимка не совпадает с полной описью сбора")
    return result


def collect(moment: datetime, zone: str, *, checkpoint_path: Path | None = None,
            snapshot: Path | None = None, start: datetime | None = None,
            carried: dict[str, str] | None = None) -> dict:
    """Commit our own verified positions only after a complete bounded inventory.

    This file contains positions, not events, delivery receipts or task_news
    acknowledgements. Collection failure leaves its last complete bytes intact.
    An explicit destination supports isolated read-only inventory verification.
    """
    import thread_tick

    path = checkpoint_path or thread_tick.STATE_DIR.parent / "daily-activity.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        repository = str(product_memory.tasks_repo().resolve())
        positions = {}
        if path.exists():
            saved = json.loads(path.read_text(encoding="utf-8"))
            payload = saved["payload"]
            if (saved.get("schema_version") != 1 or payload["repository"] != repository
                    or saved["sha256"] != startup_context.digest_text(startup_context.render(payload))
                    or not isinstance(payload["positions"], dict)):
                raise ValueError(f"Повреждена позиция чтения оперативки {path}")
            positions = payload["positions"]
        inventory = _collect(moment, zone, positions, snapshot=snapshot, start=start, carried=carried)
        result = activity_context(inventory, snapshot)
        payload = {"repository": repository, "positions": positions}
        saved = {"schema_version": 1, "payload": payload,
                 "sha256": startup_context.digest_text(startup_context.render(payload))}
        product_memory._atomic_write(path, (startup_context.render(saved) + "\n").encode())
        return result


def _collect(moment: datetime, zone: str, positions: dict, *, snapshot: Path | None,
             start: datetime | None = None, carried: dict[str, str] | None = None) -> dict:
    import process_map_state as observer
    import thread_tick

    if moment.tzinfo is None:
        raise ValueError("Сбор результатов требует время с часовым поясом")
    # The window is (start, end]. The standup passes the end of the last
    # complete edition as start, so a retry or a late edition loses no hours.
    end = moment.astimezone(timezone.utc)
    start = start.astimezone(timezone.utc) if start is not None else end - timedelta(hours=24)
    if start >= end:
        raise ValueError("Окно суток пусто: начало не раньше конца")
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
    receipt_checks: dict[Path, list[dict]] = {}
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
                    address = Path(outcome["source"])
                    receipt_checks.setdefault(address, []).append(
                        {"task": key, "at": stamp, "checkpoint": str(path),
                         "direction": name, "sha256": outcome["sha256"]})

    receipts: dict[str, list[dict]] = {}
    for address, checks in receipt_checks.items():
        current, versions = receipt_versions(address, {check["sha256"] for check in checks}, snapshot=snapshot)
        for check in checks:
            receipts.setdefault(check["task"], []).append(
                {**check, "proof": versions[check["sha256"]], "current": current})
    observations = goal_observations(start, tasks, config, snapshot=snapshot)
    receipt_observations(observations, receipts)
    # A task the previous edition could not reconcile (insufficient) comes back
    # with the start of the window it belonged to, so its result is not lost.
    carried = {key: min(instant(since), start) for key, since in (carried or {}).items() if key in tasks}
    candidates = []
    for key, (task, directory) in tasks.items():
        since = carried.get(key, start)
        paths = [directory / name for name in REPORTS if (directory / name).exists()]
        product_records = manual_records(directory, since)
        units = observations.get(key, [])
        for proof in evidence_decisions(directory, key, since, end, snapshot=snapshot):
            proof_observation(units, key, proof)
        # Candidate freshness is deliberately broader than an action's date.
        # A concurrent/future write cannot hide an earlier action in its body.
        probes = paths + [directory / name for name in FACT_PATHS if (directory / name).exists()]
        fresh = any(path.stat().st_mtime > since.timestamp() for path in probes)
        if not fresh and not product_records and not units and key not in carried:
            continue
        originals = {str(path): source(path, snapshot=snapshot) for path in paths}
        if str(directory / "task.md") not in originals:
            raise ValueError(f"Нет первичной постановки {directory / 'task.md'}")
        events, position = window_facts(directory, since, end, positions.get(str(directory), {}))
        if since == start:
            positions[str(directory)] = position
        origin = recorded_origin(directory / "task.md")
        candidates.append({"id": key, "title": task["title"], "projects": task.get("projects", []),
                           **({"origin": origin} if origin else {}),
                           "sources": list(originals.values()), "events": events,
                           "product_records": manual_record_manifest(product_records),
                           "observations": units,
                           **({"window_start": since.isoformat()} if since < start else {})})
    result = {"window": {"start": start.isoformat(), "end": end.isoformat(),
                         "timezone": zone, "interval": "(start,end]"},
              "threads": {name: {field: value.get(field, []) for field in
                                 ("title", "projects", "products")}
                          for name, value in config.items()},
              "catalogue_count": len(tasks), "candidates": candidates}
    compact_sources(result)
    return result


def validate_citations(citations: list[dict], unit: dict, *, snapshot: Path | None,
                       interval_paths: set[str]) -> dict[str, dict]:
    by_path = {}
    for citation in citations:
        path, quote = citation["source"], citation["quote"]
        if not isinstance(quote, str) or not quote.strip() or len(quote) > 2000:
            raise ValueError("Нужна точная цитата до2000 знаков")
        by_path.setdefault(path, []).append(citation)
    if not set(unit["required_sources"]).issubset(by_path):
        raise ValueError("Оценка требует чтение и цитаты полных findings/verification и первичных оснований")

    if interval_paths:
        manual_paths = {str(Path(group["directory"]) / name)
                        for group in unit.get("product_records", []) for name in group["files"]}
        if not interval_paths <= manual_paths:
            raise ValueError("Интервал требует адресную справку из product_records этой задачи")
    originals = {item["source"]: item for item in unit["sources"]}
    intervals = {}
    for path, items in by_path.items():
        if path in originals:
            ref = originals[path]
            try:
                if "parts" in ref and path not in interval_paths:
                    verify_large_citations(ref, {item["quote"] for item in items}, snapshot, require_reads=True)
                    continue
                body = read_inventory_source(Path(path), ref["bytes"], ref["sha256"], snapshot=snapshot)
            except startup_context.InputLimitError as error:
                raise SourceUnavailable(str(error)) from error
        else:
            # Addressable follow-up proof, not recursive discovery.
            roots = [Path(unit["root"])]
            if history := unit.get("history"):
                roots.append(Path(history).resolve())
            resolved = additional_source(Path(path), roots)
            raw = read_source(resolved)
            digest = hashlib.sha256(raw).hexdigest()
            if any(item.get("sha256") != digest for item in items):
                raise ValueError("Дополнительное основание изменилось или SHA256 неверен")
            body = source_text(resolved, raw)
        if any(item["quote"] not in body for item in items):
            raise ValueError(f"Цитата отсутствует в байтах описи суток: {path}")
        if path in interval_paths:
            record = json.loads(body)
            if not isinstance(record, dict) or str(record.get("task")) != unit["task_id"]:
                raise ValueError("Справка об интервале относится к другой задаче")
            intervals[path] = record
    return intervals


def validate_interval(record: dict, bounds: dict, evidence: list[dict], unit: dict,
                      start: datetime, end: datetime) -> None:
    for field, citation in bounds.items():
        value = record.get(field)
        if not isinstance(value, str) or not value.strip() or value not in citation["quote"]:
            raise ValueError("Справка требует точные цитаты обеих границ и вывода")
    if not start < instant(record["after_or_at"]) < instant(record["by"]) <= end:
        raise ValueError("Интервал действия должен целиком входить в окно суток")

    hashes = {citation["source"]: citation.get("sha256") for citation in evidence}
    for reference in unit["sources"]:
        if reference["source"] in hashes:
            hashes[reference["source"]] = reference["sha256"]
    path = bounds["result"]["source"]
    sources = record.get("sources")
    if not isinstance(sources, list) or not any(
        isinstance(ref, dict) and isinstance(ref.get("source"), str)
        and ref["source"] != path and isinstance(ref.get("sha256"), str)
        and hashes.get(ref["source"]) == ref["sha256"]
        for ref in sources
    ):
        raise ValueError("Интервал требует цитату первичного отчёта, связанного со справкой по SHA256")


def interval_citations(result: dict, citations: list[dict]) -> tuple[str, dict]:
    roles = result["interval"]
    indexes = result.get("evidence_indexes")
    if ("at" in result or "gmail_receipt" in result
            or not isinstance(roles, dict) or roles.keys() != {"after_or_at", "by", "result"}
            or not isinstance(indexes, list)
            or any(type(index) is not int or not 0 <= index < len(citations) or index not in indexes
                   for index in roles.values())
            or len(set(roles.values())) != len(roles)):
        raise ValueError("Интервал требует отдельные цитаты границ и вывода вместо точного времени")
    bounds = {field: citations[index] for field, index in roles.items()}
    paths = {citation["source"] for citation in bounds.values()}
    if len(paths) != 1:
        raise ValueError("Границы и вывод должны цитировать одну адресную справку")
    return paths.pop(), bounds


def validate(data: dict, inventory: dict, *, snapshot: Path | None = None) -> None:
    """Check identities and citations from each assessment to the brief report."""
    candidates = assessment_units(inventory)
    decisions = data.get("activity_assessments")
    rows = data.get("rows")
    if not isinstance(decisions, list) or not isinstance(rows, list):
        raise ValueError("Нужна оценка всей выборки и видимые итоги суток")
    ids = [row["id"] for row in decisions]
    if sorted(ids) != sorted(candidates):
        raise ValueError("Каждый кандидат суток требует ровно одну оценку; чужие id запрещены")
    window_start, end = (instant(inventory["window"][key]) for key in ("start", "end"))
    seen_results, result_tasks, duplicates = set(), {}, []
    gaps, again = [], {}
    takeaways, stages = set(), {}
    for row in decisions:
        disposition = row["disposition"]
        if disposition not in {"result", "no_change", "outside_scope", "insufficient"} or "duplicate_of" in row:
            raise ValueError("Неизвестный исход проверки работы за сутки")
        if not isinstance(row.get("reason"), str) or not row["reason"].strip():
            raise ValueError("Каждая оценка требует объяснение по первичным фактам")
        if disposition == "insufficient":
            # A temporary cause only (a source did not answer or was not read
            # through): the standup retries while there is time, and the last
            # attempt names it as a gap; its task comes back in the next edition
            # with this window's start. Carried work is no different: if its
            # source still does not answer, it is a gap again and keeps its
            # original start (`carried`), so nothing is dropped and nothing is
            # forced closed. A cause no later window removes is an undated
            # result instead (owner, 22.12.2026).
            if row.get("results"):
                raise ValueError("Результат разрешён только подтверждённому основанию")
            unit = candidates[row["id"]]
            gaps.append(unit["task_id"])
            if unit.get("window_start"):
                again[str(unit["task_id"])] = unit["window_start"]
            continue
        if disposition == "result":
            if not isinstance(row.get("results"), list) or not row["results"]:
                raise ValueError("Подтверждённое основание требует отдельные результаты")
        elif row.get("results"):
            raise ValueError("Результат разрешён только подтверждённому основанию")
        # Even a 'no change' decision has to cite what was actually checked.
        unit = candidates[row["id"]]
        start = instant(unit["window_start"]) if unit.get("window_start") else window_start
        citations = row.get("evidence")
        if not isinstance(citations, list) or not citations:
            raise ValueError("Оценка без прочитанного первичного источника")
        results = row.get("results", [])
        intervals = {index: interval_citations(result, citations)
                     for index, result in enumerate(results) if "interval" in result}
        records = validate_citations(citations, unit, snapshot=snapshot,
                                     interval_paths={path for path, _ in intervals.values()})
        for index, result in enumerate(results):
            identity = result["id"]
            if (not isinstance(identity, str) or not identity.startswith(row["id"] + "/")
                    or identity in seen_results):
                raise ValueError("Каждый отдельный результат требует уникальный id основания/номер")
            seen_results.add(identity)
            finding = result.get("finding")
            if not isinstance(finding, str) or not finding.strip():
                raise ValueError("Каждый результат требует внутренний вывод по источникам")
            indexes = result.get("evidence_indexes")
            if ("evidence" in result or not isinstance(indexes, list) or not indexes
                    or any(type(index) is not int or not 0 <= index < len(citations) for index in indexes)
                    or len(indexes) != len(set(indexes))):
                raise ValueError("Каждый результат требует собственные цитаты датировки и итога")
            evidence = [citations[index] for index in indexes]
            if "undated" in result:
                # Its time cannot be confirmed and a new window will not change
                # that: it is reported once, marked, instead of held or dropped.
                if (not isinstance(result["undated"], str) or not result["undated"].strip()
                        or "at" in result or index in intervals):
                    raise ValueError("Результат без подтверждённого времени требует причину вместо at и interval")
            elif index in intervals:
                path, bounds = intervals[index]
                validate_interval(records[path], bounds, evidence, unit, start, end)
            elif not isinstance(result.get("at"), str):
                raise ValueError("Требуется подтверждённое время или интервал действия")
            elif not start < instant(result["at"]) <= end:
                raise ValueError("Действие вне общего окна суток")
            primary = unit.get("primary_source")
            if primary and primary not in {item["source"] for item in evidence}:
                raise ValueError("Результат должен цитировать собственное первичное основание")
            if "duplicate_of" in result:
                target, reason = result["duplicate_of"], result.get("same_outcome")
                if (not isinstance(target, str) or not isinstance(reason, str) or not reason.strip()
                        or "takeaway" in result or "stage_of" in result):
                    raise ValueError("Повтор требует ссылку на отдельный результат и объяснение совпадения")
                duplicates.append(target)
            else:
                result_tasks[identity] = unit["task_id"]
                if "stage_of" in result:
                    target = result["stage_of"]
                    if "takeaway" in result or not isinstance(target, str):
                        raise ValueError("Этап требует только ссылку stage_of на итог своего дела")
                    stages[identity] = target
                else:
                    takeaway = result.get("takeaway")
                    if not isinstance(takeaway, str) or takeaway.strip() in {"", "—"}:
                        raise ValueError("Самостоятельный исход требует короткий видимый takeaway")
                    takeaways.add(identity)
            if "gmail_receipt" in result:
                validate_gmail_delivery(result, evidence, Path(unit["root"]))
    if any(key not in result_tasks for key in duplicates):
        raise ValueError("Повтор требует ссылку на отдельный результат этой выборки")
    reported = []
    for row in rows:
        if "summary" in row:
            raise ValueError("Ячейка «Вчера» собирается из takeaway и итогов обещаний")
        identities = row.get("result_ids", [])
        if not identities:
            continue
        if row.get("thread") not in inventory["threads"]:
            raise ValueError("Итог относится к исключённому или чужому направлению")
        if not isinstance(row.get("task_ids"), list) or not row["task_ids"]:
            raise ValueError("Итог суток требует подтверждённые работы")
        if not isinstance(identities, list) or not all(isinstance(identity, str) for identity in identities):
            raise ValueError("Краткий итог требует явные ссылки на результаты")
        if (any(identity not in result_tasks for identity in identities)
                or sorted(row["task_ids"]) != sorted({result_tasks[identity] for identity in identities})):
            raise ValueError("Итог ссылается на чужие или неподтверждённые работы")
        visible_here = takeaways.intersection(identities)
        if any(stages[key] not in visible_here for key in identities if key in stages):
            raise ValueError("Этап требует видимый takeaway в своей строке")
        shared = row.get("outcome_in_results", {})
        if (not isinstance(shared, dict)
                or any(key not in row["outcome_ids"] or not isinstance(target, str) or target not in visible_here
                       for key, target in shared.items())):
            raise ValueError("Совпавшее обещание требует видимый takeaway в своей строке")
        reported.extend(identities)
    if sorted(reported) != sorted(result_tasks):
        raise ValueError("Каждый подтверждённый результат суток должен быть связан с итогом ровно один раз")
    if result_tasks and data.get("quiet"):
        raise ValueError("Тихий день скрывает подтверждённые результаты")
    if gaps:
        gap = data.get("gap")
        if not isinstance(gap, str) or not gap.strip():
            raise ValueError("Неподтверждённая работа требует строку пробела в выпуске")
        if data.get("quiet"):
            raise ValueError("Тихий день скрывает неподтверждённую работу")
    elif data.get("gap"):
        raise ValueError("Строка пробела без неподтверждённой работы")
    if gaps:
        data["insufficient"] = sorted(set(gaps))
    # Set by the code only: the next edition reads these starts back.
    data.pop("carried", None)
    if again:
        data["carried"] = again


def main() -> None:
    parser = argparse.ArgumentParser(description="Открыть точные байты источников из описи оперативки")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--source", action="append", nargs=3,
                        metavar=("PATH", "BYTES", "SHA256"))
    mode.add_argument("--gmail-receipt", nargs=5,
                      metavar=("TASK", "PROOF", "BYTES", "SHA256", "MESSAGE_ID"))
    parser.add_argument("--packet", type=Path, help="Пакет текущей попытки оперативки")
    parser.add_argument("--source-id", action="append", default=[],
                        help="Адрес из каталога пакета; можно указать несколько")
    parser.add_argument("--part", type=int, help="Номер части большого источника с единицы")
    parser.add_argument("--snapshot", type=Path)
    args = parser.parse_args()
    if args.packet is None and not (args.source or args.gmail_receipt):
        parser.error("укажи --packet, --source или --gmail-receipt")
    if args.packet is not None and args.source:
        parser.error("--packet совместим с --source-id или --gmail-receipt")
    if args.source_id and (args.packet is None or args.gmail_receipt):
        parser.error("--source-id требует --packet без --gmail-receipt")
    if args.part is not None and (len(args.source_id) != 1 or args.snapshot is None):
        parser.error("--part требует один --source-id и --snapshot")
    references = {}
    if args.packet is not None:
        packet = json.loads(args.packet.read_text(encoding="utf-8"))
        inventory = read_activity(packet["daily_activity"], args.snapshot)
        if not (args.source_id or args.gmail_receipt):
            print(startup_context.render(inventory))
            return
        references = source_references(inventory)
    if args.source_id:
        refs = [references[key] for key in args.source_id]
        if args.part is not None:
            ref, = refs
            if not 1 <= args.part <= len(ref.get("parts", [])):
                parser.error("--part вне списка частей источника")
            part = next(part for index, part in enumerate(source_parts(ref), start=1) if index == args.part)
            text = read_inventory_source(Path(part["source"]), part["bytes"], part["sha256"],
                                         snapshot=args.snapshot)
            print(json.dumps({"source": ref["source"], "part": args.part, "text": text},
                             ensure_ascii=False), flush=True)
            part_read_marker(args.snapshot, part).touch()
            return
        if any("parts" in ref for ref in refs):
            parser.error("большой источник читается отдельно по частям через --source-id и --part")
        args.source = [(ref["source"], ref["bytes"], ref["sha256"]) for ref in refs]
    if args.gmail_receipt:
        task, proof, size, sha256, message_id = args.gmail_receipt
        root = Path(task).resolve(strict=True)
        if root.parent != (product_memory.tasks_repo() / "tasks").resolve():
            raise ValueError("Квитанция Gmail требует каталог задачи")
        filename, marker, span = proof.partition("#bytes=")
        path = additional_source(Path(filename), [root])
        address = f"{path}{marker}{span}"
        size = int(size)
        ref = next((ref for ref in references.values()
                    if (ref["source"], ref["bytes"], ref["sha256"]) == (address, size, sha256)), None)
        if (marker and ref is None) or (size > MAX_SOURCE_BYTES and "parts" not in (ref or {})):
            raise ValueError("Диапазон или большой отчёт Gmail требует точный источник из --packet")
        if ref and "parts" in ref:
            cited = cites_gmail_id_in_parts(ref, args.snapshot, message_id)
        else:
            body = read_inventory_source(Path(address), size, sha256, snapshot=args.snapshot)
            cited = cites_gmail_id(body, message_id)
        if not cited:
            raise ValueError("Цитируемый отчёт задачи не содержит идентификатор письма")
        print(json.dumps(gmail_receipt(message_id), ensure_ascii=False))
        return
    for path, size, sha256 in args.source:
        text = read_inventory_source(Path(path), int(size), sha256, snapshot=args.snapshot)
        print(json.dumps({"source": path, "text": text}, ensure_ascii=False))


if __name__ == "__main__":
    main()
