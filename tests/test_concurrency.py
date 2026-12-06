"""Several robots act at once: harness locking, concurrent MCP calls with progress and cancellation, parallel agent tools."""

import json
import queue
import threading
import time
import unittest
from collections import defaultdict
from types import SimpleNamespace

from helpers import create_scenario_task, req, sim
from opengeniemaster.agents.llm_agent import ClaudeAgent
from opengeniemaster.agents.mcp_server import MCPServer
from opengeniemaster.agents.tools import ToolRegistry
from opengeniemaster.eep.errors import Conflict
from opengeniemaster.embodiment.adapters import SimAdapter

PLACES = ["storage", "shelf_A", "shelf_B", "counter", "table_1", "table_2", "dock"]


class GatedAdapter(SimAdapter):
    """Holds every action until the test opens that robot's gate; records overlap and order."""

    def __init__(self, world, *, gated: bool = True, hold_s: float = 0.0):
        super().__init__(world)
        self.gated = gated
        self.hold_s = hold_s
        self.gates: dict[str, threading.Event] = defaultdict(threading.Event)
        self.started: dict[str, threading.Event] = defaultdict(threading.Event)
        self.calls: list[tuple[str, str]] = []
        self.intervals: list[tuple[str, str, float, float]] = []
        self.active = 0
        self.max_active = 0
        self._m = threading.Lock()

    def execute(self, robot, request, mode):
        rid = robot.robot_id
        with self._m:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.calls.append((rid, str(request.args.get("location"))))
        t0 = time.monotonic()
        self.started[rid].set()
        try:
            if self.gated:
                self.gates[rid].wait(10)
            if self.hold_s:
                time.sleep(self.hold_s)
            return super().execute(robot, request, mode)
        finally:
            with self._m:
                self.active -= 1
                self.intervals.append((rid, str(request.args.get("location")), t0, time.monotonic()))


def gated_sim(**kw):
    h, sc = sim("restocking")
    adapter = GatedAdapter(sc.world, **kw)
    for robot in h.fleet:
        robot.adapter = adapter
    return h, sc, adapter


def in_thread(fn, *args, **kwargs):
    out = {}

    def run():
        try:
            out["value"] = fn(*args, **kwargs)
        except BaseException as exc:  # surfaced by the test
            out["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, out


class HarnessConcurrencyTest(unittest.TestCase):
    def test_different_robots_act_at_once(self):
        h, _, adapter = gated_sim()
        t1, r1 = in_thread(h.execute, req("wh-01", "navigate_to", {"location": "storage"}))
        t2, r2 = in_thread(h.execute, req("wh-02", "navigate_to", {"location": "shelf_A"}))
        self.assertTrue(adapter.started["wh-01"].wait(5))
        self.assertTrue(adapter.started["wh-02"].wait(5))  # the second started while the first was still moving
        self.assertEqual(h.busy_robots().keys(), {"wh-01", "wh-02"})
        # the harness stays usable while robots move
        self.assertEqual(len(h.list_tasks()), 0)
        self.assertEqual(h.observe("cart-01").robot_id, "cart-01")
        adapter.gates["wh-01"].set()
        adapter.gates["wh-02"].set()
        t1.join(5)
        t2.join(5)
        self.assertTrue(r1["value"].success and r2["value"].success)
        self.assertEqual(adapter.max_active, 2)
        self.assertEqual(h.busy_robots(), {})
        self.assertEqual({r.robot_id: r.status for r in h.fleet}, {"cart-01": "idle", "wh-01": "idle", "wh-02": "idle"})

    def test_a_robot_that_is_still_acting_answers_robot_busy(self):
        h, _, adapter = gated_sim()
        t, first = in_thread(h.execute, req("wh-01", "navigate_to", {"location": "storage"}))
        self.assertTrue(adapter.started["wh-01"].wait(5))
        fb = h.execute(req("wh-01", "navigate_to", {"location": "shelf_A"}))
        self.assertEqual(fb.failure_reason.code, "robot_busy")
        self.assertTrue(fb.failure_reason.recoverable)
        self.assertEqual(fb.failure_reason.evidence["running"], h.busy_robots()["wh-01"])
        with self.assertRaises(Conflict):
            h.wait("wh-01", 1.0)
        adapter.gates["wh-01"].set()
        t.join(5)
        self.assertTrue(first["value"].success)
        self.assertEqual(adapter.calls, [("wh-01", "storage")])  # the busy request never reached the robot
        self.assertTrue(h.execute(req("wh-01", "navigate_to", {"location": "shelf_A"})).success)

    def test_stop_is_never_held_up_by_a_running_action(self):
        h, sc, adapter = gated_sim()
        task = create_scenario_task(h, sc)
        h.dispatch(task.task_id)
        step = next(s for s in h.get_task(task.task_id).steps if s.assigned_robot)
        rid = step.assigned_robot
        plan = h.suggest_guidance(task.task_id, step.step_id, rid)
        t, out = in_thread(h.execute, req(rid, step.skill, plan["args"], task_id=task.task_id, step_id=step.step_id))
        self.assertTrue(adapter.started[rid].wait(5))
        t0 = time.monotonic()
        stopped = h.stop_robot(rid, "intrusion")
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(stopped["status"], "stopped")
        adapter.gates[rid].set()
        t.join(5)
        self.assertNotIn("error", out)
        self.assertEqual(h.fleet.get(rid).status, "stopped")  # finishing the action does not undo the stop
        self.assertEqual(h.busy_robots(), {})

    def test_an_adapter_failure_releases_the_robot(self):
        h, _, adapter = gated_sim(gated=False)

        def boom(robot, request, mode):
            raise RuntimeError("driver crashed")

        adapter.execute = boom
        with self.assertRaises(RuntimeError):
            h.execute(req("wh-01", "navigate_to", {"location": "storage"}))
        self.assertEqual(h.busy_robots(), {})
        self.assertEqual(h.fleet.get("wh-01").status, "idle")

    def test_many_threads_keep_state_consistent(self):
        h, _, adapter = gated_sim(gated=False)
        registry = ToolRegistry(h)
        errors = []

        def robot_worker(rid):
            for i in range(25):
                try:
                    registry.call("eep_execute", {"robot_id": rid, "skill": "navigate_to",
                                                  "args": {"location": PLACES[i % len(PLACES)]}})
                except Exception as exc:  # pragma: no cover - reported below
                    errors.append(exc)

        def reader():
            for _ in range(60):
                try:
                    registry.call("eep_task_list", {})
                    registry.call("memory_records", {"limit": 5})
                    registry.call("eep_capabilities", {})
                except Exception as exc:  # pragma: no cover - reported below
                    errors.append(exc)

        threads = [threading.Thread(target=robot_worker, args=(r.robot_id,)) for r in h.fleet]
        threads += [threading.Thread(target=reader) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(len(adapter.calls), 75)
        self.assertEqual(len(h.memory.temporary), 75)
        seqs = [r["seq"] for r in h.events.rows]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        self.assertEqual(len(h.events.of_type("execute")), 75)
        self.assertGreaterEqual(adapter.max_active, 1)
        self.assertEqual(h.busy_robots(), {})


class Pipe:
    """Line-oriented stdin for MCPServer.serve that the test feeds over time."""

    def __init__(self):
        self.q: queue.Queue = queue.Queue()

    def send(self, obj):
        self.q.put(json.dumps(obj) + "\n")

    def close(self):
        self.q.put(None)

    def __iter__(self):
        while True:
            line = self.q.get()
            if line is None:
                return
            yield line


class Sink:
    """stdout for MCPServer.serve: collects messages and lets the test wait for them."""

    def __init__(self):
        self.messages: list[dict] = []
        self.cond = threading.Condition()

    def write(self, text):
        with self.cond:
            for line in text.splitlines():
                if line.strip():
                    self.messages.append(json.loads(line))
            self.cond.notify_all()

    def flush(self):
        pass

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                found = [m for m in self.messages if predicate(m)]
                if found:
                    return found
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"timed out; got {self.messages}")
                self.cond.wait(left)

    def responses(self):
        with self.cond:
            return {m["id"]: m for m in self.messages if "id" in m}


def call(msg_id, name, arguments, token=None):
    params = {"name": name, "arguments": arguments}
    if token is not None:
        params["_meta"] = {"progressToken": token}
    return {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "params": params}


def go(robot_id, location):
    return {"robot_id": robot_id, "skill": "navigate_to", "args": {"location": location}}


class MCPConcurrencyTest(unittest.TestCase):
    def start(self, **kw):
        self.h, _, self.adapter = gated_sim()
        self.server = MCPServer(self.h, progress_interval=0.05, **kw)
        self.inp, self.out = Pipe(), Sink()
        self.thread = threading.Thread(target=self.server.serve, args=(self.inp, self.out), daemon=True)
        self.thread.start()
        self.addCleanup(self.finish)

    def finish(self):
        for gate in list(self.adapter.gates.values()):
            gate.set()
        for rid in ("wh-01", "wh-02", "cart-01"):
            self.adapter.gates[rid].set()
        self.inp.close()
        self.thread.join(10)
        self.assertFalse(self.thread.is_alive())

    def result(self, msg_id):
        msg = self.out.wait_for(lambda m: m.get("id") == msg_id)[0]
        return msg["result"]["structuredContent"]

    def test_calls_for_different_robots_run_at_once(self):
        self.start()
        self.inp.send(call(1, "eep_execute", go("wh-01", "storage")))
        self.inp.send(call(2, "eep_execute", go("wh-02", "shelf_A")))
        self.assertTrue(self.adapter.started["wh-01"].wait(5))
        self.assertTrue(self.adapter.started["wh-02"].wait(5))
        # other calls are answered while both robots move
        self.inp.send(call(3, "eep_task_list", {}))
        self.assertEqual(self.result(3)["tasks"], [])
        self.inp.send({"jsonrpc": "2.0", "id": 4, "method": "ping"})
        self.out.wait_for(lambda m: m.get("id") == 4)
        self.adapter.gates["wh-01"].set()
        self.adapter.gates["wh-02"].set()
        self.assertTrue(self.result(1)["success"])
        self.assertTrue(self.result(2)["success"])
        self.assertEqual(self.adapter.max_active, 2)

    def test_calls_for_one_robot_keep_their_order(self):
        self.start()
        self.inp.send(call(1, "eep_execute", go("wh-01", "storage")))
        self.inp.send(call(2, "eep_execute", go("wh-01", "shelf_A")))
        self.assertTrue(self.adapter.started["wh-01"].wait(5))
        time.sleep(0.1)
        self.assertEqual(self.adapter.calls, [("wh-01", "storage")])  # the second waits in the lane, not robot_busy
        self.adapter.gates["wh-01"].set()
        self.assertTrue(self.result(1)["success"])
        self.assertTrue(self.result(2)["success"])
        self.assertEqual(self.adapter.calls, [("wh-01", "storage"), ("wh-01", "shelf_A")])

    def test_stop_does_not_wait_behind_a_running_action(self):
        self.start()
        self.inp.send(call(1, "eep_execute", go("wh-01", "storage")))
        self.assertTrue(self.adapter.started["wh-01"].wait(5))
        self.inp.send(call(2, "eep_robot_stop", {"robot_id": "wh-01", "reason": "person in aisle"}))
        self.assertEqual(self.result(2)["status"], "stopped")  # answered while the action is still held
        self.assertNotIn(1, self.out.responses())
        self.adapter.gates["wh-01"].set()
        self.result(1)

    def test_progress_notifications_while_waiting_and_running(self):
        self.start()
        self.inp.send(call(1, "eep_execute", go("wh-01", "storage"), token="tok-1"))
        self.inp.send(call(2, "eep_execute", go("wh-01", "shelf_A"), token="tok-2"))
        self.assertTrue(self.adapter.started["wh-01"].wait(5))
        queued = self.out.wait_for(lambda m: m.get("method") == "notifications/progress" and m["params"]["progressToken"] == "tok-2")
        self.assertIn("waiting", queued[0]["params"]["message"])
        running = self.out.wait_for(lambda m: m.get("method") == "notifications/progress"
                                    and m["params"]["progressToken"] == "tok-1" and "running" in m["params"]["message"])
        self.assertIn("navigate_to on wh-01", running[0]["params"]["message"])
        self.adapter.gates["wh-01"].set()
        self.result(1)
        self.result(2)
        values = [m["params"]["progress"] for m in self.out.messages
                  if m.get("method") == "notifications/progress" and m["params"]["progressToken"] == "tok-1"]
        self.assertEqual(values, sorted(set(values)))  # strictly increasing

    def test_no_progress_without_a_token(self):
        self.start()
        self.inp.send(call(1, "eep_execute", go("wh-01", "storage")))
        self.assertTrue(self.adapter.started["wh-01"].wait(5))
        time.sleep(0.2)
        self.adapter.gates["wh-01"].set()
        self.result(1)
        self.assertFalse([m for m in self.out.messages if m.get("method") == "notifications/progress"])

    def test_cancelling_a_queued_call_means_it_never_runs(self):
        self.start()
        self.inp.send(call(1, "eep_execute", go("wh-01", "storage")))
        self.inp.send(call(2, "eep_execute", go("wh-01", "shelf_A")))
        self.assertTrue(self.adapter.started["wh-01"].wait(5))
        self.inp.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2, "reason": "changed my mind"}})
        time.sleep(0.1)
        self.adapter.gates["wh-01"].set()
        self.result(1)
        self.inp.send(call(3, "eep_task_list", {}))  # same lane order is irrelevant here; just let the server settle
        self.result(3)
        time.sleep(0.1)
        self.assertEqual(self.adapter.calls, [("wh-01", "storage")])
        self.assertNotIn(2, self.out.responses())
        self.assertEqual(self.h.fleet.get("wh-01").status, "idle")  # a queued call is dropped, nothing is stopped

    def test_cancelling_a_running_action_stops_the_robot(self):
        self.start()
        self.inp.send(call(1, "eep_execute", go("wh-02", "storage")))
        self.assertTrue(self.adapter.started["wh-02"].wait(5))
        with self.assertLogs("opengeniemaster.agents.mcp_server", level="WARNING"):
            self.inp.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                           "params": {"requestId": 1, "reason": "user pressed Esc"}})
            deadline = time.monotonic() + 5
            while self.h.fleet.get("wh-02").status != "stopped" and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(self.h.fleet.get("wh-02").status, "stopped")
        stop = self.h.events.of_type("stop")[-1]["data"]
        self.assertIn("user pressed Esc", stop["reason"])
        self.adapter.gates["wh-02"].set()
        time.sleep(0.2)
        self.assertNotIn(1, self.out.responses())  # a cancelled request gets no answer

    def test_cancel_can_leave_the_robot_running(self):
        self.start(on_cancel="ignore")
        self.inp.send(call(1, "eep_execute", go("wh-02", "storage")))
        self.assertTrue(self.adapter.started["wh-02"].wait(5))
        self.inp.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
        time.sleep(0.1)
        self.adapter.gates["wh-02"].set()
        time.sleep(0.2)
        self.assertEqual(self.h.fleet.get("wh-02").status, "idle")
        self.assertNotIn(1, self.out.responses())

    def test_closing_stdin_still_answers_running_calls(self):
        self.start()
        self.inp.send(call(1, "eep_execute", go("wh-01", "storage")))
        self.assertTrue(self.adapter.started["wh-01"].wait(5))
        self.inp.close()
        time.sleep(0.05)
        self.adapter.gates["wh-01"].set()
        self.thread.join(5)
        self.assertTrue(self.out.responses()[1]["result"]["structuredContent"]["success"])

    def test_interrupting_the_server_stops_robots_that_are_acting(self):
        h, _, adapter = gated_sim()
        server = MCPServer(h, progress_interval=0.05)
        out = Sink()

        def stdin():
            yield json.dumps(call(1, "eep_execute", go("wh-01", "storage"))) + "\n"
            adapter.started["wh-01"].wait(5)
            raise KeyboardInterrupt  # Ctrl-C, or SIGTERM turned into one by `ogm mcp`

        t, result = in_thread(server.serve, stdin(), out)
        deadline = time.monotonic() + 5
        while h.fleet.get("wh-01").status != "stopped" and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(h.fleet.get("wh-01").status, "stopped")
        self.assertIn("MCP server interrupted", h.events.of_type("stop")[-1]["data"]["reason"])
        adapter.gates["wh-01"].set()
        t.join(5)
        self.assertIsInstance(result.get("error"), KeyboardInterrupt)

    def test_lanes(self):
        h, _ = sim("restocking")
        registry = ToolRegistry(h)
        self.assertEqual(registry.lane("eep_execute", {"robot_id": "wh-01"}), "robot:wh-01")
        self.assertEqual(registry.lane("eep_observe", {"robot_id": "wh-02"}), "robot:wh-02")
        self.assertEqual(registry.lane("eep_robot_stop", {"robot_id": "wh-01"}), "safety")
        self.assertEqual(registry.lane("eep_robot_resume", {"robot_id": "wh-01"}), "safety")
        self.assertEqual(registry.lane("eep_execute", {"robot_id": "ghost"}), "global")
        self.assertEqual(registry.lane("eep_task_list", {}), "global")

    def test_invalid_cancel_policy(self):
        with self.assertRaises(ValueError):
            MCPServer(sim()[0], on_cancel="maybe")


def block(type_, **kw):
    return SimpleNamespace(type=type_, **kw)


class AgentParallelToolsTest(unittest.TestCase):
    def turns(self):
        calls = [
            block("tool_use", id="a", name="eep_execute", input=go("wh-01", "storage")),
            block("tool_use", id="b", name="eep_execute", input=go("wh-02", "shelf_A")),
            block("tool_use", id="c", name="eep_execute", input=go("wh-01", "counter")),
            block("tool_use", id="d", name="eep_task_list", input={}),
        ]

        def turn1(kw):
            return SimpleNamespace(stop_reason="tool_use", content=calls)

        def turn2(kw):
            self.results = kw["messages"][-1]["content"]
            return SimpleNamespace(stop_reason="end_turn", content=[block("text", text="done")])

        messages = SimpleNamespace(script=[turn1, turn2])

        def stream(**kw):
            msg = messages.script.pop(0)(kw)
            return _ctx(SimpleNamespace(get_final_message=lambda: msg))

        return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))

    def test_robots_act_in_parallel_and_results_keep_call_order(self):
        h, _, adapter = gated_sim(gated=False, hold_s=0.15)
        run = ClaudeAgent(h, client=self.turns()).run("go")
        self.assertEqual((run.final_text, run.tool_calls), ("done", 4))
        self.assertEqual([r["tool_use_id"] for r in self.results], ["a", "b", "c", "d"])
        self.assertTrue(all(not r.get("is_error") for r in self.results))
        spans = {(rid, loc): (t0, t1) for rid, loc, t0, t1 in adapter.intervals}
        a, b, c = spans[("wh-01", "storage")], spans[("wh-02", "shelf_A")], spans[("wh-01", "counter")]
        self.assertLess(b[0], a[1])  # wh-02 started while wh-01 was still moving
        self.assertGreaterEqual(c[0], a[1])  # wh-01's second call waited for its first
        self.assertEqual(adapter.max_active, 2)

    def test_parallel_tools_can_be_turned_off(self):
        h, _, adapter = gated_sim(gated=False, hold_s=0.05)
        ClaudeAgent(h, client=self.turns(), parallel_tools=False).run("go")
        self.assertEqual(adapter.max_active, 1)
        self.assertEqual([c[1] for c in adapter.calls], ["storage", "shelf_A", "counter"])


class _ctx:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self.value

    def __exit__(self, *exc):
        return False


if __name__ == "__main__":
    unittest.main()
