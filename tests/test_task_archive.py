"""Finished tasks move to an archive file and stay reachable."""

import json
import tempfile
import unittest
from pathlib import Path

from helpers import create_scenario_task, sim
from opengeniemaster._util import IdFactory
from opengeniemaster.agents.tools import ToolRegistry
from opengeniemaster.eep.errors import NotFound
from opengeniemaster.eep.types import StepTemplate, TaskStatus
from opengeniemaster.harness.continuity import ARCHIVE_FILE, TaskStore

STEPS = [StepTemplate(step_id="a", skill="navigate_to", args={"location": "storage"}),
         StepTemplate(step_id="b", skill="pick", args={"sku": "cola-330"}, depends_on=["a"])]


def finished(store: TaskStore, n: int, start: int = 0) -> list[str]:
    ids = []
    for i in range(start, start + n):
        task = store.create(f"goal {i}", STEPS, t=float(i))
        store.set_status(task, TaskStatus.COMPLETED, t=float(i) + 0.5)
        ids.append(task.task_id)
    return ids


class TaskArchiveTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name)

    def store(self, keep: int = 2) -> TaskStore:
        return TaskStore(IdFactory(), self.path, keep_terminal=keep)

    def live_ids(self) -> list[str]:
        return [t["task_id"] for t in json.loads((self.path / "tasks.json").read_text())["tasks"]]

    def archive_lines(self) -> list[dict]:
        file = self.path / ARCHIVE_FILE
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []

    def test_old_finished_tasks_move_to_the_archive_and_stay_reachable(self):
        store = self.store()
        active = store.create("still running", STEPS, t=0.0)
        done = finished(store, 5)
        store.save()
        self.assertEqual(self.live_ids(), [active.task_id, *done[3:]])  # unfinished + the 2 most recent finished
        self.assertEqual([r["task_id"] for r in self.archive_lines()], done[:3])
        self.assertEqual(store.archived_count(), 3)
        self.assertEqual([t.task_id for t in store.list()], [active.task_id, *done[3:]])

        fresh = self.store()  # a restart finds archived tasks without loading them up front
        self.assertNotIn(done[0], fresh.tasks)
        task = fresh.get(done[0])
        self.assertEqual(task.goal, "goal 0")
        self.assertEqual(task.status, TaskStatus.COMPLETED)
        self.assertEqual([s.step_id for s in task.steps], ["a", "b"])
        with self.assertRaises(NotFound):
            fresh.get("task-nope")

    def test_listing_archived_tasks(self):
        store = self.store()
        done = finished(store, 4)
        cancelled = store.create("cancelled early", STEPS, t=0.1)
        store.set_status(cancelled, TaskStatus.CANCELLED, t=0.2)
        store.save()
        archived = store.archived()
        self.assertEqual([t.task_id for t in archived], [done[1], done[0], cancelled.task_id])  # most recently archived first
        self.assertEqual([t.task_id for t in store.archived(limit=1)], [done[1]])
        self.assertEqual([t.task_id for t in store.archived([TaskStatus.CANCELLED])], [cancelled.task_id])
        self.assertNotIn(done[0], store.tasks)  # listing does not bring tasks back

    def test_reading_an_archived_task_does_not_duplicate_it(self):
        store = self.store()
        done = finished(store, 4)
        store.save()
        self.assertEqual(len(self.archive_lines()), 2)
        store.get(done[0])
        self.assertIn(done[0], store.tasks)
        store.save()  # unchanged, so it goes back without a new line
        self.assertNotIn(done[0], store.tasks)
        self.assertEqual(len(self.archive_lines()), 2)
        self.assertEqual(store.archived_count(), 2)

    def test_archived_task_can_be_reopened_and_the_latest_version_wins(self):
        store = self.store()
        done = finished(store, 4)
        store.save()
        task = store.get(done[0])
        store.reopen(task, ["b"], t=10.0, note="shelf was empty again")
        store.save()
        self.assertEqual(task.status, TaskStatus.ACTIVE)
        self.assertIn(done[0], self.live_ids())
        self.assertEqual(store.archived_count(), 1)  # the stale archived copy is hidden by the live task

        store.set_status(store.get(done[0]), TaskStatus.FAILED, t=11.0)
        finished(store, 2, start=20)  # newer finished tasks push it out again
        store.save()
        self.assertNotIn(done[0], self.live_ids())
        again = self.store().get(done[0])
        self.assertEqual(again.status, TaskStatus.FAILED)
        self.assertIn("shelf was empty again", again.notes)
        self.assertEqual([t.task_id for t in self.store().archived([TaskStatus.COMPLETED])].count(done[0]), 0)

    def test_unreadable_and_partial_lines_are_skipped(self):
        store = self.store()
        done = finished(store, 3)
        store.save()
        with (self.path / ARCHIVE_FILE).open("ab") as fh:
            fh.write(b"not json\n")
            fh.write(b'{"task_id": "task-half", "goal": "being wri')  # another process is mid-write
        with self.assertLogs("opengeniemaster.harness.continuity", level="WARNING"):
            fresh = self.store()
            self.assertEqual(fresh.archived_count(), 1)
        self.assertEqual(fresh.get(done[0]).goal, "goal 0")
        with self.assertRaises(NotFound):
            fresh.get("task-half")

    def test_fragment_in_the_archive_does_not_swallow_the_next_task(self):
        store = self.store()
        finished(store, 3)
        store.save()
        with (self.path / ARCHIVE_FILE).open("ab") as fh:
            fh.write(b'{"task_id": "task-half", "goal": "being wri')  # a writer died mid-line
        later = finished(store, 2, start=10)
        with self.assertLogs("opengeniemaster.harness.continuity", level="WARNING"):
            store.save()
            fresh = self.store()
            self.assertEqual(fresh.archived_count(), 3)
        for task_id in store._archive_index:
            self.assertEqual(fresh.get(task_id).task_id, task_id)
        self.assertEqual(len(later), 2)

    def test_in_memory_store_keeps_everything(self):
        store = TaskStore(IdFactory(), None, keep_terminal=1)
        done = finished(store, 5)
        store.save()
        self.assertEqual(len(store.list()), 5)
        self.assertEqual(store.archived(), [])
        self.assertEqual(store.get(done[0]).goal, "goal 0")

    def test_saving_stays_small_as_history_grows(self):
        store = self.store(keep=3)
        for batch in range(10):
            finished(store, 10, start=batch * 10)
            store.save()
        self.assertEqual(len(self.live_ids()), 3)
        self.assertEqual(len(self.archive_lines()), 97)
        self.assertEqual(len(store.tasks), 3)


class HarnessArchiveTest(unittest.TestCase):
    def test_agent_tools_reach_archived_tasks(self):
        with tempfile.TemporaryDirectory() as d:
            h, sc = sim()
            h.tasks = TaskStore(h.ids, Path(d), keep_terminal=1)
            first = create_scenario_task(h, sc)
            second = create_scenario_task(h, sc)
            third = create_scenario_task(h, sc)
            h.update_task(first.task_id, "cancel", note="superseded")
            h.update_task(second.task_id, "cancel")
            tools = ToolRegistry(h)
            listing = tools.call("eep_task_list", {})
            self.assertEqual([t["task_id"] for t in listing["tasks"]], [second.task_id, third.task_id])
            self.assertEqual(listing["archived"], 1)
            self.assertNotIn("archived_tasks", listing)
            listing = tools.call("eep_task_list", {"include_archived": True, "status": ["cancelled"]})
            self.assertEqual([t["task_id"] for t in listing["archived_tasks"]], [first.task_id])
            self.assertEqual([t.task_id for t in h.list_tasks(include_archived=True)],
                             [second.task_id, third.task_id, first.task_id])

            got = tools.call("eep_task_get", {"task_id": first.task_id})
            self.assertEqual(got["task"]["status"], "cancelled")
            self.assertEqual(len(got["steps"]), len(first.steps))


if __name__ == "__main__":
    unittest.main()
