from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

from app.agent_runner import AgentRunError, start_agent
from app.config import Project
from app.kanban_rules import apply_move
from app.story_store import create_story, list_stories, load_story, update_story, write_story_atomic


class KanbanCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.project = Project(
            id="test-project",
            name="Тестовый проект",
            repo_path=self.repo,
            stories_dir="docs/stories",
            agent_command=None,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def make_story(self, title: str, **fields):
        return create_story(self.project, title, fields=fields)

    def move(self, story_id: str, target: str, confirm: bool = False, project: Project | None = None):
        active_project = project or self.project
        stories, _ = list_stories(active_project)
        story = load_story(active_project, story_id)
        moved, check = apply_move(story, target, stories, confirm)
        if check.allowed:
            write_story_atomic(moved["path"], moved["frontmatter"], moved["body"])
        return load_story(active_project, story_id), check

    def wait_agent(self, story_id: str, timeout: float = 5.0, project: Project | None = None):
        active_project = project or self.project
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            story = load_story(active_project, story_id)
            if story["frontmatter"]["agent_status"] != "running":
                return story
            time.sleep(0.05)
        self.fail(f"Агент {story_id} не завершился за {timeout} секунд")

    def test_create_update_and_list(self) -> None:
        story = self.make_story("Первая задача", tags=["one", "two"], estimate_size="S")
        self.assertEqual(story["frontmatter"]["id"], "US-001")
        self.assertEqual(story["frontmatter"]["column"], "inbox")
        self.assertIn("создана в `inbox`", story["body"])

        updated = update_story(
            self.project,
            "US-001",
            fields={"title": "Новое название", "priority": "high"},
            body="## Контекст / User Story\nОбновлённый контекст\n",
        )
        self.assertEqual(updated["frontmatter"]["title"], "Новое название")
        self.assertEqual(updated["frontmatter"]["priority"], "high")
        stories, errors = list_stories(self.project)
        self.assertEqual(len(stories), 1)
        self.assertEqual(errors, [])

    def test_corrupt_yaml_is_isolated(self) -> None:
        self.make_story("Корректная")
        (self.project.story_dir / "US-999.md").write_text("---\nid: [\n---\n", encoding="utf-8")
        stories, errors = list_stories(self.project)
        self.assertEqual(len(stories), 1)
        self.assertEqual(len(errors), 1)
        self.assertIn("Битый YAML", errors[0]["message"])

    def test_implement_requires_criteria_and_closed_blockers(self) -> None:
        self.make_story("Без критериев")
        update_story(self.project, "US-001", body="## Контекст / User Story\nБез чек-листа\n")
        _, check = self.move("US-001", "implement")
        self.assertFalse(check.allowed)
        self.assertTrue(any("критерий" in item for item in check.violations))

        blocker = self.make_story("Блокирующая задача")
        story = self.make_story("Заблокированная", blocked_by=["US-002"])
        self.assertEqual(blocker["frontmatter"]["id"], "US-002")
        self.assertEqual(story["frontmatter"]["id"], "US-003")
        _, blocker_check = self.move("US-002", "ready")
        self.assertTrue(blocker_check.allowed)
        _, blocker_done = self.move("US-002", "done")
        self.assertTrue(blocker_done.allowed)
        _, blocked_check = self.move("US-003", "implement")
        self.assertTrue(blocked_check.allowed)

    def test_wip_limit_requires_confirmation_and_timestamps(self) -> None:
        ids = [self.make_story(f"Задача {index}")["frontmatter"]["id"] for index in range(3)]
        for story_id in ids:
            self.assertTrue(self.move(story_id, "ready")[1].allowed)
        self.assertTrue(self.move(ids[0], "implement")[1].allowed)
        self.assertTrue(self.move(ids[1], "implement")[1].allowed)
        _, third = self.move(ids[2], "implement")
        self.assertFalse(third.allowed)
        self.assertTrue(third.requires_confirmation)
        moved, confirmed = self.move(ids[2], "implement", confirm=True)
        self.assertTrue(confirmed.allowed)
        self.assertIsNotNone(moved["frontmatter"]["started_at"])
        self.assertIsNone(moved["frontmatter"]["completed_at"])
        done, done_check = self.move(ids[0], "done")
        self.assertTrue(done_check.allowed)
        self.assertIsNotNone(done["frontmatter"]["completed_at"])
        self.assertIn("переведена из `implement` в `done`", done["body"])

    def test_agent_run_lock_and_log(self) -> None:
        command = (
            f'"{sys.executable}" -c "import sys, time; print(\'agent-start\'); '
            'time.sleep(0.4); print(open(sys.argv[1], encoding=\'utf-8\').read())" {story_file}'
        )
        project = Project(
            id="agent-project",
            name="Проект с агентом",
            repo_path=self.repo,
            stories_dir="docs/stories",
            agent_command=command,
        )
        story = create_story(project, "Задача агента", fields={"assignee": "agent"})
        story_id = story["frontmatter"]["id"]
        with self.assertRaises(AgentRunError):
            start_agent(project, story_id)

        _, ready_check = self.move(story_id, "ready", project=project)
        self.assertTrue(ready_check.allowed)
        _, implement_check = self.move(story_id, "implement", project=project)
        self.assertTrue(implement_check.allowed)
        result = start_agent(project, story_id)
        self.assertEqual(result["agent_status"], "running")
        with self.assertRaises(AgentRunError) as duplicate:
            start_agent(project, story_id)
        self.assertEqual(duplicate.exception.status_code, 409)

        finished = self.wait_agent(story_id, project=project)
        self.assertEqual(finished["frontmatter"]["agent_status"], "succeeded")
        log = (project.logs_dir / f"{story_id}.log").read_text(encoding="utf-8")
        self.assertIn("agent-start", log)
        self.assertIn("Задача агента", log)


if __name__ == "__main__":
    unittest.main()
