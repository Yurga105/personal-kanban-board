"""Фоновый запуск локального AI-агента и запись его лога."""

from __future__ import annotations

import locale
import os
import re
import shlex
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Project, ensure_story_directories
from .story_store import StoryError, load_story, set_agent_status, story_path, utc_now

BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


class AgentRunError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


_runner_locks: dict[tuple[str, str], threading.RLock] = {}
_running: set[tuple[str, str]] = set()
_guard = threading.Lock()


def _key(project_id: str, story_id: str) -> tuple[str, str]:
    return (project_id, story_id)


def _runner_lock(project_id: str, story_id: str) -> threading.RLock:
    with _guard:
        return _runner_locks.setdefault(_key(project_id, story_id), threading.RLock())


def _safe_branch_name(branch: str) -> str:
    value = branch.strip()
    if not value:
        return ""
    if not BRANCH_RE.fullmatch(value) or ".." in value:
        raise AgentRunError(
            "Некорректное имя ветки: допускаются буквы, цифры, '.', '_', '/' и '-'", 422
        )
    return value


def _parse_command(template: str, story_file: Path) -> list[str]:
    try:
        tokens = shlex.split(template)
    except ValueError as exc:
        raise AgentRunError(f"Некорректная agent_command: {exc}", 422) from exc
    if not tokens:
        raise AgentRunError("agent_command пуста", 400)

    story_argument = str(story_file)
    replaced = False
    result: list[str] = []
    for token in tokens:
        if "{story_file}" in token:
            replaced = True
        result.append(token.replace("{story_file}", story_argument))
    if not replaced:
        result.append(story_argument)
    return result


def _display_command(tokens: list[str]) -> str:
    return " ".join(repr(token) for token in tokens)


def _decode_process_bytes(data: bytes) -> str:
    """UTF-8 — основной формат, локальная кодировка — запасной вариант Windows."""

    encodings = ["utf-8"]
    local_encoding = locale.getpreferredencoding(False)
    if local_encoding and local_encoding.lower() not in encodings:
        encodings.append(local_encoding)
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _agent_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment.setdefault("PYTHONUNBUFFERED", "1")
    return environment


def _append_log(log_file: Path, text: str) -> None:
    with log_file.open("a", encoding="utf-8", errors="replace", newline="\n") as handle:
        handle.write(text)
        handle.flush()


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _write_header(log_file: Path, story_id: str, tokens: list[str], branch: str | None) -> None:
    branch_text = branch or "не указана"
    header = (
        f"===== Запуск {story_id} в {_timestamp()} =====\n"
        f"Команда: {_display_command(tokens)}\n"
        f"Ветка: {branch_text}\n"
        "===== Вывод =====\n"
    )
    _append_log(log_file, header)


def _run_git(project: Project, arguments: list[str], log_file: Path) -> None:
    assert project.repo_path is not None
    process = subprocess.Popen(
        ["git", *arguments],
        cwd=project.repo_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    output, _ = process.communicate()
    if output:
        _append_log(log_file, _decode_process_bytes(output))
    if process.returncode != 0:
        raise AgentRunError(
            f"Git-команда не выполнена (код {process.returncode}): git {' '.join(arguments)}",
            500,
        )


def _git_succeeds(project: Project, arguments: list[str]) -> bool:
    assert project.repo_path is not None
    process = subprocess.run(
        ["git", *arguments],
        cwd=project.repo_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return process.returncode == 0


def _prepare_branch(project: Project, branch: str | None, log_file: Path) -> None:
    if not branch:
        return
    assert project.repo_path is not None
    if not (project.repo_path / ".git").exists():
        _append_log(log_file, "Каталог не является Git-репозиторием; ветка не создаётся.\n")
        return
    if _git_succeeds(project, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"]):
        _run_git(project, ["switch", branch], log_file)
    else:
        _run_git(project, ["switch", "--create", branch], log_file)


def _mark_running(key: tuple[str, str]) -> None:
    with _guard:
        _running.add(key)


def _mark_finished(key: tuple[str, str]) -> None:
    with _guard:
        _running.discard(key)


def _finish_process(project: Project, story_id: str, process: subprocess.Popen[bytes], log_file: Path) -> None:
    key = _key(project.id, story_id)
    returncode = process.wait()
    status = "succeeded" if returncode == 0 else "failed"
    try:
        set_agent_status(project, story_id, status)
    except StoryError as exc:
        _append_log(log_file, f"Не удалось обновить agent_status: {exc}\n")
    finally:
        _mark_finished(key)
    _append_log(
        log_file,
        f"===== Завершено в {_timestamp()}: {status}, код {returncode} =====\n",
    )


def start_agent(project: Project, story_id: str) -> dict[str, Any]:
    """Запускает agent_command в фоновом потоке и сразу возвращает результат старта."""

    ensure_story_directories(project)
    key = _key(project.id, story_id)
    with _runner_lock(project.id, story_id):
        with _guard:
            already_started = key in _running
        if already_started:
            raise AgentRunError("Агент уже запущен; повторный запуск запрещён.", 409)

        story = load_story(project, story_id)
        frontmatter = story["frontmatter"]
        if frontmatter.get("column") != "implement":
            raise AgentRunError("Агента можно запускать только из колонки implement.", 409)
        if frontmatter.get("agent_status") == "running":
            raise AgentRunError("agent_status уже равен running; повторный запуск запрещён.", 409)
        if not project.agent_command:
            raise AgentRunError("Для проекта не настроена agent_command.", 400)

        path = story_path(project, story_id)
        tokens = _parse_command(project.agent_command, path)
        branch = _safe_branch_name(str(frontmatter.get("branch") or "")) or None
        log_file = project.logs_dir / f"{story_id}.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("", encoding="utf-8", newline="\n")

        try:
            _prepare_branch(project, branch, log_file)
            _write_header(log_file, story_id, tokens, branch)
        except AgentRunError as exc:
            try:
                set_agent_status(project, story_id, "failed")
            except StoryError:
                pass
            _append_log(log_file, f"Ошибка подготовки: {exc}\n")
            raise

        set_agent_status(project, story_id, "running")
        _mark_running(key)
        try:
            process = subprocess.Popen(
                tokens,
                cwd=project.repo_path,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=_agent_environment(),
            )
        except OSError as exc:
            _mark_finished(key)
            try:
                set_agent_status(project, story_id, "failed")
            except StoryError:
                pass
            _append_log(log_file, f"Ошибка запуска процесса: {exc}\n")
            raise AgentRunError(f"Не удалось запустить агента: {exc}", 500) from exc

        thread = threading.Thread(
            target=_watch_process,
            args=(project, story_id, process, log_file),
            name=f"agent-{project.id}-{story_id}",
            daemon=True,
        )
        thread.start()

    return {
        "status": "started",
        "agent_status": "running",
        "log_path": str(log_file),
    }


def _watch_process(
    project: Project, story_id: str, process: subprocess.Popen[bytes], log_file: Path
) -> None:
    try:
        assert process.stdout is not None
        pending = b""
        with log_file.open("a", encoding="utf-8", errors="replace", newline="\n") as log_handle:
            while True:
                chunk = process.stdout.read(4096)
                if not chunk:
                    break
                pending += chunk
                lines = pending.splitlines(keepends=True)
                if lines and not (lines[-1].endswith(b"\n") or lines[-1].endswith(b"\r")):
                    pending = lines.pop()
                else:
                    pending = b""
                for raw_line in lines:
                    log_handle.write(_decode_process_bytes(raw_line))
                log_handle.flush()
            if pending:
                log_handle.write(_decode_process_bytes(pending))
                log_handle.flush()
    finally:
        if process.stdout is not None:
            process.stdout.close()
        _finish_process(project, story_id, process, log_file)
