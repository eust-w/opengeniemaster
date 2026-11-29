"""Reflected execution records move to an archive; several processes may share the directory."""

import contextlib
import io
import json
import multiprocessing
import tempfile
import unittest
from pathlib import Path

from opengeniemaster.cli import main
from opengeniemaster.harness.admission import SharedAdmission
from opengeniemaster.memory.reflection import Proposal
from opengeniemaster.memory.store import RECORDS_ARCHIVE, ExecutionRecord, MemoryStore, TemporaryMemory


def rec(rid: str, *, success: bool = True, task: str = "t1", step: str = "s1") -> ExecutionRecord:
    return ExecutionRecord(record_id=rid, t=0.0, robot_id="r1", robot_model="cart", skill="pick", success=success,
                           outcome="success" if success else "failure", domain="store", task_id=task, step_id=step,
                           failure_code=None if success else "grasp_failed", tags=["small"])


def ids(records) -> list[str]:
    return [r.record_id for r in records]


def _writer(path: str, name: str, count: int) -> None:
    """Runs in another process: append records and reflect every few, which triggers compaction."""
    mem = TemporaryMemory(Path(path), keep_reflected=4)
    for i in range(count):
        mem.add(rec(f"{name}-{i}"))
        if i % 5 == 4:
            mem.advance()


class RecordCompactionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name)

    def mem(self, keep: int = 3) -> TemporaryMemory:
        return TemporaryMemory(self.path, keep_reflected=keep)

    def fill(self, mem: TemporaryMemory, n: int, start: int = 0) -> list[str]:
        out = [f"r{i}" for i in range(start, start + n)]
        for rid in out:
            mem.add(rec(rid))
        return out

    def live_file_ids(self) -> list[str]:
        rows = [json.loads(line) for line in (self.path / "records.jsonl").read_text().splitlines()]
        return [r["data"]["record_id"] for r in rows if r["type"] == "record"]

    def test_reflected_records_are_archived_and_stay_reachable(self):
        m = self.mem()
        all_ids = self.fill(m, 10)
        m.advance()
        self.assertEqual(ids(m.records), all_ids[7:])  # the 3 most recent reflected records stay live
        self.assertEqual(self.live_file_ids(), all_ids[7:])
        self.assertEqual((len(m), m.archived_count, m.cursor), (10, 7, 10))
        self.assertEqual(m.pending(), [])
        self.assertEqual(m.get("r0").record_id, "r0")
        self.assertIn("r6", m)
        self.assertNotIn("r99", m)
        self.assertEqual(ids(m.iter_all()), all_ids)

        fresh = self.mem()  # a restart loads only the live file
        self.assertEqual(ids(fresh.records), all_ids[7:])
        self.assertEqual((len(fresh), fresh.archived_count, fresh.cursor), (10, 7, 10))
        self.assertEqual(fresh.pending(), [])
        self.assertEqual(fresh.get("r3").skill, "pick")
        self.assertEqual(ids(fresh.iter_all()), all_ids)

    def test_unreflected_records_are_never_archived(self):
        m = self.mem(keep=2)
        all_ids = self.fill(m, 10)
        m.advance(8)
        self.assertEqual(ids(m.records), all_ids[6:])  # 2 reflected + 2 pending
        self.assertEqual(ids(m.pending()), ["r8", "r9"])
        more = self.fill(m, 3, start=10)
        self.assertEqual(ids(m.pending()), ["r8", "r9", *more])
        fresh = self.mem(keep=2)
        self.assertEqual(ids(fresh.pending()), ["r8", "r9", *more])
        self.assertEqual(len(fresh), 13)

    def test_compaction_waits_for_a_batch(self):
        m = self.mem(keep=4)
        self.fill(m, 5)
        m.advance()  # 5 reflected: below keep + keep // 2
        self.assertEqual(m.archived_count, 0)
        self.assertFalse((self.path / RECORDS_ARCHIVE).exists())
        self.assertEqual(m.compact(), 1)  # an explicit compaction does not wait
        self.assertEqual(m.compact(), 0)
        self.assertEqual(m.compact(keep_reflected=1), 3)
        self.assertEqual((m.archived_count, len(m.records), len(m)), (4, 1, 5))

    def test_another_process_follows_a_compaction(self):
        a, b = self.mem(), self.mem()
        all_ids = self.fill(a, 10)
        self.assertEqual(len(b), 10)
        self.assertEqual(len(b.records), 10)
        a.advance()  # compacts: b still holds the old file in memory
        self.assertEqual(len(b), 10)
        self.assertEqual(ids(b.records), all_ids[7:])
        self.assertEqual(b.pending(), [])
        b.add(rec("from-b"))
        self.assertEqual(self.live_file_ids(), [*all_ids[7:], "from-b"])
        self.assertEqual(ids(a.pending()), ["from-b"])
        self.assertEqual(ids(b.pending()), ["from-b"])
        self.assertEqual((len(a), len(b)), (11, 11))
        self.assertEqual(b.get("r0").record_id, "r0")

    def test_writer_with_a_stale_view_does_not_corrupt_the_new_file(self):
        a, b = self.mem(), self.mem()
        all_ids = self.fill(a, 10)
        len(b)  # b has read all ten
        a.advance()
        b.add(rec("late"))  # b's byte offset belongs to the old file
        b.advance()
        fresh = self.mem()
        self.assertEqual(ids(fresh.iter_all()), [*all_ids, "late"])
        self.assertEqual(len(fresh), 11)
        self.assertEqual(fresh.pending(), [])

    def test_contradicting_archived_records(self):
        m = self.mem()
        self.fill(m, 4)
        self.assertTrue(m.mark_contradicted("r0", "dropped in transit"))  # still live: the flag travels with it
        self.fill(m, 6, start=4)
        m.advance()
        self.assertTrue(m.get("r0").contradicted)
        self.assertEqual(m.get("r0").contradiction, "dropped in transit")
        self.assertTrue(m.mark_contradicted("r2", "close-range check failed"))  # already archived
        self.assertFalse(m.mark_contradicted("r2", "again"))
        self.assertEqual(self.live_file_ids(), ["r7", "r8", "r9"])
        fresh = self.mem()
        self.assertEqual(fresh.get("r2").contradiction, "close-range check failed")
        self.assertEqual([r.record_id for r in fresh.iter_all() if r.contradicted], ["r0", "r2"])

    def test_contradiction_from_a_process_that_still_sees_the_record_as_live(self):
        a, b = self.mem(), self.mem()
        self.fill(a, 10)
        self.assertFalse(b.get("r1").contradicted)  # live in b's view
        a.advance()  # archives r1
        self.assertTrue(b.mark_contradicted("r1", "wrong object"))
        self.assertEqual(self.live_file_ids(), ["r7", "r8", "r9"])
        self.assertEqual(self.mem().get("r1").contradiction, "wrong object")
        self.assertTrue(a.get("r1").contradicted)

    def test_crash_between_archiving_and_rewriting_leaves_no_duplicates(self):
        m = self.mem()
        all_ids = self.fill(m, 10)
        m.advance()
        with (self.path / RECORDS_ARCHIVE).open("ab") as fh:  # as if a later compaction died after step 1
            fh.write(json.dumps({"type": "record", "data": m.get("r8").to_dict()}).encode() + b"\n")
            fh.write(b"not json\n")
            fh.write(b'{"type": "record", "data": {"record_id": "half')
        with self.assertLogs("opengeniemaster.memory.store", level="WARNING"):
            fresh = self.mem()
            self.assertEqual(ids(fresh.iter_all()), all_ids)
        self.assertIsNone(fresh.get("half"))
        self.fill(fresh, 5, start=10)
        fresh.advance()
        self.assertEqual(ids(self.mem().iter_all()), [*all_ids, *[f"r{i}" for i in range(10, 15)]])

    def test_fragment_in_the_live_file_does_not_swallow_the_next_record(self):
        m = self.mem()
        self.fill(m, 2)
        with (self.path / "records.jsonl").open("ab") as fh:
            fh.write(b'{"type": "record", "data": {"record_id": "half')  # a writer died mid-line
        with self.assertLogs("opengeniemaster.memory.store", level="WARNING"):
            m.add(rec("after"))
            self.assertEqual(ids(self.mem().records), ["r0", "r1", "after"])
        self.assertEqual(ids(m.records), ["r0", "r1", "after"])

    def test_query_reads_the_archive_only_when_asked(self):
        m = self.mem()
        m.add(rec("old-ok", task="t-old", step="place"))
        m.add(rec("old-fail", task="t-old", step="place", success=False))
        self.fill(m, 8)
        m.advance()
        self.assertEqual(m.query(task_id="t-old"), [])
        self.assertEqual(ids(m.query(task_id="t-old", include_archived=True)), ["old-ok", "old-fail"])
        self.assertEqual(ids(m.query(task_id="t-old", step_id="place", success=True, include_archived=True)), ["old-ok"])
        self.assertEqual(ids(m.query(task_id="t1", include_archived=True)), [f"r{i}" for i in range(8)])

    def test_in_memory_store_is_not_compacted(self):
        m = TemporaryMemory(None, keep_reflected=1)
        for i in range(10):
            m.add(rec(f"r{i}"))
        m.advance()
        self.assertEqual((len(m.records), m.archived_count, m.compact()), (10, 0, 0))
        self.assertEqual(m.pending(), [])

    def test_archived_evidence_still_supports_memory_entries(self):
        store = MemoryStore(self.path, keep_reflected=2)
        for i in range(8):
            store.temporary.add(rec(f"f{i}", success=False))
        store.temporary.advance()
        self.assertEqual(store.temporary.archived_count, 6)
        self.assertEqual(store.stats()["records"], 8)
        self.assertEqual(store.stats()["archived_records"], 6)
        proposal = Proposal(scope="embodiment", kind="guidance", text="Approach small items from above with the wrist camera.",
                            when={"skill": "pick"}, evidence=["f0", "f1", "f2"])
        decision = SharedAdmission(min_support=2).check_proposal(proposal, store)
        self.assertTrue(decision.admitted, decision.reasons)

    def test_processes_writing_and_compacting_at_once_lose_nothing(self):
        ctx = multiprocessing.get_context("spawn")
        workers = [ctx.Process(target=_writer, args=(str(self.path), name, 40)) for name in ("a", "b", "c")]
        for w in workers:
            w.start()
        for w in workers:
            w.join(60)
            self.assertEqual(w.exitcode, 0)
        m = self.mem(keep=4)
        seen = ids(m.iter_all())
        self.assertEqual(len(seen), 120)
        self.assertEqual(sorted(seen), sorted(f"{n}-{i}" for n in "abc" for i in range(40)))
        self.assertEqual(len(m), 120)
        self.assertGreater(m.archived_count, 0)
        for name in "abc":  # every writer's records keep their order
            mine = [s for s in seen if s.startswith(name)]
            self.assertEqual(mine, [f"{name}-{i}" for i in range(40)])

    def test_cli_compact(self):
        store = MemoryStore(self.path / "memory")
        for i in range(6):
            store.temporary.add(rec(f"r{i}"))
        store.temporary.advance()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["memory", "compact", "--state-dir", str(self.path), "--keep", "2"]), 0)
        self.assertEqual(json.loads(out.getvalue()), {"archived_now": 4, "archived_total": 4, "live": 2})


if __name__ == "__main__":
    unittest.main()
