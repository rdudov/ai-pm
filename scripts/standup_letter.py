"""Lay out one composed standup as the owner reads it: the letter and its attachment.

Every decision here was already made by the model (direction, priority, state,
attention, the sentence for each work) and checked by `daily_standup`; this
module only orders, counts and escapes. The letter is short: what needs the
owner, what the product decided itself, each direction with its state and the
works worth attention, deviations and the backlog cleanup. Every work the day
moved goes to the attachment, one tab per direction.
"""
from __future__ import annotations

from datetime import datetime
from html import escape

# Worst first: the order directions take in the letter and the order of the tally.
STATES = {
    "broken": ("сломано", "#b3261e"),
    "waiting_owner": ("ждёт вас", "#9a6700"),
    "stalled": ("стоит", "#6b6b6b"),
    "in_progress": ("идёт", "#1f5fae"),
    "done": ("сделано", "#2e7d32"),
}
PRIORITIES = {"asked": ("★", "вы просили"), "breakage": ("⚠", "поломка"), "other": ("·", "остальное")}
ORIGINS = {"owner_request": "из вашей просьбы", "product_breakage": "поломка, найденная продактом",
           "product_proposal": "предложение продакта", "followup": "хвост прежней задачи",
           "unknown": "происхождение не установлено"}
STATUS_MARKS = {"получилось": "✓", "частично": "◐", "перенесено": "→"}
UNDATED_MARK = "(время не подтверждено)"
LEGEND = "★ вы просили · ⚠ поломка · · остальное"


def ends_sentence(text: str) -> str:
    """A phrase with one closing mark: its own, if it has one, else a full stop."""
    text = text.strip()
    return text if not text or text.endswith((".", "!", "?", "…", ":")) else text + "."


def takeaway(result: dict) -> str:
    """A result whose time no window can confirm is reported once, marked."""
    return f"{result['takeaway']} {UNDATED_MARK}" if "undated" in result else result["takeaway"]


def deadline_passed(row: dict, at: datetime | None) -> bool:
    return bool(at is not None and row.get("due_at") and datetime.fromisoformat(row["due_at"]) <= at)


def deadline_text(row: dict, at: datetime | None) -> str:
    deadline = row.get("deadline") or ""
    return f"{deadline} (срок прошёл)" if deadline_passed(row, at) else deadline


def row_facts(data: dict, row: dict, *, at: datetime | None = None) -> list[str]:
    """What came of yesterday's promise, what was done beyond it, what is next.

    These are the reconciled facts behind the row's sentence; the attachment
    shows them under each work.
    """
    outcomes = {item["id"]: item for item in data["outcomes"]}
    results = {result["id"]: result for assessment in data.get("activity_assessments", [])
               for result in assessment.get("results", [])}
    matched = set(row.get("outcome_in_results", {}).values())
    visible = [key for key in row.get("result_ids", []) if "stage_of" not in results[key]]
    planned = [takeaway(results[key]) for key in visible if key in matched]
    extra = [takeaway(results[key]) for key in visible if key not in matched]
    planned += [
        f"{STATUS_MARKS[outcomes[key]['status']]} {outcomes[key]['detail']}"
        + (f"; {deadline_text(outcomes[key], None if data.get('quiet') else at)}; {outcomes[key]['approach']}"
           if outcomes[key]["status"] == "перенесено" else "")
        for key in row["outcome_ids"] if key not in row.get("outcome_in_results", {})]
    plans = [data["plans"][index] for index in row["plan_indexes"]]
    return ["; ".join(planned), "; ".join(extra),
            "; ".join(f"{p['action']} → {p['result']}" for p in plans),
            "; ".join(deadline_text(p, at) for p in plans)]


FACT_LABELS = ("Из плана", "Сверх плана", "Назначенный шаг → результат", "Срок")


def removed_rows(data: dict) -> list[str]:
    return [f"✗ {row.get('label', row['id'])}: {row['detail']}"
            for row in data["outcomes"] if row["status"] == "снято"] + data.get("removed", [])


def progress_text(progress: dict | None) -> str:
    return f"{progress['done']} из {progress['total']} {progress['counts']}" if progress else ""


def titles(data: dict) -> dict[str, str]:
    """Direction titles as `daily_standup.place_directions` stored them, in the stored order.

    A composition laid out before placement (a test, a saved edition) names
    only its new directions; any other key stands for itself.
    """
    if "direction_titles" in data:
        return data["direction_titles"]
    result = {row["key"]: row["title"] for row in data.get("new_directions", [])}
    for direction in data["directions"]:
        result.setdefault(direction["key"], direction["key"])
    return result


def by_direction(data: dict) -> list[tuple[dict, list[tuple[int, dict]]]]:
    """Directions that moved, worst state first, each with its rows by priority."""
    order = list(titles(data))
    rows: dict[str, list[tuple[int, dict]]] = {}
    for index, row in enumerate(data["rows"]):
        rows.setdefault(row["direction"], []).append((index, row))
    ranked = sorted(data["directions"], key=lambda d: (list(STATES).index(d["state"]), order.index(d["key"])))
    priority = list(PRIORITIES)
    return [(d, sorted(rows[d["key"]], key=lambda pair: priority.index(pair[1]["priority"])))
            for d in ranked]


def tally(rows: list[tuple[int, dict]]) -> str:
    counts = {state: sum(row["state"] == state for _, row in rows) for state in STATES}
    return ", ".join(f"{STATES[state][0]} {count}" for state, count in counts.items() if count)


def told_as_deviation(data: dict) -> set[int]:
    return {index for deviation in data["deviations"] for index in deviation.get("rows", [])}


def in_letter(row: dict) -> bool:
    """A work the letter names by its sentence: open, and asked, a breakage or worth attention."""
    return row["state"] != "done" and (row["priority"] != "other" or row["attention"])


class _Out:
    """The plain part and the HTML part, built from the same calls."""

    def __init__(self):
        self.plain: list[str] = []
        self.html: list[str] = []

    def head(self, text: str):
        self.plain += ["", text] if self.plain else [text]
        self.html.append(f"<h2>{escape(text)}</h2>")

    def para(self, text: str, cls: str = ""):
        self.plain.append(text)
        self.html.append(f"<p{f' class={cls}' if cls else ''}>{escape(text)}</p>")

    def items(self, lines: list[str], numbered: bool = False):
        self.plain += [f"{i}. {x}" if numbered else f"- {x}" for i, x in enumerate(lines, 1)]
        tag = "ol" if numbered else "ul"
        self.html.append(f"<{tag}>" + "".join(f"<li>{escape(x)}</li>" for x in lines) + f"</{tag}>")


def closed_line(row: dict) -> str:
    return f"{row['what'].strip().rstrip('.')} — {ends_sentence(row['why'])}"


def ask_line(row: dict) -> str:
    return f"{row['what'].strip().rstrip('.')}: {ends_sentence(row['question'])}"


def question_line(question: dict) -> str:
    return (f"{ends_sentence(question['question'])} Рекомендую: {ends_sentence(question['recommendation'])}"
            f" Цена: {ends_sentence(question['tradeoff'])}")


def cleanup_sections(data: dict) -> dict:
    items = data["cleanup"]
    review = data.get("cleanup_review")
    if review is None:  # Archived compositions have only the original wording.
        return {"closed": [(closed_line(x), x.get("product")) for x in items["closed"]],
                "ask": [(ask_line(x), x.get("product")) for x in items["ask"]],
                "resolved": [],
                "contradictions": [(ends_sentence(x["what"]), x) for x in items["contradictions"]]}
    sections = {"closed": [(ends_sentence(update["text"]), row.get("product"))
                            for row, update in zip(items["closed"], review["closed"], strict=True)],
                "ask": [], "resolved": [],
                "contradictions": [(ends_sentence(update["text"]), row)
                                    for row, update in zip(items["contradictions"], review["contradictions"], strict=True)]}
    for row, update in zip(items["ask"], review["ask"], strict=True):
        key = "resolved" if update["resolved"] else "ask"
        sections[key].append((ends_sentence(update["text"]), row.get("product")))
    return sections


def cleanup_time(data: dict) -> str:
    if data.get("cleanup_at"):
        return f"Последняя уборка — {datetime.fromisoformat(data['cleanup_at']):%d.%m.%Y в %H:%M} МСК."
    return ""


def overdue_promises(data: dict, at: datetime | None) -> list[str]:
    plans = [f"{row['product']} — {row['deadline']}" for row in data["plans"] if deadline_passed(row, at)]
    if not data.get("quiet"):
        plans += [f"{row.get('label', row['id'])} — {row['deadline']}"
                  for row in data.get("outcomes", []) if row["status"] == "перенесено" and deadline_passed(row, at)]
    return plans


def letter(data: dict, *, at: datetime | None = None) -> _Out:
    out = _Out()
    overdue = overdue_promises(data, at)
    if data.get("quiet"):
        out.para(f"Без изменений. В работе {len(data['plans'])}, вопросов нет.")
        if data["deviations"]:
            out.head("Отклонения")
            out.items([x["text"] for x in data["deviations"]])
        if overdue:
            out.head("Сроки прошли к отправке")
            out.items(overdue)
        return out
    needs = [question_line(q) for q in data["questions"]] + [
        f"Действие: {ends_sentence(x['text'])}" for x in data["actions"]]
    if needs:
        out.head("Нужно от вас")
        out.items(needs, numbered=True)
    if data["decided"]:
        out.head("Решил сам")
        out.items([ends_sentence(x["text"]) for x in data["decided"]])
    if data.get("gap_line"):
        out.para(data["gap_line"], "gap")
    told = told_as_deviation(data)
    groups = by_direction(data)
    if groups:
        out.head("По направлениям")
    for direction, rows in groups:
        title = titles(data)[direction["key"]]
        label = STATES[direction["state"]][0]
        progress = progress_text(direction.get("progress"))
        heading = f"{title} — {label}" + (f" · {progress}" if progress else "") + f". За сутки: {tally(rows)}."
        out.plain += ["", heading, ends_sentence(direction["status"])]
        out.html.append(f"<h3>{escape(heading)}</h3><p>{escape(ends_sentence(direction['status']))}</p>")
        shown = [(i, row) for i, row in rows if in_letter(row) and i not in told]
        if shown:
            out.items([f"{PRIORITIES[row['priority']][0]} {row['line']}"
                       + (f" ({progress_text(row['progress'])})" if row.get("progress") else "")
                       + f" [{STATES[row['state']][0]}]" for _, row in shown])
    if data["deviations"]:
        out.head("Отклонения")
        out.items([x["text"] for x in data["deviations"]])
    if overdue:
        out.head("Сроки прошли к отправке")
        out.items(overdue)
    if any(data["cleanup"].values()):
        cleanup = cleanup_sections(data)
        out.head("Уборка бэклога")
        if when := cleanup_time(data):
            out.para(when)
        for key, title in (("closed", "Закрыл сам"), ("ask", "Нужен ваш ответ"),
                           ("resolved", "Вопрос решён")):
            if cleanup[key]:
                out.para(f"{title} ({len(cleanup[key])})")
                out.items([text for text, _ in cleanup[key]])
        if cleanup["contradictions"]:
            new = sum(not row["already_recorded"] for _, row in cleanup["contradictions"])
            out.para(f"Противоречий при уборке {len(cleanup['contradictions'])}, из них новых {new}."
                     " Подробно — вкладка «Уборка бэклога» во вложении.")
    footer = []
    if data.get("idle_directions"):
        footer.append("Без движения за сутки: " + ", ".join(data["idle_directions"]) + ".")
    if data["rows"]:
        footer += [f"Все работы суток ({len(data['rows'])}) по направлениям — во вложении.", LEGEND]
    if footer:
        out.plain.append("")
        for line in footer:
            out.para(line, "muted")
    return out


def render_plain(data: dict, *, at: datetime | None = None) -> str:
    return "\n".join(letter(data, at=at).plain).strip("\n")


BODY_CSS = ("body{margin:0;color:#202124;font:16px/1.45 Arial,sans-serif}"
            ".card{max-width:760px;margin:auto;padding:16px;overflow-wrap:anywhere}"
            "h1{font-size:22px;margin:0 0 8px}h2{font-size:18px;margin:22px 0 6px}"
            "h3{font-size:16px;margin:16px 0 2px}p{margin:4px 0}li{margin:5px 0}"
            "ul,ol{padding-left:22px;margin:6px 0}.muted,.gap{color:#5f6368;font-size:14px}"
            "@media(max-width:520px){.card{padding:10px}}")


def render_html(data: dict, *, at: datetime | None = None) -> str:
    return ("<!doctype html><html lang=ru><head><meta charset=utf-8>"
            '<meta name=viewport content="width=device-width, initial-scale=1">'
            f"<style>{BODY_CSS}</style></head><body><main class=card><h1>Оперативка</h1>"
            + "".join(letter(data, at=at).html) + "</main></body></html>")


# ---------------------------------------------------------------------------
# The attachment: every work of the day, one tab per direction
# ---------------------------------------------------------------------------

# Flat and plain, as the owner asked on 22.12.2026: small corners, no shadows,
# one quiet background; the state reads from a thin stripe and its word.
ATTACHMENT_CSS = """
*{box-sizing:border-box}body{margin:0;font:15px/1.45 -apple-system,Segoe UI,Roboto,Arial,sans-serif;color:#1f1f1f;background:#fafafa}
header{padding:12px 14px 6px}h1{font-size:18px;margin:0 0 4px}.sub{color:#5f6368;font-size:13px}
.tabs>input{position:absolute;opacity:0;pointer-events:none}
.bar{display:flex;flex-wrap:nowrap;overflow-x:auto;gap:4px;padding:6px 14px;position:sticky;top:0;background:#fafafa;z-index:2;border-bottom:1px solid #dadada;-webkit-overflow-scrolling:touch}
.bar label{flex:0 0 auto;white-space:nowrap;padding:5px 10px;border:1px solid #cfcfcf;border-radius:3px;background:#fff;cursor:pointer;font-size:14px}
.bar label .n{color:#5f6368;font-size:12px;margin-left:4px}
.panel{display:none;padding:10px 14px 24px;max-width:900px}
.item{background:#fff;border:1px solid #e2e2e2;border-left:4px solid #999;border-radius:3px;padding:8px 12px;margin:0 0 8px}
.item h3{font-size:15px;margin:0 0 2px}.item p{margin:3px 0}
.state{font-size:13px;font-weight:bold}.meta{font-size:13px;color:#5f6368}
dl{margin:4px 0;font-size:13px}dt{color:#5f6368;margin-top:3px}dd{margin:0}
h2{font-size:16px;margin:16px 0 6px}ul{padding-left:20px;margin:4px 0}li{margin:4px 0}
"""


def _state(state: str) -> str:
    label, colour = STATES[state]
    return f"<span class=state style='color:{colour}'>{label}</span>"


def _item(data: dict, row: dict, at: datetime | None) -> str:
    mark, priority = PRIORITIES[row["priority"]]
    origin = row["origin"]
    origin_text = ORIGINS[origin["kind"]] + ("" if origin["recorded"] else " — по входам задачи, не записано")
    facts = "".join(f"<dt>{label}</dt><dd>{escape(value)}</dd>"
                    for label, value in zip(FACT_LABELS, row_facts(data, row, at=at)) if value)
    progress = progress_text(row.get("progress"))
    return (f"<div class=item style='border-left-color:{STATES[row['state']][1]}'>"
            f"<h3>{mark} {escape(row['work'])}</h3><div>{_state(row['state'])}"
            f"<span class=meta> · {priority}{' · ' + escape(progress) if progress else ''}</span></div>"
            f"<p>{escape(row['line'])}</p>" + (f"<dl>{facts}</dl>" if facts else "")
            + f"<p class=meta>{escape(origin_text)}</p></div>")


def render_attachment(data: dict, day: str, *, at: datetime | None = None) -> str:
    groups = by_direction(data)
    tabs = [("overview", "Обзор", None)] + [
        (f"d{n}", titles(data)[d["key"]], len(rows)) for n, (d, rows) in enumerate(groups)]
    cleanup = data["cleanup"]
    if any(cleanup.values()):
        tabs.append(("cleanup", "Уборка бэклога", None))
    css = ATTACHMENT_CSS + "".join(
        f"#t-{k}:checked~.bar label[for=t-{k}]{{background:#1f1f1f;color:#fff;border-color:#1f1f1f}}"
        f"#t-{k}:checked~.bar label[for=t-{k}] .n{{color:#ddd}}#t-{k}:checked~#p-{k}{{display:block}}"
        for k, _, _ in tabs)
    out = ["<!doctype html><html lang=ru><head><meta charset=utf-8>"
           "<meta name=viewport content='width=device-width,initial-scale=1'>"
           f"<title>Оперативка {escape(day)} — все работы суток</title><style>{css}</style></head><body>",
           f"<header><h1>Оперативка {escape(day)}: все работы суток</h1>"
           f"<div class=sub>{escape(data.get('window_text', ''))} Работ с движением: {len(data['rows'])}. "
           f"{LEGEND}</div></header><div class=tabs>"]
    out += [f"<input type=radio name=tab id=t-{k}{' checked' if n == 0 else ''}>" for n, (k, _, _) in enumerate(tabs)]
    out.append("<nav class=bar>" + "".join(
        f"<label for=t-{k}>{escape(title)}{f'<span class=n>{count}</span>' if count else ''}</label>"
        for k, title, count in tabs) + "</nav>")
    overview = []
    for direction, rows in groups:
        title = titles(data)[direction["key"]]
        progress = progress_text(direction.get("progress"))
        overview.append(
            f"<div class=item style='border-left-color:{STATES[direction['state']][1]}'><h3>{escape(title)}</h3>"
            f"<div>{_state(direction['state'])}<span class=meta> · за сутки: {escape(tally(rows))}"
            f"{' · ' + escape(progress) if progress else ''}</span></div>"
            f"<p>{escape(direction['status'])}</p></div>")
    if data.get("idle_directions"):
        overview.append(f"<p class=meta>Без движения за сутки: {escape(', '.join(data['idle_directions']))}.</p>")
    if removed := removed_rows(data):
        overview.append("<h2>Снято</h2><ul>" + "".join(f"<li>{escape(x)}</li>" for x in removed) + "</ul>")
    out.append("<section class=panel id=p-overview>" + "".join(overview) + "</section>")
    for n, (_, rows) in enumerate(groups):
        out.append(f"<section class=panel id=p-d{n}>" + "".join(_item(data, row, at) for _, row in rows) + "</section>")
    if any(cleanup.values()):
        sections = cleanup_sections(data)
        when = cleanup_time(data)
        parts = [f"<p>{escape(when)}</p>"] if when else []
        contradictions = [(text + ("" if row["already_recorded"] else " Новое при уборке."),
                           row.get("product")) for text, row in sections["contradictions"]]
        for title, values in (("Закрыл сам", sections["closed"]), ("Нужен ваш ответ", sections["ask"]),
                              ("Вопрос решён", sections["resolved"]), ("Противоречия", contradictions)):
            if values:
                parts.append(f"<h2>{title} ({len(values)})</h2><ul>"
                             + "".join(f"<li>{escape(text)}"
                                       + (f" <span class=meta>{escape(product)}</span>" if product else "")
                                       + "</li>" for text, product in values) + "</ul>")
        out.append("<section class=panel id=p-cleanup>" + "".join(parts) + "</section>")
    out.append("</div></body></html>")
    return "".join(out)
