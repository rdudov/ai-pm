#!/usr/bin/env python3
"""One wake-up of a product thread.

Cheap by construction: it compares the current observable state with the last
snapshot and wakes the product owner only when there is something to wake them
for. That run starts from disk state, never from a transcript.

Transitions that wake the product owner:
  - a live run finished since the last tick
  - a run claims `running` while its process is gone
  - a task entered `blocked`
  - a repository the thread owns moved to a new commit
  - a task's recorded start condition became met, so it is startable now
  - a decision recorded on a task is still not carried out
  - on the `process` direction: model keys charged outside the products' logs,
    or a low balance under the running products (`spend_watch`)

Those two last ones exist because the first four could not answer «что теперь
можно запускать». On 2026-08-06 task 831 named its condition in a sentence —
«после завершения прогона 830, то же рабочее дерево» — and the tick saw only
«прогон 830 завершился». Nothing said what that made possible, so 831 stood
forty minutes and moved when the user asked. A condition that is a field becomes
a transition like any other.

A durable goal is read before any of that and adds two more of each. Turning on
reinforced control, and a goal changing state, are transitions; a goal standing
with nothing live doing its work is a state. The goal itself lives in the product
store on disk precisely because this process does not survive its own wake-up:
the timer raises a new one every interval and the router may hand it to the other
family, so «что обещано пользователю и где это стоит» cannot live in a session.

And three *states* wake it too, because a transition is not the only kind of news:

  - идёт простой: no live run of this direction while its queue is not empty
  - «сделано, но не доставлено» стоит дольше разумного порога
  - долговечная цель стоит: ничего живого не занимается ни основной задачей,
    ни её корректирующими

The first two are the same defect seen from two sides, and both were invisible
here by construction. A direction with ten startable tasks and no live run produces no
edge at all, so `if not events: return 0` made it mute forever: on 2026-08-07 all
four timers fired at 16:06:56, sixteen tasks stood startable across the contour,
nothing was running, and neither a letter nor a line on the board appeared.
The user asked why nothing was being done while the board showed nothing in
progress. Standing idle with work available *is* the event.

The model is called only for a new reason: a change it has not confirmed, a
failure, a lost letter, a deadline that arrived. A standing reminder is said once
per signature and a queue that changed is news again immediately; a wait the
product confirmed, its own new decision to wait, and the events of a task that a
live coordinator chat leads do not wake it. The tick itself still runs every
twenty minutes without the model, so a lost event is picked up by the next one.

Whatever the tick decides, it records what it saw and what came of it in the
direction's own state file. That record — not the prose of a woken agent — is
what the board reads to answer «когда продакт проверял в прошлый раз и чем та
проверка кончилась». When the *next* check falls is not written here: this
process is the service paired with the timer, so it would always be recording
the one instant systemd holds that timer unarmed. The board asks systemd itself,
as it is built (`process_map_state.next_check`).

Usage: thread_tick.py <thread> [--dry-run] [--force]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codex_budget  # noqa: E402
import daily_standup  # noqa: E402
import drying  # noqa: E402
import goal_session  # noqa: E402  (обращения только в рантайме: импорт взаимный)
import outbound  # noqa: E402
import product_goal  # noqa: E402
import product_memory  # noqa: E402
import process_map_recorder  # noqa: E402
import startup_context  # noqa: E402
import task_news  # noqa: E402
import runner_contract  # noqa: E402
import server_sweep  # noqa: E402
import spend_watch  # noqa: E402
import wake_shadow  # noqa: E402
from process_map_schema import run_entrypoint  # noqa: E402
from process_map_state import RUNNER_SCRIPTS, TERMINAL, _file_sha256, tunable  # noqa: E402
from process_map_state import THREAD_STATE as STATE_DIR  # noqa: E402
from thread_state import HOME, REPO, build  # noqa: E402

CLAUDE_PRODUCT_OWNER = HOME / "scripts" / "claude_product_owner.py"
# The letter leaves through the task system's own mail client, and goes to the
# address this installation declares. All three are conditions of the same door,
# named here rather than found inside the sender, so a test can state them and
# an installation missing one can be told which. No address, no client, no
# interpreter — no mail door, which the ledger already handles: a letter that
# could not be sent stays held rather than being written down as said.
MAIL_TO = product_memory.mail_to()
MAIL_SCRIPT = REPO / "skills" / "gmail-client" / "scripts" / "send_email.py"
MAIL_PYTHON = REPO / ".venv" / "bin" / "python"


def route_diagnostics(stderr: str) -> list[str]:
    """Keep the router's selected route without replaying model stderr."""
    return [line for line in stderr.splitlines()
            if line.startswith("product-owner: route selected;")]


# How often a durable goal standing with nothing live doing its work may be said
# again. Shorter than the idle reminder on purpose: a goal under reinforced
# control is problematic work the user asked to be *driven*, so one tick with
# nothing happening on it is already news. One wake-up interval, so it is said
# every tick the goal stands and never twice for the same tick.
GOAL_REMIND_SECONDS = tunable("PRODUCT_OWNER_GOAL_REMIND_SECONDS", 1200)
# How often the same broken runner contract is mailed again.
ALARM_REMIND_SECONDS = tunable("PRODUCT_OWNER_ALARM_REMIND_SECONDS", 3600)
# How long a finished task may hold a document nobody was shown before that
# becomes an event. The user saw one stand over forty minutes, and then several
# at once; half an hour is inside the span they were already unhappy about.
UNDELIVERED_SECONDS = tunable("PRODUCT_OWNER_UNDELIVERED_SECONDS", 1800)
# How long the woken owner may take, and how long the two side channels may.
WAKE_TIMEOUT = tunable("PRODUCT_OWNER_WAKE_TIMEOUT_SECONDS", 1800)
MAIL_TIMEOUT = tunable("PRODUCT_OWNER_MAIL_TIMEOUT_SECONDS", 180)
# A letter code owes is short: the model writes it from the facts it is handed.
LETTER_TIMEOUT = tunable("PRODUCT_OWNER_LETTER_TIMEOUT_SECONDS", 600)
# An explicit diagnostic threshold. Zero leaves the threshold unset.
CODEX_HEAVY_PERCENT = tunable("PRODUCT_OWNER_CODEX_HEAVY_PERCENT", 0) or None
# Письма, которые при неудачной отправке не уходят в общую очередь проактивных
# новостей, и что о каждом из них записано. Ответ принадлежит своей побудке,
# оперативка — своему утру, а письмо о зарегистрированной инструкции пересобирается
# следующим тиком: цифра в нём считается с байтов файла в минуту отправки, и
# полежавший в очереди текст назвал бы редакцию, которой на диске может уже не
# быть.
FAILED_SEND = {
    "reply": "отправка ответа не удалась; повтор не выполнен",
    "daily": "отправка оперативки не удалась; следующий утренний тик повторит",
    "instruction": ("письмо о зарегистрированной инструкции не ушло; следующий тик соберёт "
                    "его заново с текущим sha256"),
    "task_statement": "обязательное письмо с постановкой не ушло; задача не стартует",
    "task_completion": "обязательное письмо с результатом не ушло; задача не закрывается",
}


def process_observation(report: dict) -> dict:
    """Normalized availability of the detached-process observation.

    Reports written before task 839 had no marker and did contain an actual
    observation, so absence remains the compatible `available` case.
    """
    observation = report.get("long_lived_processes_observation") or {}
    return {
        "available": observation.get("available", True) is True,
        "reason": observation.get("reason"),
    }


def snapshot(report: dict, previous: dict | None = None) -> dict:
    observation = process_observation(report)
    processes = sorted(({
        "pid": item["pid"], "since": item["since"], "task": item["task"],
        "command": item["command"], "repo": item["repo"],
        "duplicate_count": item["duplicate_count"],
    } for item in report.get("long_lived_processes", [])),
                       key=lambda item: (item["task"] or 0, item["command"],
                                         item["pid"]))
    if not observation["available"] and previous is not None:
        # Unobservable is not empty. Retain the last externally observed
        # identities until the owning registry can distinguish registered runs
        # from detached work again.
        processes = list(previous.get("long_lived", []))
    return {
        "live": sorted(item["id"] for item in report["live_runs"]),
        "blocked": sorted(item["id"] for item in report["needs_attention"] if item["status"] == "blocked"),
        "stale": sorted(item["id"] for item in report["live_runs"] if item["run"]["stale_running"]),
        "heads": {repo["repo"]: repo.get("head", "") for repo in report["repos"] if repo["present"]},
        # Startability is a state now, so it can be compared between two ticks
        # like every other state here. Without it «условие снялось» could only be
        # inferred by a reader, and readers of a background tick are the thing
        # this file does not have.
        "ready": sorted(item["id"] for item in report["ready_to_start"]),
        "decided": sorted(item["id"] for item in report["decided_not_done"]),
        # Not a transition and never was: what can be picked up simply *stands*,
        # and it standing next to zero live runs is the whole of the idle event.
        # It is in the snapshot so the reminder can tell «та же очередь» from «в
        # очереди что-то изменилось» without a second file to keep in step.
        "pickup": sorted(item["id"] for item in report["can_pick_up"]),
        # Очередь плана — тоже стоящее состояние, и она движется чаще прочих:
        # без неё «та же очередь» осталось бы правдой после того, как владелец
        # порядка переставил работы местами.
        "plan_queue": [item["id"] for item in (report.get("queued_by_plan") or [])],
        "undelivered": sorted(item["id"] for item in report["undelivered"]),
        # A process can outlive the run record and even its completed task. Its
        # identity belongs in the tick's state so appearance, cleanup and a new
        # duplicate are edges rather than facts seen only by a manual CLI call.
        "long_lived": processes,
        "long_lived_observation": observation,
    }


def persisted_process_inventory(report: dict, stored: dict) -> list[dict]:
    """The full inventory to persist without converting unknown into empty."""
    if process_observation(report)["available"]:
        return report.get("long_lived_processes", [])
    return stored.get("long_lived_processes", [])


def transitions(previous: dict, current: dict, led=()) -> list[str]:
    """What changed since the previous tick; `led` — tasks a live coordinator
    chat leads, whose run ends the runner already typed into that chat."""
    events = []
    led = set(led)
    for task_id in sorted(set(previous.get("live", [])) - set(current["live"]) - led):
        events.append(f"прогон задачи {task_id} завершился")
    for task_id in [task_id for task_id in current["stale"] if task_id not in led]:
        events.append(f"задача {task_id} числится running, но процесс мёртв")
    for task_id in sorted(set(current["blocked"]) - set(previous.get("blocked", [])) - led):
        events.append(f"задача {task_id} перешла в blocked")
    observation = current.get(
        "long_lived_observation", {"available": True, "reason": None})
    previous_observation = previous.get(
        "long_lived_observation", {"available": True, "reason": None})
    if not observation["available"] and previous_observation.get("available", True):
        events.append(
            "опись долгоживущих процессов недоступна: "
            f"{observation.get('reason') or 'причина не указана'}")
    old_processes = {(item.get("pid"), item.get("since")): item
                     for item in previous.get("long_lived", [])}
    new_processes = {(item.get("pid"), item.get("since")): item
                     for item in current.get("long_lived", [])}
    for identity in sorted(set(new_processes) - set(old_processes)):
        item = new_processes[identity]
        events.append(
            f"у завершённой задачи {item['task']} живёт процесс {item['command']} "
            f"(pid {item['pid']})")
    for identity in sorted(set(old_processes) - set(new_processes)):
        item = old_processes[identity]
        events.append(
            f"долгоживущий процесс задачи {item['task']} {item['command']} "
            f"(pid {item['pid']}) больше не жив")
    old_duplicates = {(item["task"], item["repo"], item["command"]):
                      item.get("duplicate_count", 1)
                      for item in old_processes.values()}
    new_duplicates = {(item["task"], item["repo"], item["command"]):
                      item.get("duplicate_count", 1)
                      for item in new_processes.values()}
    for signature, count in sorted(new_duplicates.items()):
        if count > 1 and count > old_duplicates.get(signature, 1):
            events.append(
                f"ДУБЛЬ: процесс задачи {signature[0]} {signature[2]} поднят {count} раза")
    # A condition that has just cleared is the transition the queue was missing.
    # It is reported on the edge, exactly like a finished run: standing in
    # «готово к запуску» is a state, becoming startable is the event.
    for task_id in sorted(set(current["ready"]) - set(previous.get("ready", []))):
        events.append(f"условие запуска задачи {task_id} выполнено — её можно запускать")
    # An unexecuted decision is reported on its edge too, so a decision taken and
    # then forgotten does not have to wait for the next unrelated event to be
    # mentioned.
    for task_id in sorted(set(current["decided"]) - set(previous.get("decided", []))):
        events.append(f"решение по задаче {task_id} записано и не исполнено")
    for repo, head in current["heads"].items():
        if previous.get("heads", {}).get(repo, head) != head:
            events.append(f"{Path(repo).name}: новый коммит {head}")
    return events


def queue(report: dict) -> dict:
    """How much work of each kind is standing, and none of it is a transition.

    One place, so the event, the reminder's «та же очередь» test and the line the
    board prints cannot disagree about what «непустая очередь» meant.
    """
    return {
        "live": len(report["live_runs"]),
        "pickup": len(report["can_pick_up"]),
        "ready": len(report["ready_to_start"]),
        "decided": len(report["decided_not_done"]),
        "undelivered": len(report["undelivered"]),
        "waiting_user": len(report["waiting_user"]),
    }


def startable(report: dict) -> int:
    """Work this direction could put a child on right now.

    «Можно подхватить», «готово к запуску» and «решено, но не исполнено» are the
    three areas that say nothing observable is holding the task.

    Очередь плана считается здесь же, и это не расширение понятия, а его
    восстановление: раньше эти задачи стояли в «можно подхватить» и считались
    вот тут — они просто не были названы очередью, потому что очередь выводилась
    из наблюдения. Работа с назначенным местом в очереди — не простой, но и не
    затор: живых прогонов нет, а работа есть, и разбудить владельца надо. Что
    план держит своим словом или не называет вовсе, здесь не считается: это
    работа, которую пользователь остановил или про которую решения нет.
    """
    return (len(report["can_pick_up"]) + len(report["ready_to_start"])
            + len(report["decided_not_done"]) + len(report.get("queued_by_plan") or []))


def overdue_undelivered(report: dict) -> list[dict]:
    """Tasks whose ready document has waited longer than the threshold."""
    return [item for item in report["undelivered"]
            if (item["age_seconds"] or 0) >= UNDELIVERED_SECONDS]


def registered_undelivered(report: dict) -> list[dict]:
    """The sole registered HTML the held-document door may attach.

    The board decides that a task owes a document. This last mechanical check
    decides which exact bytes may leave. One registered HTML is unambiguous; no
    HTML or several HTML files leave the debt on the board for the product owner
    to resolve. Manifest position and filename words never choose between them.
    """
    found = []
    for item in overdue_undelivered(report):
        task_path = item.get("path")
        if not isinstance(task_path, str):
            continue
        task_dir = REPO / task_path
        missing = item.get("missing")
        if not isinstance(missing, list):
            continue
        box = task_dir / "deliverables"
        try:
            manifest = json.loads((box / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        names = manifest.get("deliverables") if isinstance(manifest, dict) else None
        if not isinstance(names, list):
            continue
        html = [name for name in names
                if isinstance(name, str) and Path(name).name == name
                and Path(name).suffix.casefold() == ".html"
                and (box / name).is_file()]
        if len(html) != 1:
            continue
        path = box / html[0]
        relative = path.relative_to(task_dir)
        if str(relative) not in missing:
            continue
        digest = _file_sha256(path)
        if digest is None:
            continue
        found.append({
            "task": item.get("id"), "title": item.get("title"),
            "name": str(relative), "path": str(path.resolve()),
            "sha256": digest,
        })
    return found


def document_event_id(item: dict) -> str:
    """Stable identity of one exact task document, independent of direction."""
    return f"document:{item['task']}:{item['sha256']}"


def deliver_undelivered(thread: str, title: str, report: dict,
                        moment: datetime) -> list[dict]:
    """Attach all newly owed reader documents in one direction message."""
    selected = registered_undelivered(report)
    with outbound.Ledger() as ledger:
        pending = []
        for item in selected:
            document_id = document_event_id(item)
            attachment_id = outbound.attachment_event_id(item["sha256"])
            if (outbound.event_delivered_anywhere(ledger.data, document_id)
                    or outbound.event_delivered_anywhere(ledger.data, attachment_id)):
                ledger.record({
                    "at": moment.isoformat(), "thread": thread, "kind": "document",
                    "event_id": document_id, "attachment_event_id": attachment_id,
                    "channel": "gmail", "action": "drop",
                    "reason": "файл с этим sha256 уже доставлен любым путём",
                    "delivered": None, "decision_owner": "undelivered_door",
                    "composer_selected": False,
                })
            else:
                pending.append(item)
        selected = pending
    if not selected:
        return []
    document_aliases = [document_event_id(item) for item in selected]
    attachment_aliases = [outbound.attachment_event_id(item["sha256"])
                          for item in selected]
    event_aliases = document_aliases + attachment_aliases
    if len(document_aliases) == 1:
        event_id = document_aliases[0]
    else:
        digest = hashlib.sha256(
            "\n".join(sorted(document_aliases)).encode("utf-8")).hexdigest()
        event_id = f"documents:{digest}"
    facts = {
        "направление": title,
        "что случилось": "готовые документы задач лежали на диске и не были "
                         "доставлены владельцу; теперь они приложены к письму",
        "документы": [{"задача": item["title"], "файл": Path(item["name"]).name}
                      for item in selected],
    }
    return [written_letter(
        thread, "document",
        "готовые документы, которые не были доставлены" if len(selected) > 1
        else f"готовый документ «{Path(selected[0]['name']).name}», который не был доставлен",
        facts, moment,
        attachments=[item["path"] for item in selected],
        event_id=event_id, event_aliases=event_aliases,
        selected_by="undelivered_door")]


def repeatable(previous: dict | None, signature: str, now: datetime,
               interval: int | None = None) -> bool:
    """Whether a standing reminder may be said again.

    A changed signature is news at the very next tick, and a missing or
    unreadable previous record means «say it»: the doubtful case is loud.
    Without `interval` the same signature is said once: the product that heard
    it has decided, and only a wake-up that actually happened consumes it (see
    `record`). Goals pass an interval, because a standing goal the product has
    not answered is news again every tick.
    """
    if not previous or previous.get("signature") != signature:
        return True
    if interval is None:
        return False
    try:
        last = datetime.fromisoformat(previous["at"])
    except (KeyError, TypeError, ValueError):
        return True
    return (now - last).total_seconds() >= interval


def standing_events(report: dict, current: dict, stored: dict,
                    moment: datetime, reasons: list[dict] | None = None
                    ) -> tuple[list[str], dict | None, dict | None]:
    """The two states that wake the owner without being transitions.

    Idleness with work available is the first, and it is the whole of the defect
    the user named: `transitions()` can only speak on an edge, and a direction
    with ten startable tasks and no live run has no edge to offer. It stood mute
    forever, which on 2026-08-07 read as «панель показывает, что в работе ничего
    нет… тогда почему ничего не делаешь?».

    A document nobody was shown, standing longer than the threshold, is the
    second. That area has been on the board since 783 and could wake nobody, so
    the user watched one entry pass forty minutes and then several appear at once.

    Both are said once per signature, and the signature is the queue itself:
    the same queue is not repeated to a product that already heard it, and a
    queue that moved is news at the very next tick.
    """
    now = moment.isoformat()
    events = []

    idle_signature = json.dumps(current["pickup"] + current["ready"] + current["decided"]
                                + current.get("plan_queue", []))
    idle_reminder = stored.get("idle_reminder")
    if not report["live_runs"] and startable(report) and repeatable(
            idle_reminder, idle_signature, moment):
        waiting = next((item for item in reasons or [] if item["code"] == "goal_wait"), None)
        events.append(waiting["text"] if waiting else
            f"идёт простой: живых прогонов нет, а к запуску {startable(report)} "
            f"(в очереди плана {len(report.get('queued_by_plan') or [])}, "
            f"можно подхватить {len(report['can_pick_up'])}, "
            f"готово к запуску {len(report['ready_to_start'])}, "
            f"решено и не исполнено {len(report['decided_not_done'])})")
        idle_reminder = {"at": now, "signature": idle_signature}

    overdue = overdue_undelivered(report)
    held_signature = json.dumps(sorted(item["id"] for item in overdue))
    held_reminder = stored.get("undelivered_reminder")
    if overdue and repeatable(held_reminder, held_signature, moment):
        events.append(
            f"«документ готов, но не доставлен» стоит дольше {UNDELIVERED_SECONDS // 60} мин: задачи "
            + ", ".join(str(item["id"]) for item in overdue))
        held_reminder = {"at": now, "signature": held_signature}
    return events, idle_reminder, held_reminder


def goal_transitions(panel: list[dict], previous_goals: list[dict]) -> list[str]:
    """Что изменилось в целях направления относительно прежней их записи."""
    previous = {str(goal.get("id")): goal for goal in previous_goals}
    seen = []
    for goal in panel:
        was = previous.get(str(goal["id"]))
        if goal["control"] == "reinforced" and (
                was is None or was.get("control") != "reinforced"):
            codes = ", ".join(sorted({item["code"] for item in goal["signals"]}))
            seen.append(
                f"цель {goal['id']} переведена в усиленный контроль: {codes}")
        if was is not None and was.get("state") != goal["state"]:
            seen.append(
                f"цель {goal['id']} перешла из {was.get('state')} в {goal['state']}")
        # Новость — только байты источника, которых продакт не подтверждал: не
        # та версия, что записана в его решении ждать, и не та, что видел
        # прошлый тик. Своё же новое решение ждать и наступивший срок новостью
        # здесь не считаются: срок говорит `product_goal.standing`.
        if was is not None and goal.get("waiting"):
            old_hash = (was.get("waiting") or {}).get("current_source_sha256")
            new_hash = goal["waiting"].get("current_source_sha256")
            if new_hash not in (old_hash, goal["waiting"].get("source_sha256")):
                seen.append(f"изменился источник ожидания цели {goal['id']}")
    return seen


def goal_watch(thread: str, report: dict, stored: dict, moment: datetime) -> dict:
    """The durable goals of this direction: read, escalated and made loud.

    Read *before* anything is decided, because that is the whole difference
    between a mode and an intention. A timer raises a new process every twenty
    minutes and the router may hand it to the other family, so nothing a previous
    wake-up understood survives except what is on disk.

    Three things happen here and none of them needs a human. The deviations
    observable in the main task's own artifacts are collected and recorded, so
    reinforced control switches on by observation rather than by somebody
    noticing. A goal that turned on control since the last tick is a transition
    like any other. And a goal with nothing live doing its work is a standing
    state exactly like идёт простой — rate-limited rather than silenced, because
    a goal standing still *is* the news.

    A store that cannot be read is said out loud rather than treated as «целей
    нет»: an unreadable goal is the case where silence costs the most.
    """
    # A task a live coordinator chat leads is live work on its goal, exactly
    # like a live run: the chat is what will answer its next event.
    led = set(report.get("led_by_coordinator") or [])
    live_ids = {item["id"] for item in report["live_runs"]} | led
    try:
        for goal in product_goal.active(thread):
            product_goal.apply_observed(goal["id"])
        panel = product_goal.panel(thread)
        # A technical task can be blocked or completed while its goal still
        # owes installation, acceptance or delivery. Launchability is therefore
        # not the test for whether the product owner has a next decision.
        # Explicit holds still belong to the observer, not to status labels.
        held_ids = {item["id"] for item in report.get("continuation_holds") or []}
        continuation_ids = {number for goal in panel
                            for number in goal.get("waiting_on") or []} - held_ids
        waiting = product_goal.standing(
            thread, list(live_ids), list(continuation_ids), moment)
    except (product_goal.GoalError, OSError, ValueError) as error:
        return {"transitions": [f"долговечные цели направления не читаются: {error}"],
                "standing": [], "reminder": stored.get("goal_reminder"), "panel": [],
                "heard": [], "objects": []}

    heard = [goal for goal in panel if not set(goal.get("waiting_on") or []) & led]
    transitions_seen = goal_transitions(heard, stored.get("goals") or [])

    reminder = stored.get("goal_reminder")
    standing_now = []
    signature = json.dumps(waiting, ensure_ascii=False)
    if waiting and repeatable(reminder, signature, moment, GOAL_REMIND_SECONDS):
        standing_now = waiting
        reminder = {"at": moment.isoformat(), "signature": signature}
    # Сами стоячие цели, а не только фразы о них. Частота повторения решает, что
    # сказать пользователю; обязательный исход пробуждения решается по факту
    # стояния, иначе замолчавший повтор снимал бы и проверку.
    objects = [goal for goal in panel
               if not product_goal.waiting_unchanged(goal.get("waiting"), moment)
               and not set(goal.get("waiting_on") or []) & live_ids
               and (product_goal.waiting_due(goal.get("waiting"), moment)
                    or set(goal.get("waiting_on") or []) & continuation_ids)]
    return {"transitions": transitions_seen, "standing": standing_now,
            "reminder": reminder, "panel": panel, "heard": heard, "objects": objects}


def session_leads(session: dict, standing_goals: list[dict]) -> tuple[bool, list[str]]:
    """Уступает ли тик направление сессии — и что записать, когда не уступает.

    Уступка — самое дорогое решение этого пробуждения: пока она стоит, тик
    сознательно не поднимает своего продакта. Поэтому она берётся из одного поля
    watchdog'а, который единственный наблюдал сессию, а не собирается здесь из
    признаков. Раньше собиралась: успешно принятый запрос `systemd-run` считался
    за ведущую сессию, дочерняя единица видела маршрут на Codex и выходила, и при
    активной усиленной цели направление оставалось без продакта вовсе.

    Вторая половина того же — обратная. Если вести цель сессии некем, вести её
    обязан продакт тика, и обязан на этом же пробуждении, а не когда совпадёт
    частота напоминания: иначе стоячая цель ждала бы двадцать минут ради того же
    решения, а обязательный пост-контроль судил бы пробуждение, которого не было.
    """
    if session.get("mode") != "session" or session.get("holds"):
        return bool(session.get("holds")), []
    if not standing_goals:
        return False, []
    return False, ["цель " + ", ".join(str(goal["id"]) for goal in standing_goals)
                   + " осталась без непрерывной сессии: " + str(session.get("detail"))
                   + " — ведёт продакт тика"]


def codex_window() -> dict | None:
    """The weekly Codex window, from the CLI's own session records."""
    try:
        return codex_budget.latest()
    except Exception:
        return None


def idle_reasons(report: dict, standing: dict, goals: list[dict] | None = None) -> list[dict]:
    """Why this direction may be standing still, in the words the user named.

    «Занят другой продакт, исчерпан бюджет, занято рабочее дерево, ждём ответа
    пользователя, нет проверяющего» — each one observed, or not stated. And when
    nothing observable explains it, that is said out loud too: «везде нули» with
    no reason is the defect, so the absence of a reason is itself the finding and
    not an empty list somebody has to notice.
    """
    reasons = []
    others = (standing.get("yielded_to_awake_owner") or {}).get("to") or []
    if others:
        who = ", ".join(f"{o['kind']} «{o['thread'] or 'консоль'}»" for o in others)
        reasons.append({
            "code": "awake_owner",
            "text": f"занят другой продакт: {who} — он может занять то же рабочее дерево",
            "src": "командные строки и рабочие каталоги процессов в /proc",
        })
    busy = [item for item in report["live_runs"]
            if (item["run"] or {}).get("process_alive")]
    if busy:
        reasons.append({
            "code": "worktree_busy",
            "text": "занято рабочее дерево: живёт прогон "
                    + ", ".join(str(item["id"]) for item in busy),
            "src": "pid и стартовый тик ядра из .runner/runner.json",
        })
    window = codex_window()
    if codex_budget.heavy_work_allowed(window, threshold=CODEX_HEAVY_PERCENT) is False:
        reasons.append({
            "code": "codex_budget",
            "text": f"тяжёлая работа на Codex приостановлена: недельное окно "
                    f"израсходовано на {window['used_percent']}%, сброс {window['resets_at']}.",
            "src": f"снимок rate_limits в сессии Codex {window['observed_from']}",
        })
    # The only reason on this list tied to particular tasks, and therefore the
    # only one that can be said about the wrong ones. «Занят другой продакт»,
    # «занято рабочее дерево» and «исчерпан бюджет» hold the whole direction, so
    # they explain standing still whatever is in the queue. A question standing
    # on task 827 holds task 827 and nothing else: with nine free tasks next to
    # it, printing it as the reason for idleness explains the nine by the tenth.
    # It also cost the honest answer — `none_observed` below stands under `if not
    # reasons`, so a single open question silenced «значит запускать надо» — and
    # went into the wake-up prompt, handing the woken owner a ready excuse made
    # of somebody else's task.
    if report["waiting_user"] and not startable(report):
        waiting = ", ".join(str(item["id"]) for item in report["waiting_user"])
        reasons.append({
            "code": "waiting_user",
            "text": f"свободной работы нет, а что стоит — стоит на ответе пользователя: "
                    f"задачи {waiting}",
            "src": "область «ждёт решения пользователя» наблюдаемого состояния треда, "
                   "сверенная с пустыми «можно подхватить», «готово к запуску» и "
                   "«решено, но не исполнено»",
        })
    # And the case the user actually wrote in about. It is only a finding when
    # the direction really is standing still with work available: on a direction
    # that has nothing to start, «значит запускать надо» would be a false claim,
    # and an empty list there is the honest answer.
    if not reasons and not report["live_runs"] and startable(report) and goals:
        # Typed goal/plan bindings, never task status or a phrase about waiting.
        # An independent ready task must still be surfaced as available work.
        waits = {goal["id"] for goal in goals
                 if product_goal.waiting_source_unchanged(goal.get("waiting"))}
        # Deadline expiry asks for a decision through goal_watch. By itself it
        # does not turn a still-observed obstacle into an automatic idle letter.
        covered = {task for goal in goals if goal["id"] in waits
                   for task in [goal.get("main_task"), *(goal.get("waiting_on") or [])]
                   if task is not None}
        for link in (product_memory.current_plan() or {}).get("outcome_links", []):
            if link.get("goals") and set(link["goals"]) <= waits:
                covered.update(link.get("tasks") or [])
        available = {task["id"] for key in ("can_pick_up", "ready_to_start",
                                             "decided_not_done", "queued_by_plan")
                     for task in report.get(key) or []}
        if available <= covered:
            reasons.append({
                "code": "goal_wait",
                "text": "проверка условий явного ожидания целей " + ", ".join(sorted(waits))
                        + ": причины и следующие переходы сохранены в active_goals; "
                          "доступные задачи связаны с ними текущим планом",
                "src": "явные wait долговечных целей и outcome_links текущего плана",
            })
    if not reasons and not report["live_runs"] and startable(report):
        reasons.append({
            "code": "none_observed",
            "text": "причина простоя не наблюдается: ни другого продакта, ни занятого "
                    "дерева, ни вопроса к пользователю — "
                    "значит запускать надо",
            "src": "тот же снимок треда, в котором ни одна из известных причин не сработала",
        })
    return reasons


def started_runs(before: dict, after: dict | None) -> list[int]:
    """Runs that were not live before the wake-up and are live after it."""
    return sorted(set((after or {}).get("live", [])) - set(before["live"]))


def outcome(before: dict, after: dict | None, woke: bool, report: dict,
            session: dict | None = None, owner_holds: bool = False) -> str:
    """What the check came to, in ordinary words, from what was observed.

    Never from the text the woken owner returned. The owner's own account of what
    it did is exactly the prose the board is not allowed to believe: what is
    printed here is the difference between the live runs before the wake-up and
    the live runs after it.
    """
    if not woke:
        if owner_holds:
            return "не будился: занят другой продакт в том же рабочем дереве"
        # Не будиться, потому что направление уже ведёт непрерывная сессия, — это
        # не то же самое, что не будиться, потому что новостей нет. Смешать их
        # значило бы показать пользователю тишину там, где идёт работа.
        if session and session.get("mode") == "session":
            if session.get("live"):
                # Имя сессии в эту фразу не входит: UUID написан машине и ни на
                # один вопрос доски не отвечает, а искать его есть где — та же
                # запись несёт `goal_session.session.id`, и `check.src` называет
                # файл. Приклеивать его к собственной русской фразе — тот же
                # дефект, что доска уже сняла у причины затора.
                return ("не будился: направление ведёт непрерывная сессия "
                        f"(ходов {session.get('turns')})")
            if session.get("recovered"):
                return ("не будился: watchdog поднял непрерывную сессию заново — "
                        + str(session.get("recovery_reason")))
            if session.get("handover"):
                # Сессии нет, и уступать было некому: направление ведёт этот
                # тик. Будить было не за чем — стоячая цель разбудила бы его
                # выше, — но «сессия не ведёт» и «новостей нет» на доске должны
                # читаться по-разному.
                return ("не будился: новостей нет; непрерывной сессии нет — "
                        + str(session.get("detail")))
        return "не будился: ни событий, ни простоя при доступной работе"
    started = started_runs(before, after)
    if started:
        return f"запустил {len(started)} — задачи " + ", ".join(str(i) for i in started)
    if startable(report):
        return f"не нашёл, что запустить, хотя работы к запуску {startable(report)}"
    if report["waiting_user"]:
        return "жду ответов на вопросы пользователю"
    return "запускать нечего: свободной работы в очереди нет"


def send_mail(subject: str, body: str, *,
              reply_to_message_id: str | None = None,
              attachments: list[str] | None = None,
              raw_message: bytes | None = None) -> str | bool | None:
    """Put one letter in the mailbox the user actually reads.

    Whether a letter should exist and which channel owns it was decided by its
    composer before this function. What is decided here is only whether Gmail
    accepted it, which the receipt ledger needs. On success the Gmail message id
    is returned when the sender prints it; `True` preserves the older success
    contract if that receipt is absent.
    """
    if not MAIL_TO or not MAIL_SCRIPT.is_file() or not MAIL_PYTHON.is_file():
        return False
    if raw_message is not None and (reply_to_message_id or attachments):
        raise ValueError("raw_message owns its MIME structure and cannot be combined")
    command = [str(MAIL_PYTHON), str(MAIL_SCRIPT), "--to", MAIL_TO]
    if raw_message is not None:
        command += ["--raw-message", "-"]
    else:
        command += ["--body", body]
    # A finished report is delivered only when the user can open it. An
    # approved research report once sat on disk for fourteen hours because the
    # only door mail leaves through could carry text and nothing else, and the
    # user had to ask where the reports they were told about actually were.
    for path in attachments or []:
        command += ["--attach", str(path)]
    if raw_message is not None:
        pass
    elif reply_to_message_id:
        command += ["--reply-to-message-id", reply_to_message_id]
    else:
        command += ["--subject", subject]
    try:
        result = subprocess.run(
            command, input=raw_message,
            cwd=str(REPO), capture_output=True, text=raw_message is None,
            timeout=MAIL_TIMEOUT, check=False,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    stdout = (result.stdout or b"").decode() if isinstance(result.stdout, bytes) else (result.stdout or "")
    receipt = re.search(r"Message ID:\s*([A-Za-z0-9_-]+)", stdout)
    # A successful upload must never be retried merely because a future sender
    # changed its human-readable receipt. The string is evidence when present;
    # True preserves the older success contract without risking a duplicate.
    return receipt.group(1) if receipt else True


COMPOSED_KEYS = ("channel", "kind", "event_id", "subject", "body", "attachments")
COMPOSED_EVENT = re.compile(r"^[a-z0-9][a-z0-9:._-]{5,199}$")
COMPOSED_FENCE = re.compile(
    r"```(?:json)?[ \t]*\r?\n(?P<payload>.*?)\r?\n```", re.DOTALL)


def parse_composed_message(text: str) -> dict | None:
    """Read the composer's route declaration without interpreting its prose."""
    payload = text.strip()
    if re.fullmatch(r"\*\*[ \t]*SILENT[ \t]*\*\*", payload):
        payload = "SILENT"
    if payload in {"", "SILENT"}:
        return None
    fenced = [match.group("payload") for match in COMPOSED_FENCE.finditer(payload)]
    if fenced:
        if len(set(fenced)) != 1:
            raise ValueError("composer returned multiple different fenced blocks")
        payload = fenced[0].strip()
    try:
        value = json.loads(payload)
    except json.JSONDecodeError as error:
        raise ValueError(f"composer returned neither SILENT nor JSON: {error}") from error
    if not isinstance(value, dict) or set(value) != set(COMPOSED_KEYS):
        raise ValueError(
            "composer JSON keys must be channel, kind, event_id, subject, body, attachments")
    if value["channel"] != "gmail":
        raise ValueError("a background product message may select only gmail")
    if value["kind"] not in {"question", "report"}:
        raise ValueError("composer kind must be question or report")
    if not isinstance(value["event_id"], str) or not COMPOSED_EVENT.fullmatch(value["event_id"]):
        raise ValueError("composer event_id is missing or unstable")
    if not isinstance(value["subject"], str) or not value["subject"].strip():
        raise ValueError("composer subject is empty")
    if not isinstance(value["body"], str) or not value["body"].strip():
        raise ValueError("composer body is empty")
    attachments = value["attachments"]
    if (not isinstance(attachments, list)
            or not all(isinstance(path, str) and Path(path).is_absolute()
                       for path in attachments)):
        raise ValueError("composer attachments must be absolute paths")
    return value


def composer_failure(raw_response: str, error: ValueError, src: str) -> dict:
    """Describe one composed response that did not satisfy its envelope."""
    return {
        "error": str(error),
        "raw_response": raw_response,
        "src": src,
    }


def persist_composer_failure(state_path: Path, state: dict,
                             raw_response: str, error: ValueError,
                             retry_snapshot: dict | None = None) -> None:
    """Keep a malformed response durable without consuming its observation."""
    state["composer_failure"] = composer_failure(
        raw_response, error, f"stdout составителя; {state_path}")
    if retry_snapshot is not None:
        state["snapshot"] = retry_snapshot
    if isinstance(state.get("check"), dict):
        state["check"]["outcome"] = "составитель вернул ответ без допустимого конверта"
        state["check"]["outcome_src"] = f"composer_failure; {state_path}"
    task_news.save(state_path, state)
    with outbound.Ledger() as ledger:
        ledger.record({"at": state.get("updated_at"),
                       "thread": state.get("thread"),
                       "kind": "composer_failure", "action": "fail",
                       "reason": str(error), "raw_response": raw_response,
                       "src": f"stdout составителя; {state_path}"})


def engine_failure(result: subprocess.CompletedProcess, label: str) -> str:
    """Keep full engine streams in the journal, only an explanation in mail."""
    print(f"[{label}] движок завершился с ошибкой: код {result.returncode}", file=sys.stderr)
    print(f"stderr:\n{result.stderr or ''}", file=sys.stderr)
    print(f"stdout:\n{result.stdout or ''}", file=sys.stderr)
    diagnostics = ((result.stderr or "") + "\n" + (result.stdout or "")).casefold()
    if ("input_too_large" in diagnostics
            or "input exceeds the maximum length" in diagnostics):
        reason = "Вход для модели превысил допустимый размер."
    else:
        reason = f"Движок завершился с ошибкой (код {result.returncode}); причина не установлена."
    return reason + " Подробности — в журнале службы."


def persist_wake_failure(state_path: Path, state: dict, reason: str,
                         retry_snapshot: dict) -> None:
    """One current health observation, no mail and no consumed transition."""
    state["snapshot"] = retry_snapshot
    state["wake_failure"] = {"at": state["updated_at"], "reason": reason,
                             "src": str(state_path)}
    state["check"]["outcome"] = "пробуждение не состоялось: " + reason
    state["check"]["outcome_src"] = f"wake_failure; {state_path}"
    task_news.save(state_path, state)


def deliver(thread: str, kind: str, subject: str, body: str, moment: datetime,
            *, reply_to_message_id: str | None = None,
            attachments: list[str] | None = None,
            raw_message: bytes | None = None,
            names_instructions: list[dict] | None = None,
            event_id: str | None = None,
            event_aliases: list[str] | None = None,
            selected_by: str = "delivery_door",
            daily_edition: dict | None = None,
            prepare_daily: Callable[[dict, str], tuple[str, bytes | None, dict] | None] | None = None) -> dict:
    """Send one already-routed Gmail message and receipt its exact event."""
    if prepare_daily is not None and daily_edition is None:
        raise ValueError("Preparing a daily letter requires its edition")
    if daily_edition is not None and kind != "daily":
        raise ValueError("Only daily delivery can persist a daily edition")
    if prepare_daily is None and daily_edition is not None and "body" not in daily_edition:
        # Already prepared daily letters keep the text they send.
        daily_edition = {**daily_edition, "body": body}
    if (kind == "reply") != bool(reply_to_message_id):
        raise ValueError("kind='reply' and reply_to_message_id must be supplied together")
    if event_id is None:
        if reply_to_message_id:
            event_id = f"reply:{reply_to_message_id}"
        elif names_instructions:
            event_id = outbound.instruction_event_id(thread, names_instructions[0])
        else:
            # Mechanical legacy callers have no semantic event field yet. An
            # exact byte digest prevents a retry from becoming a duplicate; it
            # does not interpret the text or decide whether it was worth mail.
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:24]
            event_id = f"{kind}:{thread}:{digest}"
    with outbound.Ledger() as ledger:
        entry = ledger.thread(thread)
        duplicate = outbound.event_delivered_anywhere(ledger.data, event_id)
        if event_aliases and any(outbound.event_delivered_anywhere(ledger.data, alias)
                                 for alias in event_aliases):
            # A concurrent direction may have won after the batch was built.
            # Drop the whole attempt rather than repeat one file; any remaining
            # file is selected alone on the next tick.
            duplicate = True
        if names_instructions and not outbound.unnamed_instructions(entry, names_instructions):
            duplicate = True
        action = "drop" if duplicate else "send"
        reason = ("это событие уже доставлено" if duplicate else
                  f"канал Gmail выбран до текста: {selected_by}")
        delivered = None
        message_id = None
        attachment_aliases = []
        for path in attachments or []:
            digest = _file_sha256(Path(path))
            if digest is not None:
                attachment_aliases.append(outbound.attachment_event_id(digest))
        if action == "send" and daily_edition is not None:
            prior = [x for x in entry.get("letters", []) if x.get("kind") == "daily"]
            prior_id = prior[-1]["event_id"] if prior else None
            if daily_edition.get("previous_event_id") != prior_id:
                action = "fail"
                reason = "Предыдущая оперативка изменилась во время составления; повторить сборку"
        cleanup_changed = False
        if action == "send" and prepare_daily is not None:
            prepared = prepare_daily(entry, body)
            if prepared is None:
                action = "fail"
                reason = "За время сборки изменилась ожидающая уборка или она ещё не сверена"
                cleanup_changed = True
            else:
                body, raw_message, daily_edition = prepared
        if action == "send":
            mail_options = {"reply_to_message_id": reply_to_message_id,
                            "attachments": attachments}
            if raw_message is not None:
                mail_options["raw_message"] = raw_message
            send_result = send_mail(subject, body, **mail_options)
            delivered = bool(send_result)
            message_id = send_result if isinstance(send_result, str) else None
            if not delivered:
                action = "fail"
                reason = FAILED_SEND.get(kind, "отправка не удалась; событие не отмечено доставленным")
            else:
                outbound.remember_delivery(
                    entry, event_id=event_id, subject=subject, body=body,
                    kind=kind, now=moment, message_id=message_id, daily_edition=daily_edition)
                if prepare_daily is not None and any(daily_edition["composition"].get("cleanup", {}).values()):
                    entry.pop("daily_cleanup_pending", None)
                    entry.pop("daily_cleanup_pending_at", None)
                outbound.remember_event_aliases(
                    entry, [alias for alias in (event_aliases or []) + attachment_aliases
                            if alias != event_id],
                    kind=kind, now=moment, message_id=message_id)
            if delivered and names_instructions:
                outbound.remember_instructions(entry, names_instructions, moment)
        record = {"at": moment.isoformat(), "thread": thread, "kind": kind,
                  "event_id": event_id, "channel": "gmail", "subject": subject,
                  "action": action, "reason": reason,
                  "delivered": None if delivered is None else bool(delivered),
                  "message_id": message_id,
                  "reply_to_message_id": reply_to_message_id,
                  "decision_owner": selected_by,
                  "composer_selected": selected_by == "composer"}
        if delivered:
            # `at` is the moment the attempt began; the standup deadline is
            # judged by the letter's own time.
            record["sent_at"] = datetime.now(timezone.utc).isoformat()
        if cleanup_changed:
            record["code"] = "CleanupChanged"
        if daily_edition is not None and action == "send":
            record["daily_edition"] = entry["daily_editions"][-1]
        if event_aliases:
            record["event_aliases"] = event_aliases
        if attachment_aliases:
            record["attachment_event_ids"] = attachment_aliases
        ledger.record(record)
    return {**record, "src": "state/outbound.json — успешные event_id; "
            "state/outbound-journal.jsonl — все попытки доставки подряд"}


LETTER_REQUEST = """Код должен отправить владельцу письмо: {about}.
Что известно, ниже; это всё, других источников не открывай и ничего не добавляй.
{attached}Напиши тему и текст письма по тексту о стиле, который ты получил.
Верни только JSON: {{"subject": "...", "body": "..."}}.

{facts}"""


def written_letter(thread: str, kind: str, about: str, facts: dict,
                   moment: datetime, **delivery) -> dict:
    """Send a letter the code owes, in words the model writes.

    Code knows that a letter is due and which facts and files it carries; until
    21.12.2026 it also wrote the text from a template, and the owner read task
    numbers, sha256 and headings nobody had explained. Now the model writes the
    text from the facts under the same style text as every other letter, and
    `deliver` still owns the event, the attachments and the receipt.

    If the model gives no letter, nothing about the event is sent and the next
    tick asks again; the owner gets `model_failure_notice` instead, which is the
    one letter code still writes itself.
    """
    attached = ("Файлы код приложит к письму сам.\n"
                if delivery.get("attachments") else "")
    request = LETTER_REQUEST.format(
        about=about, attached=attached,
        facts=json.dumps(facts, ensure_ascii=False, indent=2))
    try:
        result = ask_for_letter(request)
    except (OSError, subprocess.TimeoutExpired) as error:
        return model_failure_notice(thread, about, f"{type(error).__name__}", moment)
    if result.returncode != 0:
        return model_failure_notice(
            thread, about, engine_failure(result, thread), moment)
    try:
        letter = parse_letter(result.stdout or "")
    except ValueError as error:
        print(f"[{thread}] письмо «{about}»: {error}", file=sys.stderr)
        return model_failure_notice(
            thread, about, "модель вернула не тему и текст письма", moment)
    return deliver(thread, kind, letter["subject"], letter["body"], moment, **delivery)


def ask_for_letter(request: str) -> subprocess.CompletedProcess:
    """The same launcher as every other background call, so the same style text."""
    return subprocess.run(
        [str(CLAUDE_PRODUCT_OWNER), "--entry", "print"], input=request,
        capture_output=True, text=True, cwd=HOME,
        env={**os.environ, "IS_SANDBOX": "1"}, timeout=LETTER_TIMEOUT)


def parse_letter(text: str) -> dict:
    payload = text.strip()
    fenced = COMPOSED_FENCE.search(payload)
    if fenced:
        payload = fenced.group("payload").strip()
    try:
        value = json.loads(payload)
    except json.JSONDecodeError as error:
        raise ValueError(f"не JSON: {error}") from error
    if (not isinstance(value, dict)
            or not all(isinstance(value.get(key), str) and value[key].strip()
                       for key in ("subject", "body"))):
        raise ValueError("нужны непустые subject и body")
    return {"subject": value["subject"].strip(), "body": value["body"].strip()}


def model_failure_notice(thread: str, about: str, reason: str,
                         moment: datetime) -> dict:
    """The one letter code writes itself: the model could not write one.

    At most one a day, whatever the number of letters waiting: the event the
    model failed to describe stays unsent and is asked for again next tick.
    The returned record is the failed letter's, so callers never mistake the
    notice for the letter they owed.
    """
    print(f"[{thread}] письмо «{about}» не написано: {reason}", file=sys.stderr)
    day = moment.astimezone(daily_standup.LOCAL_ZONE).date().isoformat()
    deliver(thread, "alarm", "Продакт: модель не смогла написать письмо",
            f"Я должен был написать вам: {about}. Модель, которая пишет письма, "
            "не ответила. Попробую снова при следующей проверке, через 20 минут, "
            "и письмо придёт, когда модель ответит. Если его нет и через час, "
            "модель всё ещё недоступна; причина — в журнале службы.",
            moment, event_id=f"model-failure:{day}", selected_by="model_failure_notice")
    return {"at": moment.isoformat(), "thread": thread, "action": "fail",
            "delivered": None, "reason": f"письмо не написано: {reason}",
            "decision_owner": "written_letter"}


def product_review_boundary_violations() -> list[dict]:
    """Return enforced review boundaries that degraded to unavailable owners."""
    tasks_root = product_memory.tasks_repo() / "tasks"
    violations: list[dict] = []
    for policy_path in sorted(tasks_root.glob("*/.runner/companion-application-policy.json")):
        task_path = policy_path.parents[1]
        terminal = process_map_recorder.read_frontmatter(task_path).get("status") in TERMINAL
        try:
            policy = json.loads(policy_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        boundary = policy.get("product_review_boundary") if isinstance(policy, dict) else None
        if not isinstance(boundary, dict) or boundary.get("mode") != "unavailable":
            continue
        if terminal and boundary.get("alarm_reported_at"):
            continue
        detail = str(boundary.get("detail") or "")
        if "mail owner is missing" in detail:
            reason = "программа отправки писем о проверке не найдена"
        elif "check could not run" in detail:
            reason = "программу проверки задачи не удалось запустить"
        elif "owner is not runnable" in detail:
            reason = "программа проверки задачи завершилась с ошибкой"
        elif "returned no boolean decision" in detail:
            reason = "программа проверки задачи не вернула решение"
        else:
            reason = "программа проверки или отправки письма не готова"
        violations.append({
            "kind": "product_review_boundary",
            "text": (
                f"{task_path.name}: система запросила обязательную проверку, "
                f"но {reason}"
            ),
            "src": str(policy_path),
            "policy_path": str(policy_path),
            "terminal": terminal,
        })
    return violations


def remember_reported_boundary_alarms(violations: list[dict], moment: datetime) -> None:
    """Receipt terminal boundary failures once in their existing policy record."""
    for item in violations:
        if item.get("kind") != "product_review_boundary":
            continue
        policy_path = Path(str(item.get("policy_path") or ""))
        try:
            policy = json.loads(policy_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        boundary = policy.get("product_review_boundary") if isinstance(policy, dict) else None
        if not isinstance(boundary, dict) or boundary.get("mode") != "unavailable":
            continue
        boundary["alarm_reported_at"] = moment.isoformat()
        policy_path.write_text(
            json.dumps(policy, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


def runner_contract_alarm(thread: str, stored: dict, moment: datetime,
                          announce: bool) -> tuple[list[dict], dict | None]:
    """Report broken runner names and unavailable mandatory task-review owners.

    The observation of every direction is built on names imported from
    `task-agent`. On 2026-08-08 one of them was renamed there, nothing here
    noticed, and all four directions spent about ten hours answering
    `AttributeError` instead of answering. Nobody was told: the failure lived in
    a systemd journal, and the board simply kept showing the state files of the
    previous night.

    A test guarded the names, and review 954 (HIGH-1) pointed out that no live
    mechanism ran that test — so the guard runs from here, where a mechanism
    genuinely exists: four timers, every twenty minutes each. What it changes is
    not the breakage but the silence around it. A divergence now leaves through
    Gmail, is written into the direction's own state file where the board reads
    it, and makes the unit fail.

    Rate-limited like the other standing reminders, and for the same reason: the
    contour wakes twelve times an hour and the same alarm twelve times an hour is
    a mute button by other means. A *changed* set of violations is news at once.
    """
    violations = runner_contract.check()
    if thread == "process":
        violations = [*violations, *product_review_boundary_violations()]
    reminder = stored.get("runner_contract_reminder")
    print(runner_contract.report(violations, RUNNER_SCRIPTS), file=sys.stderr)
    if not violations:
        # Nothing to remember: the next divergence must be loud even if an
        # identical one was announced an hour ago and then repaired.
        return [], None
    signature = json.dumps(sorted(item["text"] for item in violations))
    if announce and repeatable(reminder, signature, moment, ALARM_REMIND_SECONDS):
        boundary = [item for item in violations if item.get("kind") == "product_review_boundary"]
        contract = [item for item in violations if item.get("kind") != "product_review_boundary"]
        facts = {"направление": thread}
        if contract:
            facts["что сломалось"] = (
                "наблюдение продакта держится на именах из task-agent, и они "
                "разошлись; пока это не починено, живые прогоны, простой и "
                "свежесть работы считает код, который может падать с ошибкой")
            facts["расхождения"] = [item["text"] for item in contract]
        if boundary:
            facts["обязательная проверка задач"] = (
                "не работает; пока причина не устранена, задача может пройти без "
                "проверки постановки или результата")
            facts["где не работает"] = [item["text"] for item in boundary]
        delivery = written_letter(
            thread, "alarm",
            "сломалась связь продакта с запускателем задач" if contract
            else "обязательная проверка задач отключилась",
            facts, moment)
        if delivery.get("delivered") is True or delivery.get("action") == "drop":
            remember_reported_boundary_alarms(boundary, moment)
            reminder = {"at": moment.isoformat(), "signature": signature}
        # Otherwise the alarm is not said yet: the next tick asks again.
    return violations, reminder


def yielded(report: dict) -> dict | None:
    """What this tick did not start because another product owner is awake.

    Yielding is correct: two children in one working tree is the collision the
    start condition exists to prevent, and the tick has no way to know what the
    other instance is about to do. What was wrong is that yielding was silent —
    on 2026-08-06 the background owner stood down and the list of work it did not
    start existed only inside its own text, so nothing and nobody held it.

    So the list is written down instead. It is an observation, not a claim: who
    else was seen awake, and which tasks were startable at that moment. The
    interactive owner reads the same file the tick writes, which is the whole
    point — a timer wakes a process, never a conversation.

    What changed on 2026-08-07 is *whom* it yields to. Yielding used to mean «any
    other process with thread_tick.py in its command line», and the four timers
    all fired in the same second, so on every synchronous wake-up exactly one
    direction could act and it was always the same one: `client` stood down
    for `process`, `platform` for `client` and `process`, `product` for all
    three, and `process` for nobody. The four directions own four disjoint sets
    of repositories, so not one of those collisions was real. A collision is a
    working tree two children would land in, and nothing else.
    """
    mine = set(report["worktrees"])
    others = []
    handed_off = []
    for owner in report["owners_awake"]:
        if owner["pid"] == os.getpid():
            # Excluding by thread instead would throw away exactly the case that
            # cost the forty minutes: the second owner of 2026-08-06 was awake on
            # the *same* direction, and it is a same-direction second owner that
            # must not put a second child into one working tree.
            continue
        shared = sorted(mine & set(owner.get("worktrees") or []))
        if not shared:
            continue
        # Awake is not the same as deciding. A terminal session the user left
        # open holds no working tree in any sense that matters: it starts no
        # child, writes nothing and burns no processor time. Yielding to it
        # forever is how «фоновый продакт» would quietly turn back into «следи
        # за доступностью терминала», which is the thing being repaired here.
        # The observation is a difference between two sightings one wake-up
        # apart, and it is written down rather than dropped: work not started
        # because of somebody else must always be visible on disk.
        activity = owner.get("activity") or {}
        if activity.get("active") is False:
            handed_off.append({**owner, "shared_worktrees": shared})
            continue
        others.append({**owner, "shared_worktrees": shared})
    if not others and not handed_off:
        return None
    return {
        "at": datetime.now(timezone.utc).isoformat(),
        "to": others,
        # Whom this tick did *not* stand down for, and it is here rather than
        # dropped for the same reason `to` is: a decision about somebody else's
        # window has to be checkable on disk.
        "not_yielded_to": handed_off,
        # What was not started because of a yield. Empty when nothing was
        # yielded to: work this tick was free to start was not held by anyone.
        "ready_to_start": report["ready_to_start"] if others else [],
        "decided_not_done": report["decided_not_done"] if others else [],
        "src": "командные строки и рабочие каталоги процессов в /proc, сверенные с "
               "репозиториями направления из threads.json; работает ли бодрствующий "
               "продакт — по разнице его процессорного времени между наблюдениями тика",
    }


def heard_block(said: list[dict]) -> str:
    """Successful Gmail events shown before the composer chooses a channel."""
    if not said:
        return ""
    letters = "\n".join(
        f"- {item.get('event_id') or 'старое событие без id'} — "
        f"{str(item['at'])[:16].replace('T', ' ')} UTC «{item['subject']}»: "
        f"{' '.join(item['excerpt'].split())[:220]}" for item in said
    )
    return f"""
Уже доставленные Gmail-события (из реестра успешной отправки):
{letters}

Не создавай второе сообщение с тем же `event_id`. Если нового Gmail-события нет,
верни SILENT. Ответ, который уже дан пользователю в текущем CLI-диалоге,
принадлежит тому диалогу и сам по себе Gmail-событием не становится.
"""


def plan_block() -> str:
    """The current portfolio revision, read from disk on every wake-up.

    The tick used to infer order from task statuses, and a `planned` task read
    as permission to start. It is not: the order between products is set by one
    current revision, and a direction the user paused stays paused even when its
    queue is full. Reading it here is also what makes a decision taken in the
    CLI reach the background owner without anyone carrying it by hand.
    """
    try:
        plan = product_memory.current_plan()
    except product_memory.ContentError as error:
        return ("\nПортфельный план не читается: " + str(error)
                + "\nПорядок работ не установлен — не выводи его из статусов задач;\n"
                  "назови это вслух и не запускай работу, меняющую пользу.\n")
    return f"""
Текущая редакция портфельного плана (порядок работ задаёт она, а не статус
`planned` и не старый план в чьём-то тексте):
{product_memory.plan_text(plan)}

Направление на паузе не запускается, даже если очередь непуста; наличие
`planned` разрешением не является. Очередь и паузы задают номера в queue и held;
текст их объясняет. Если решение меняет порядок, ответственного, срок или паузу,
сначала сохрани его запись и выпусти новую редакцию, потом отвечай. Замер или
перенос проверки — не решение: python3 scripts/product_memory.py --observe '<текст>'.
"""


def verdict_block() -> str:
    """One output contract for both the ordinary tick and a goal session.

    It owns the envelope only: channel, event and JSON keys. How the letter
    itself is written is the shared style text the launcher hands to every
    turn (`plain_russian`); until 21.12.2026 this block also fixed a five-line
    «Итог / Дальше / От вас» form and appended a reference section with a second
    form, and the three disagreed.
    """
    return """Контракт результата:
- сначала выбери канал и устойчивый event_id, затем текст. Ответ в текущем
  CLI-диалоге не дублируется почтой; технические отбивки — Telegram,
  продуктовые отчёты/вопросы — Gmail. Нет отдельного Gmail-события —
  верни ровно `SILENT` и не пиши письмо. Прогон и коммит событием не становятся.
- Иначе только JSON с точными ключами:
  {"channel":"gmail","kind":"question|report","event_id":"...","subject":"...","body":"...","attachments":[]}.
  attachments — абсолютные пути. Один переход имеет один event_id независимо
  от формулировки; новое состояние — новый id. kind=question требует выбора,
  report сообщает пользовательский результат/завершение.
- Отчёт без вопроса, который войдёт в ближайшую оперативку, отдельно не
  отправляй: выбери SILENT. Обязательный ответ, документ и срочное событие
  доставляй прежним путём.
- Не выдумывай: факты, цены, сроки и варианты бери только из источников.
Как писать само письмо — в тексте о стиле, который ты уже получил."""


def prompt(report: dict, events: list[str], reasons: list[dict],
           said: list[dict], startup: str = "") -> str:
    state_source = f"state/threads/{report.get('thread', '')}.json"
    event_text = startup_context.fit(
        events, startup_context.reference(events, state_source + "#/check/events"),
        20_000, "wake events")
    reason_text = startup_context.fit(
        reasons, startup_context.reference(reasons, state_source + "#/check/reasons"),
        20_000, "wake reasons")
    heard = heard_block(said)
    if len(heard) > 20_000:
        heard = startup_context.render(startup_context.reference(said, str(outbound.LEDGER)))
    # Shown only when there is something observed to show. A heading over an
    # empty list reads as «причин нет», which is a different claim.
    seen = ("\nЧто наблюдение говорит о простое (это не приговор, а то, что видно с диска):\n"
            + ("\n".join(f"- {item['text']} [{item['src']}]" for item in reasons)
               if reason_text is reasons else startup_context.render(reason_text)) + "\n"
            ) if reasons else ""
    bounded = startup.lstrip().startswith("{")
    startup_intro = ("""
Стартовый пакет: общий текущий план и материалы этого направления.
Текущие решения включены дословно; при неизменном ожидании используй причину,
следующий шаг и наблюдённые хеши. Оригиналы открывай при новом факте,
неразрешённом вопросе, реальном запуске или приёмке.
Манифест и выборочное чтение не сдвигают read_through.
""" if bounded else "")
    startup_block = startup if bounded else plan_block() + startup
    report_block = ("Текущее наблюдение — в thread_states; если там ссылка, "
                    "открой нужные поля по адресу."
                    if bounded else
                    "Наблюдаемое состояние треда (собрано механически, не со слов исполнителя):\n"
                    + json.dumps(report, ensure_ascii=False, indent=2))
    def compose(event_rows: str, heard: str, seen: str, sources: str) -> str:
        return f"""Ты продакт на фоновом событии «{report['title']}».
{startup_intro}
{sources}
{heard}
События:
{event_rows}
{seen}
{report_block}

Реши: принять, вернуть автору, продолжить следующий шаг, задать необходимый
вопрос либо сохранить подтверждённое необходимое ожидание. При известном
неизменном wait проверь по событию срок и условие возврата; отсутствие живого
PID само по себе ожидание не отменяет. Новый или неизвестный источник, новый
исход, наступившее условие возврата, реальный запуск или приёмка требуют
адресной проверки. Независимая доступная работа требует запуска или конкретного
препятствия. При работе в общем дереве уступай только наблюдаемо работающему
владельцу. Правила чтения и записи — в загруженном AGENTS.
Новый сохранённый исход задачи требует действия по этой задаче: запусти разрешённую
доработку/проверку, проведи живую приёмку либо проверь и запиши препятствие.
После штатного запуска запиши его связь с каждым обработанным событием:
python3 scripts/task_news.py {report.get('thread', '')} --event '<event_id из события>'
  --kind run_started --run-id '<run_id запущенного прогона>' --action author|reviewer
  --reason '<какое требуемое продолжение запущено>'.
Запуск наследует TASK_AGENT_OWNER_TURN этого хода; не убирай эту переменную.
Наблюдатель сверяет личность, роль и начало прогона. Чужой/диагностический прогон
или один новый PID исходом не считаются. Для приёмки или препятствия:
python3 scripts/task_news.py {report.get('thread', '')} --event '<event_id из события>'
  --kind acceptance|impediment --reason '<что проверено>' --source '<файл доказательства>'
  --next '<проверяемое условие возврата для препятствия>'.
Источник сначала прочитай адресно. Команда сохраняет его SHA256 в прежнем состоянии
направления. Запиши исход каждого события; один проверенный исход может относиться
к нескольким событиям. Письмо и голый SILENT обработку не подтверждают.
Соблюдай паузы, план, бюджет, последний круг и одного пишущего владельца;
новость не разрешает запуск продукта на паузе. SILENT выбирает отсутствие письма
после действия или записанного исхода.
Верни SILENT или одно сообщение по контракту:
{verdict_block()}
"""
    rows = ("\n".join("- " + event for event in events) if event_text is events
            else startup_context.render(event_text))
    text = compose(rows, heard, seen, startup_block)
    return startup_context.checked_prompt(text, event_base=compose("", "", "", "") if bounded else None)



def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("thread")
    parser.add_argument("--dry-run", action="store_true", help="показать события и выйти")
    parser.add_argument("--force", action="store_true", help="разбудить агента даже без событий")
    args = parser.parse_args()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_path = STATE_DIR / f"{args.thread}.json"
    stored = {}
    if state_path.is_file():
        try:
            stored = json.loads(state_path.read_text())
        except (json.JSONDecodeError, OSError) as error:
            print(f"[{args.thread}] состояние направления не читается: {error}", file=sys.stderr)
            return 1
    moment = datetime.now(timezone.utc)
    now = moment.isoformat()

    # The existing process timer fires on :00/:20/:40. Its first firing at or
    # after 08:00 owns the daily letter. A failed mail is retried hourly from
    # the observation already written here, without adding another scheduler.
    daily_result = None
    daily_failure = None
    if args.thread == "process" and not args.dry_run:
        try:
            daily_result = daily_standup.maybe_send(
                moment, previous=stored.get("daily_standup"))
        except Exception as error:
            print(f"[daily] {type(error).__name__}: {error}", file=sys.stderr)
            daily_result = daily_standup.record_failure(
                moment, "unexpected", "Оперативка не собрана; подробности — в журнале службы.")
        if daily_result.get("action") == "fail":
            daily_failure = daily_result["reason"]
            print(f"утренняя оперативка не доставлена: {daily_failure}", file=sys.stderr)

    # The weekly sweep of the machines rides the same timer: its first firing at
    # or after the configured weekday and hour of a week without a sweep. It
    # runs after the standup so it never delays the morning letter, and its own
    # letter goes through `written_letter` like every letter code owes.
    sweep_result = stored.get("server_sweep")
    if args.thread == "process" and not args.dry_run:
        sweep_result = server_sweep.maybe_run(
            moment, previous=stored.get("server_sweep"),
            letter=lambda about, facts, event_id: written_letter(
                args.thread, "sweep", about, facts, moment,
                event_id=event_id, selected_by="server_sweep"))

    # Saturday drying rides the same timer and wakes the product once a week
    # with a proposed subsystem; the `drying` skill says what to do with it.
    drying_result = stored.get("drying")
    if args.thread == "process" and not args.dry_run:
        drying_result = drying.maybe_wake(moment, previous=stored.get("drying"))

    # Spend on the model keys outside the products' own logs, and a low
    # balance under the running products, wake the product owner the same way.
    spend_result = stored.get("spend_watch")
    if args.thread == "process" and not args.dry_run:
        spend_result = spend_watch.maybe_check(moment, previous=stored.get("spend_watch"))

    # Before anything is observed, because a broken contract with the runner is
    # what makes the observation itself worthless — and it comes first so the
    # alarm is already out even if `build` then dies on that very name.
    contract, contract_reminder = runner_contract_alarm(
        args.thread, stored, moment, announce=not args.dry_run)

    report = build(args.thread)
    previous = stored.get("snapshot", {})
    current = snapshot(report, previous)
    if args.thread == "process":
        current["daily_failure"] = (hashlib.sha256(json.dumps(
            [daily_result.get("stage"), daily_result.get("code") or daily_failure],
            ensure_ascii=False).encode()).hexdigest()
            if daily_failure else None)
    long_lived_processes = persisted_process_inventory(report, stored)

    led = report.get("led_by_coordinator") or []
    events = transitions(previous, current, led) if previous else ["первый запуск треда"]
    news = task_news.observe(report, stored.get("task_news", {}))
    events += task_news.events(news)
    if (current.get("daily_failure")
            and current["daily_failure"] != previous.get("daily_failure")):
        events.append("Оперативка не собрана или не доставлена: " + daily_failure)
    if (args.thread == "process" and sweep_result and sweep_result.get("at") == now
            and sweep_result.get("event")):
        # The sweep decides what wakes the product and how often: its new
        # items, or its own failure, at most once a week.
        events.append(sweep_result["event"])
    if (args.thread == "process" and spend_result and spend_result.get("at") == now
            and spend_result.get("event")):
        events.append(spend_result["event"])
    if (args.thread == "process" and drying_result and drying_result.get("at") == now
            and drying_result.get("event")):
        events.append(drying_result["event"])

    # Before the idle test and before the wake-up decision: a goal is the memory
    # this process does not have, and «что стоит по цели» is a reason to wake up
    # in its own right, even on a direction whose queue looks busy.
    goals = goal_watch(args.thread, report, stored, moment)
    events += goals["transitions"]

    # Written whether or not an agent is woken, and before it is: the list of
    # work standing ready has to survive a tick that decides to say nothing, and
    # it must not depend on what the woken agent chose to write down.
    standing = {
        "ready_to_start": report["ready_to_start"],
        "decided_not_done": report["decided_not_done"],
        "yielded_to_awake_owner": yielded(report),
    }
    reasons = idle_reasons(report, standing, goals["panel"])
    standing_now, idle_reminder, held_reminder = standing_events(
        report, current, stored, moment, reasons)
    events += standing_now + goals["standing"]

    # Кем ведётся направление прямо сейчас. Пока цель под усиленным контролем не
    # разрешена, обычный режим — одна продолжающаяся сессия, а тик при ней
    # watchdog: он не поднимает второго продакта поверх живой сессии и
    # восстанавливает её, когда она умерла или была вынуждена ротироваться.
    # Обычная работа сюда не попадает: без усиленной цели `mode` остаётся `none`
    # и всё ниже идёт ровно как раньше.
    owner_holds = bool((standing["yielded_to_awake_owner"] or {}).get("to"))
    # The same observed collision holds both launch paths. Keep the goals and
    # wait on disk; the next tick can continue once the overlapping owner exits.
    session = goal_session.watchdog(
        args.thread, moment, act=not args.dry_run and not owner_holds)
    session_holds, handover = session_leads(session, goals["objects"])
    events += handover
    woke = (bool(events) or args.force) and not session_holds and not owner_holds
    pending_deadline = any(product_goal.waiting_due(goal.get("waiting"), moment)
                           for goal in goals["panel"])
    if not woke and current.get("daily_failure"):
        # Observation while another owner holds the tree is not handling the
        # failure. Retain the prior transition boundary until an actual wake.
        current["daily_failure"] = previous.get("daily_failure")

    def record(final: dict | None, done: bool, *, retry: bool = False) -> dict:
        """The direction's state file, in the one shape the board reads."""
        return {
            "thread": args.thread, "updated_at": now, "snapshot": current,
            "task_news": news,
            **({"wake_failure": stored["wake_failure"]} if stored.get("wake_failure") else {}),
            "long_lived_processes": long_lived_processes,
            "long_lived_processes_observation": process_observation(report),
            "last_events": events, **standing,
            # Said once per signature, so only a wake-up that happened spends it;
            # a held or failed one leaves the previous record to say it again.
            "idle_reminder": idle_reminder if woke and not retry else stored.get("idle_reminder"),
            "undelivered_reminder": (held_reminder if woke and not retry
                                     else stored.get("undelivered_reminder")),
            # The durable goals of this direction, as the store holds them at the
            # moment of the check. Written whether or not an owner is woken, so
            # the board can show «что обещано пользователю и где это стоит»
            # without asking a running agent anything.
            "goals": goals["panel"],
            # A held or failed wake has observed the deadline, not handled it.
            # Reuse the existing reminder, preserving its pending signature.
            "goal_reminder": (stored.get("goal_reminder")
                              if pending_deadline and (retry or not woke)
                              else goals["reminder"]),
            # Кто ведёт направление и что тик с этим сделал. Написано и когда
            # сессии нет: «усиленных целей нет» — тоже ответ на вопрос «почему
            # тик разбудил продакта сам».
            "goal_session": session,
            # Written on every tick, healthy or not, so the board can tell «эта
            # проверка была и прошла» from «этой проверки никто не делал». The
            # observation the previous outage never produced.
            "runner_contract": {
                "at": now,
                "violations": contract,
                "src": f"скан RUNNER.<имя> в scripts/*.py против {RUNNER_SCRIPTS}",
            },
            "runner_contract_reminder": contract_reminder,
            # A daily failure must stay visible without suppressing the normal
            # thread observation that tells the user what else happened.
            "daily_standup": daily_result,
            "server_sweep": sweep_result,
            "spend_watch": spend_result,
            "drying": drying_result,
            # What this check saw and what came of it, at the moment of the
            # check. When the *next* one falls is deliberately not here: this
            # process is the service paired with the timer, so the only instant
            # it could write that field is the one instant systemd is holding
            # the timer unarmed. `process_map_state.next_check` asks systemd
            # when the board is built, which is the moment the answer is about.
            "check": {
                "at": now,
                "outcome": (outcome(current, final, woke, report, session, owner_holds) if done
                            else "проверка идёт: продакт разбужен, решение ещё не принято"),
                "outcome_src": (
                    "события и очередь треда в момент проверки" if not woke else
                    "живые прогоны треда, наблюдённые до и после пробуждения" if done else
                    "тик записал начало проверки до запуска продакта"),
                "woke_owner": woke,
                # What the check actually put in motion. `None` while the owner
                # is still deciding: «ещё не запустил» and «не стал запускать»
                # are two different states, and the board shows the reasons for
                # standing still only for the second one. Without the split the
                # panel printed «запустил 3 — задачи 823, 872, 873» and «причина
                # простоя не наблюдается» on the same column.
                "started": started_runs(current, final) if done and woke else None,
                "events": events,
                "reasons": reasons,
                "queue": queue(report),
                "src": f"state/threads/{args.thread}.json — запись тика в момент проверки",
            },
        }

    # A divergence with the runner makes the unit fail even when this tick still
    # managed to observe something: an exit code is the one signal that survives
    # a wake-up nobody reads, and «наблюдение считает сломанным кодом» is not a
    # success whatever came out of it.
    verdict = 1 if contract or daily_failure else 0

    if args.dry_run:
        print(json.dumps({"events": events, "snapshot": current, **standing,
                          "goals": goals["panel"], "goal_session": session,
                          "check": record(None, not woke)["check"]},
                         ensure_ascii=False, indent=2))
        return verdict

    task_news.save(state_path, record(None, not woke))

    # Письмо об актуальной зарегистрированной инструкции внешнему исполнителю.
    # Здесь, а не внутри разбуженного продакта: дверь наблюдает файл, последний
    # записанный круг независимой проверки, завершение ребёнка и отсутствие
    # возвращённого внешнего результата в той же задаче. Уходит один раз на
    # готовую редакцию — `deliver` под замком реестра проверяет, не назвал ли её
    # уже соседний тик, — и своим письмом, поэтому чужие письма направления
    # остаются ровно такими, какими были.
    mail = []
    with outbound.Ledger() as ledger:
        letter = outbound.instruction_letter(args.thread, ledger.thread(args.thread))
    if letter is not None:
        mail.append(written_letter(
            args.thread, "instruction",
            "инструкцию для внешнего исполнителя пора передать ему",
            {"направление": report["title"], **letter["facts"]}, moment,
            names_instructions=letter["names"],
            event_id=letter["event_id"], selected_by="instruction_door"))

    # A held document is the same kind of mechanical event as a registered
    # external instruction: exact files and an exact event identity are known
    # before the model writes anything. Send it here so a composed report — or
    # `SILENT` — cannot suppress the file, and keep every send in `deliver`.
    mail.extend(deliver_undelivered(args.thread, report["title"], report, moment))

    if not woke:
        if mail:
            final = record(None, True)
            final["mail"] = mail
            task_news.save(state_path, final)
        return verdict

    # Same trust level as the user's own full session: the directories this
    # installation names in `workspace_dirs` must be reachable or the tick is
    # blind to every thread but this one. IS_SANDBOX=1 is what lets Claude Code
    # skip permissions. The prompt goes through stdin because `--add-dir` is
    # variadic and would otherwise swallow a trailing positional prompt.
    # Read before the owner is woken, not after it has written: a repeat that
    # was never composed costs nothing, and one that was costs a wake-up.
    with outbound.Ledger() as ledger:
        said = outbound.already_said(ledger.thread(args.thread))

    # Теневой журнал: что вызвало этот вызов модели и вызвал бы его тик,
    # сравнивающий с состоянием после её прошлого хода. Решений тика он не меняет.
    shadow = wake_shadow.begin(
        STATE_DIR, args.thread, moment, stored=stored, events=events, forced=args.force,
        news=news, panel=goals["panel"],
        reminders={"idle": idle_reminder, "undelivered": held_reminder,
                   "goal": goals["reminder"]},
        compare=lambda then, goals_then: transitions(then, current, led) + goal_transitions(
            goals["heard"], goals_then))

    environment = {**os.environ, "IS_SANDBOX": "1", "TASK_AGENT_OWNER_TURN": news["turn_id"]}
    try:
        model_input = prompt(report, events, reasons, said,
                             startup_context.render(startup_context.packet((args.thread, report))))
        result = subprocess.run(
            [str(CLAUDE_PRODUCT_OWNER), "--entry", "print"],
            input=model_input, env=environment,
            capture_output=True, text=True, cwd=HOME, timeout=WAKE_TIMEOUT,
        )
    except (startup_context.InputLimitError, product_memory.ContentError,
            OSError, subprocess.TimeoutExpired) as error:
        reason = str(error)
        persist_wake_failure(state_path, record(None, True, retry=True), reason, previous)
        print(f"[{args.thread}] {reason}", file=sys.stderr)
        wake_shadow.finish(shadow, failed="wake")
        return 1
    if result.returncode != 0:
        # The existing service journal owns engine failures, including output
        # before a final answer. A changing runtime banner is not a mail event.
        persist_wake_failure(
            state_path, record(None, True, retry=True),
            engine_failure(result, args.thread), previous)
        wake_shadow.finish(shadow, failed="engine")
        return 1
    stored.pop("wake_failure", None)
    for diagnostic in route_diagnostics(result.stderr or ""):
        print(diagnostic, file=sys.stderr)
    message = (result.stdout or "").strip()

    try:
        composed = parse_composed_message(message)
    except ValueError as error:
        failure = f"[{args.thread}] составитель не выбрал канал до текста: {error}"
        persist_composer_failure(
            state_path, record(None, True, retry=True), message, error,
            retry_snapshot=previous)
        print(failure, file=sys.stderr)
        wake_shadow.finish(shadow, failed="composer")
        return 1
    message_body = composed["body"] if composed else ""

    # What the wake-up came to, observed rather than believed: the same
    # projection taken again, and the difference in live runs is the answer.
    recorded = json.loads(state_path.read_text()).get("task_news", {}).get("outcomes", {})
    try:
        after_report = build(args.thread)
        after = snapshot(after_report, current)
    except Exception:
        after_report = {}
        after = None
    task_news.save(state_path, record(after, True))

    # Обязательный исход пробуждения по стоячей цели, проверенный наблюдением, а
    # не обещанный промптом: живой прогон по её задаче или названный блокер
    # в ответе либо долговечной цели. SILENT выбирает отсутствие письма,
    # а post_check перечитывает записанную причину ожидания после хода.
    goal_check = goal_session.post_check(
        args.thread, goals["objects"], (after or {}).get("live", []), message_body, moment)

    # Reread explicit checked outcomes written during this actual owner turn.
    # Cursor commitment is per task, so one idle task cannot eat another's news.
    news_after = task_news.observe(after_report, {"initialized": True,
                                                  "tasks": news["tasks"]})
    news_check = task_news.check(news, news_after, recorded)
    turn = {"started": started_runs(current, after), "handled": news["handled"],
            "snapshot": after, "news": news_after,
            "changes": lambda: transitions(current, after)}
    if not news_check["resolved"]:
        final = record(after, True)
        final["check"]["outcome"] = "сохранённый исход задачи не обработан: нет действия или проверенного препятствия"
        final["goal_post_check"] = goal_check
        task_news.save(state_path, final)
        print(f"[{args.thread}] {final['check']['outcome']}", file=sys.stderr)
        wake_shadow.finish(shadow, failed="task_outcome_missing", **turn)
        return 1

    task_news.save(state_path, record(after, True))

    if composed:
        mail.append(deliver(
            args.thread, composed["kind"], composed["subject"], composed["body"],
            moment, attachments=composed["attachments"],
            event_id=composed["event_id"], selected_by="composer"))
    # An idle direction whose owner chose silence gets no letter. Until
    # 21.12.2026 code wrote one here from a template («простоя не сняли…»):
    # nobody had understood the situation, and on 20.12 it reported eight tasks
    # the owner had paused himself. Idleness still wakes the model, which writes
    # if there is something to say.
    if mail or goal_check:
        # Written after the fact and into the same file the board reads, because
        # «письмо не ушло» is an observation about this check like every other
        # one here, and the only place it could otherwise be seen is a journal
        # nobody opens.
        final = record(after, True)
        final["mail"] = mail
        final["goal_post_check"] = goal_check
        task_news.save(state_path, final)
    wake_shadow.finish(shadow, reply=composed["kind"] if composed else "silent",
                       mail=mail, **turn)
    print(message)
    # A wake-up that left a standing goal without either outcome is a failure of
    # this mechanism, not a quiet result: the exit code is the one signal that
    # survives a check nobody reads.
    return 1 if goal_check and not goal_check["resolved"] else verdict


if __name__ == "__main__":
    sys.exit(run_entrypoint(main))
