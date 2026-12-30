#!/usr/bin/env python3
"""Saturday drying of long-lived subsystems: when it falls and what it would take.

What drying is, what it looks for and how the product runs it is the `drying`
skill (`.agents/skills/drying/SKILL.md`). This module only does the mechanical
part. The product's `process` tick calls `maybe_wake`. Its first firing at or after the
configured weekday and hour of a week without a drying wakes the product once
with the week's edits per subsystem and a proposal. The product picks the
subsystem by the skill. The proposal is a starting point, not the decision. On
the command line it shows when the next drying falls and what it would take,
and records a finished drying.

Installation data: `drying` in `threads.json` (see `threads.example.json`). It
holds the one list of subsystems with their lifetime (`long` or `short`) and where their code
is. Hosts are the `server_sweep` hosts, so ssh hops are not written twice.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import daily_standup
import product_memory
import server_sweep

STATE = Path(__file__).resolve().parents[1] / "state" / "drying.json"
WINDOW_DAYS = 7
MONTH_DAYS = 28


def config() -> dict:
    conf = product_memory.installation().get("drying")
    if not isinstance(conf, dict) or not isinstance(conf.get("subsystems"), list):
        raise ValueError("threads.json has no drying.subsystems")
    for item in conf["subsystems"]:
        if not isinstance(item.get("name"), str) or item.get("lifetime") not in ("long", "short"):
            raise ValueError(f"drying subsystem needs name and lifetime long|short: {item}")
    return conf


def done() -> dict[str, str]:
    """Date of the last drying per subsystem, as `drying.py done` recorded it."""
    try:
        return json.loads(STATE.read_text()).get("done", {})
    except FileNotFoundError:
        return {}


def edits(conf: dict, moment: datetime) -> dict[str, int | None]:
    """Commits of the past week on the installed branch of each long-lived subsystem.

    None means the history could not be read; it is shown as such, never as zero.
    """
    hosts = server_sweep.config()["hosts"]
    since = (moment - timedelta(days=WINDOW_DAYS)).isoformat()
    result = {}
    for item in conf["subsystems"]:
        if item["lifetime"] != "long":
            continue
        commits: set[str] | None = set()
        for code in item.get("code", []):
            run = server_sweep.run(hosts[code["host"]], [
                "git", "-C", code["path"], "log", f"--since={since}", "--no-merges",
                "--format=%H", "HEAD", "--", *code.get("paths", [])])
            if run.returncode:
                commits = None
                break
            commits |= set(run.stdout.split())
        result[item["name"]] = None if commits is None else len(commits)
    return result


def propose(conf: dict, moment: datetime, last: dict[str, str],
            week_edits: dict[str, int | None]) -> tuple[str, str]:
    """The subsystem a drying at `moment` would take, and why."""
    day = moment.astimezone(daily_standup.LOCAL_ZONE).date()
    planned = (conf.get("planned") or {}).get(day.isoformat())
    if planned:
        return planned, "назначено заранее (drying.planned)"
    names = list(week_edits)
    age = {name: (day - date.fromisoformat(last[name])).days if name in last else None
           for name in names}
    overdue = [name for name in names if age[name] is None or age[name] >= MONTH_DAYS]
    pool = overdue or names
    choice = max(pool, key=lambda name: (week_edits[name] or 0,
                                         age[name] if age[name] is not None else 10_000))
    edited = week_edits[choice]
    reason = f"правок за неделю {edited if edited is not None else 'не прочитано'}"
    if choice in overdue:
        reason += (", ещё не сушилась" if age[choice] is None
                   else f", не сушилась {age[choice]} дн.")
    return choice, reason


def next_run(moment: datetime, conf: dict, previous: dict | None) -> datetime:
    """When `maybe_wake` fires next: this week's slot, or the next week's once it has woken."""
    local = moment.astimezone(daily_standup.LOCAL_ZONE)
    slot = (local - timedelta(days=local.weekday() - int(conf["weekday"]))).replace(
        hour=int(conf["hour"]), minute=0, second=0, microsecond=0)
    if local >= slot and (previous or {}).get("week") == server_sweep._week(moment):
        slot += timedelta(days=7)
    return slot


def maybe_wake(moment: datetime, previous: dict | None) -> dict:
    """Wake the product once a week at the configured weekday and hour; otherwise keep the record."""
    try:
        conf = config()
    except ValueError as error:
        return {**(previous or {}), "action": "skip", "reason": str(error), "event": None}
    if not server_sweep.due(moment, previous, conf):
        return previous or {}
    try:
        week_edits = edits(conf, moment)
        choice, reason = propose(conf, moment, done(), week_edits)
    except Exception as error:  # the product still dries; it picks without the facts
        choice, reason, week_edits = None, f"{type(error).__name__}: {error}"[:300], {}
    counts = ", ".join(f"{name} {count if count is not None else '?'}"
                       for name, count in week_edits.items())
    event = (f"Сушка недели (навык drying): предложена подсистема «{choice}» — {reason}. "
             f"Правки за неделю: {counts}." if choice else
             f"Сушка недели (навык drying): факты не собраны ({reason}); выбери подсистему сам.")
    return {"at": moment.isoformat(), "week": server_sweep._week(moment), "action": "woke",
            "proposal": choice, "reason": reason, "edits": week_edits, "event": event}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("show", help="когда ближайшая сушка и что она возьмёт (по умолчанию)")
    record = sub.add_parser("done", help="записать проведённую сушку подсистемы")
    record.add_argument("name")
    record.add_argument("--date", default=None, help="YYYY-MM-DD, по умолчанию сегодня")
    args = parser.parse_args()
    conf = config()
    names = [item["name"] for item in conf["subsystems"]]
    moment = datetime.now(timezone.utc)
    if args.command == "done":
        if args.name not in names:
            print(f"нет такой подсистемы: {args.name}; есть: {', '.join(names)}", file=sys.stderr)
            return 2
        state = {"done": {**done(), args.name: args.date or
                          moment.astimezone(daily_standup.LOCAL_ZONE).date().isoformat()}}
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n")
        print(json.dumps(state, ensure_ascii=False))
        return 0
    try:
        previous = json.loads((STATE.parent / "threads" / "process.json").read_text()).get("drying")
    except (OSError, ValueError):
        previous = None
    when = next_run(moment, conf, previous)
    last = done()
    week_edits = edits(conf, moment)
    choice, reason = propose(conf, when, last, week_edits)
    unplanned = propose({**conf, "planned": {}}, when, last, week_edits)
    slot = "на ближайшем тике" if when <= moment else f"{when:%a %d.%m.%Y %H:%M %Z}"
    print(f"Ближайшая сушка: {slot} — «{choice}» ({reason}).")
    if unplanned[0] != choice:
        print(f"Без назначения по истории правок взялась бы «{unplanned[0]}» ({unplanned[1]}).")
    print("Правки за последние 7 дней (сейчас):")
    for name, count in week_edits.items():
        print(f"  {name}: {count if count is not None else 'история не прочитана'}"
              f"; последняя сушка {last.get(name, 'не было')}")
    print("Срок жизни: долгоживущие — " + ", ".join(
        item["name"] for item in conf["subsystems"] if item["lifetime"] == "long")
          + "; разовые — " + (", ".join(
        item["name"] for item in conf["subsystems"] if item["lifetime"] == "short") or "нет"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
