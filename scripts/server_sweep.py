#!/usr/bin/env python3
"""The weekly sweep of the product's machines: order, backups, product health.

Before this sweep every December clean-up was done after a letter from the
owner, and two of the four machines -- the development host and the backup host
-- were checked by nobody. The sweep answers three questions once a week from
the product's own `process` tick, and on request from the command line:

* order -- the finish check of the task engine (`task_engine finish`) for every
  task closed since the previous sweep, the engine's repeated clean-up of kept
  task clones (`task_engine cleanup-retry`), Git work that no remote holds in the
  working copies of this machine (`git_publication`, the same owner the finish
  check asks), the code report of the existing preservation check of the other
  machines, failed units, idle tmux sessions, disk usage, and temporary entries
  named after closed tasks;
* backups -- the regular jobs the standup already reads (`regular_jobs`), the
  newest local Borg archive and a small restore of it, the newest packets and
  restore receipt on the backup host, and whether every required root of the
  backup policy is still on disk;
* health -- the units of every product in the product table and the extra units
  the installation names.

What is unambiguously the product's own is removed here, each class under an
owner decision that already exists: temporary entries of closed tasks, Python
environments and tool caches inside tasks closed `ENV_RETENTION_DAYS` ago, and
Git worktree records whose directories are gone. Nothing named in the paused
part of the current plan is touched. Everything else is listed. A letter goes
out only when something was removed or a listed item is new; it is written by
the model through `thread_tick.written_letter`, like every other letter code
owes.

Hosts, paths, units and commands are installation data (`server_sweep` in
`threads.json`, see `threads.example.json`) and the product table of the task
system; none of them is written here.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import daily_standup
import product_memory
import regular_jobs

HOME = Path(__file__).resolve().parents[1]
STATE = HOME / "state" / "server-sweep"
REMOTE_TIMEOUT = 60
TASK_CHECK_BUDGET_SECONDS = 600
ENV_RETENTION_DAYS = 14          # owner decision of 21.12.2026
QUIET_DAYS = 2                   # nothing below a path changed for this long
FIRST_TASK_WINDOW_DAYS = 14
FIRST_ENV_WINDOW_DAYS = 30
RETRY_MINUTES = 60
# Directories that are an environment or a tool cache wherever they sit; the
# same names the nightly copy of the task tree stopped taking (task 161).
ENV_NAMES = ("node_modules", ".pytest_cache", ".mypy_cache", ".ruff_cache",
             "uv-cache", "ms-playwright", "site-packages")
KEEP_PARTS = ("evidence", "deliverables", "live-evidence", "review-evidence")
TASK_TOKEN = re.compile(r"(?<![0-9])([0-9]{4})(?![0-9])")
# The task number as a word of its own: at the start, or after word prefixes
# joined by `-`/`_`, and followed by a separator that is not a month.
TASK_WORD = re.compile(r"^(?:[A-Za-z][A-Za-z0-9]*[-_])*([0-9]{4})(?=[._]|-(?![01][0-9](?:[-_.]|$))|$)")


# --------------------------------------------------------------------------
# configuration and transport

def config() -> dict:
    value = product_memory.installation().get("server_sweep")
    if not isinstance(value, dict) or not isinstance(value.get("hosts"), dict):
        raise ValueError("threads.json has no server_sweep.hosts")
    return value


def products_table() -> dict:
    try:
        value = json.loads((product_memory.tasks_repo() / "products.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def run(host: dict, argv: list[str], timeout: int = REMOTE_TIMEOUT
        ) -> subprocess.CompletedProcess:
    """Run argv on a host: locally, or through each ssh hop in `host['ssh']`."""
    command = list(argv)
    for hop in reversed(host.get("ssh") or []):
        command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", hop,
                   "--", shlex.join(command)]
    try:
        return subprocess.run(command, capture_output=True, text=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(command, 255, "", str(error))


def shell(host: dict, script: str, *args: str, timeout: int = REMOTE_TIMEOUT):
    return run(host, ["sh", "-c", script, "sh", *args], timeout=timeout)


def item(kind: str, host: str, what: str, **detail) -> dict:
    """One listed thing; `key` stays the same week after week while it lasts."""
    return {"kind": kind, "host": host, "what": what,
            "key": f"{kind}:{host}:{detail.pop('key', what)}", **detail}


# --------------------------------------------------------------------------
# tasks

def engine(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    """The task engine's public surface, in the task system's own environment."""
    try:
        return subprocess.run([sys.executable, "-m", "task_agent.task_engine", *args],
                              capture_output=True, text=True, timeout=timeout,
                              cwd=product_memory.tasks_repo(), check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(args, 255, "", str(error))


def closed_tasks() -> dict[int, dict]:
    """Closed tasks of the task system: number -> path, status and closing time.

    The closing time is the finished run's `finished_at`; a task closed without
    the runner has only its `task.md` write time, which is when its status was
    last written.
    """
    script = product_memory.tasks_repo() / "skills" / "task-creator" / "scripts" / "tasks_index.py"
    tasks: dict[int, dict] = {}
    for status in ("completed", "cancelled"):
        result = subprocess.run(
            [sys.executable, str(script), "query", "--status", status, "--format", "json"],
            capture_output=True, text=True, cwd=product_memory.tasks_repo(), timeout=120)
        if result.returncode:
            raise RuntimeError(f"tasks_index query failed: {result.stderr.strip()[:300]}")
        for row in json.loads(result.stdout or "[]"):
            path = product_memory.tasks_repo() / row["path"]
            closed = None
            with contextlib.suppress(OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
                closed = datetime.fromisoformat(
                    json.loads((path / ".runner" / "runner.json").read_text())["finished_at"])
            if closed is None:
                with contextlib.suppress(OSError):
                    closed = datetime.fromtimestamp((path / "task.md").stat().st_mtime, timezone.utc)
            if closed is not None and closed.tzinfo is None:
                closed = closed.replace(tzinfo=timezone.utc)
            tasks[int(row["id"])] = {"path": path, "status": status, "closed": closed}
    return tasks


def paused_numbers() -> set[int]:
    """Task numbers the current plan names in its paused part: hands off."""
    try:
        plan = product_memory.current_plan() or {}
    except product_memory.ContentError:
        return set()
    text = json.dumps(plan.get("paused", []), ensure_ascii=False)
    return {int(number) for number in TASK_TOKEN.findall(text)}


def finish_problems(tasks: dict[int, dict], since: datetime, deadline: float
                    ) -> tuple[list[dict], datetime | None]:
    """The finish check, again, for every task closed after `since`."""
    found = []
    checked_up_to = None
    for number, task in sorted(tasks.items(), key=lambda pair: pair[1]["closed"] or since):
        closed = task["closed"]
        if closed is None or closed <= since:
            continue
        if datetime.now().timestamp() > deadline:
            break
        result = engine("finish", str(task["path"]))
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError:
            found.append(item("finish", "mini-tv", f"задача {number}: проверка завершения не ответила",
                              key=str(number), detail=(result.stderr or "")[-300:]))
            continue
        for problem in report.get("problems", []):
            found.append(item("finish", "mini-tv", f"задача {number}: {problem}",
                              key=f"{number}:{hashlib.sha256(problem.encode()).hexdigest()[:12]}"))
        checked_up_to = closed
    return found, checked_up_to


def environments(tasks: dict[int, dict], low: datetime, high: datetime,
                 paused: set[int], act: bool) -> tuple[list[dict], list[dict]]:
    """Environments and caches inside tasks closed between `low` and `high`."""
    removed, kept = [], []
    for number, task in sorted(tasks.items()):
        closed = task["closed"]
        if closed is None or not (low < closed <= high) or not task["path"].is_dir():
            continue
        for candidate in _environment_dirs(task["path"]):
            relative = candidate.relative_to(task["path"])
            entry = {"task": number, "path": str(candidate), "bytes": _bytes(candidate)}
            if number in paused:
                kept.append(item("paused", "mini-tv",
                                 f"{task['path']}: окружения не тронуты, задача {number} названа в паузах плана",
                                 key=str(task["path"])))
                continue
            if any(part in KEEP_PARTS for part in relative.parts) or _recent(candidate):
                continue
            if act:
                try:
                    shutil.rmtree(candidate)
                except OSError as error:
                    kept.append(item("environment", "mini-tv", f"{candidate}: не удалено ({error})",
                                     key=str(candidate)))
                    continue
            removed.append(entry)
    return removed, kept


def _environment_dirs(root: Path) -> list[Path]:
    found = []
    for directory, subdirs, files in os.walk(root):
        here = Path(directory)
        if "pyvenv.cfg" in files or here.name in ENV_NAMES:
            if not here.is_symlink() and here != root:
                found.append(here)
            subdirs[:] = []
            continue
        subdirs[:] = [name for name in subdirs if name != ".git"
                      and not (here / name).is_symlink()]
    return found


def _bytes(path: Path) -> int:
    result = subprocess.run(["du", "-sb", str(path)], capture_output=True, text=True, check=False)
    with contextlib.suppress(ValueError, IndexError):
        return int(result.stdout.split()[0])
    return 0


def _recent(path: Path) -> bool:
    result = subprocess.run(["find", str(path), "-newermt", f"{QUIET_DAYS} days ago",
                             "-print", "-quit"], capture_output=True, text=True, check=False)
    return bool(result.stdout.strip())


# --------------------------------------------------------------------------
# machines

def temporaries(name: str, host: dict, tasks: dict[int, dict], paused: set[int],
                act: bool) -> tuple[list[dict], list[dict]]:
    """Top-level entries of the host's scratch directories named after a closed task.

    An entry is the task's when its name carries the task number as a word of
    its own (`1883-prior.txt`, `robot-1949-proof.Xy12`, `max-1975-sign`) or the
    task's own notes name it. It is removed when the task is closed, the plan
    does not pause it, and nothing below it changed for `QUIET_DAYS`. Kept and
    listed instead: a number that is a user id on that machine (`tmux-1002` is a
    live user's socket directory), anything that holds Git history (a bundle or
    a repository can be the only copy of commits), a number followed by a month
    (`report-2026-12`), and entries of another user where the host names one.
    """
    dirs = host.get("temporary_dirs") or []
    if not dirs:
        return [], []
    listing = shell(host, 'for d in "$@"; do find "$d" -mindepth 1 -maxdepth 1 '
                          '-printf "%p\\t%u\\n" 2>/dev/null; done', *dirs)
    if listing.returncode == 255:
        return [], [item("unreachable", name, "машина не ответила", detail=listing.stderr[-200:])]
    uids = {int(uid) for uid in shell(host, "getent passwd | cut -d: -f3").stdout.split() if uid.isdigit()}
    removed, listed = [], []
    owner = host.get("remove_owner")
    for line in listing.stdout.splitlines():
        path, _, user = line.partition("\t")
        base = Path(path).name
        number = next((int(token) for token in TASK_TOKEN.findall(base)
                       if int(token) in tasks and int(token) not in uids), None)
        if number is None:
            continue
        if number in paused:
            listed.append(item("paused", name, f"{path}: задача {number} названа в паузах плана", key=path))
            continue
        if not (TASK_WORD.match(base) and TASK_WORD.match(base).group(1) == str(number)
                or _named_in_task(tasks[number]["path"], base)):
            listed.append(item("temporary", name,
                               f"{path}: задача {number} закрыта, но имя не связано с ней однозначно", key=path))
            continue
        if owner and user != owner:
            listed.append(item("temporary", name, f"{path}: задача {number} закрыта, владелец {user}", key=path))
            continue
        if base.endswith((".bundle", ".git")) or shell(
                host, 'test -n "$(find "$1" -maxdepth 3 -name .git -print -quit 2>/dev/null)"', path).returncode == 0:
            listed.append(item("temporary", name, f"{path}: задача {number} закрыта, внутри история Git", key=path))
            continue
        quiet = shell(host, 'test -z "$(find "$1" -newermt "$2 days ago" -print -quit 2>/dev/null)"',
                      path, str(QUIET_DAYS)).returncode == 0
        if not quiet:
            continue  # still in use: the next sweep decides
        size = shell(host, 'du -sb "$1" 2>/dev/null | cut -f1', path).stdout.strip()
        if act:
            gone = shell(host, 'rm -rf --one-file-system -- "$1" && test ! -e "$1"', path)
            if gone.returncode:
                listed.append(item("temporary", name, f"{path}: не удалено", key=path,
                                   detail=gone.stderr[-200:]))
                continue
        removed.append({"host": name, "path": path, "task": number,
                        "bytes": int(size) if size.isdigit() else None})
    return removed, listed


def _named_in_task(task_dir: Path, name: str) -> bool:
    for path in task_dir.glob("*.md"):
        with contextlib.suppress(OSError):
            if path.stat().st_size < 5_000_000 and name in path.read_text(errors="replace"):
                return True
    return False


def machine(name: str, host: dict, sweep: dict) -> tuple[dict, list[dict]]:
    """Disk, failed units and idle tmux sessions of one machine."""
    facts: dict = {"host": name}
    listed: list[dict] = []
    disk = shell(host, 'df -P -B1 / | tail -1')
    if disk.returncode == 255:
        return {"host": name, "reachable": False}, [
            item("unreachable", name, "машина не ответила", detail=disk.stderr[-200:])]
    fields = disk.stdout.split()
    if len(fields) >= 5:
        facts["disk"] = {"size": int(fields[1]), "used": int(fields[2]),
                         "free": int(fields[3]), "percent": int(fields[4].rstrip("%"))}
        if facts["disk"]["percent"] >= int(sweep.get("disk_percent", 85)):
            listed.append(item("disk", name, f"диск занят на {facts['disk']['percent']} %",
                               key="root", free_bytes=facts["disk"]["free"]))
    failed = shell(host, "systemctl --failed --plain --no-legend --no-pager | awk '{print $1}'")
    facts["failed_units"] = failed.stdout.split()
    for unit in facts["failed_units"]:
        listed.append(item("unit", name, f"юнит {unit} в состоянии failed", key=unit))
    if host.get("tmux"):
        sessions = shell(host, "tmux ls -F '#{session_name}\t#{session_activity}' 2>/dev/null")
        idle = timedelta(hours=int(sweep.get("tmux_idle_hours", 48)))
        facts["tmux"] = []
        for line in sessions.stdout.splitlines():
            session, _, activity = line.partition("\t")
            if not activity.isdigit():
                continue
            last = datetime.fromtimestamp(int(activity), timezone.utc)
            facts["tmux"].append({"session": session, "last_activity": last.isoformat()})
            if datetime.now(timezone.utc) - last > idle:
                listed.append(item("tmux", name, f"сессия tmux {session} без вывода с {last:%d.%m %H:%M} UTC",
                                   key=session))
    return facts, listed


def worktree_records(repositories: list[Path], paused: set[int], act: bool
                     ) -> tuple[list[dict], list[dict]]:
    """`git worktree prune` where Git itself reports a record as prunable."""
    pruned, listed = [], []
    for repository in repositories:
        listing = subprocess.run(["git", "-C", str(repository), "worktree", "list", "--porcelain"],
                                 capture_output=True, text=True, check=False)
        stale = [block.split("\n", 1)[0].removeprefix("worktree ")
                 for block in listing.stdout.split("\n\n") if "\nprunable" in block]
        held = [path for path in stale if {int(n) for n in TASK_TOKEN.findall(path)} & paused]
        if held:
            # `prune` takes every record of the repository or none.
            listed.append(item("paused", "mini-tv", f"{repository}: записи рабочих деревьев "
                               f"{', '.join(held)} не убраны — задача названа в паузах плана",
                               key=str(repository)))
            continue
        if stale:
            if act:
                subprocess.run(["git", "-C", str(repository), "worktree", "prune"],
                               capture_output=True, check=False)
            pruned.extend({"repository": str(repository), "worktree": path} for path in stale)
    return pruned, listed


def local_repositories(patterns: list[str]) -> list[Path]:
    found = []
    for pattern in patterns:
        for candidate in sorted(Path("/").glob(pattern.lstrip("/"))):
            if (candidate / ".git").exists() and candidate.is_dir():
                found.append(candidate)
    return found


@contextlib.contextmanager
def readable_by_git():
    """Let this process read repositories another user owns, as a reader only."""
    saved = {key: os.environ.get(key) for key in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0")}
    os.environ.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory",
                       "GIT_CONFIG_VALUE_0": "*"})
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def unpublished(repositories: list[Path]) -> list[dict]:
    """Git work no remote holds, judged by the owner the finish check asks."""
    from task_agent import git_publication  # the task system's environment
    listed = []
    with readable_by_git(), tempfile.TemporaryDirectory(prefix="server-sweep-") as notebook:
        for repository in repositories:
            # Judged as if one task had held this repository for writing: the
            # same answer the finish check gives that task, with no deferral.
            meta = {"access_grant": {"grants_write": True, "granted_directories": [str(repository)]}}
            for problem in git_publication.publication_problems(Path(notebook), meta):
                listed.append(item("git", "mini-tv", problem, key=f"{repository}:"
                                   + hashlib.sha256(problem.encode()).hexdigest()[:12]))
    return listed


def preservation_report(sweep: dict, hosts: dict) -> tuple[dict, list[dict]]:
    """The newest report of the existing code-preservation check of other machines."""
    conf = sweep.get("preservation") or {}
    host = hosts.get(conf.get("host"))
    if not host:
        return {}, []
    result = run(host, ["journalctl", "-u", conf["unit"], "-o", "cat", "--since", "-9d", "--no-pager"])
    reports = [line for line in result.stdout.splitlines() if line.startswith('{"servers"')]
    if not reports:
        return {"found": False}, [item("preservation", conf["host"],
                                       f"отчёта {conf['unit']} за 9 суток нет", key=conf["unit"])]
    listed = []
    report = json.loads(reports[-1])
    for server in report.get("servers", []):
        for repository in server.get("repositories", []):
            for finding in repository.get("findings", []):
                listed.append(item("git", server["host"], f"{repository['path']}: {finding}",
                                   key=f"{repository['path']}:{finding}"))
    return {"found": True, "repositories": sum(len(s.get("repositories", [])) for s in report["servers"]),
            "with_findings": sum(1 for s in report["servers"] for r in s.get("repositories", [])
                                 if r.get("findings"))}, listed


# --------------------------------------------------------------------------
# backups and health

def backups(sweep: dict, hosts: dict, act: bool, jobs: list[dict]) -> tuple[dict, list[dict]]:
    conf = sweep.get("backup") or {}
    facts: dict = {"jobs": [{key: job.get(key) for key in ("id", "title", "state", "last_success")}
                            for job in jobs if job.get("id") in conf.get("jobs", [])]}
    listed = [item("backup", "—", f"{job['title']}: последняя успешная работа "
                   f"{job.get('last_success') or 'не найдена'}, сейчас {job['state']}", key=job["id"])
              for job in jobs if job.get("id") in conf.get("jobs", []) and job.get("state") != "ok"]
    borg = conf.get("borg")
    if borg:
        archive, restore, problems = _borg(borg, hosts[borg["host"]], act)
        facts["borg"] = {"newest_archive": archive, "restore": restore}
        listed += problems
    store = conf.get("store")
    if store:
        facts["store"], problems = _store(store, hosts[store["host"]])
        listed += problems
    for name in conf.get("policy_hosts", []):
        missing = shell(hosts[name], 'python3 -c "import json,os,sys; c=json.load(open(sys.argv[1]))[\'hosts\'][sys.argv[2]]; '
                        '[print(r) for r in c[\'required_roots\']+c.get(\'task_roots\',[]) if not os.path.lexists(r)]" '
                        '"$1" "$2"', conf["policy"], name)
        if missing.returncode:
            listed.append(item("backup", name, "обязательные корни копии не прочитаны", key="policy",
                               detail=missing.stderr[-200:]))
        for root in missing.stdout.split("\n"):
            if root:
                listed.append(item("backup", name, f"обязательного корня ночной копии нет на диске: {root}",
                                   key=root))
        facts.setdefault("policy_checked", []).append(name)
    return facts, listed


def _borg(conf: dict, host: dict, act: bool) -> tuple[str | None, dict | None, list[dict]]:
    """The newest archive, and a restore of a few small files from it."""
    env = ["env", f"BORG_REPO={conf['repo']}", "BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK=yes",
           "BORG_RELOCATED_REPO_ACCESS_IS_OK=yes"]
    newest = run(host, ["sudo", "-n", *env, "borg", "list", "--lock-wait", "120", "--last", "1",
                        "--glob-archives", conf["glob"], "--format", "{archive}\t{time}{NL}"], timeout=300)
    name, _, when = newest.stdout.strip().partition("\t")
    if newest.returncode or not name:
        return None, None, [item("backup", conf["host"], "последний архив ночной копии не прочитан",
                                 key="borg", detail=newest.stderr[-200:])]
    if not act:
        return when, None, []
    scratch = tempfile.mkdtemp(prefix="server-sweep-restore-")
    try:
        paths = [path.lstrip("/") for path in conf.get("restore_probe", [])]
        restored = run(host, ["sudo", "-n", "sh", "-c", 'cd "$1" && shift && "$@"', "sh", scratch,
                              *env, "borg", "extract", "--lock-wait", "120", f"::{name}", *paths],
                       timeout=600)
        checked = []
        for path in paths:
            copy = Path(scratch) / path
            source = Path("/") / path
            data = subprocess.run(["sudo", "-n", "cat", str(copy)], capture_output=True, check=False)
            original = subprocess.run(["sudo", "-n", "cat", str(source)], capture_output=True, check=False)
            # Equal bytes prove the restore; a source changed since the archive
            # proves only that the file came back.
            same = (hashlib.sha256(data.stdout).digest() == hashlib.sha256(original.stdout).digest()
                    if not data.returncode and not original.returncode else None)
            checked.append({"path": "/" + path, "restored": not data.returncode,
                            "same_as_source": same})
        ok = restored.returncode == 0 and all(entry["restored"] for entry in checked)
        restore = {"archive": name, "at": datetime.now(timezone.utc).isoformat(), "ok": ok, "files": checked}
        problems = [] if ok else [item("backup", conf["host"], f"проверочное восстановление из {name} не удалось",
                                       key="restore", detail=restored.stderr[-200:])]
        return when, restore, problems
    finally:
        subprocess.run(["sudo", "-n", "rm", "-rf", "--one-file-system", scratch], check=False)


def _store(conf: dict, host: dict) -> tuple[dict, list[dict]]:
    """Read-only: the newest packet per source, the newest restore receipt, disk."""
    script = r'''
for d in "$@"; do
  newest=$(ls -t "$d"/*.tar.gz "$d"/*.db.gz 2>/dev/null | head -1)
  [ -n "$newest" ] && printf 'dir\t%s\t%s\n' "$d" "$(stat -c %Y "$newest")" || printf 'dir\t%s\t\n' "$d"
done
receipt=$(ls -t RECEIPTS 2>/dev/null | head -1)
[ -n "$receipt" ] && printf 'receipt\t%s\t' "$receipt" && python3 -c "import json,sys; d=json.load(open(sys.argv[1])); print(d.get('observed_at',''), d.get('all_source_sha256_match'), sep='\t')" "$receipt"
'''.replace("RECEIPTS", conf["receipts"])
    result = shell(host, script, *conf["directories"])
    if result.returncode == 255:
        return {"reachable": False}, [item("unreachable", conf["host"], "хранилище копий не ответило",
                                           detail=result.stderr[-200:])]
    facts: dict = {"newest": {}, "last_restore": None}
    listed = []
    limit = timedelta(hours=int(conf.get("fresh_hours", 36)))
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if parts[0] == "dir":
            stamp = datetime.fromtimestamp(int(parts[2]), timezone.utc) if parts[2] else None
            facts["newest"][parts[1]] = stamp.isoformat() if stamp else None
            if stamp is None or datetime.now(timezone.utc) - stamp > limit:
                listed.append(item("backup", conf["host"], f"в {parts[1]} нет пакета свежее {limit.total_seconds() / 3600:.0f} ч",
                                   key=parts[1]))
        elif parts[0] == "receipt" and len(parts) >= 4:
            facts["last_restore"] = {"receipt": parts[1], "at": parts[2], "all_match": parts[3] == "True"}
    return facts, listed


def health(sweep: dict, hosts: dict, table: dict, jobs: list[dict]) -> tuple[list[dict], list[dict]]:
    """Every product unit the product table and the installation name, as systemd sees it."""
    units: dict[str, list[tuple[str, str]]] = {}
    for product in table.get("products", []):
        for unit in product.get("services", []) or []:
            units.setdefault(product.get("host"), []).append((product.get("name"), unit))
    for host_name, extra in (sweep.get("health_units") or {}).items():
        for product, unit_list in extra.items():
            units.setdefault(host_name, []).extend((product, unit) for unit in unit_list)
    facts, listed = [], []
    for host_name, pairs in units.items():
        host = hosts.get(host_name)
        if host is None:
            continue
        result = run(host, ["systemctl", "show", "--timestamp=unix", "-p", "Id", "-p", "ActiveState",
                            "-p", "NRestarts", "-p", "ActiveEnterTimestamp", *[unit for _, unit in pairs]])
        if result.returncode == 255:
            listed.append(item("unreachable", host_name, "машина не ответила"))
            continue
        for (product, unit), block in zip(pairs, result.stdout.strip().split("\n\n")):
            fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            entry = {"host": host_name, "product": product, "unit": unit,
                     "state": fields.get("ActiveState"), "restarts": fields.get("NRestarts"),
                     "since": fields.get("ActiveEnterTimestamp", "").lstrip("@") or None}
            facts.append(entry)
            if entry["state"] != "active":
                listed.append(item("health", host_name, f"{product}: {unit} — {entry['state']}", key=unit))
    for job in jobs:
        if job.get("id") in (sweep.get("health_jobs") or []):
            facts.append({"job": job["id"], "title": job["title"], "state": job["state"],
                          "last_success": job.get("last_success")})
            if job["state"] != "ok":
                listed.append(item("health", "—", f"{job['title']}: последняя успешная работа "
                                   f"{job.get('last_success') or 'не найдена'}", key=job["id"]))
    return facts, listed


# --------------------------------------------------------------------------
# the sweep

def sweep(moment: datetime, previous: dict | None, act: bool,
          parts: tuple[str, ...] = ("order", "backups", "health")) -> dict:
    conf = config()
    hosts = conf["hosts"]
    previous = previous or {}
    table = products_table()
    listed: list[dict] = []
    cleaned: dict[str, list] = {}
    facts: dict = {}
    jobs = regular_jobs.collect(moment) if {"backups", "health"} & set(parts) else []
    if "order" in parts:
        tasks = closed_tasks()
        paused = paused_numbers()
        since = (datetime.fromisoformat(previous["tasks_checked_up_to"])
                 if previous.get("tasks_checked_up_to") else moment - timedelta(days=FIRST_TASK_WINDOW_DAYS))
        problems, checked_up_to = finish_problems(
            tasks, since, datetime.now().timestamp() + TASK_CHECK_BUDGET_SECONDS)
        listed += problems
        facts["tasks_checked_since"] = since.isoformat()
        facts["tasks_checked_up_to"] = (checked_up_to or since).isoformat()
        env_high = moment - timedelta(days=ENV_RETENTION_DAYS)
        env_low = (datetime.fromisoformat(previous["environments_up_to"]) if previous.get("environments_up_to")
                   else env_high - timedelta(days=FIRST_ENV_WINDOW_DAYS))
        cleaned["environments"], kept = environments(tasks, env_low, env_high, paused, act)
        listed += kept
        facts["environments_up_to"] = env_high.isoformat()
        if act and tasks:
            # Any task directory names the tasks root the engine walks.
            retry = engine("cleanup-retry", str(next(iter(tasks.values()))["path"]))
            with contextlib.suppress(json.JSONDecodeError):
                cleaned["task_clones"] = [entry for entry in json.loads(retry.stdout).get("results", [])
                                          if entry.get("outcome") == "removed"]
        repositories = local_repositories(conf.get("repositories", []))
        cleaned["worktree_records"], held = worktree_records(repositories, paused, act)
        listed += held
        listed += unpublished(repositories)
        report, preservation = preservation_report(conf, hosts)
        facts["preservation"] = report
        listed += preservation
        # That check exits 1 whenever it has findings; with its report read,
        # the findings are listed and the unit state says nothing more.
        found_unit = (conf.get("preservation") or {}).get("unit") if report.get("found") else None
        facts["machines"] = []
        cleaned["temporary"] = []
        for name, host in hosts.items():
            state, machine_listed = machine(name, host, conf)
            facts["machines"].append(state)
            listed += [entry for entry in machine_listed
                       if not (entry["kind"] == "unit" and entry["key"] == f"unit:{name}:{found_unit}")]
            if state.get("reachable", True) and not host.get("read_only"):
                removed, temp_listed = temporaries(name, host, tasks, paused, act)
                cleaned["temporary"] += removed
                listed += temp_listed
    if "backups" in parts:
        facts["backups"], backup_listed = backups(conf, hosts, act, jobs)
        listed += backup_listed
    if "health" in parts:
        facts["health"], health_listed = health(conf, hosts, table, jobs)
        listed += health_listed
    unique = {entry["key"]: entry for entry in listed}
    # A reported item that went away and came back is new again.
    reported = set(previous.get("reported_keys", [])) & set(unique)
    return {"at": moment.isoformat(), "week": _week(moment), "acted": act, "parts": list(parts),
            "facts": facts, "cleaned": {key: value for key, value in cleaned.items() if value},
            "listed": list(unique.values()),
            "new_keys": sorted(set(unique) - reported),
            "reported_keys": sorted(reported)}


def _week(moment: datetime) -> str:
    year, week, _ = moment.astimezone(daily_standup.LOCAL_ZONE).isocalendar()
    return f"{year}-W{week:02d}"


def due(moment: datetime, previous: dict | None, conf: dict) -> bool:
    """The first tick at or after the configured weekday and hour of a week without a sweep."""
    local = moment.astimezone(daily_standup.LOCAL_ZONE)
    start = (local - timedelta(days=local.weekday() - int(conf.get("weekday", 0)))).replace(
        hour=int(conf.get("hour", 11)), minute=0, second=0, microsecond=0)
    if local < start:
        return False
    previous = previous or {}
    if previous.get("week") == _week(moment) and previous.get("action") != "fail":
        return False
    if previous.get("action") == "fail" and previous.get("week") == _week(moment):
        last = datetime.fromisoformat(previous["at"])
        return moment - last >= timedelta(minutes=RETRY_MINUTES)
    return True


def save(result: dict) -> Path:
    STATE.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromisoformat(result["at"]).strftime("%Y%m%dT%H%M%SZ")
    path = STATE / f"{stamp}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    (STATE / "latest.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return path


ABOUT = ("итог недельного обхода серверов (mini-tv, 88, 83, 155): что продакт убрал сам и что "
         "осталось. Вопросом владельцу пиши только то, что по разделу «Как принимать решения» "
         "решает он; ремонт и остальное своё назови как работу продакта. Дату последнего "
         "проверочного восстановления и свежесть копий назови всегда")


def _grouped(entries: list[dict], examples: int = 5) -> list[dict]:
    """Counts by kind and machine with a few examples; the full list stays in the report."""
    groups: dict[tuple[str, str], list[str]] = {}
    for entry in entries:
        groups.setdefault((entry["kind"], entry["host"]), []).append(entry["what"])
    return [{"вид": kind, "машина": host, "сколько": len(whats), "например": whats[:examples]}
            for (kind, host), whats in sorted(groups.items())]


def letter_facts(result: dict, path: Path) -> dict:
    new = [entry for entry in result["listed"] if entry["key"] in set(result["new_keys"])]
    backups_facts = result["facts"].get("backups", {})
    return {
        "убрано": {kind: {"сколько": len(entries),
                          "байт": sum(entry.get("bytes") or 0 for entry in entries),
                          "например": entries[:5]}
                   for kind, entries in result["cleaned"].items()},
        "новое в списке": _grouped(new),
        "всего в списке": len(result["listed"]),
        "копии": {"последний архив mini-tv": (backups_facts.get("borg") or {}).get("newest_archive"),
                  "проверочное восстановление mini-tv": (backups_facts.get("borg") or {}).get("restore"),
                  "последнее проверочное восстановление на 155": (backups_facts.get("store") or {}).get("last_restore"),
                  "свежие пакеты на 155": (backups_facts.get("store") or {}).get("newest"),
                  "работы": backups_facts.get("jobs")},
        "отчёт обхода": str(path),
    }


def maybe_run(moment: datetime, previous: dict | None,
              letter: Callable[[str, dict, str], dict]) -> dict:
    """Run the weekly sweep when it is due; otherwise hand back the previous record."""
    try:
        conf = config()
    except ValueError as error:
        return {**(previous or {}), "action": "skip", "reason": str(error)}
    if not due(moment, previous, conf):
        return previous or {}
    try:
        result = sweep(moment, previous, act=True)
    except Exception as error:  # the tick must go on; the next hour asks again
        print(f"[server_sweep] {type(error).__name__}: {error}", file=sys.stderr)
        return {**(previous or {}), "at": moment.isoformat(), "week": _week(moment),
                "action": "fail", "reason": f"{type(error).__name__}: {error}"[:500]}
    path = save(result)
    record = {"at": result["at"], "week": result["week"], "report": str(path),
              "tasks_checked_up_to": result["facts"].get("tasks_checked_up_to"),
              "environments_up_to": result["facts"].get("environments_up_to"),
              "listed": len(result["listed"]), "new": len(result["new_keys"]),
              "cleaned": {key: len(value) for key, value in result["cleaned"].items()},
              "reported_keys": result["reported_keys"]}
    if not result["cleaned"] and not result["new_keys"]:
        return {**record, "action": "quiet", "reason": "нечего убирать и нового в списке нет"}
    delivery = letter(ABOUT, letter_facts(result, path), f"server-sweep:{result['week']}")
    sent = bool(delivery.get("delivered")) or delivery.get("action") == "drop"
    return {**record, "action": "sent" if sent else "fail",
            "reason": delivery.get("reason"),
            # Only a delivered letter has told the owner about the new items.
            "reported_keys": sorted({entry["key"] for entry in result["listed"]}) if sent
            else result["reported_keys"],
            "letter": {key: delivery.get(key) for key in ("event_id", "message_id", "action", "delivered")}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--part", action="append", choices=("order", "backups", "health"),
                        help="только эта часть (можно повторить); по умолчанию все")
    parser.add_argument("--act", action="store_true",
                        help="убрать своё, как недельный обход; без флага только смотреть")
    args = parser.parse_args()
    previous = None
    with contextlib.suppress(OSError, json.JSONDecodeError):
        previous = json.loads((STATE / "latest.json").read_text())
    result = sweep(datetime.now(timezone.utc), previous, act=args.act,
                   parts=tuple(args.part or ("order", "backups", "health")))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
