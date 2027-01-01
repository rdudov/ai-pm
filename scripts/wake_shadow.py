#!/usr/bin/env python3
"""Теневой журнал: что вызвало пробуждение модели и нужно ли оно было.

Тик будит модель, когда наблюдение отличается от сохранённого прошлым тиком. А
сохраняет он состояние, снятое до работы модели. Поэтому всё, что модель за свой
ход сделала или подтвердила сама — новый файл решения, продлённое ожидание
цели, свой коммит, — следующий тик читает как новость и будит её снова. За
6–19 декабря 2026 модель разбудили 1320 раз, и 1293 раза письма владельцу не было.

Этот модуль ничего не решает: тик зовёт модель ровно как раньше. Рядом с каждым
вызовом в `state/wake-shadow/<направление>.jsonl` остаются две строки:

  wake     перед вызовом — события, которые его вызвали; какие из них уже
           стояли в прошлом запросе модели и какие возникли за её прошлый ход;
           разбудил бы её тик, сравнивающий с состоянием после этого хода;
  outcome  после вызова — письмо, запуск, записанный исход задачи, редакция
           плана, изменение цели — или ничего.

Строки связывает `wake_id`. У тика, снятого по времени, строки outcome нет.
Состояние после хода лежит в `state/wake-shadow/<направление>.json` и годится
только следующему тику: если прошлый тик модель не будил или её ход не
состоялся, сравнивать не с чем, и это записано явно.

Сбой журнала работу тика не меняет: ошибка уходит в stderr службы.
"""
from __future__ import annotations

import functools
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import product_goal
import product_memory
import task_news

# Поля цели, по которым видно, что именно в ней поменялось. У ожидания это и
# срок, и источник, и его байты: журнал должен отличить продление срока от
# смены источника и от изменения самого источника.
GOAL_FIELDS = ("state", "control", "gap", "next_transition")
WAIT_FIELDS = ("reason", "src", "watch_paths", "review_at", "source_sha256",
               "current_source_sha256")
# Событие может нести до 20 000 знаков; журналу хватает начала.
TEXT_CHARS = 400


def directory(state_dir: Path) -> Path:
    return state_dir.parent / "wake-shadow"


def never_breaks_the_tick(function):
    """Журнал наблюдает тик и не вправе его уронить."""
    @functools.wraps(function)
    def guarded(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except Exception as error:  # noqa: BLE001 — любая ошибка здесь не дело тика
            print(f"[wake-shadow] {function.__name__}: "
                  f"{type(error).__name__}: {error}", file=sys.stderr)
            return None
    return guarded


def goal_changes(before: list[dict], after: list[dict]) -> list[dict]:
    """Какие поля целей различаются между двумя записями панели целей."""
    old = {str(goal.get("id")): goal for goal in before}
    new = {str(goal.get("id")): goal for goal in after}
    changes = []
    for goal_id in sorted(set(old) | set(new)):
        if goal_id not in old or goal_id not in new:
            changes.append({"goal": goal_id,
                            "changed": ["opened" if goal_id in new else "closed"]})
            continue
        was, now = old[goal_id], new[goal_id]
        changed = [field for field in GOAL_FIELDS if was.get(field) != now.get(field)]
        was_wait, now_wait = was.get("waiting") or {}, now.get("waiting") or {}
        changed += [f"waiting.{field}" for field in WAIT_FIELDS
                    if was_wait.get(field) != now_wait.get(field)]
        if changed:
            changes.append({"goal": goal_id, "changed": changed})
    return changes


def news_keys(news: dict) -> list[str]:
    """Идентификаторы сохранённых исходов задач, ждущих обработки."""
    return sorted(task_news.event_key(task, row)
                  for task, item in (news.get("tasks") or {}).items()
                  for row in item.get("events", []))


def plan_revision() -> int | None:
    try:
        plan = product_memory.current_plan()
        return int(plan["revision"]) if plan and plan.get("revision") else None
    except (product_memory.ContentError, OSError, ValueError):
        return None


def goals_now(thread: str) -> list[dict] | None:
    try:
        return product_goal.panel(thread)
    except (product_goal.GoalError, OSError, ValueError):
        return None


def after_previous_turn(state_dir: Path, thread: str, stored: dict) -> dict | None:
    """Состояние после прошлого хода модели, если оно относится к прошлому тику."""
    try:
        value = json.loads((directory(state_dir) / f"{thread}.json").read_text())
    except (OSError, ValueError):
        return None
    return value if value.get("tick_at") == stored.get("updated_at") else None


def append(state_dir: Path, thread: str, record: dict) -> None:
    home = directory(state_dir)
    home.mkdir(parents=True, exist_ok=True)
    with (home / f"{thread}.jsonl").open("a", encoding="utf-8") as journal:
        journal.write(json.dumps(record, ensure_ascii=False) + "\n")


def short(texts: list[str]) -> list[str]:
    return [text[:TEXT_CHARS] for text in texts]


@never_breaks_the_tick
def begin(state_dir: Path, thread: str, moment: datetime, *, stored: dict,
          events: list[str], forced: bool, news: dict, panel: list[dict],
          reminders: dict, compare) -> dict:
    """Записать причины вызова модели до того, как он начался.

    `compare(снимок, цели)` — события тика, зависящие от точки сравнения: с ней
    тик сравнивает нынешнее наблюдение. Вызванная с сохранённым состоянием, она
    даёт то, что тик увидел на деле; с состоянием после прошлого хода модели —
    то, что он увидел бы, запоминай он подтверждённую моделью версию.
    """
    check = stored.get("check") or {}
    previous_woke = bool(check.get("woke_owner"))
    previous_prompt = set(stored.get("last_events") or []) if previous_woke else set()
    baseline = after_previous_turn(state_dir, thread, stored) if previous_woke else None
    stored_goals = stored.get("goals") or []

    # Что из увиденного тиком — след прошлого хода самой модели: события,
    # которых нет при сравнении с состоянием после этого хода, и исходы задач,
    # появившиеся, пока он шёл. `added` — обратный случай: события, которые
    # видны только при таком сравнении.
    own, own_news, added = set(), set(), []
    if baseline is not None:
        seen = compare(stored.get("snapshot") or {}, stored_goals)
        left = compare(baseline["snapshot"], baseline["goals"])
        own = set(seen) - set(left)
        own_news = set(baseline.get("news_keys") or [])
        added = [text for text in left if text not in seen]
    # Прошлый тик модель не звал — ей нечего было ни видеть, ни менять. Звал,
    # но состояния после хода нет — ответ неизвестен, и он не угадывается.
    unknown = previous_woke and baseline is None
    causes = [{
        "text": text[:TEXT_CHARS],
        "in_previous_prompt": text in previous_prompt,
        "arose_during_previous_turn": None if unknown else (
            text in own or any(f"event_id={key};" in text for key in own_news)),
    } for text in events]
    fixed = None
    if not unknown:
        remaining = [cause["text"] for cause in causes
                     if not cause["arose_during_previous_turn"]]
        fixed = {"rule": "сравнение с состоянием после прошлого хода модели",
                 "would_wake": bool(remaining or added or forced),
                 "remaining": remaining, "added": short(added)}

    fired = {}
    for name, reminder in reminders.items():
        if reminder and reminder.get("at") == moment.isoformat():
            before = stored.get(f"{name}_reminder") or {}
            fired[name] = ("repeat" if before.get("signature") == reminder.get("signature")
                           else "new")

    wake_id = f"{thread}:{moment.isoformat()}"
    append(state_dir, thread, {
        "record": "wake", "wake_id": wake_id, "thread": thread, "at": moment.isoformat(),
        "forced": forced, "causes": causes, "reminders": fired,
        "previous_tick": {"at": stored.get("updated_at"), "woke": previous_woke,
                          "outcome": check.get("outcome"),
                          "state_after_turn_known": baseline is not None},
        "fixed_logic": fixed,
        # Что модель поменяла в целях за прошлый ход и что поменялось после него.
        # По полям видно, было ли это продление срока или смена источника.
        "goals_changed_in_previous_turn": (goal_changes(stored_goals, baseline["goals"])
                                           if baseline is not None else None),
        "goals_changed_since": goal_changes(
            baseline["goals"] if baseline is not None else stored_goals, panel),
    })
    return {"state_dir": state_dir, "thread": thread, "wake_id": wake_id,
            "tick_at": moment.isoformat(), "started": time.monotonic(),
            "plan": plan_revision(), "panel": panel, "prompt_news": news_keys(news)}


@never_breaks_the_tick
def finish(wake: dict | None, *, failed: str | None = None, reply: str | None = None,
           mail: list[dict] | None = None, started: list[int] | None = None,
           handled: list[dict] | None = None, snapshot: dict | None = None,
           changes=None, news: dict | None = None) -> None:
    """Записать, чем вызов кончился, и сохранить состояние после хода модели.

    `reply` — что модель вернула тику: `silent` или вид письма. `changes()` —
    переходы снимка направления за время её хода; считается здесь, чтобы и
    эта ошибка не стала ошибкой тика.
    """
    if wake is None:
        return
    thread, state_dir = wake["thread"], wake["state_dir"]
    # Сорванный вызов тик повторит от прежнего снимка: что стало с целями после
    # него, читать незачем.
    panel = goals_now(thread) if failed is None or snapshot is not None else None
    plan = plan_revision()
    goals = goal_changes(wake["panel"], panel) if panel is not None else None
    letters = [{"kind": item.get("kind"), "action": item.get("action"),
                "delivered": item.get("delivered"), "by": item.get("decision_owner")}
               for item in mail or []]
    did = [name for name, happened in (
        ("letter", any(item["by"] == "composer" and item["delivered"] for item in letters)),
        ("run_started", bool(started)),
        ("task_outcome", bool(handled)),
        ("plan_revision", plan != wake["plan"]),
        ("goal_update", bool(goals)),
    ) if happened]
    append(state_dir, thread, {
        "record": "outcome", "wake_id": wake["wake_id"], "thread": thread,
        "at": datetime.now(timezone.utc).isoformat(),
        "seconds": round(time.monotonic() - wake["started"], 1),
        "failed": failed, "did": did, "reply": reply,
        "mail": letters, "started_runs": started or [],
        "task_outcomes": [{"event_id": item.get("event_id"),
                           "kind": (item.get("outcome") or {}).get("kind")}
                          for item in handled or []],
        "plan": {"before": wake["plan"], "after": plan},
        "goals_changed": goals,
        "changes_during_turn": short(changes()) if changes and snapshot is not None else None,
    })
    if snapshot is not None and panel is not None:
        # Точку сравнения оставляет только доведённый до конца ход. В ней и
        # исходы задач, появившиеся за этот ход: в запросе модели их не было.
        task_news.save(directory(state_dir) / f"{thread}.json", {
            "tick_at": wake["tick_at"], "snapshot": snapshot, "goals": panel,
            "news_keys": sorted(set(news_keys(news or {})) - set(wake["prompt_news"])),
        })
