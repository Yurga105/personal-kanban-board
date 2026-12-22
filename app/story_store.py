"""Чтение и атомарная запись Kanban-карточек в Markdown."""

from __future__ import annotations

import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .config import Project, ensure_story_directories

STORY_ID_RE = re.compile(r"^US-(\d{3,})$")
FRONTMATTER_RE = re.compile(
    r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)(.*)\Z",
    re.DOTALL,
)

ALLOWED_TYPES = {"feature", "bug", "chore", "spike", "idea"}
ALLOWED_PRIORITIES = {"low", "medium", "high", "critical"}
ALLOWED_ASSIGNEES = {"human", "agent"}
ALLOWED_ESTIMATES = {"XS", "S", "M", "L"}
ALLOWED_AGENT_STATUSES = {"idle", "running", "succeeded", "failed"}
ALLOWED_COLUMNS = {"inbox", "ready", "implement", "review", "done"}

DEFAULT_METADATA: dict[str, Any] = {
    "id": None,
    "project": None,
    "title": "",
    "type": "feature",
    "priority": "medium",
    "column": "inbox",
    "assignee": "human",
    "estimate_size": "M",
    "tags": [],
    "branch": "",
    "blocked_by": [],
    "agent_status": "idle",
    "created_at": None,
    "updated_at": None,
    "started_at": None,
    "completed_at": None,
}

EDITABLE_FIELDS = {
    "title",
    "type",
    "priority",
    "assignee",
    "estimate_size",
    "tags",
    "branch",
    "blocked_by",
}


class StoryError(Exception):
    """Базовая ошибка хранилища карточек."""


class StoryNotFound(StoryError):
    """Файл карточки не найден."""


class StoryValidationError(StoryError):
    """Frontmatter или тело карточки не соответствуют формату."""


_project_locks: dict[str, threading.RLock] = {}
_story_locks: dict[tuple[str, str], threading.RLock] = {}
_locks_guard = threading.Lock()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_timestamp(value: Any, field: str = "дата") -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise StoryValidationError(f"{field}: некорректная ISO-дата «{text}»") from exc
    else:
        raise StoryValidationError(f"{field}: ожидается ISO-дата")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _project_lock(project_id: str) -> threading.RLock:
    with _locks_guard:
        return _project_locks.setdefault(project_id, threading.RLock())


def _story_lock(project_id: str, story_id: str) -> threading.RLock:
    key = (project_id, story_id)
    with _locks_guard:
        return _story_locks.setdefault(key, threading.RLock())


def story_path(project: Project, story_id: str) -> Path:
    if not STORY_ID_RE.fullmatch(story_id):
        raise StoryValidationError(f"Некорректный ID карточки: {story_id!r}")
    return project.story_dir / f"{story_id}.md"


def split_markdown(text: str) -> tuple[dict[str, Any], str]:
    match = FRONTMATTER_RE.match(text)
    if not match:
        raise StoryValidationError("Файл должен начинаться с YAML frontmatter в формате --- ... ---")
    try:
        frontmatter = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise StoryValidationError(f"Битый YAML frontmatter: {exc}") from exc
    if frontmatter is None:
        frontmatter = {}
    if not isinstance(frontmatter, dict):
        raise StoryValidationError("YAML frontmatter должен содержать объект")
    return dict(frontmatter), match.group(2).lstrip("\r\n")


def _string_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise StoryValidationError(f"{field}: ожидается список строк")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise StoryValidationError(f"{field}: все элементы должны быть строками")
        stripped = item.strip()
        if stripped and stripped not in result:
            result.append(stripped)
    return result


def _enum(value: Any, allowed: set[str], field: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        allowed_text = ", ".join(sorted(allowed))
        raise StoryValidationError(f"{field}: допустимые значения — {allowed_text}")
    return value


def normalize_metadata(metadata: dict[str, Any], fallback_id: str, project: Project) -> dict[str, Any]:
    result = dict(DEFAULT_METADATA)
    result.update(metadata)
    result["id"] = result.get("id") or fallback_id
    if result["id"] != fallback_id:
        raise StoryValidationError(f"Frontmatter id «{result['id']}» не совпадает с именем файла «{fallback_id}»")
    if not STORY_ID_RE.fullmatch(str(result["id"])):
        raise StoryValidationError(f"Некорректный id: {result['id']!r}")
    result["project"] = result.get("project") or project.id
    if result["project"] != project.id:
        raise StoryValidationError(
            f"Frontmatter project «{result['project']}» не совпадает с проектом «{project.id}»"
        )
    title = result.get("title")
    if not isinstance(title, str) or not title.strip():
        raise StoryValidationError("title: ожидается непустая строка")
    result["title"] = title.strip()

    result["type"] = _enum(result.get("type"), ALLOWED_TYPES, "type")
    result["priority"] = _enum(result.get("priority"), ALLOWED_PRIORITIES, "priority")
    result["column"] = _enum(result.get("column"), ALLOWED_COLUMNS, "column")
    result["assignee"] = _enum(result.get("assignee"), ALLOWED_ASSIGNEES, "assignee")
    result["estimate_size"] = _enum(result.get("estimate_size"), ALLOWED_ESTIMATES, "estimate_size")
    result["agent_status"] = _enum(result.get("agent_status"), ALLOWED_AGENT_STATUSES, "agent_status")
    result["tags"] = _string_list(result.get("tags"), "tags")
    result["blocked_by"] = _string_list(result.get("blocked_by"), "blocked_by")
    branch = result.get("branch", "")
    if branch is None:
        branch = ""
    if not isinstance(branch, str):
        raise StoryValidationError("branch: ожидается строка")
    result["branch"] = branch.strip()

    for field in ("created_at", "updated_at"):
        if result[field] is None:
            raise StoryValidationError(f"{field}: обязательная ISO-дата")
        parsed = parse_timestamp(result[field], field)
        result[field] = parsed.isoformat(timespec="seconds").replace("+00:00", "Z")
    for field in ("started_at", "completed_at"):
        if result[field] is not None:
            parsed = parse_timestamp(result[field], field)
            result[field] = parsed.isoformat(timespec="seconds").replace("+00:00", "Z")
    return result


def serialize_story(frontmatter: dict[str, Any], body: str) -> str:
    yaml_text = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False).strip()
    normalized_body = body.rstrip() + "\n"
    return f"---\n{yaml_text}\n---\n\n{normalized_body}"


def write_story_atomic(path: Path, frontmatter: dict[str, Any], body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = serialize_story(frontmatter, body)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass


def load_story(project: Project, story_id: str) -> dict[str, Any]:
    path = story_path(project, story_id)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise StoryNotFound(f"Карточка {story_id} не найдена в проекте {project.id}") from exc
    frontmatter, body = split_markdown(text)
    normalized = normalize_metadata(frontmatter, story_id, project)
    return {"frontmatter": normalized, "body": body, "path": path}


def parse_acceptance_criteria(body: str) -> list[dict[str, Any]]:
    heading = re.search(
        r"(?im)^##\s+Критерии приёмки(?:\s*\([^)]*\))?\s*$", body
    )
    if not heading:
        return []
    section = body[heading.end() :]
    next_heading = re.search(r"(?m)^##\s+", section)
    if next_heading:
        section = section[: next_heading.start()]
    items = []
    for match in re.finditer(r"(?m)^\s*-\s+\[([ xX])\]\s+(.+?)\s*$", section):
        items.append({"text": match.group(2), "done": match.group(1).lower() == "x"})
    return items


def criteria_progress(body: str) -> dict[str, int]:
    items = parse_acceptance_criteria(body)
    done = sum(1 for item in items if item["done"])
    return {"done": done, "total": len(items)}


def list_stories(project: Project) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Читает корректные карточки и отдельно возвращает ошибки повреждённых файлов."""

    ensure_story_directories(project)
    stories: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    with _project_lock(project.id):
        for path in sorted(project.story_dir.glob("*.md")):
            story_id = path.stem
            try:
                stories.append(load_story(project, story_id))
            except StoryError as exc:
                errors.append({"file": str(path), "message": str(exc)})
    return stories, errors


def _apply_editable_fields(
    frontmatter: dict[str, Any], fields: dict[str, Any], story_id: str
) -> dict[str, Any]:
    if not isinstance(fields, dict):
        raise StoryValidationError("fields: ожидается объект")
    unknown = sorted(set(fields) - EDITABLE_FIELDS)
    if unknown:
        raise StoryValidationError(f"Нельзя изменить поля: {', '.join(unknown)}")

    result = dict(frontmatter)
    if "title" in fields:
        title = fields["title"]
        if not isinstance(title, str) or not title.strip():
            raise StoryValidationError("title: ожидается непустая строка")
        result["title"] = title.strip()
    for field, allowed in (
        ("type", ALLOWED_TYPES),
        ("priority", ALLOWED_PRIORITIES),
        ("assignee", ALLOWED_ASSIGNEES),
        ("estimate_size", ALLOWED_ESTIMATES),
    ):
        if field in fields:
            result[field] = _enum(fields[field], allowed, field)
    if "tags" in fields:
        result["tags"] = _string_list(fields["tags"], "tags")
    if "blocked_by" in fields:
        blockers = _string_list(fields["blocked_by"], "blocked_by")
        if story_id in blockers:
            raise StoryValidationError("blocked_by: карточка не может блокировать сама себя")
        for blocker in blockers:
            if not STORY_ID_RE.fullmatch(blocker):
                raise StoryValidationError(f"blocked_by: некорректный ID «{blocker}»")
        result["blocked_by"] = blockers
    if "branch" in fields:
        branch = fields["branch"]
        if branch is None:
            branch = ""
        if not isinstance(branch, str):
            raise StoryValidationError("branch: ожидается строка")
        result["branch"] = branch.strip()
    return result


def _next_story_id(project: Project) -> str:
    maximum = 0
    for path in project.story_dir.glob("US-*.md"):
        match = STORY_ID_RE.fullmatch(path.stem)
        if match:
            maximum = max(maximum, int(match.group(1)))
    return f"US-{maximum + 1:03d}"


def _initial_body(title: str, context: str, acceptance: list[str] | None) -> str:
    criteria = acceptance if acceptance else ["Заполнить проверяемый результат."]
    criteria_text = "\n".join(f"- [ ] {item.strip()}" for item in criteria if item.strip())
    if not criteria_text:
        criteria_text = "- [ ] Заполнить проверяемый результат."
    story_context = context.strip() or f"Как пользователь, я хочу «{title}», чтобы ..."
    now = utc_now()
    return (
        "## Контекст / User Story\n"
        f"{story_context}\n\n"
        "## Критерии приёмки (Definition of Done)\n"
        f"{criteria_text}\n\n"
        "## Технические заметки и ссылки\n"
        "- Затрагиваемые файлы / модули: ...\n"
        "- Ограничения / edge-cases: ...\n\n"
        "## Журнал переходов\n"
        f"- {now} — создана в `inbox`\n"
    )


def create_story(
    project: Project,
    title: str,
    fields: dict[str, Any] | None = None,
    body: str | None = None,
    context: str = "",
    acceptance_criteria: list[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(title, str) or not title.strip():
        raise StoryValidationError("title: ожидается непустая строка")
    ensure_story_directories(project)
    with _project_lock(project.id):
        story_id = _next_story_id(project)
        now = utc_now()
        frontmatter = dict(DEFAULT_METADATA)
        frontmatter.update(
            {
                "id": story_id,
                "project": project.id,
                "title": title.strip(),
                "created_at": now,
                "updated_at": now,
            }
        )
        frontmatter = _apply_editable_fields(frontmatter, fields or {}, story_id)
        path = story_path(project, story_id)
        final_body = body if body is not None else _initial_body(title, context, acceptance_criteria)
        write_story_atomic(path, frontmatter, final_body)
    return load_story(project, story_id)


def update_story(
    project: Project,
    story_id: str,
    fields: dict[str, Any] | None = None,
    body: str | None = None,
) -> dict[str, Any]:
    with _story_lock(project.id, story_id):
        story = load_story(project, story_id)
        frontmatter = _apply_editable_fields(story["frontmatter"], fields or {}, story_id)
        frontmatter["updated_at"] = utc_now()
        final_body = story["body"] if body is None else body
        write_story_atomic(story["path"], frontmatter, final_body)
    return load_story(project, story_id)


def set_agent_status(project: Project, story_id: str, status: str) -> dict[str, Any]:
    with _story_lock(project.id, story_id):
        story = load_story(project, story_id)
        frontmatter = story["frontmatter"]
        frontmatter["agent_status"] = _enum(status, ALLOWED_AGENT_STATUSES, "agent_status")
        frontmatter["updated_at"] = utc_now()
        write_story_atomic(story["path"], frontmatter, story["body"])
    return load_story(project, story_id)
