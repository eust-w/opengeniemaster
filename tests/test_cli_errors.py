"""Wrong arguments and bad input files end in one clear line, not a traceback."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import create_scenario_task, sim
from opengeniemaster.cli import main
from opengeniemaster.harness.orchestrator import GENIEMASTER, ScriptedOrchestrator
from opengeniemaster.replay import replay
from opengeniemaster.runtime import harness_from_fleet_file


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(list(argv))
        except SystemExit as exc:  # argparse rejects the arguments itself
            code = exc.code
    return code, out.getvalue(), err.getvalue()


class CliErrorTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("OGM_DEBUG", None)

    def write(self, name: str, data) -> str:
        path = self.dir / name
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return str(path)

    def assert_clean_error(self, result, *fragments):
        code, out, err = result
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)
        self.assertTrue(err.startswith("error: "), err)
        for fragment in fragments:
            self.assertIn(fragment, err)

    def test_unknown_scenario(self):
        result = run_cli("demo", "--scenario", "nope")
        self.assert_clean_error(result, "unknown scenario 'nope'", "restocking")
        self.assertEqual(result[1], "")  # nothing printed before the check

    def test_fleet_file_problems(self):
        self.assert_clean_error(run_cli("mcp", "--fleet", str(self.dir / "missing.json")), "missing.json")
        self.assert_clean_error(run_cli("mcp", "--fleet", self.write("a.json", "not json")), "not valid JSON")
        self.assert_clean_error(run_cli("mcp", "--fleet", self.write("b.json", {"robots": [{"robot_id": "a"}]})),
                                "robots[0] is missing model, endpoint")
        self.assert_clean_error(run_cli("mcp", "--fleet", self.write("c.json", {"domain": "nope", "robots": []})), "unknown domain")
        robot = {"robot_id": "a", "model": "wheeled_humanoid", "endpoint": "http://127.0.0.1:9"}
        self.assert_clean_error(run_cli("mcp", "--fleet", self.write("d.json", {"robots": [dict(robot, model="zzz")]})),
                                "unknown robot model 'zzz'")
        with self.assertRaisesRegex(ValueError, "duplicate robot_id 'a'"):
            harness_from_fleet_file(self.write("e.json", {"robots": [robot, robot]}))
        with self.assertRaisesRegex(ValueError, "'robots' list"):
            harness_from_fleet_file(self.write("f.json", ["not", "an", "object"]))
        self.assertEqual(len(list(harness_from_fleet_file(self.write("g.json", {"robots": [robot]})).fleet)), 1)

    def test_replay_does_not_pass_on_a_missing_or_empty_log(self):
        self.assert_clean_error(run_cli("replay", str(self.dir / "missing.jsonl")), "No such event log")
        self.assert_clean_error(run_cli("dataset", str(self.dir / "missing.jsonl"), "--out", str(self.dir / "o.jsonl")),
                                "No such event log")
        self.assert_clean_error(run_cli("replay", self.write("bad.jsonl", "garbage\n")), "invalid JSON line")
        code, out, _ = run_cli("replay", self.write("empty.jsonl", ""))
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])
        self.assertFalse(replay([], scenario="restocking").ok)

    def test_replay_still_passes_on_a_real_log(self):
        h, sc = sim("item_retrieval")
        task = create_scenario_task(h, sc)
        ScriptedOrchestrator(h, GENIEMASTER).run(task.task_id)
        log = self.write("events.jsonl", "".join(json.dumps(r, default=str) + "\n" for r in h.events.rows))
        code, out, _ = run_cli("replay", log, "--scenario", "item_retrieval")
        self.assertEqual(code, 0, out)
        self.assertTrue(json.loads(out)["ok"])

    def test_counts_must_be_positive(self):
        for argv in (["demo", "--trials", "0"], ["demo", "--rounds", "-1"], ["bench", "--trials", "0"], ["bench", "--hours", "0"]):
            code, _, err = run_cli(*argv)
            self.assertEqual(code, 2, argv)
            self.assertIn("must be", err)

    def test_debug_switch_keeps_the_traceback(self):
        os.environ["OGM_DEBUG"] = "1"
        with self.assertRaises(KeyError), contextlib.redirect_stdout(io.StringIO()):
            main(["demo", "--scenario", "nope"])

    def test_interrupt_exits_quietly(self):
        with mock.patch("opengeniemaster.cli.cmd_scenarios", side_effect=KeyboardInterrupt):
            code, _, err = run_cli("scenarios")
        self.assertEqual(code, 130)
        self.assertEqual(err, "")


if __name__ == "__main__":
    unittest.main()
