"""Загрузка и валидация реестра локальных репозиториев."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

APP_DIR = Path(__file__).resolve().parent
BASE_DIR = APP_DIR.parent
DEFAULT_CONFIG_PATH = BASE_DIR / "projects.json"
PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class ConfigError(Exception):
    """Ошибка чтения или структуры projects.json."""


class ProjectUnavailable(ConfigError):
    """Проект настроен, но его локальный репозиторий сейчас недоступен."""


@dataclass(frozen=True)
class Project:
    id: str
    name: str
    repo_path: Path | None
    stories_dir: str
    agent_command: str | None
    error: str | None = None

    @property
    def available(self) -> bool:
        return self.error is None and self.repo_path is not None

    @property
    def story_dir(self) -> Path:
        if self.repo_path is None:
            raise ProjectUnavailable(f"Проект «{self.id}» настроен некорректно")
        return self.repo_path / self.stories_dir

    @property
    def logs_dir(self) -> Path:
        return self.story_dir / "logs"


def _require_string(value: Any, field: str, index: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"projects[{index}].{field}: ожидается непустая строка")
    return value.strip()


def _normalize_stories_dir(value: str) -> str:
    normalized = value.replace("\\", "/").strip("/")
    path = PurePosixPath(normalized)
    if not normalized or path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ConfigError("stories_dir должен быть относительным путём внутри репозитория")
    return normalized


def _build_project(raw: Any, index: int, config_dir: Path) -> Project:
    if not isinstance(raw, dict):
        raise ConfigError(f"projects[{index}]: ожидается объект")

    project_id = _require_string(raw.get("id"), "id", index)
    name = _require_string(raw.get("name"), "name", index)
    repo_raw = _require_string(raw.get("repo_path"), "repo_path", index)
    stories_raw = _require_string(raw.get("stories_dir", "docs/stories"), "stories_dir", index)
    command = raw.get("agent_command")

    if not PROJECT_ID_RE.fullmatch(project_id):
        raise ConfigError(
            f"projects[{index}].id: допускаются латинские буквы, цифры, '-' и '_'; "
            "первый символ — буква или цифра"
        )
    if command is not None and (not isinstance(command, str) or not command.strip()):
        raise ConfigError(f"projects[{index}].agent_command: ожидается непустая строка или null")

    stories_dir = _normalize_stories_dir(stories_raw)
    repo_value = Path(repo_raw).expanduser()
    repo_path = repo_value if repo_value.is_absolute() else (config_dir / repo_value)
    repo_path = repo_path.resolve(strict=False)

    error = None
    if not repo_path.exists():
        error = f"Корень репозитория не существует: {repo_path}"
    elif not repo_path.is_dir():
        error = f"repo_path указывает не на каталог: {repo_path}"

    return Project(
        id=project_id,
        name=name,
        repo_path=repo_path,
        stories_dir=stories_dir,
        agent_command=command.strip() if isinstance(command, str) else None,
        error=error,
    )


def load_projects(config_path: Path | None = None) -> list[Project]:
    """Возвращает проекты; ошибочная запись изолируется и не роняет доску."""

    path = Path(config_path or DEFAULT_CONFIG_PATH).resolve(strict=False)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"Конфигурация не найдена: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Некорректный JSON в {path}: {exc}") from exc

    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        raise ConfigError("projects.json должен содержать объект с массивом projects")

    projects: list[Project] = []
    for index, item in enumerate(data["projects"]):
        try:
            projects.append(_build_project(item, index, path.parent))
        except ConfigError as exc:
            projects.append(
                Project(
                    id=f"invalid-{index + 1}",
                    name=f"Некорректный проект {index + 1}",
                    repo_path=None,
                    stories_dir="docs/stories",
                    agent_command=None,
                    error=str(exc),
                )
            )

    identifiers = [project.id for project in projects if project.error is None]
    duplicates = sorted({item for item in identifiers if identifiers.count(item) > 1})
    if duplicates:
        raise ConfigError(f"Дублируются ID проектов: {', '.join(duplicates)}")
    return projects


def get_project(project_id: str, config_path: Path | None = None) -> Project:
    for project in load_projects(config_path):
        if project.id == project_id:
            if project.error:
                raise ProjectUnavailable(project.error)
            return project
    raise ProjectUnavailable(f"Проект «{project_id}» не найден в projects.json")


def ensure_story_directories(project: Project) -> None:
    """Создаёт stories/ и stories/logs/, если проект существует на диске."""

    if project.error:
        raise ProjectUnavailable(project.error)
    assert project.repo_path is not None
    if not project.repo_path.is_dir():
        raise ProjectUnavailable(f"Корень репозитория недоступен: {project.repo_path}")
    project.story_dir.mkdir(parents=True, exist_ok=True)
    project.logs_dir.mkdir(parents=True, exist_ok=True)
