"""FastAPI-приложение локальной Kanban-доски."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agent_runner import AgentRunError, start_agent
from .config import BASE_DIR, ConfigError, Project, ProjectUnavailable, get_project, load_projects
from .kanban_rules import (
    COLUMNS,
    COLUMN_ORDER,
    apply_move,
    calculate_metrics,
    column_count,
    is_stale,
)
from .story_store import (
    StoryError,
    StoryNotFound,
    StoryValidationError,
    criteria_progress,
    list_stories,
    load_story,
    parse_acceptance_criteria,
    parse_timestamp,
    story_path,
    create_story,
    update_story,
    write_story_atomic,
)

STATIC_DIR = BASE_DIR / "static"
app = FastAPI(title="Локальная Kanban-доска AI-агентов", docs_url="/api/docs", openapi_url="/api/openapi.json")


class APIError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


@app.exception_handler(APIError)
async def api_error_handler(_: Request, exc: APIError) -> JSONResponse:
    return error_response(exc.status_code, exc.code, exc.message, exc.details)


@app.exception_handler(ConfigError)
async def config_error_handler(_: Request, exc: ConfigError) -> JSONResponse:
    status = 503 if isinstance(exc, ProjectUnavailable) else 500
    code = "project_unavailable" if isinstance(exc, ProjectUnavailable) else "config_error"
    return error_response(status, code, str(exc))


@app.exception_handler(StoryError)
async def story_error_handler(_: Request, exc: StoryError) -> JSONResponse:
    if isinstance(exc, StoryNotFound):
        return error_response(404, "story_not_found", str(exc))
    return error_response(422, "story_invalid", str(exc))


@app.exception_handler(AgentRunError)
async def agent_error_handler(_: Request, exc: AgentRunError) -> JSONResponse:
    return error_response(exc.status_code, "agent_run_error", str(exc))


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    return error_response(422, "request_invalid", "Некорректные параметры запроса", {"errors": exc.errors()})


@app.exception_handler(Exception)
async def unexpected_error_handler(_: Request, exc: Exception) -> JSONResponse:
    return error_response(500, "internal_error", f"Неожиданная ошибка сервера: {exc}")


def error_response(
    status_code: int, code: str, message: str, details: dict[str, Any] | None = None
) -> JSONResponse:
    body: dict[str, Any] = {"error": {"code": code, "message": message}}
    if details:
        body["error"]["details"] = details
    return JSONResponse(status_code=status_code, content=body)


class QuickCreate(BaseModel):
    project: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=300)
    type: Literal["feature", "bug", "chore", "spike", "idea"] = "feature"
    priority: Literal["low", "medium", "high", "critical"] = "medium"
    tags: list[str] = Field(default_factory=list)
    context: str = ""
    acceptance_criteria: list[str] = Field(default_factory=list)


class StoryUpdateRequest(BaseModel):
    fields: dict[str, Any] = Field(default_factory=dict)
    body: str | None = None


class MoveRequest(BaseModel):
    column: str
    confirm_wip: bool = False


def _format_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _project_summary(project: Project, stories: list[dict[str, Any]] | None) -> dict[str, Any]:
    counts = {column: 0 for column in COLUMN_ORDER}
    latest: datetime | None = None
    if stories is not None:
        for story in stories:
            frontmatter = story["frontmatter"]
            column = frontmatter.get("column")
            if column in counts:
                counts[column] += 1
            updated = parse_timestamp(frontmatter.get("updated_at"), "updated_at")
            latest = updated if latest is None or updated > latest else latest
    return {
        "id": project.id,
        "name": project.name,
        "available": project.available,
        "error": project.error,
        "repo_path": str(project.repo_path) if project.repo_path else None,
        "stories_dir": project.stories_dir,
        "has_agent_command": bool(project.agent_command),
        "counts": counts,
        "last_updated_at": _format_datetime(latest),
    }


def _story_summary(story: dict[str, Any]) -> dict[str, Any]:
    frontmatter = story["frontmatter"]
    updated = parse_timestamp(frontmatter.get("updated_at"), "updated_at")
    age_days = round((datetime.now(timezone.utc) - updated).total_seconds() / 86400, 2)
    return {
        "id": frontmatter["id"],
        "project": frontmatter["project"],
        "title": frontmatter["title"],
        "type": frontmatter["type"],
        "priority": frontmatter["priority"],
        "column": frontmatter["column"],
        "assignee": frontmatter["assignee"],
        "estimate_size": frontmatter["estimate_size"],
        "tags": frontmatter["tags"],
        "branch": frontmatter["branch"],
        "blocked_by": frontmatter["blocked_by"],
        "agent_status": frontmatter["agent_status"],
        "created_at": frontmatter["created_at"],
        "updated_at": frontmatter["updated_at"],
        "started_at": frontmatter["started_at"],
        "completed_at": frontmatter["completed_at"],
        "criteria_progress": criteria_progress(story["body"]),
        "acceptance_criteria": parse_acceptance_criteria(story["body"]),
        "metrics": calculate_metrics(frontmatter),
        "is_stale": is_stale(frontmatter),
        "age_days": age_days,
    }


def _full_story(story: dict[str, Any]) -> dict[str, Any]:
    result = _story_summary(story)
    result["frontmatter"] = dict(story["frontmatter"])
    result["body"] = story["body"]
    result["path"] = str(story["path"])
    return result


def _matches_filters(
    story: dict[str, Any],
    story_type: str | None,
    tag: str | None,
    search: str | None,
) -> bool:
    frontmatter = story["frontmatter"]
    if story_type and frontmatter.get("type") != story_type:
        return False
    if tag and tag.lower() not in [item.lower() for item in frontmatter.get("tags", [])]:
        return False
    if search:
        needle = search.lower()
        haystack = "\n".join(
            [
                str(frontmatter.get("id", "")),
                str(frontmatter.get("project", "")),
                str(frontmatter.get("title", "")),
                " ".join(frontmatter.get("tags", [])),
                story["body"],
            ]
        ).lower()
        if needle not in haystack:
            return False
    return True


def _load_board(
    project_id: str | None,
) -> tuple[list[Project], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, str]]]:
    projects = load_projects()
    selected: list[Project] = []
    summaries: list[dict[str, Any]] = []
    stories: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for project in projects:
        if project_id and project.id != project_id:
            continue
        selected.append(project)
        if project.error:
            summaries.append(_project_summary(project, None))
            errors.append({"project": project.id, "message": project.error})
            continue
        try:
            project_stories, story_errors = list_stories(project)
        except (ConfigError, StoryValidationError, OSError) as exc:
            summaries.append(_project_summary(project, None))
            errors.append({"project": project.id, "message": str(exc)})
            continue
        stories.extend(project_stories)
        summaries.append(_project_summary(project, project_stories))
        for story_error in story_errors:
            errors.append({"project": project.id, **story_error})

    if project_id and not selected:
        raise APIError(404, "project_not_found", f"Проект «{project_id}» не найден")
    return selected, summaries, stories, errors


def _board_payload(
    project_id: str | None,
    story_type: str | None = None,
    tag: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    _, summaries, all_stories, errors = _load_board(project_id)
    visible = [
        story
        for story in all_stories
        if _matches_filters(story, story_type, tag, search)
    ]
    columns: list[dict[str, Any]] = []
    for column in COLUMN_ORDER:
        visible_cards = [
            _story_summary(story)
            for story in visible
            if story["frontmatter"].get("column") == column
        ]
        limit = COLUMNS[column]["wip"]
        wip_count = column_count(all_stories, column)
        columns.append(
            {
                "id": column,
                "title": COLUMNS[column]["title"],
                "wip_limit": limit,
                "wip_count": wip_count,
                "visible_count": len(visible_cards),
                "over_limit": limit is not None and wip_count > limit,
                "cards": visible_cards,
            }
        )
    return {"projects": summaries, "columns": columns, "errors": errors}


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "time": datetime.now(timezone.utc).isoformat()}


@app.get("/api/projects")
def get_projects() -> dict[str, Any]:
    _, summaries, _, errors = _load_board(None)
    return {"projects": summaries, "errors": errors}


@app.get("/api/board")
def get_board(
    project: str = Query(default="all"),
    type: str | None = Query(default=None, alias="type"),
    tag: str | None = Query(default=None),
    search: str | None = Query(default=None),
) -> dict[str, Any]:
    allowed_types = {"feature", "bug", "chore", "spike", "idea"}
    if type and type not in allowed_types:
        raise APIError(422, "request_invalid", f"Неизвестный тип карточки «{type}»")
    project_id = None if project in ("", "all") else project
    return _board_payload(project_id, type, tag.strip() if tag else None, search.strip() if search else None)


@app.post("/api/stories", status_code=201)
def create_new_story(payload: QuickCreate) -> dict[str, Any]:
    project = get_project(payload.project)
    story = create_story(
        project,
        payload.title,
        fields={
            "type": payload.type,
            "priority": payload.priority,
            "tags": payload.tags,
        },
        context=payload.context,
        acceptance_criteria=payload.acceptance_criteria,
    )
    return {"story": _full_story(story)}


@app.get("/api/stories/{project}/{story_id}")
def get_story(project: str, story_id: str) -> dict[str, Any]:
    return {"story": _full_story(load_story(get_project(project), story_id))}


@app.put("/api/stories/{project}/{story_id}")
def edit_story(project: str, story_id: str, payload: StoryUpdateRequest) -> dict[str, Any]:
    story = update_story(get_project(project), story_id, payload.fields, payload.body)
    return {"story": _full_story(story)}


@app.patch("/api/stories/{project_id}/{story_id}/move")
def move_story(project_id: str, story_id: str, payload: MoveRequest) -> dict[str, Any]:
    project = get_project(project_id)
    stories, _ = list_stories(project)
    story = load_story(project, story_id)
    source_column = story["frontmatter"]["column"]
    moved, check = apply_move(story, payload.column, stories, payload.confirm_wip)

    if not check.allowed:
        if check.requires_confirmation:
            raise APIError(
                409,
                "wip_limit_confirmation",
                "Перенос превысит WIP-лимит. Повторите запрос с подтверждением.",
                {
                    "column": payload.column,
                    "current_count": check.current_count,
                    "limit": check.limit,
                },
            )
        raise APIError(422, "move_forbidden", "Переход запрещён правилами Kanban", {
            "violations": check.violations
        })

    write_story_atomic(moved["path"], moved["frontmatter"], moved["body"])
    target_column = moved["frontmatter"]["column"]
    agent_run: dict[str, Any] | None = None
    if target_column == "implement" and moved["frontmatter"].get("assignee") == "agent":
        try:
            agent_run = start_agent(project, story_id)
        except AgentRunError as exc:
            agent_run = {
                "status": "error",
                "code": "agent_run_error",
                "message": str(exc),
            }
        except Exception as exc:
            agent_run = {
                "status": "error",
                "code": "agent_internal_error",
                "message": f"Перенос сохранён, но автозапуск агента не выполнен: {exc}",
            }

    refreshed = load_story(project, story_id)
    return {
        "story": _full_story(refreshed),
        "move": {
            "from": source_column,
            "to": target_column,
            "confirmed_wip": payload.confirm_wip,
        },
        "agent_run": agent_run,
    }


@app.post("/api/stories/{project}/{story_id}/run")
def run_agent(project: str, story_id: str) -> dict[str, Any]:
    project_config = get_project(project)
    result = start_agent(project_config, story_id)
    return {"run": result, "story": _full_story(load_story(project_config, story_id))}


@app.get("/api/stories/{project}/{story_id}/log")
def get_agent_log(project: str, story_id: str) -> dict[str, Any]:
    project_config = get_project(project)
    path = project_config.logs_dir / f"{story_id}.log"
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError as exc:
        raise APIError(404, "log_not_found", f"Лог {story_id} не найден") from exc
    return {"log": content, "path": str(path), "updated_at": _format_datetime(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc))}


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
