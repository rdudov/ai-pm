#!/usr/bin/env python3
"""Доставить модели продакта один текст о стиле — не держать его здесь.

Сам текст лежит в навыке `.agents/skills/writing-to-owner/SKILL.md`: его же
открывают координаторы и исполнители, которые пишут владельцу, а строка в
Python до них не доходила. Второго текста о стиле нет ни здесь, ни в
`AGENTS.md`, ни в контрактах письма и оперативки.

Модели продакта текст отдаёт один вход, `claude_product_owner`: Codex получает
его developer-сообщением (`-c developer_instructions=…`) и в консоли, и в
каждом фоновом ходе, Claude — системной вставкой. Так он доходит и до ответов,
промпт которых собирает почтовая дверь соседнего репозитория.

До 21.12.2026 здесь стояли сами правила, а копии жили в `AGENTS.md`,
`thread_tick.verdict_block()`, `daily_standup.prompt()` и справочнике — пять
мест, которые спорили друг с другом. Прежние редакции — в Git.
"""

from __future__ import annotations

from pathlib import Path

STYLE = (Path(__file__).resolve().parents[1]
         / ".agents" / "skills" / "writing-to-owner" / "SKILL.md")


def text() -> str:
    """Текст навыка без шапки навыка: шапка нужна каталогу навыков, не модели."""
    body = STYLE.read_text(encoding="utf-8")
    if body.startswith("---\n"):
        body = body.split("\n---\n", 1)[1]
    return body.strip()
