"""Колонки, WIP-лимиты и политики переходов Kanban."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .story_store import parse_acceptance_criteria, parse_timestamp, utc_now

COLUMNS: dict[str, dict[str, Any]] = {
    "inbox": {"title": "Входящие", "wip": None},
    "ready": {"title": "Готово к работе", "wip": 5},
    "implement": {"title": "В работе / Агент", "wip": 2},
    "review": {"title": "Проверка", "wip": 3},
    "done": {"title": "Готово", "wip": None},
}
COLUMN_ORDER = list(COLUMNS)
STALE_DAYS = 14


@dataclass(frozen=True)
class MoveCheck:
    allowed: bool
    requires_confirmation: bool
    violations: list[str]
    current_count: int
    limit: int | None


def column_count(stories: list[dict[str, Any]], column: str) -> int:
    return sum(1 for story in stories if story["frontmatter"].get("column") == column)


def _has_open_blockers(
    story: dict[str, Any], stories: list[dict[str, Any]]
) -> list[str]:
    frontmatter = story["frontmatter"]
    by_id = {item["frontmatter"].get("id"): item for item in stories}
    problems: list[str] = []
    for blocker in frontmatter.get("blocked_by", []):
        blocker_story = by_id.get(blocker)
        if blocker_story is None:
            problems.append(f"блокирующая карточка {blocker} не найдена")
        elif blocker_story["frontmatter"].get("column") != "done":
            problems.append(
                f"блокирующая карточка {blocker} находится в «{blocker_story['frontmatter'].get('column')}»"
            )
    return problems


def check_move(
    story: dict[str, Any],
    target_column: str,
    stories: list[dict[str, Any]],
    confirm_wip: bool = False,
) -> MoveCheck:
    frontmatter = story["frontmatter"]
    source_column = frontmatter.get("column")
    if target_column not in COLUMNS:
        return MoveCheck(False, False, [f"Неизвестная колонка «{target_column}»"], 0, None)
    current_count = column_count(stories, target_column)
    limit = COLUMNS[target_column]["wip"]

    if source_column == target_column:
        return MoveCheck(True, False, [], current_count, limit)

    violations: list[str] = []
    requires_confirmation = False
    if target_column == "implement":
        criteria = [
            item["text"].strip()
            for item in parse_acceptance_criteria(story["body"])
            if item["text"].strip()
        ]
        if not criteria:
            violations.append("Для перехода в implement нужен хотя бы один критерий приёмки.")
        violations.extend(
            f"Definition of Ready: {problem}" for problem in _has_open_blockers(story, stories)
        )

    if limit is not None and current_count >= limit and not confirm_wip:
        requires_confirmation = True
        violations.append(
            f"WIP-лимит колонки «{COLUMNS[target_column]['title']}» уже исчерпан "
            f"({current_count}/{limit}). Требуется явное подтверждение."
        )

    return MoveCheck(
        allowed=not requires_confirmation and not violations,
        requires_confirmation=requires_confirmation,
        violations=violations,
        current_count=current_count,
        limit=limit,
    )


def append_transition_journal(body: str, source: str, target: str, timestamp: str | None = None) -> str:
    moment = timestamp or utc_now()
    entry = f"- {moment} — переведена из `{source}` в `{target}`"
    heading = re.search(r"(?im)^##\s+Журнал переходов\s*$", body)
    if heading:
        return body.rstrip() + "\n" + entry + "\n"
    return body.rstrip() + "\n\n## Журнал переходов\n" + entry + "\n"


def apply_move(
    story: dict[str, Any],
    target_column: str,
    stories: list[dict[str, Any]],
    confirm_wip: bool = False,
) -> tuple[dict[str, Any], MoveCheck]:
    """Возвращает обновлённую карточку, не записывая её на диск."""

    check = check_move(story, target_column, stories, confirm_wip)
    if not check.allowed:
        return story, check

    source_column = story["frontmatter"]["column"]
    if source_column == target_column:
        return story, check

    now = utc_now()
    frontmatter = dict(story["frontmatter"])
    frontmatter["column"] = target_column
    frontmatter["updated_at"] = now
    if target_column == "implement" and not frontmatter.get("started_at"):
        frontmatter["started_at"] = now
    frontmatter["completed_at"] = now if target_column == "done" else None
    body = append_transition_journal(story["body"], source_column, target_column, now)
    return {"frontmatter": frontmatter, "body": body, "path": story["path"]}, check


def is_stale(frontmatter: dict[str, Any], now: datetime | None = None) -> bool:
    moment = now or datetime.now(timezone.utc)
    updated = parse_timestamp(frontmatter.get("updated_at"), "updated_at")
    return (moment - updated).total_seconds() > STALE_DAYS * 24 * 3600


def calculate_metrics(frontmatter: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    moment = now or datetime.now(timezone.utc)
    created = parse_timestamp(frontmatter.get("created_at"), "created_at")
    started = (
        parse_timestamp(frontmatter.get("started_at"), "started_at")
        if frontmatter.get("started_at")
        else None
    )
    completed = (
        parse_timestamp(frontmatter.get("completed_at"), "completed_at")
        if frontmatter.get("completed_at")
        else None
    )
    day = 24 * 3600
    metrics: dict[str, Any] = {
        "lead_time_days": round((completed - created).total_seconds() / day, 2) if completed else None,
        "cycle_time_days": round((completed - started).total_seconds() / day, 2)
        if completed and started
        else None,
        "active_cycle_days": round((moment - started).total_seconds() / day, 2)
        if started and not completed
        else None,
    }
    return metrics
