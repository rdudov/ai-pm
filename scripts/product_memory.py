#!/usr/bin/env python3
"""Durable owner of live product content: outside git, inside the backup.

Git owns the portable core of the product owner — this module, the schema it
writes, the empty templates, the migration and the tests. It does not own the
live content of one installation: the product snapshots, the portfolio plan, the
decisions and the attachments of this particular user.

The reason is observed, not stylistic. Product work and a technical review
candidate shared one carrier — the tracked worktree — so saving a discussion
changed the evidence base of a review that had nothing to do with it. That is
how review of 839 was refused. Moving the content to an ignored root makes
`git status --short` blind to product work, while бэкап keeps the only copy safe.

The layout is a set of independent files, never one growing monolith:

    content/
      products/<slug>/snapshot.md          compact current state of one product
      products/<slug>/history/<record>.md  addressable decisions and reports
      products/<slug>/attachments/<name>   bytes, with a .sha256 beside them
      plan/plan.json                       the one current plan; its history
                                           is `git log` of the local repo plan/
      plan/observations.jsonl              measurements and moved checks
      plan/revisions/<000042>.json         the archive of the old plan, frozen
      decisions/<record>.md                cross-product decisions
      archive/<date>/…                     the frozen predecessors

Two product owners write at once, so nothing here is a read-modify-write of a
shared file except under an explicit lock. A plan is published under that lock
against the revision its author merged from: the loser of the race re-reads and
merges instead of overwriting.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Iterator


HOME = Path(__file__).resolve().parents[1]

# The environment override exists for the tests and for a restore check into a
# temporary directory. Production has exactly one root and it is not a symlink
# to the tracked tree.
ROOT = Path(os.environ.get("PRODUCT_OWNER_CONTENT") or (HOME / "content"))

# This installation's own file: which directions exist, where the task system it
# observes is installed, and which address its letters go to. Outside git for
# the same reason the content is — it describes one installation, not the core.
CONFIG = HOME / "threads.json"

SNAPSHOT = "snapshot.md"
LOCK = ".lock"
MAX_PLAN_CHARS = 6_000
MAX_SNAPSHOT_CHARS = 4_000
MAX_GOAL_CHARS = 3_000
TASK_RECORD_NAMES = {
    "task.md", "plan.md", "findings.md", "verification.md", "status.json",
    "progress.json", "manifest.json",
}

# The sections a snapshot is allowed to carry. Everything dated, technical or
# historical belongs to `history/`, which is why the list is short and closed:
# the snapshot is what a starting product owner must read, not what is known.
SNAPSHOT_SECTIONS = (
    "Концепция",
    "Пользовательские пути",
    "Текущая ставка",
    "Не делаем",
    "В работе",
    "Журнал эффекта",
    "Открытые вопросы",
)

WORK_SECTION = "В работе"

# What each section of a new product's snapshot is for, in the words the rules
# use. Written beside the section list rather than in a file of its own, so a
# template can never carry a section the store refuses or miss one it demands.
SECTION_PROMPTS = {
    "Концепция": "Что это за продукт и для кого, несколькими фразами.",
    "Пользовательские пути": (
        "Одна строка на путь и его состояние: работает / не работает / не "
        "сделан. Состояние меняется только по артефакту задачи или живой "
        "проверке, никогда по прозе исполнителя."),
    "Текущая ставка": "Одна ставка этого направления сейчас, и почему она.",
    "Не делаем": "То, что решено не делать, чтобы это не предлагали снова.",
    "В работе": (
        "Только текущие обещания с наблюдаемой задачей; события и прежние "
        "состояния пишутся в history/. Новое обещание добавляется через "
        "`product_memory.append_work_line`, а не руками: рядом работает второй "
        "продакт."),
    "Журнал эффекта": (
        "Одна датированная строка на поставленное изменение, "
        "в пользовательских словах."),
    "Открытые вопросы": (
        "Открытый вопрос по умолчанию наш. В область пользователя он уходит, "
        "только если в самой строке стоит канал и идентификатор сообщения, "
        "которым он спрошен."),
}


class ContentError(RuntimeError):
    """The store could not answer, and must not be mistaken for an empty store."""


class PlanConflict(ContentError):
    """Another owner published a revision from the same base."""


def root() -> Path:
    return ROOT


def installation() -> dict:
    """This installation's own settings, or an empty answer.

    A missing file is not a broken core. A fresh clone has no installation yet,
    every setting read through here has a documented default, and the one thing
    that must never happen is a path of somebody else's installation baked into
    the code that gets published.
    """
    try:
        config = json.loads(CONFIG.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return config if isinstance(config, dict) else {}


def tasks_repo() -> Path:
    """Where the task system this product owner observes is installed.

    Asked in this order: the environment, this installation's own file, a task
    system checked out beside this repository. Product work happens in that
    other repository — this one only reads it — so the answer is a setting of
    the installation and never a constant of the core.
    """
    told = (os.environ.get("PRODUCT_OWNER_TASKS_REPO")
            or installation().get("tasks_repo"))
    return Path(told).expanduser() if told else HOME.parent / "task-agent"


def leak_check_repo() -> Path:
    """Where the owner of the pre-push leak check is installed.

    Normally the same task system this product owner observes, and that is the
    default. It is a separate setting because the two answers can differ: an
    installation may watch a task system whose copy of the check is older than
    the guard needs, and then the guard must be pointed at one that is not,
    rather than quietly running a weaker check or refusing every push.
    """
    told = (os.environ.get("PRODUCT_OWNER_LEAK_CHECK_REPO")
            or installation().get("leak_check_repo"))
    return Path(told).expanduser() if told else tasks_repo()


def mail_to() -> str:
    """The address a letter to the user goes to; empty when there is no mail.

    Empty is a working installation, not a broken one: the board and the push
    still say everything, and the mail door simply reports that it could not
    send instead of pretending it did.
    """
    return (os.environ.get("PRODUCT_OWNER_MAIL_TO")
            or installation().get("mail_to") or "")


def run_registry_module() -> str:
    """The module of this installation that lists live run processes, or empty.

    The observer wants one thing from it: an identity-checked inventory of the
    processes a registered run owns, so a detached one is not shown twice. Which
    module answers that is a property of the installation — a task system may
    have such an adapter, may have none, and its name is nobody else's business.
    An installation that names none is a working installation: the inventory of
    long-lived processes is suppressed by name rather than answered with a guess.
    """
    return (os.environ.get("PRODUCT_OWNER_RUN_REGISTRY")
            or str(installation().get("run_registry_module") or ""))


def workspace_dirs() -> list[str]:
    """Directories besides this checkout the owner's CLI may work in.

    One installation watches a shelf of repositories, another only its own home.
    Empty is the default and a working installation: the CLI then works in this
    checkout alone, which is what a fresh clone should do before anybody has said
    where else the work lives.
    """
    told = os.environ.get("PRODUCT_OWNER_WORKSPACE_DIRS")
    if told:
        return [part for part in told.split(os.pathsep) if part]
    configured = installation().get("workspace_dirs") or []
    if isinstance(configured, str):
        configured = [configured]
    return [str(item) for item in configured if str(item)]


def delivery_dialog() -> str:
    """The push dialog whose files count as this product's hand-over, folded.

    A historical chat export spans every private dialog, so a file is evidence of
    delivery only when the user sent it themselves or received it from the bot
    this product delivers through. That bot's name belongs to the installation;
    an installation that names none keeps only the first half of the rule.
    """
    return str(installation().get("delivery_dialog") or "").casefold()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def ensure_root(base: Path | None = None) -> Path:
    """Create the skeleton. Never touches content that already exists."""
    base = base or ROOT
    for leaf in ("products", "plan/revisions", "decisions", "archive"):
        (base / leaf).mkdir(parents=True, exist_ok=True)
    return base


def available(base: Path | None = None) -> bool:
    """Whether the durable root is observable at all.

    A missing root is not an empty store. Callers that read product state must
    say «наблюдение недоступно» rather than print zero products, for the same
    reason the process inventory may not report an empty list when the owning
    registry is unavailable.
    """
    base = base or ROOT
    return (base / "products").is_dir()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def require_current_size(text: str, limit: int, name: str) -> None:
    if len(text) > limit:
        raise ContentError(f"{name}: {len(text)} символов > {limit}; "
                           "сократите текущее состояние, сохранив обязательства; запись отказана")


def archive_address(path: Path, directory: Path, sha256: str) -> Path:
    return directory / f"{path.stem}-{sha256}{path.suffix}"


def archive_current(path: Path, directory: Path) -> Path | None:
    """Preserve exact previous bytes before replacement; content addresses never change."""
    if not path.exists():
        return None
    raw = path.read_bytes()
    target = archive_address(path, directory, hashlib.sha256(raw).hexdigest())
    if target.exists():
        if target.read_bytes() != raw:
            raise ContentError(f"исторический адрес изменён: {target}")
    else:
        _atomic_write(target, raw)
    return target


class _Lock:
    """Whole-root lock, held only around read-modify-write of a shared file."""

    def __init__(self, base: Path):
        self.path = base / LOCK
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "a+")
        fcntl.flock(self.handle, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.handle, fcntl.LOCK_UN)
        self.handle.close()
        self.handle = None
        return False


# ---------------------------------------------------------------------------
# Product snapshots
# ---------------------------------------------------------------------------


def products_dir(base: Path | None = None) -> Path:
    return (base or ROOT) / "products"


def slugs(base: Path | None = None) -> list[str]:
    directory = products_dir(base)
    if not directory.is_dir():
        return []
    return sorted(entry.name for entry in directory.iterdir()
                  if (entry / SNAPSHOT).is_file())


def safe_slug(slug: str) -> str:
    """One product name, checked to stay inside the durable root.

    `--start-product` is the first command a stranger runs from the README, and
    its argument reaches a path. An absolute name throws `content/products` away,
    `..` climbs above it, and a name with a separator writes a snapshot somewhere
    nobody will ever read it back from. A product is one directory here, so one
    path segment is the whole of what may be given.
    """
    cleaned = (slug or "").strip()
    if (not cleaned or cleaned in {".", ".."}
            or "/" in cleaned or "\\" in cleaned or "\0" in cleaned
            or Path(cleaned).is_absolute() or Path(cleaned).name != cleaned):
        raise ContentError(
            f"имя продукта должно быть одним сегментом пути, а не {slug!r}")
    return cleaned


def snapshot_path(slug: str, base: Path | None = None) -> Path:
    return products_dir(base) / safe_slug(slug) / SNAPSHOT


def snapshot_template(slug: str) -> str:
    """The snapshot a new product starts from.

    Built from the section list rather than kept as a file beside it: a template
    that drifts from the store's own contract is worse than no template, because
    the first thing it teaches a new installation is a shape `--check` refuses.
    """
    lines = [f"# {slug}", ""]
    for title in SNAPSHOT_SECTIONS:
        lines += [f"## {title}", "", f"<!-- {SECTION_PROMPTS[title]} -->", ""]
    return "\n".join(lines)


def start_product(slug: str, base: Path | None = None) -> Path:
    """Create one product from the template. Never touches an existing snapshot."""
    path = snapshot_path(slug, base)
    if path.is_file():
        raise ContentError(f"продукт {slug} уже заведён: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    text = snapshot_template(slug)
    require_current_size(text, MAX_SNAPSHOT_CHARS, "snapshot")
    _atomic_write(path, text.encode("utf-8"))
    return path


def read_snapshot(slug: str, base: Path | None = None) -> str:
    path = snapshot_path(slug, base)
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise ContentError(f"снимок продукта {slug} не читается: {error}") from error


def snapshots(base: Path | None = None) -> Iterator[tuple[str, Path]]:
    """Every readable product snapshot, in the order the board prints them."""
    for slug in slugs(base):
        yield slug, snapshot_path(slug, base)


def section_heading(line: str, title: str, casefold: bool = False) -> str | None:
    """Only a schema heading ends a snapshot section; incidental headings are body."""
    if not line.startswith("## "):
        return None
    heading = line[3:].strip()
    normalize = str.casefold if casefold else str
    known = {normalize(value) for value in SNAPSHOT_SECTIONS}
    if normalize(title) not in known or normalize(heading) in known:
        return heading
    return None


def section(text: str, title: str, casefold: bool = False) -> list[str]:
    """List items of one `## title` section, in the board's own reading.

    The board delegates here. Snapshot boundaries come from the schema; an
    incidental heading cannot hide a later promise. Generic headings retain
    their ordinary Markdown boundary behavior.
    """
    items: list[str] = []
    inside = False
    for line in text.splitlines():
        heading = section_heading(line, title, casefold)
        if heading is not None:
            inside = heading.casefold() == title.casefold() if casefold else heading == title
            continue
        if not inside:
            continue
        if line.startswith("- "):
            items.append(line[2:].strip())
        elif items and line.startswith("  ") and line.strip():
            items[-1] += " " + line.strip()
    return items


def section_text(text: str, title: str) -> str:
    """The raw body of one section, for digests that must see it verbatim."""
    body: list[str] = []
    inside = False
    for line in text.splitlines():
        heading = section_heading(line, title)
        if heading is not None:
            inside = heading == title
            continue
        if inside:
            body.append(line.strip())
    return "\n".join(body)


def append_work_line(slug: str, line: str, base: Path | None = None) -> Path:
    """Add one line to `## В работе` of a snapshot, without losing a neighbour.

    The background tick and an interactive owner both write here, and they do it
    minutes apart. Read-modify-write of the whole file under a lock is honest
    for a section of prose; the history records that carry the substance are
    lock-free because their names are unique.
    """
    base = base or ROOT
    path = snapshot_path(slug, base)
    entry = "- " + " ".join(line.split())
    with _Lock(base):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            raise ContentError(f"снимок продукта {slug} не читается: {error}") from error
        lines = text.splitlines()
        if entry in lines:
            return path
        head = None
        for index, value in enumerate(lines):
            if value.strip() == f"## {WORK_SECTION}":
                head = index
                break
        if head is None:
            raise ContentError(
                f"в снимке {slug} нет раздела «{WORK_SECTION}»; строка не записана")
        tail = head + 1
        while tail < len(lines) and section_heading(lines[tail], WORK_SECTION) is None:
            tail += 1
        stop = tail
        while stop > head + 1 and not lines[stop - 1].strip():
            stop -= 1
        lines.insert(stop, entry)
        result = "\n".join(lines) + "\n"
        require_current_size(result, MAX_SNAPSHOT_CHARS, "snapshot")
        archive_current(path, path.parent / "history" / "current-state")
        _atomic_write(path, result.encode("utf-8"))
    return path


def replace_snapshot(slug: str, text: str, expected_sha256: str,
                     base: Path | None = None) -> Path:
    """Replace a current slice under the same lock, with exact archive and race check."""
    base = base or ROOT
    path = snapshot_path(slug, base)
    require_current_size(text, MAX_SNAPSHOT_CHARS, "snapshot")
    missing = [title for title in SNAPSHOT_SECTIONS if f"## {title}" not in text]
    if missing:
        raise ContentError("в снимке нет разделов: " + ", ".join(missing))
    with _Lock(base):
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise ContentError("снимок изменился; перечитайте и сведите заново")
        if raw != text.encode("utf-8"):
            archive_current(path, path.parent / "history" / "current-state")
            _atomic_write(path, text.encode("utf-8"))
    return path


# ---------------------------------------------------------------------------
# History records and attachments
# ---------------------------------------------------------------------------


# Cyrillic stays in the name. Stripping it left every Russian title as
# `record-<digest>.md`, which turns an addressable history into a directory
# nobody can read; the filesystem here is UTF-8 and the names are opened by
# people far more often than by scripts.
SAFE = re.compile(r"[^\w-]+", re.UNICODE)


def _slugify(title: str) -> str:
    cleaned = SAFE.sub("-", title.lower().strip().replace(" ", "-")).strip("-")
    return cleaned[:60] or "record"


def write_record(title: str, body: str, product: str | None = None,
                 base: Path | None = None, source: str | None = None,
                 replaces: str | None = None) -> Path:
    """Save one independent record. Never overwrites, never merges.

    Concurrency is settled by the name, not by a lock: two owners saving at the
    same second land on different files because the digest of the body and the
    pid are part of it. Losing a record to another owner's save is the failure
    this shape exists to prevent.
    """
    base = base or ROOT
    directory = (products_dir(base) / product / "history") if product \
        else (base / "decisions")
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:8]
    name = f"{_stamp()}-{_slugify(title)}-{digest}.md"
    path = directory / name
    header = [f"# {title}", "", f"Записано: {now()}"]
    if product:
        header.append(f"Продукт: {product}")
    if source:
        header.append(f"Источник: {source}")
    if replaces:
        header.append(f"Заменяет: {replaces}")
    header.append("")
    document = "\n".join(header) + "\n" + body.rstrip("\n") + "\n"
    # O_EXCL: if the same owner writes the same body twice in one second, the
    # second write is a duplicate and must be visible as an error, not silently
    # merged into the first.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        handle = os.open(path, flags, 0o644)
    except FileExistsError:
        path = directory / f"{path.stem}-{os.getpid()}.md"
        handle = os.open(path, flags, 0o644)
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(document)
    return path


def attach(name: str, data: bytes, product: str | None = None,
           base: Path | None = None) -> tuple[Path, str]:
    """Store bytes unchanged, with their SHA-256 beside them.

    The digest is written as a separate small file on purpose: the board, the
    backup check and a restore can compare it without reading — or loading into
    a model's context — a file that may be hundreds of megabytes.
    """
    base = base or ROOT
    directory = (products_dir(base) / product / "attachments") if product \
        else (base / "attachments")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    if path.exists():
        raise ContentError(f"вложение {path} уже существует; байты не перезаписаны")
    _atomic_write(path, data)
    digest = hashlib.sha256(data).hexdigest()
    (directory / f"{name}.sha256").write_text(f"{digest}  {name}\n", encoding="utf-8")
    return path, digest


def records(product: str | None = None, base: Path | None = None) -> list[Path]:
    base = base or ROOT
    directory = (products_dir(base) / product / "history") if product \
        else (base / "decisions")
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if p.suffix == ".md")


# ---------------------------------------------------------------------------
# The one cross-product plan
# ---------------------------------------------------------------------------


PLAN_FIELDS = ("headline", "now", "next", "outcome_links", "parallel", "paused",
               "grounds", "contradictions", "queue", "held")
# What automation acts on is stated by task number, never read out of prose:
# `queue` is the order work may be started in, `held` is work that stands by a
# decision and is not started or reported idle. The text fields explain them.
PLAN_TASK_FIELDS = ("queue", "held")
# Bookkeeping the publisher writes itself; a plan that differs only here is the
# same decision and gets no revision.
PLAN_META = ("revision", "replaces", "accepted_at")


def authored_size(plan: dict) -> int:
    """Characters of what the plan's author wrote, the part MAX_PLAN_CHARS bounds.

    The unread-task set and the read boundary are computed by the publisher; the
    author cannot shorten them. Counted in, they took a third of the limit on
    01.01.2027 and left the plan at 5999 of 6000 characters, written in fragments.
    """
    return len(json.dumps({key: value for key, value in plan.items()
                           if key not in (*PLAN_META, "read_through", "unread_tasks")},
                          ensure_ascii=False, separators=(",", ":")))


def plan_dir(base: Path | None = None) -> Path:
    return (base or ROOT) / "plan"


def plan_file(base: Path | None = None) -> Path:
    return plan_dir(base) / "plan.json"


def revisions_dir(base: Path | None = None) -> Path:
    """The archive of revisions written before the plan became one file."""
    return plan_dir(base) / "revisions"


def plan_revisions(base: Path | None = None) -> list[Path]:
    directory = revisions_dir(base)
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if p.suffix == ".json")


def current_plan(base: Path | None = None) -> dict | None:
    """The single current projection, or None when none was ever published.

    None is «плана нет», and every caller must say that out loud instead of
    inventing an order from task statuses. A `planned` task is not a queue.
    """
    path = plan_file(base)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ContentError(f"текущая редакция плана не читается: {error}") from error


def validate_task_fields(plan: dict) -> None:
    for field in PLAN_TASK_FIELDS:
        values = plan.get(field, [])
        if (not isinstance(values, list) or len(set(values)) != len(values) or any(
                not isinstance(value, int) or isinstance(value, bool) or value < 1
                for value in values)):
            raise ContentError(f"план: {field} — список разных номеров задач")


def validate_outcome_links(plan: dict) -> dict[int, dict]:
    """Validate and index the explicit result relations of one plan revision."""
    now_lines = plan.get("now") or []
    next_lines = plan.get("next") or []
    raw_links = plan.get("outcome_links", [])
    if not isinstance(raw_links, list):
        raise ContentError("план: outcome_links должен быть списком")
    links = {}
    for link in raw_links:
        if not isinstance(link, dict) or not {"now", "next"} <= set(link) \
                or set(link) - {"now", "next", "tasks", "goals"}:
            raise ContentError(
                "план: outcome_links содержит запись не формы now/next/tasks/goals")
        now_index, next_indexes = link["now"], link["next"]
        if (not isinstance(now_index, int) or isinstance(now_index, bool)
                or not 1 <= now_index <= len(now_lines)):
            raise ContentError(
                "план: outcome_links ссылается на отсутствующую строку now")
        if now_index in links:
            raise ContentError(
                "план: строка now дважды объявлена в outcome_links")
        if (not isinstance(next_indexes, list)
                or any(not isinstance(value, int) or isinstance(value, bool)
                       or not 1 <= value <= len(next_lines) for value in next_indexes)):
            raise ContentError(
                "план: outcome_links ссылается на отсутствующую строку next")
        task_ids = link.get("tasks", [])
        if (not isinstance(task_ids, list) or any(
                not isinstance(value, int) or isinstance(value, bool) or value < 1
                for value in task_ids)):
            raise ContentError("план: outcome_links содержит неверный список tasks")
        goal_ids = link.get("goals", [])
        if not isinstance(goal_ids, list) or not all(
                isinstance(value, str) and value.strip() for value in goal_ids):
            raise ContentError("план: outcome_links содержит неверный список goals")
        links[now_index] = {"next": next_indexes, "tasks": task_ids, "goals": goal_ids}
    return links


def task_records(task_id: int) -> Iterator[Path]:
    """The task's own reports at its root, shared by plan acknowledgement and startup reading.

    Until 21.12.2026 this walked the whole task directory, evidence included,
    and told test fixtures from real reports by name heuristics. Each new way of
    running tests inside a task slipped past them, and a fixture with an
    undecodable byte stopped the morning standup three times (25.11, 13.12,
    19.12). The root reports name any nested proof by address; the reader opens
    it from there.
    """
    task_root = Path(installation().get("tasks_repo") or "") / "tasks"
    for directory in task_root.glob(f"{int(task_id)}-*"):
        for name in sorted(TASK_RECORD_NAMES):
            path = directory / name
            if path.is_file() and not path.is_symlink():
                yield path


def _archived_plan(base: Path) -> dict | None:
    """The last revision of the archive, read once to start the one file."""
    files = plan_revisions(base)
    if not files:
        return None
    try:
        return json.loads(files[-1].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ContentError(f"последняя редакция архива не читается: {error}") from error


def _git(directory: Path, *arguments: str) -> None:
    result = subprocess.run(["git", "-C", str(directory), *arguments],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise ContentError(f"план: git {arguments[0]}: "
                           f"{(result.stderr or result.stdout).strip()}")


def _commit_plan(base: Path, revision: int) -> None:
    """History of the plan is the local repository around its one file."""
    directory = plan_dir(base)
    if not (directory / ".git").exists():
        _git(directory, "init", "-q")
        _git(directory, "config", "user.name", "product-owner")
        _git(directory, "config", "user.email", "product-owner@localhost")
        (directory / ".gitignore").write_text("*\n!plan.json\n!.gitignore\n")
    _git(directory, "add", "plan.json", ".gitignore")
    _git(directory, "commit", "-q", "-m", f"редакция {revision}")


def publish_plan(plan: dict, base: Path | None = None,
                 expect_revision: int | None = None) -> Path:
    """Publish the next revision, or refuse because someone else published one.

    `expect_revision` is the revision the caller merged from. When another owner
    published in the meantime, this raises `PlanConflict` and the caller re-reads
    and merges again. It never wins by overwriting: a lost decision is exactly
    the failure the user described.

    A plan equal to the current one is the same decision: nothing is written and
    no revision appears. A measurement is not a decision either; it goes to
    `observe`.
    """
    base = base or ROOT
    with _Lock(base):
        previous = current_plan(base) or _archived_plan(base)
        latest = int((previous or {}).get("revision") or 0)
        if expect_revision is not None and expect_revision != latest:
            raise PlanConflict(
                f"план сдвинулся: вы сводили от редакции {expect_revision}, "
                f"текущая — {latest}; перечитайте и сведите заново")
        document = dict(plan)
        # Old grounds remain in history. Repeating them does not make them
        # grounds for a new decision. Current pauses/rights belong in paused/now.
        old_grounds = (previous or {}).get("grounds", [])
        document["grounds"] = [value for value in document.get("grounds", [])
                              if value not in old_grounds]
        document.setdefault("read_through", (previous or {}).get(
            "read_through", (previous or {}).get("accepted_at", now())))
        # Removing a finished result from the plan must not erase its unread task
        # artifacts. Keep their bounded address set until the complete prefix is read.
        old_boundary = (previous or {}).get("read_through", (previous or {}).get("accepted_at"))
        # A caller may advance this only after reading the complete prefix. Merely
        # publishing a plan, seeing a manifest or reading one event never does so.
        try:
            read_through = datetime.fromisoformat(document["read_through"])
            if read_through.tzinfo is None or read_through > datetime.now(timezone.utc):
                raise ValueError("invalid read boundary")
        except (TypeError, ValueError) as error:
            raise ContentError("план: неверная граница read_through") from error
        retained = (set((previous or {}).get("unread_tasks", [])) |
                    {task for link in (previous or {}).get("outcome_links", [])
                     for task in link.get("tasks", [])})
        if old_boundary and read_through > datetime.fromisoformat(old_boundary):
            retained = {task for task in retained if any(
                path.stat().st_mtime > read_through.timestamp()
                for path in task_records(task))}
        document["unread_tasks"] = sorted(retained | {
            task for link in document.get("outcome_links", []) for task in link.get("tasks", [])})
        for field in PLAN_FIELDS:
            document.setdefault(field, [] if field != "headline" else "")
        validate_outcome_links(document)
        validate_task_fields(document)
        path = plan_file(base)
        if previous is not None and path.is_file() and all(
                document.get(key) == previous.get(key)
                for key in set(document) | set(previous) if key not in PLAN_META):
            return path
        document["revision"] = latest + 1
        document["replaces"] = latest or None
        document["accepted_at"] = now()
        # The limit is on what the author wrote; the file is indented so that
        # `git log -p` shows which decision moved.
        if authored_size(document) > MAX_PLAN_CHARS:
            raise ContentError(f"plan: {authored_size(document)} символов > {MAX_PLAN_CHARS}; "
                               "сократите текущее состояние, сохранив обязательства; "
                               "запись отказана")
        _atomic_write(path, (json.dumps(document, ensure_ascii=False, indent=1) + "\n")
                      .encode("utf-8"))
        _commit_plan(base, document["revision"])
    return path


def observe(text: str, product: str | None = None, base: Path | None = None) -> Path:
    """Append one measurement or moved check to the observation journal.

    Disk usage, the state of a service, a check moved to a later time: facts of
    the moment that change nothing in the order of work. Written here, they stop
    producing plan revisions that nobody reads.
    """
    if not text.strip():
        raise ContentError("наблюдение: пустой текст")
    path = plan_dir(base) / "observations.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"at": now(), "product": product, "text": text.strip()}
    with _Lock(base or ROOT), path.open("a", encoding="utf-8") as journal:
        journal.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


# ---------------------------------------------------------------------------
# Directions: the stable list the morning standup groups work by
# ---------------------------------------------------------------------------

# One small record of its own. The plan revision would be the natural home, but
# the plan is written to its 6000-character limit every time, so a list kept
# inside it would be squeezed out by the next revision the model writes.
DIRECTIONS = "directions.json"
DIRECTION_KEY = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_DIRECTIONS_CHARS = 4_000


def directions_path(base: Path | None = None) -> Path:
    return (base or ROOT) / DIRECTIONS


def _checked_directions(rows) -> list[dict]:
    if not isinstance(rows, list):
        raise ContentError("направления: нужен список")
    keys, titles = set(), set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) - {"key", "title", "since"}
                or not isinstance(row.get("key"), str) or not DIRECTION_KEY.fullmatch(row["key"])
                or not isinstance(row.get("title"), str) or not row["title"].strip()
                or len(row["title"]) > 60 or "\n" in row["title"]):
            raise ContentError("направления: запись требует key латиницей через дефис и title до 60 знаков")
        title = row["title"].strip().casefold()
        if row["key"] in keys or title in titles:
            raise ContentError(f"направления: повтор {row['key']} / {row['title']}")
        keys.add(row["key"])
        titles.add(title)
    return rows


def directions(base: Path | None = None) -> list[dict]:
    """The stored directions in their order; an empty list before the first one."""
    path = directions_path(base)
    if not path.exists():
        return []
    try:
        return _checked_directions(json.loads(path.read_text(encoding="utf-8")).get("directions"))
    except (OSError, ValueError, AttributeError) as error:
        raise ContentError(f"направления не читаются: {error}") from error


def add_directions(entries: list[dict], base: Path | None = None) -> list[dict]:
    """Append new directions; keys already stored are left exactly as they are.

    A direction is never renamed or dropped here: the list is what keeps the
    standup's grouping the same from one morning to the next.
    """
    base = base or ROOT
    path = directions_path(base)
    with _Lock(base):
        current = directions(base)
        known = {row["key"] for row in current}
        added = [{"key": row["key"], "title": row["title"].strip(), "since": now()}
                 for row in entries if row["key"] not in known]
        if not added:
            return current
        result = _checked_directions(current + added)
        payload = json.dumps({"directions": result}, ensure_ascii=False, indent=1) + "\n"
        require_current_size(payload, MAX_DIRECTIONS_CHARS, "directions")
        archive_current(path, base / "history" / "directions")
        _atomic_write(path, payload.encode("utf-8"))
    return result


def plan_text(plan: dict | None) -> str:
    """The plan as the user and the model both read it: plain lines, no markup."""
    if plan is None:
        return ("Портфельного плана нет. Порядок работ не установлен; статус "
                "`planned` очередью не является.")
    lines = [f"Редакция: {plan.get('revision')}",
             f"Принята: {plan.get('accepted_at')}",
             f"Заменяет: {plan.get('replaces') or 'нет'}",
             "",
             "Главный результат:",
             f"  {plan.get('headline', '')}"]
    for title, field in (("Очередь — номера задач по порядку запуска", "queue"),
                         ("Задачи на паузе — не запускать и не считать простоем", "held")):
        lines.append("")
        lines.append(f"{title}: " + (", ".join(str(value) for value in plan.get(field) or [])
                                     or "нет"))
    for title, field in (("Сейчас", "now"), ("Следом", "next"),
                         ("Параллельно разрешено", "parallel"),
                         ("На паузе", "paused"), ("Основания", "grounds"),
                         ("Неустранённые противоречия", "contradictions")):
        lines.append("")
        lines.append(f"{title}:")
        values = plan.get(field) or []
        lines.extend([f"  - {value}" for value in values] or ["  - нет"])
    lines.append("")
    lines.append("Явные связи результатов (now → next, tasks, goals):")
    links = plan.get("outcome_links") or []
    lines.extend([f"  - now {link.get('now')} → next {link.get('next', [])}; "
                  f"tasks {link.get('tasks', [])}; goals {link.get('goals', [])}"
                  for link in links] or ["  - нет"])
    lines.append("")
    lines.append("Не является очередью:")
    lines.append("  - все прочие задачи со статусом planned")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Integrity
# ---------------------------------------------------------------------------


def checksums(base: Path | None = None) -> dict[str, str]:
    """SHA-256 of every stored file, for the migration and the restore check."""
    base = base or ROOT
    result: dict[str, str] = {}
    for path in sorted(base.rglob("*")):
        if not path.is_file() or path.name == LOCK or ".git" in path.parts:
            continue
        result[str(path.relative_to(base))] = hashlib.sha256(
            path.read_bytes()).hexdigest()
    return result


def check(base: Path | None = None) -> list[str]:
    """Everything observably wrong with the store, as plain sentences."""
    base = base or ROOT
    problems: list[str] = []
    if not available(base):
        return [f"долговечный корень {base} недоступен: продуктовое содержание не наблюдается"]
    for slug, path in snapshots(base):
        text = path.read_text(encoding="utf-8")
        if len(text) > MAX_SNAPSHOT_CHARS:
            problems.append(f"{slug}: снимок {len(text)} символов > {MAX_SNAPSHOT_CHARS}")
        missing = [title for title in SNAPSHOT_SECTIONS
                   if f"## {title}" not in text]
        if missing:
            problems.append(f"{slug}: в снимке нет разделов " + ", ".join(missing))
    for directory in (base / "products").glob("*/attachments"):
        for path in directory.iterdir():
            if path.suffix == ".sha256" or not path.is_file():
                continue
            sidecar = directory / f"{path.name}.sha256"
            if not sidecar.is_file():
                problems.append(f"вложение {path} без контрольной суммы")
                continue
            stored = sidecar.read_text(encoding="utf-8").split()[0]
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if stored != actual:
                problems.append(f"вложение {path}: SHA-256 не совпал")
    try:
        plan = current_plan(base)
    except ContentError as error:
        problems.append(str(error))
        plan = None
    if plan is not None and authored_size(plan) > MAX_PLAN_CHARS:
        problems.append(f"текущий план: {authored_size(plan)} символов > {MAX_PLAN_CHARS}")
    try:
        directions(base)
    except ContentError as error:
        problems.append(str(error))
    for path in (base / "goals").glob("*.json"):
        if len(path.read_text()) > MAX_GOAL_CHARS:
            problems.append(f"цель {path.stem}: больше {MAX_GOAL_CHARS} символов")
    problems.extend(legacy_divergence(base))
    return problems


def legacy_divergence(base: Path | None = None) -> list[str]:
    """Whether the retired monoliths became a second editable truth.

    The migration left `products/*/product.md` on disk as a dated archive and
    as the rollback path, and nothing reads them any more. That is only true
    while they do not move: an owner editing one by habit would be writing into
    a file no consumer reads, and would believe the product record was updated.
    Compatibility here is one-directional and refuses on divergence rather than
    syncing back.
    """
    base = base or ROOT
    manifest_path = base / "MIGRATION.json"
    if not manifest_path.is_file():
        return []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return [f"опись переноса {manifest_path} не читается: {error}"]
    problems: list[str] = []
    for slug, record in (manifest.get("products") or {}).items():
        source = HOME / record.get("source", "")
        if not source.is_file():
            continue
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if digest != record.get("source_sha256"):
            problems.append(
                f"{slug}: архивная запись {record['source']} изменена после переноса "
                "— её больше никто не читает, правка потеряна; перенесите её в "
                f"content/products/{slug}/snapshot.md")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, help="проверить другой корень (восстановление)")
    parser.add_argument("--init", action="store_true",
                        help="создать пустое хранилище этой установки")
    parser.add_argument("--start-product", metavar="SLUG",
                        help="завести продукт по шаблону снимка")
    parser.add_argument("--check", action="store_true", help="целостность хранилища")
    parser.add_argument("--inventory", action="store_true", help="что лежит в хранилище")
    parser.add_argument("--plan", action="store_true", help="текущая редакция плана")
    parser.add_argument("--observe", metavar="ТЕКСТ",
                        help="записать замер или перенос проверки в журнал наблюдений")
    parser.add_argument("--product", metavar="SLUG", help="продукт замера")
    parser.add_argument("--checksums", action="store_true", help="SHA-256 всех файлов")
    args = parser.parse_args()
    base = args.root or ROOT

    if args.init:
        print(f"корень: {ensure_root(base)}")
    if args.start_product:
        ensure_root(base)
        try:
            print(f"заведён: {start_product(args.start_product, base)}")
        except ContentError as exc:
            print(exc)
            return 1
    if args.init or args.start_product:
        return 0

    if args.plan:
        print(plan_text(current_plan(base)))
        return 0
    if args.observe is not None:
        try:
            print(f"записано: {observe(args.observe, args.product, base)}")
        except ContentError as exc:
            print(exc)
            return 1
        return 0
    if args.checksums:
        for name, digest in checksums(base).items():
            print(f"{digest}  {name}")
        return 0
    if args.inventory or not args.check:
        if not available(base):
            print(f"корень {base} недоступен")
            return 1
        plan = current_plan(base)
        print(f"корень: {base}")
        print(f"план: редакция {plan['revision']} от {plan['accepted_at']}"
              if plan else "план: не опубликован")
        for slug in slugs(base):
            text = read_snapshot(slug, base)
            attachments = list((products_dir(base) / slug / "attachments").glob("*")) \
                if (products_dir(base) / slug / "attachments").is_dir() else []
            print(f"{slug}: снимок {len(text)} симв., записей "
                  f"{len(records(slug, base))}, вложений "
                  f"{len([a for a in attachments if a.suffix != '.sha256'])}")
        print(f"кросс-продуктовых решений: {len(records(None, base))}")
        if not args.check:
            return 0

    problems = check(base)
    for problem in problems:
        print(problem)
    print("хранилище цело" if not problems else f"дефектов: {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
