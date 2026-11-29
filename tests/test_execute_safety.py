"""One action at a time per robot, and a lost connection never makes an action run twice."""

import threading
import time
import unittest

from opengeniemaster.eep.types import ActionResult, ExecutionMode, ExecutionRequest, Feedback, Observation, Outcome
from opengeniemaster.embodiment.adapters import AdapterError, HttpAdapter
from opengeniemaster.embodiment.robots import make_robot
from opengeniemaster.embodiment.service import RobotBackend, RobotService, make_server


class SlowBackend(RobotBackend):
    """Counts actions and holds each one until the test lets it finish."""

    robot_id = "g2-01"

    def __init__(self, fail: bool = False) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.runs: list[str] = []
        self.concurrent = 0
        self.max_concurrent = 0
        self.stops = 0
        self.fail = fail
        self._lock = threading.Lock()

    def execute(self, req: ExecutionRequest, mode: ExecutionMode) -> Feedback:
        with self._lock:
            self.runs.append(req.request_id or "")
            self.concurrent += 1
            self.max_concurrent = max(self.max_concurrent, self.concurrent)
        self.started.set()
        try:
            self.release.wait(10)
            if self.fail:
                raise RuntimeError("arm fault")
            return Feedback(request_id=req.request_id or "", robot_id=self.robot_id, success=True,
                            observation=Observation(robot_id=self.robot_id, t=1.0),
                            action_result=ActionResult(skill=req.skill, mode=mode, outcome=Outcome.SUCCESS))
        finally:
            with self._lock:
                self.concurrent -= 1

    def observe(self, camera="head", location=None) -> Observation:
        return Observation(robot_id=self.robot_id, t=0.0, camera=camera)

    def stop(self) -> None:
        self.stops += 1


def body(rid: str | None) -> dict:
    return {"request": ExecutionRequest(robot_id="g2-01", skill="pick", args={"sku": "cola-330"}, request_id=rid).to_dict()}


def in_thread(fn, *args):
    out: dict = {}
    t = threading.Thread(target=lambda: out.setdefault("value", fn(*args)), daemon=True)
    t.start()
    return t, out


class RobotServiceSerializationTest(unittest.TestCase):
    def setUp(self):
        self.backend = SlowBackend()
        self.service = RobotService(self.backend, inflight_wait_s=5)

    def test_a_second_action_is_refused_while_one_runs_but_stop_is_not(self):
        t, first = in_thread(self.service.handle, "POST", "/eep/v0/execute", body("req-1"))
        self.assertTrue(self.backend.started.wait(5))
        status, payload = self.service.handle("POST", "/eep/v0/execute", body("req-2"))
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "robot_busy")
        self.assertEqual(payload["error"]["running"], "req-1")
        self.assertEqual(self.service.handle("POST", "/eep/v0/stop", {})[0], 200)  # never blocked by the action
        self.assertEqual(self.service.handle("POST", "/eep/v0/observe", {})[0], 200)
        self.assertEqual(self.backend.stops, 1)
        self.backend.release.set()
        t.join(5)
        self.assertEqual(first["value"][0], 200)
        self.assertEqual(self.service.handle("POST", "/eep/v0/execute", body("req-2"))[0], 200)  # free again
        self.assertEqual(self.backend.runs, ["req-1", "req-2"])
        self.assertEqual(self.backend.max_concurrent, 1)

    def test_requests_without_an_id_are_serialized_too(self):
        t, _ = in_thread(self.service.handle, "POST", "/eep/v0/execute", body(None))
        self.assertTrue(self.backend.started.wait(5))
        self.assertEqual(self.service.handle("POST", "/eep/v0/execute", body(None))[0], 409)
        self.backend.release.set()
        t.join(5)
        self.assertEqual(self.backend.runs, [""])

    def test_a_repeated_request_id_returns_the_stored_result(self):
        self.backend.release.set()
        status, first = self.service.handle("POST", "/eep/v0/execute", body("req-1"))
        self.assertEqual(status, 200)
        status, again = self.service.handle("POST", "/eep/v0/execute", body("req-1"))
        self.assertEqual(status, 200)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["feedback"], first["feedback"])
        self.assertEqual(self.backend.runs, ["req-1"])

    def test_a_repeated_request_waits_for_the_running_one(self):
        t, first = in_thread(self.service.handle, "POST", "/eep/v0/execute", body("req-1"))
        self.assertTrue(self.backend.started.wait(5))
        t2, again = in_thread(self.service.handle, "POST", "/eep/v0/execute", body("req-1"))
        time.sleep(0.05)
        self.assertNotIn("value", again)  # still waiting, not refused
        self.backend.release.set()
        t.join(5)
        t2.join(5)
        self.assertEqual(again["value"][0], 200)
        self.assertTrue(again["value"][1]["replayed"])
        self.assertEqual(self.backend.runs, ["req-1"])

    def test_waiting_too_long_reports_in_progress(self):
        service = RobotService(self.backend, inflight_wait_s=0.05)
        t, _ = in_thread(service.handle, "POST", "/eep/v0/execute", body("req-1"))
        self.assertTrue(self.backend.started.wait(5))
        status, payload = service.handle("POST", "/eep/v0/execute", body("req-1"))
        self.assertEqual((status, payload["error"]["code"]), (409, "in_progress"))
        self.backend.release.set()
        t.join(5)

    def test_failed_actions_are_remembered(self):
        backend = SlowBackend(fail=True)
        backend.release.set()
        service = RobotService(backend)
        self.assertEqual(service.handle("POST", "/eep/v0/execute", body("req-1"))[0], 500)
        status, payload = service.handle("POST", "/eep/v0/execute", body("req-1"))
        self.assertEqual((status, payload["replayed"]), (500, True))
        self.assertEqual(backend.runs, ["req-1"])  # the arm is not moved again after a fault

    def test_memory_of_finished_requests_is_bounded(self):
        self.backend.release.set()
        service = RobotService(self.backend, remember=3)
        for i in range(10):
            service.handle("POST", "/eep/v0/execute", body(f"req-{i}"))
        self.assertEqual(list(service._done), ["req-7", "req-8", "req-9"])
        self.assertTrue(service.handle("POST", "/eep/v0/execute", body("req-9"))[1]["replayed"])

    def test_health_advertises_deduplication(self):
        self.assertIn("idempotent_execute", self.service.handle("GET", "/eep/v0/health", None)[1]["features"])

    def test_concurrent_http_clients(self):
        try:
            server = make_server(self.service, "127.0.0.1", 0)
        except OSError as exc:
            self.skipTest(f"cannot bind a local port: {exc}")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}"
            robot = make_robot("g2-01", "wheeled_humanoid", HttpAdapter(url))
            results = []
            threads = [threading.Thread(target=lambda i=i: results.append(robot.adapter.execute(
                robot, ExecutionRequest(robot_id="g2-01", skill="pick", request_id=f"req-{i}"), ExecutionMode.LANGUAGE)))
                for i in range(4)]
            for t in threads:
                t.start()
            self.assertTrue(self.backend.started.wait(5))
            time.sleep(0.2)
            self.backend.release.set()
            for t in threads:
                t.join(10)
            codes = sorted(fb.failure_reason.code if fb.failure_reason else "ok" for fb in results)
            self.assertEqual(codes, ["ok", "robot_busy", "robot_busy", "robot_busy"])
            self.assertEqual(self.backend.max_concurrent, 1)
            busy = next(fb for fb in results if fb.failure_reason)
            self.assertTrue(busy.failure_reason.recoverable)
            self.assertIn("running", busy.failure_reason.evidence)
        finally:
            server.shutdown()
            server.server_close()


class LossyTransport:
    """Delivers the request, then loses the answer the first ``drops`` times."""

    def __init__(self, service: RobotService, drops: int, features: bool = True):
        self.inner = service.as_transport()
        self.drops = drops
        self.features = features

    def __call__(self, method, url, body, timeout):
        if url.endswith("/health") and not self.features:
            return {"ok": True, "protocol": "open-eep/0.1", "robot_id": "g2-01"}  # an older service
        out = self.inner(method, url, body, timeout)
        if url.endswith("/execute") and self.drops > 0:
            self.drops -= 1
            raise AdapterError("connection reset by peer")
        return out


class AdapterExecuteRetryTest(unittest.TestCase):
    def setUp(self):
        self.backend = SlowBackend()
        self.backend.release.set()
        self.service = RobotService(self.backend)

    def adapter(self, transport, **kw):
        adapter = HttpAdapter("http://g2", transport=transport, backoff_s=0, **kw)
        return adapter, make_robot("g2-01", "wheeled_humanoid", adapter)

    def test_lost_answer_is_asked_again_without_moving_twice(self):
        adapter, robot = self.adapter(LossyTransport(self.service, drops=2))
        fb = adapter.execute(robot, ExecutionRequest(robot_id="g2-01", skill="pick", request_id="req-1"), ExecutionMode.LANGUAGE)
        self.assertTrue(fb.success)
        self.assertEqual(self.backend.runs, ["req-1"])

    def test_gives_up_after_the_retry_budget(self):
        adapter, robot = self.adapter(LossyTransport(self.service, drops=10), execute_retries=2)
        fb = adapter.execute(robot, ExecutionRequest(robot_id="g2-01", skill="pick", request_id="req-1"), ExecutionMode.LANGUAGE)
        self.assertEqual(fb.failure_reason.code, "service_unavailable")
        self.assertEqual(self.backend.runs, ["req-1"])

    def test_older_service_is_never_asked_twice(self):
        transport = LossyTransport(self.service, drops=1, features=False)
        calls = []
        adapter, robot = self.adapter(lambda m, u, b, t: (calls.append(u), transport(m, u, b, t))[1])
        fb = adapter.execute(robot, ExecutionRequest(robot_id="g2-01", skill="pick", request_id="req-1"), ExecutionMode.LANGUAGE)
        self.assertEqual(fb.failure_reason.code, "service_unavailable")
        self.assertEqual(sum(u.endswith("/execute") for u in calls), 1)

    def test_request_without_id_is_never_asked_twice(self):
        adapter, robot = self.adapter(LossyTransport(self.service, drops=1))
        fb = adapter.execute(robot, ExecutionRequest(robot_id="g2-01", skill="pick"), ExecutionMode.LANGUAGE)
        self.assertEqual(fb.failure_reason.code, "service_unavailable")
        self.assertEqual(len(self.backend.runs), 1)

    def test_health_failure_is_not_cached_as_unsupported(self):
        flaky = {"health_down": True}
        inner = LossyTransport(self.service, drops=1)

        def transport(m, u, b, t):
            if u.endswith("/health") and flaky["health_down"]:
                raise AdapterError("connection refused")
            return inner(m, u, b, t)

        adapter, robot = self.adapter(transport, retries=0)
        self.assertFalse(adapter.supports_idempotent_execute())
        flaky["health_down"] = False
        self.assertTrue(adapter.supports_idempotent_execute())

    def test_busy_robot_is_recoverable_through_the_harness_playbook(self):
        from opengeniemaster.harness import recovery

        self.assertEqual([r.name for r in recovery.plan("robot_busy", "pick")][:1], ["wait_for_service"])


if __name__ == "__main__":
    unittest.main()
