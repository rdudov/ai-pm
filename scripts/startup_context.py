#!/usr/bin/env python3
"""Build one bounded, source-complete context for a background owner wake.

The packet is ephemeral. An event entry reads the shared current plan and only
its own direction's snapshots, observation and goals. Other current sources
stay addressable; dependencies expand reading rather than launching a full
portfolio audit. A manual/daily overview keeps all directions. Historical detail
is addressed only when an event needs it. Serialized packet and complete caller
input retain the outer hard limits from the existing implementation.

"""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_product_owner
import codex_budget
import product_goal
import product_memory
import thread_state


HISTORICAL_SNAPSHOT_SECTION = "Журнал эффекта"
MAX_RECORD_BYTES = 65_536
# Keep unread bodies at their existing durable addresses. The current decision
# blocks already fill most of a tick's initial input; copying the unread tail
# as well exceeded the engine's turn/start limit. Its existing manifest keeps
# every source, digest and size without advancing the plan cursor.
MAX_POST_CURSOR_BYTES = 0

# Python/JSON character counts, not UTF-8 bytes or provider tokens. Leave room
# for the runtime's instructions/tools below the observed 1 Mi-character limit.
MAX_PACKET_CHARS = 480_000
MAX_PROMPT_CHARS = 600_000
# 16 000 until 21.12.2026. The shared style text then moved out of AGENTS.md
# into a skill of its own, with reasons and examples (about 6 600 characters
# instead of 900), and it reaches every wake beside the loaded AGENTS.md.
MAX_EVENT_BASE_CHARS = 24_000
SECTION_CHARS = {
    "portfolio_plan": 80_000, "product_snapshots": 80_000,
    "thread_states": 60_000, "model_budgets": 10_000,
    "active_goals": 60_000, "post_cursor_records": 160_000,
}


class InputLimitError(ValueError):
    """Source completeness cannot be preserved within the input bound."""


def require_size(text: str, limit: int, section: str) -> str:
    if len(text) > limit:
        raise InputLimitError(
            f"{section}: {len(text)} символов > {limit}; "
            "полный источник или его манифест не помещается; модель не вызвана")
    return text


def reference(value, source: str, **identity) -> dict:
    """Name a complete original; hashes of projections are explicitly labelled."""
    text = value if isinstance(value, str) else render(value)
    return {"source": source, "manifested": True,
            "projection_sha256": digest_text(text), "projection_chars": len(text),
            "projection_bytes": len(text.encode("utf-8")),
            "read_before_decision": True, **identity}


def file_reference(value, path: Path) -> dict:
    raw = path.read_bytes()
    if value is None:
        return {"source": str(path), "source_sha256": hashlib.sha256(raw).hexdigest(),
                "source_bytes": len(raw), "source_chars": len(raw.decode("utf-8"))}
    return reference(value, str(path), source_sha256=hashlib.sha256(raw).hexdigest(),
                     source_bytes=len(raw))


def fit(value, original: dict, limit: int, section: str):
    candidate = value if len(render(value)) <= limit else original
    require_size(render(candidate), limit, section)
    return candidate


def fit_items(values: dict, originals: dict, limit: int, section: str) -> dict:
    """Bound every item and the whole manifest, including its keys/count."""
    each = limit // max(1, len(values))
    result = {key: fit(value, originals[key], each, section)
              for key, value in values.items()}
    require_size(render(result), limit, section)
    return result


def bounded_packet(value: dict, current_thread: str | None = None,
                   plan: dict | None = None, frozen_at: datetime | None = None) -> dict:
    """Reuse source manifests and page oversized unread inventories."""
    value = dict(value)
    plan_path = (product_memory.revisions_dir() / f"{int(plan['revision']):06d}.json"
                 if plan else None)
    plan_source = str(plan_path) if plan_path else "python3 scripts/product_memory.py --plan"
    plan_ref = (file_reference(value["portfolio_plan"], plan_path) if plan_path else
                reference(value["portfolio_plan"], plan_source))
    if plan_path:
        plan_ref["revision"] = plan["revision"]
        plan_ref["accepted_at"] = plan["accepted_at"]
    sources = {"portfolio_plan": plan_ref}
    value["portfolio_plan"] = fit(value["portfolio_plan"], plan_ref,
                                  SECTION_CHARS["portfolio_plan"], "portfolio_plan")
    snapshots = value["product_snapshots"]
    refs = {slug: reference(
                view, str(product_memory.root() / view["source"].removeprefix("content/")),
                source_sha256=view["source_sha256"])
            for slug, view in snapshots.items()}
    sources["product_snapshots"] = {slug: ref["source"] for slug, ref in refs.items()}
    if current_thread:
        config = product_memory.installation().get("threads", {}).get(current_thread, {})
        relevant = config.get("products", [])
        snapshots = {slug: view if slug in relevant else refs[slug]
                     for slug, view in snapshots.items()}
    value["product_snapshots"] = fit_items(
        snapshots, refs, SECTION_CHARS["product_snapshots"], "product_snapshots")
    reports = value["thread_states"]
    refs = {name: reference(report, f"python3 scripts/thread_state.py {name}")
            for name, report in reports.items()}
    sources["thread_states"] = {name: ref["source"] for name, ref in refs.items()}
    value["thread_states"] = fit_items(reports, refs, SECTION_CHARS["thread_states"], "thread_states")
    commands = {"codex": "python3 scripts/codex_budget.py",
                "route": "python3 scripts/claude_product_owner.py --status"}
    sources["model_budgets"] = commands
    refs = {name: reference(budget, commands[name])
            for name, budget in value["model_budgets"].items()}
    value["model_budgets"] = fit_items(
        value["model_budgets"], refs, SECTION_CHARS["model_budgets"], "model_budgets")
    goals = {str(index): goal for index, goal in enumerate(value["active_goals"])}
    refs = {index: file_reference(goal, product_goal.root() / f"{goal['id']}.json")
            for index, goal in goals.items()}
    sources["active_goals"] = [ref["source"] for ref in refs.values()]
    value["active_goals"] = list(fit_items(
        goals, refs, SECTION_CHARS["active_goals"], "active_goals").values())
    # Factor repeated paths, never source identities. Larger inventories stay
    # readable through the same collector's bounded, digest-bound CLI pages.
    records = value["post_cursor_records"]
    compact = compact_records(records)
    if len(render(compact)) > SECTION_CHARS["post_cursor_records"]:
        frozen_at = frozen_at or datetime.now().astimezone()
        digest = digest_text(render(records))
        compact = {"source": "python3 scripts/startup_context.py --records "
                             f"--frozen-at {frozen_at.isoformat()} --manifest-sha256 {digest}",
                   "count": len(records), "manifested": True,
                   "reading": "Open bounded pages; a manifest is not reading. "
                              "Continue with every returned continuation argument. "
                              "Changed sources invalidate continuation; restart reading."}
    require_size(render(compact), SECTION_CHARS["post_cursor_records"], "post_cursor_records")
    value["post_cursor_records"] = compact
    # Inline projections still name their originals; records already carry
    # their own addresses. The final cap also counts this source catalog.
    value["contract"] = {**value["contract"], "sources": sources}
    require_size(render(value), MAX_PACKET_CHARS, "startup packet")
    return value


def checked_prompt(text: str, event_base: str | None = None) -> str:
    # The router hands the style text to the model beside every prompt.
    style = claude_product_owner.plain_russian.text()
    if event_base is not None:
        rules = (claude_product_owner.HOME / "AGENTS.md").read_text(encoding="utf-8")
        require_size(rules + style + "\n\n" + event_base,
                     MAX_EVENT_BASE_CHARS, "event base including loaded AGENTS and style")
    require_size(style + "\n\n" + text,
                 MAX_PROMPT_CHARS, "complete prompt including the style text")
    return text


def digest_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compact_records(records: list[dict]) -> dict:
    """Lossless original identities; each parent address appears only once."""
    directories = {}
    for record in records:
        path = Path(record["source"])
        file = {key: value for key, value in record.items()
                if key not in {"source", "manifested", "reason"}}
        file["name"] = path.name
        directories.setdefault(str(path.parent), []).append(file)
    return {"reading": "Unread originals: open directory/name. Sort full paths "
                       "for prefix order. Grouping never advances read_through.",
            "directories": [{"directory": directory, "files": files}
                            for directory, files in directories.items()]}


def record_page(records: list[dict], frozen_at: datetime, *,
                after: str | None = None, manifest_sha256: str | None = None) -> dict:
    """A continuation cannot silently skip a changed or disappearing source."""
    digest = digest_text(render(records))
    if after is not None and manifest_sha256 is None:
        raise InputLimitError("continuation requires --manifest-sha256 and --frozen-at")
    if manifest_sha256 is not None and manifest_sha256 != digest:
        raise InputLimitError("unread sources changed; restart the complete prefix reading")
    paths = [record["source"] for record in records]
    if after is not None and after not in paths:
        raise InputLimitError("continuation source is absent; restart prefix reading")
    start = paths.index(after) + 1 if after is not None else 0

    def page(end):
        return {"total": len(records), "count": end - start,
                "manifest_sha256": digest, "frozen_at": frozen_at.isoformat(),
                "continuation": ({"after": paths[end - 1], "manifest_sha256": digest,
                                  "frozen_at": frozen_at.isoformat()}
                                 if start < end < len(records) else None),
                **compact_records(records[start:end])}

    # Find the largest whole-record page that fits, including its continuation.
    low, high = start, len(records)
    limit = SECTION_CHARS["post_cursor_records"]
    while low < high:
        end = (low + high + 1) // 2
        if len(render(page(end))) <= limit:
            low = end
        else:
            high = end - 1
    if low == start and start < len(records):
        raise InputLimitError("one unread source identity cannot fit the record page")
    result = page(low)
    require_size(render(result), limit, "post-cursor record page")
    return result


def exact_section(text: str, title: str) -> str:
    """Section body without whitespace rewriting."""
    lines = text.splitlines(keepends=True)
    start = None
    for index, line in enumerate(lines):
        if line.rstrip("\r\n") == f"## {title}":
            start = index + 1
            break
    if start is None:
        return ""
    end = len(lines)
    for index in range(start, len(lines)):
        if product_memory.section_heading(lines[index], title) is not None:
            end = index
            break
    return "".join(lines[start:end]).strip("\r\n")


def snapshot_view(slug: str) -> dict:
    """Current snapshot decisions verbatim; dated effect history by address."""
    text = product_memory.read_snapshot(slug)
    sections = {}
    for title in product_memory.SNAPSHOT_SECTIONS:
        body = exact_section(text, title)
        if title == HISTORICAL_SNAPSHOT_SECTION:
            sections[title] = {
                "entries": len(product_memory.section(text, title)),
                "sha256": digest_text(body),
                "history": f"content/products/{slug}/history/",
            }
        else:
            sections[title] = body
    return {
        "source": str(product_memory.snapshot_path(slug)),
        "source_sha256": digest_text(text),
        "sections": sections,
    }


def goal_view(goal: dict) -> dict:
    """Keep the active decision; collapse only repeated historical evidence."""
    # Completed repair detail is historical; only unresolved repairs belong to
    # the event's current decision. Their status remains in the goal's index.
    current = {**goal, "correctives": [item for item in goal.get("correctives", [])
                                      if not product_goal.settlement(item)],
               "settled_correctives": {}}
    projected = product_goal.projection(current)
    projected["history"] = str(product_goal.root() / "history" / str(goal.get("id")))
    signals = projected.pop("signals", [])
    projected["signal_summary"] = {
        "count": len(signals),
        "codes": sorted({item["code"] for item in signals}),
        "sha256": digest_text(json.dumps(signals, ensure_ascii=False, sort_keys=True)),
        "source": projected["src"],
    }
    return projected


def event_goal_view(goal: dict) -> dict:
    """Current continuation decision; acceptance detail stays at the goal address."""
    current = {key: goal.get(key) for key in (
        "id", "state", "main_task", "next_transition", "pause")}
    current["waiting"] = product_goal.waiting_decision(goal)
    current["pending"] = product_goal.pending(goal)
    if current["waiting"]:
        # The same owner's next_transition is already present once above.
        current["waiting"].pop("next_transition", None)
        current["waiting"].pop("at", None)
    else:
        current["gap"] = goal.get("gap")
    if goal.get("unreadable"):
        current["unreadable"] = goal["outcome"]
    return current


def post_cursor(plan: dict, frozen_at: datetime | None = None,
                products: set[str] | None = None) -> list[dict]:
    """Unread prefix boundary survives publication and selective event reading."""
    if not plan:
        return []
    cursor = datetime.fromisoformat(plan.get("read_through", plan["accepted_at"])).timestamp()
    ceiling = frozen_at.timestamp() if frozen_at else datetime.now().timestamp()
    paths: set[Path] = set()
    root = product_memory.root()
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if (not path.is_file() or path.name == "snapshot.md"
                or relative.parts[0] in {"plan", "goals"}
                or "current-state" in relative.parts
                or "attachments" in relative.parts
                or path.suffix.lower() not in {".md", ".json", ".jsonl", ".txt"}):
            continue
        if (products is not None and len(relative.parts) > 2
                and relative.parts[0] == "products"
                and relative.parts[1] not in products):
            continue
        stamp = path.stat().st_mtime
        if cursor < stamp <= ceiling:
            paths.add(path)
    task_ids = {task for link in plan.get("outcome_links", [])
                for task in link.get("tasks", [])}
    task_ids.update(plan.get("unread_tasks", []))
    for task_id in task_ids:
        for path in product_memory.task_records(task_id):
            if cursor < path.stat().st_mtime <= ceiling:
                paths.add(path)
    records = []
    used = 0
    for path in sorted(paths, key=str):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise InputLimitError(f"не прочитан обязательный источник {path}: {error}") from error
        size = len(text.encode("utf-8"))
        if size > MAX_RECORD_BYTES or used + size > MAX_POST_CURSOR_BYTES:
            records.append({
                "source": str(path), "manifested": True, "bytes": size, "chars": len(text),
                "sha256": digest_text(text),
                "reason": "post-cursor input bound; open this durable original addressably",
            })
            continue
        records.append({"source": str(path), "text": text})
        used += size
    return records


def packet(current_thread: tuple[str, dict] | None = None) -> dict:
    frozen_at = datetime.now().astimezone()
    try:
        plan = product_memory.current_plan()
    except product_memory.ContentError as error:
        raise InputLimitError(f"Портфельный план не читается: {error}; модель не вызвана") from error
    else:
        plan_text = product_memory.plan_text(plan)
    config = product_memory.installation().get("threads", {})
    selected = ({current_thread[0]} if current_thread else set(config))
    relevant_products = (set(config.get(current_thread[0], {}).get("products", []))
                         if current_thread else set(product_memory.slugs()))
    reports = {}
    for name in selected:
        reports[name] = (current_thread[1] if current_thread and current_thread[0] == name
                         else thread_state.build(name))
    observation = claude_product_owner.inspect_observation("print")
    if current_thread:
        name, report = current_thread
        plan_path = (product_memory.revisions_dir() / f"{int(plan['revision']):06d}.json"
                     if plan else None)
        # Reuse the current owners' decisions, not an index that forces the
        # model to rediscover an unchanged wait in old task reports.
        value = {
            "contract": {
                "kind": "event-current-state-v3", "plan_available": plan is not None,
                "reading": "Inline current decisions are verbatim. Unchanged waits "
                           "use their observed source hashes; expand by address for "
                           "new facts, unresolved dependencies or an actual action. "
                           "Manifests do not acknowledge reading.",
                "other_sources": {
                    "snapshots": str(product_memory.root() / "products/*/snapshot.md"),
                    "goals": str(product_goal.root() / "<id>.json"),
                    "threads": "python3 scripts/thread_state.py <thread>",
                },
            },
            "portfolio_plan": ({"current": plan_text,
                                **file_reference(None, plan_path)}
                               if plan else plan_text),
            "product_snapshots": {slug: snapshot_view(slug)
                                  for slug in sorted(relevant_products)},
            "thread_states": {name: {**report, "owners_awake": [
                owner for owner in report.get("owners_awake", [])
                if owner.get("pid") != os.getpid()
                and set(owner.get("worktrees") or []) & set(report.get("worktrees") or [])]}},
            "model_budgets": {"codex": codex_budget.latest(),
                              "route": {"engine": observation.route.engine,
                                        "model": observation.route.model,
                                        "reason": observation.route.reason}},
            "active_goals": [event_goal_view(goal) for goal in product_goal.active(name)],
            "post_cursor_records": {
                "source": f"python3 scripts/startup_context.py --thread {name} --records",
                "read_through": plan.get("read_through", plan["accepted_at"]) if plan else None,
                "reading": "Unread originals remain available by this address. "
                           "Current decisions cover unchanged waits; open records "
                           "needed by new event facts. Neither publication nor "
                           "this address advances their boundary.",
            },
        }
        require_size(render(value), MAX_PACKET_CHARS, "startup packet")
        return value
    value = {
        "contract": {
            "kind": "event-current-state-v3" if current_thread else "current-overview-v3",
            "plan_available": plan is not None,
            "rules": "AGENTS.md is already loaded by the model runtime; do not read it twice",
            "historical_detail": (
                "Read event materials and the shared current plan, priorities and pauses. "
                "Expand reading by exact address when a dependency concerns another product, "
                "including a paused product. History is optional unless this event needs it. "
                "A manifest or selective reading never advances read_through. "
                "Inline current decisions are verbatim; open relevant manifested originals."
            ),
            "other_sources": {
                "snapshots": {slug: str(product_memory.snapshot_path(slug))
                              for slug in product_memory.slugs() if slug not in relevant_products},
                "threads": {name: f"python3 scripts/thread_state.py {name}"
                            for name in config if name not in selected},
                "goals": "python3 scripts/product_goal.py list",
            },
        },
        "portfolio_plan": plan_text,
        "product_snapshots": {slug: snapshot_view(slug) for slug in sorted(relevant_products)},
        "thread_states": reports,
        "model_budgets": {
            "codex": codex_budget.latest(),
            "route": {
                "engine": observation.route.engine,
                "model": observation.route.model,
                "reason": observation.route.reason,
                "claude_usage": observation.usage,
                "codex_budget": observation.codex_budget,
            },
        },
        "active_goals": [goal_view(goal) for goal in product_goal.active(
            current_thread[0] if current_thread else None)],
        "post_cursor_records": post_cursor(plan, frozen_at=frozen_at,
                                           products=relevant_products if current_thread else None)
                               if plan else [],
    }
    return bounded_packet(value, current_thread[0] if current_thread else None, plan, frozen_at)


def render(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--thread")
    parser.add_argument("--records", action="store_true")
    parser.add_argument("--after")
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--frozen-at", type=datetime.fromisoformat)
    args = parser.parse_args()
    if args.records:
        if args.after and not args.frozen_at:
            parser.error("continuation requires --frozen-at")
        frozen_at = args.frozen_at or datetime.now().astimezone()
        if frozen_at.tzinfo is None:
            parser.error("--frozen-at requires an explicit timezone")
        config = product_memory.installation().get("threads", {})
        if args.thread and args.thread not in config:
            parser.error("unknown thread")
        products = set(config[args.thread].get("products", [])) if args.thread else None
        value = post_cursor(product_memory.current_plan(), frozen_at=frozen_at, products=products)
        print(render(record_page(value, frozen_at, after=args.after,
                                 manifest_sha256=args.manifest_sha256)))
    else:
        print(render(packet((args.thread, thread_state.build(args.thread)) if args.thread else None)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
