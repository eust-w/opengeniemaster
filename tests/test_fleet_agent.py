"""Real-fleet inputs: hand-written business records, and the built-in agent driving robot services over HTTP."""

import contextlib
import io
import json
import os
import signal
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from opengeniemaster._serde import SerdeError
from opengeniemaster.cli import main
from opengeniemaster.domain.records import BusinessRecords
from opengeniemaster.embodiment.service import RobotService, SimBackend, make_server
from opengeniemaster.runtime import harness_from_fleet_file
from opengeniemaster.sim.scenes import build


class RecordsInputTest(unittest.TestCase):
    def test_catalog_and_places_as_lists_with_numeric_attributes(self):
        r = BusinessRecords.from_dict({
            "catalog": [{"sku": "cola-330", "name": "cola can", "category": "drink",
                         "attributes": {"volume_ml": 330, "diet": False, "price": 2.5}, "home": "shelf_A", "slot": "r1c1"}],
            "places": [{"loc_id": "shelf_A", "kind": "shelf", "slots": ["r1c1"]}],
        })
        self.assertEqual(r.catalog["cola-330"].attributes, {"volume_ml": "330", "diet": "false", "price": "2.5"})
        self.assertEqual(r.places["shelf_A"].kind, "shelf")
        self.assertEqual([i.sku for i in r.lookup("330")], ["cola-330"])
        self.assertEqual(r.planogram("shelf_A"), [("r1c1", "cola-330")])

    def test_keyed_objects_may_leave_out_their_id(self):
        r = BusinessRecords.from_dict({"catalog": {"cola-330": {"name": "cola", "category": "drink"}},
                                       "places": {"storage": {"kind": "storage"}}})
        self.assertEqual(r.catalog["cola-330"].sku, "cola-330")
        self.assertEqual(r.places["storage"].loc_id, "storage")

    def test_round_trip_of_the_example_is_unchanged(self):
        data = json.loads((Path(__file__).resolve().parents[1] / "examples" / "records.json").read_text(encoding="utf-8"))
        r = BusinessRecords.from_dict(data)
        self.assertEqual(BusinessRecords.from_dict(r.to_dict()).to_dict(), r.to_dict())

    def test_mistakes_are_named(self):
        cases = [
            ({"catalog": [{"name": "cola", "category": "drink"}]}, r"catalog\[0\]: each entry needs a 'sku'"),
            ({"catalog": [{"sku": "a", "name": "n", "category": "c"}] * 2}, r"catalog\[1\]: duplicate sku 'a'"),
            ({"catalog": {"a": {"sku": "b", "name": "n", "category": "c"}}}, r"catalog\.a: sku is 'b'"),
            ({"catalog": {"a": {"sku": "a", "name": "n"}}}, r"missing required field 'category'"),
            ({"catalog": "nope"}, r"expected an object"),
        ]
        for data, pattern in cases:
            with self.subTest(pattern=pattern), self.assertRaisesRegex(SerdeError, pattern):
                BusinessRecords.from_dict(data)

    def test_fleet_file_names_the_records_file_on_errors(self):
        with tempfile.TemporaryDirectory() as d:
            fleet = Path(d) / "fleet.json"
            fleet.write_text(json.dumps({"records": "records.json", "robots": []}), encoding="utf-8")
            (Path(d) / "records.json").write_text(json.dumps({"catalog": [{"name": "x"}]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"records\.json: .*needs a 'sku'"):
                harness_from_fleet_file(fleet)
            (Path(d) / "records.json").write_text("{broken", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"records\.json: not valid JSON"):
                harness_from_fleet_file(fleet)


class GatedBackend(SimBackend):
    def __init__(self, world, robot_id):
        super().__init__(world, robot_id)
        self.started = threading.Event()
        self.release = threading.Event()
        self.stops = 0

    def execute(self, req, mode):
        self.started.set()
        self.release.wait(10)
        return super().execute(req, mode)

    def stop(self):
        self.stops += 1
        super().stop()


def fake_client(turns):
    script = list(turns)

    def stream(**kw):
        message = script.pop(0)(kw)
        return contextlib.nullcontext(SimpleNamespace(get_final_message=lambda: message))

    return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))


def block(type_, **kw):
    return SimpleNamespace(type=type_, **kw)


class AgentOnFleetTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        sc = build("store_deployment", 0)
        self.backend = GatedBackend(sc.world, "wh-01")
        try:
            self.server = make_server(RobotService(self.backend), "127.0.0.1", 0)
        except OSError as exc:
            self.skipTest(f"cannot bind a local port: {exc}")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.backend.release.set)
        self.fleet = self.dir / "fleet.json"
        self.fleet.write_text(json.dumps({"domain": "store", "robots": [
            {"robot_id": "wh-01", "model": "wheeled_humanoid", "endpoint": f"http://127.0.0.1:{self.server.server_address[1]}"}]}),
            encoding="utf-8")
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("OGM_DEBUG", None)

    def run_cli(self, client, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("opengeniemaster.agents.llm_agent.make_client", return_value=client), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_the_agent_drives_a_robot_service(self):
        self.backend.release.set()
        seen = {}

        def turn1(kw):
            return SimpleNamespace(stop_reason="tool_use", content=[block(
                "tool_use", id="t1", name="eep_execute",
                input={"robot_id": "wh-01", "skill": "navigate_to", "args": {"location": "storage"}})])

        def turn2(kw):
            seen["result"] = json.loads(kw["messages"][-1]["content"][0]["content"])
            return SimpleNamespace(stop_reason="end_turn", content=[block("text", text="wh-01 is at storage.")])

        code, out, err = self.run_cli(fake_client([turn1, turn2]), "agent", "--fleet", str(self.fleet),
                                      "--state-dir", str(self.dir / "state"), "go to storage")
        self.assertEqual(code, 0, err)
        self.assertIn("wh-01 is at storage.", out)
        self.assertIn("physical emergency stop", err)
        self.assertIn("[run] turns=2 tool_calls=1", err)
        self.assertNotIn("ground truth", err)
        self.assertTrue(seen["result"]["success"])
        self.assertEqual(self.backend.world.robot("wh-01").location, "storage")
        self.assertTrue((self.dir / "state" / "events.jsonl").exists())

    def test_a_goal_is_required_on_a_fleet(self):
        code, _, err = self.run_cli(fake_client([]), "agent", "--fleet", str(self.fleet))
        self.assertEqual(code, 2)
        self.assertIn("give the goal", err)

    def press_ctrl_c_when_moving(self):
        def press():
            if self.backend.started.wait(5):
                os.kill(os.getpid(), signal.SIGINT)  # a real SIGINT, delivered to the main thread

        threading.Thread(target=press, daemon=True).start()

    @unittest.skipIf(sys.platform == "win32", "needs POSIX signals")
    def test_ctrl_c_during_an_action_stops_the_robot(self):
        # One call: the action runs on the main thread, so the interrupt lands inside the HTTP request.
        def turn1(kw):
            return SimpleNamespace(stop_reason="tool_use", content=[block(
                "tool_use", id="t1", name="eep_execute",
                input={"robot_id": "wh-01", "skill": "navigate_to", "args": {"location": "storage"}})])

        self.press_ctrl_c_when_moving()
        code, _, err = self.run_cli(fake_client([turn1]), "agent", "--fleet", str(self.fleet), "go to storage")
        self.assertEqual(code, 130)
        self.assertIn("!! stopped wh-01", err)
        self.assertNotIn("NOT confirmed", err)
        self.assertEqual(self.backend.stops, 1)
        self.assertTrue(self.backend.world.robot("wh-01").stopped)

    @unittest.skipIf(sys.platform == "win32", "needs POSIX signals")
    def test_ctrl_c_stops_robots_acting_on_other_threads(self):
        # Two lanes: the action runs on a worker thread while the main thread waits for it.
        def turn1(kw):
            return SimpleNamespace(stop_reason="tool_use", content=[
                block("tool_use", id="t1", name="eep_execute",
                      input={"robot_id": "wh-01", "skill": "navigate_to", "args": {"location": "storage"}}),
                block("tool_use", id="t2", name="eep_task_list", input={}),
            ])

        self.press_ctrl_c_when_moving()
        code, _, err = self.run_cli(fake_client([turn1]), "agent", "--fleet", str(self.fleet), "go to storage")
        self.assertEqual(code, 130)
        self.assertIn("!! stopped wh-01", err)
        self.assertEqual(self.backend.stops, 1)


if __name__ == "__main__":
    unittest.main()
