"""End-to-end smoke-проверка реального HTTP-сервера стандартной библиотекой Python."""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "ai-recomp-coach"
STORIES_DIR = ROOT / "demo" / PROJECT / "docs" / "stories"


class SmokeFailure(AssertionError):
    pass


def smoke_port() -> int:
    return int(os.environ.get("KANBAN_SMOKE_PORT", "18765"))


class SmokeClient:
    def __init__(self, port: int) -> None:
        self.port = port

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request(
                method,
                path,
                body=data,
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            response = connection.getresponse()
            body = response.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(body) if body else {}
            except json.JSONDecodeError:
                parsed = {"raw": body}
            return int(response.status), parsed
        except (OSError, http.client.HTTPException) as exc:
            return 0, {"error": {"message": str(exc)}}
        finally:
            connection.close()

    def require(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        status, data = self.request(method, path, payload)
        if not 200 <= status < 300:
            raise SmokeFailure(f"{method} {path} вернул {status}: {data}")
        return data

    def require_status(self, method: str, path: str, expected: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        status, data = self.request(method, path, payload)
        if status != expected:
            raise SmokeFailure(f"{method} {path} вернул {status}, ожидался {expected}: {data}")
        return data


def wait_health(client: SmokeClient, process: subprocess.Popen[bytes], timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: dict[str, Any] = {"message": "запрос не выполнялся"}
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise SmokeFailure(f"Uvicorn завершился до health-check, код {process.returncode}")
        status, last_error = client.request("GET", "/api/health")
        if status == 200:
            return
        time.sleep(0.15)
    raise SmokeFailure(f"Uvicorn не ответил на /api/health: {last_error}")


def wait_agent_status(client: SmokeClient, story_id: str, timeout: float = 8.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        story = client.require("GET", f"/api/stories/{PROJECT}/{story_id}")["story"]
        if story["frontmatter"]["agent_status"] != "running":
            return story
        time.sleep(0.1)
    raise SmokeFailure(f"Агент {story_id} не завершился за {timeout} секунд")


def run_smoke() -> str:
    port = smoke_port()
    client = SmokeClient(port)
    command = [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)]
    process = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    smoke_id: str | None = None
    try:
        wait_health(client, process)
        for static_path, expected_text in (
            ("/", "quickAddForm"),
            ("/app.js", "function renderBoard"),
            ("/styles.css", ".kanban-column"),
        ):
            static_status, static_data = client.request("GET", static_path)
            static_body = static_data.get("raw", "")
            if static_status != 200 or expected_text not in static_body:
                raise SmokeFailure(f"Статический ресурс {static_path} недоступен или повреждён")

        board = client.require("GET", "/api/board?project=all")
        if len(board["columns"]) != 5:
            raise SmokeFailure(f"Ожидалось 5 колонок, получено {len(board['columns'])}")
        demo = client.require("GET", f"/api/stories/{PROJECT}/US-001")["story"]
        if demo["frontmatter"]["column"] != "ready":
            raise SmokeFailure("Демо-карточка US-001 должна находиться в ready")

        created = client.require("POST", "/api/stories", {"project": PROJECT, "title": "API smoke: проверка агента"})["story"]
        smoke_id = created["frontmatter"]["id"]
        body = (
            "## Контекст / User Story\nПроверка API.\n\n"
            "## Критерии приёмки (Definition of Done)\n- [ ] Smoke-критерий выполнен.\n"
        )
        updated = client.require(
            "PUT",
            f"/api/stories/{PROJECT}/{smoke_id}",
            {
                "fields": {
                    "title": "API smoke: проверка агента",
                    "priority": "high",
                    "assignee": "agent",
                    "tags": ["smoke"],
                    "branch": "",
                },
                "body": body,
            },
        )["story"]
        if updated["frontmatter"]["assignee"] != "agent":
            raise SmokeFailure("PUT не сохранил assignee=agent")

        client.require("PATCH", f"/api/stories/{PROJECT}/{smoke_id}/move", {"column": "ready"})
        moved = client.require("PATCH", f"/api/stories/{PROJECT}/{smoke_id}/move", {"column": "implement"})
        if moved["story"]["frontmatter"]["column"] != "implement":
            raise SmokeFailure("Карточка не перемещена в implement")
        if moved.get("agent_run", {}).get("status") != "started":
            raise SmokeFailure(f"Автозапуск агента не начался: {moved.get('agent_run')}")

        finished = wait_agent_status(client, smoke_id)
        if finished["frontmatter"]["agent_status"] != "succeeded":
            raise SmokeFailure(f"agent_status={finished['frontmatter']['agent_status']}, ожидался succeeded")
        log = client.require("GET", f"/api/stories/{PROJECT}/{smoke_id}/log")["log"]
        if "Demo agent получил:" not in log:
            raise SmokeFailure("В логе нет вывода демо-агента")
        reviewed = client.require("PATCH", f"/api/stories/{PROJECT}/{smoke_id}/move", {"column": "review"})["story"]
        if "Журнал переходов" not in reviewed["body"]:
            raise SmokeFailure("Журнал переходов не записан")

        filtered = client.require("GET", f"/api/board?project={PROJECT}&type=feature&tag=smoke")
        visible = sum(column["visible_count"] for column in filtered["columns"])
        if visible != 1:
            raise SmokeFailure(f"Фильтр type+tag должен был показать 1 карточку, показано {visible}")
        return f"SMOKE_OK story={smoke_id} port={port} log_chars={len(log)}"
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        if smoke_id and re.fullmatch(r"US-\d{3}", smoke_id):
            (STORIES_DIR / f"{smoke_id}.md").unlink(missing_ok=True)
            (STORIES_DIR / "logs" / f"{smoke_id}.log").unlink(missing_ok=True)


if __name__ == "__main__":
    print(run_smoke())
