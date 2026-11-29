"""Robot-side EEP execution service (reference implementation).

A real robot exposes its execution services (policy inference, robot
control, perception/detectors) through a small HTTP/JSON surface that
:class:`~opengeniemaster.embodiment.adapters.HttpAdapter` calls::

    POST /eep/v0/execute  {"request": ExecutionRequest, "mode": "language"} -> {"feedback": Feedback}
                          (409 robot_busy while another action runs; a repeated request_id returns the stored result)
    POST /eep/v0/observe  {"camera": "head", "location": null}            -> {"observation": Observation}
    POST /eep/v0/check    {"criterion": "on_slot", "args": {...}, "close_range": false} -> {"result": CriterionResult}
    GET  /eep/v0/state                                                   -> {"state": {...}}
    GET  /eep/v0/health                                                  -> {"ok": true, "protocol": "open-eep/0.1"}
    POST /eep/v0/stop | /eep/v0/resume                                   -> {"ok": true}

Integrators implement :class:`RobotBackend` (wrapping their VLA server, WBC
controller and detectors) and run :func:`serve`. Request handling lives in
:meth:`RobotService.handle`, independent of the socket server.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .._serde import SerdeError
from ..eep.types import (
    PROTOCOL_VERSION,
    CriterionResult,
    ExecutionMode,
    ExecutionRequest,
    Feedback,
    Observation,
)

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 8 * 1024 * 1024  # observations may carry inline images; anything larger is refused
FEATURES = ("idempotent_execute",)


class RobotBackend:
    """What a robot must provide. Override every method."""

    robot_id: str = "robot"

    def execute(self, req: ExecutionRequest, mode: ExecutionMode) -> Feedback:  # pragma: no cover - interface
        raise NotImplementedError

    def observe(self, camera: str = "head", location: str | None = None) -> Observation:  # pragma: no cover
        raise NotImplementedError

    def check(self, criterion: str, args: dict[str, Any], close_range: bool = False) -> CriterionResult:  # pragma: no cover
        raise NotImplementedError

    def state(self) -> dict[str, Any]:
        return {}

    def stop(self) -> None:
        pass

    def resume(self) -> None:
        pass


class SimBackend(RobotBackend):
    """Exposes one robot of a :class:`~opengeniemaster.sim.world.SimWorld` as a service."""

    def __init__(self, world, robot_id: str) -> None:
        self.world = world
        self.robot_id = robot_id
        self._lock = threading.Lock()

    def execute(self, req: ExecutionRequest, mode: ExecutionMode) -> Feedback:
        with self._lock:
            return self.world.execute(self.robot_id, req, mode)

    def observe(self, camera: str = "head", location: str | None = None) -> Observation:
        with self._lock:
            return self.world.observe(self.robot_id, camera=camera, location=location)

    def check(self, criterion: str, args: dict[str, Any], close_range: bool = False) -> CriterionResult:
        with self._lock:
            result, _ = self.world.check(self.robot_id, criterion, args, close_range=close_range)
            return result

    def state(self) -> dict[str, Any]:
        r = self.world.robot(self.robot_id)
        return {"location": r.location, "holding": r.holding is not None, "clock_s": round(r.clock, 2), "stopped": r.stopped}

    def stop(self) -> None:
        self.world.robot(self.robot_id).stopped = True

    def resume(self) -> None:
        self.world.robot(self.robot_id).stopped = False


class RobotService:
    """Request handling for one robot.

    A robot executes one action at a time: an ``execute`` that arrives while
    another is running gets 409 ``robot_busy`` (``observe``, ``state`` and
    especially ``stop`` are never held up by a running action). Executions
    are deduplicated by ``request_id``: asking again for a request that
    already finished returns its stored response instead of moving the robot
    a second time, and asking for one that is still running waits up to
    ``inflight_wait_s`` for it (409 ``in_progress`` after that). This lets
    the harness retry an ``execute`` whose connection was lost.
    """

    def __init__(self, backend: RobotBackend, *, token: str | None = None, remember: int = 256,
                 inflight_wait_s: float = 30.0) -> None:
        self.backend = backend
        self.token = token
        self.remember = max(1, int(remember))
        self.inflight_wait_s = max(0.0, float(inflight_wait_s))
        self._guard = threading.Lock()  # protects the fields below; never held while the robot moves
        self._running: str | None = None  # request id of the action in progress ("" for one without an id)
        self._inflight: dict[str, threading.Event] = {}
        self._done: OrderedDict[str, tuple[int, dict[str, Any]]] = OrderedDict()

    def _execute(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        req = ExecutionRequest.from_dict(body["request"])
        if req.robot_id != self.backend.robot_id:
            return 400, {"error": {"code": "wrong_robot", "message": f"this service controls {self.backend.robot_id}, not {req.robot_id}"}}
        mode = ExecutionMode(body.get("mode") or (req.mode.value if req.mode else "language"))
        rid = req.request_id or ""
        with self._guard:
            if rid and rid in self._done:
                self._done.move_to_end(rid)
                status, payload = self._done[rid]
                return status, dict(payload, replayed=True)
            waiting = self._inflight.get(rid) if rid else None
            if waiting is None:
                if self._running is not None:
                    return 409, {"error": {"code": "robot_busy", "message": f"{self.backend.robot_id} is executing another request",
                                           "running": self._running or None}}
                self._running = rid
                if rid:
                    self._inflight[rid] = threading.Event()
        if waiting is not None:  # the same request again while it still runs: wait for its result
            waiting.wait(self.inflight_wait_s)
            with self._guard:
                if rid in self._done:
                    status, payload = self._done[rid]
                    return status, dict(payload, replayed=True)
            return 409, {"error": {"code": "in_progress", "message": f"request {rid} is still running", "running": rid}}
        status, payload = 500, {"error": {"code": "backend_error", "message": "backend did not answer"}}
        try:
            try:
                status, payload = 200, {"feedback": self.backend.execute(req, mode).to_dict()}
            except (KeyError, ValueError, SerdeError) as exc:
                status, payload = 400, {"error": {"code": "invalid_request", "message": str(exc)}}
            except Exception as exc:  # backend failure: report, keep serving
                log.exception("backend error")
                status, payload = 500, {"error": {"code": "backend_error", "message": str(exc)}}
        finally:
            with self._guard:
                self._running = None
                if rid:
                    # Failures are remembered too: the action may have moved the robot before it failed.
                    self._done[rid] = (status, payload)
                    while len(self._done) > self.remember:
                        self._done.popitem(last=False)
                    self._inflight.pop(rid).set()
        return status, payload

    def handle(self, method: str, path: str, body: Any, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        if self.token and not self.authorized(headers):
            return 401, {"error": {"code": "unauthorized", "message": "missing or invalid bearer token"}}
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return 400, {"error": {"code": "invalid_request", "message": "request body must be a JSON object"}}
        try:
            if method == "GET" and path == "/eep/v0/health":
                return 200, {"ok": True, "protocol": PROTOCOL_VERSION, "robot_id": self.backend.robot_id, "features": list(FEATURES)}
            if method == "GET" and path == "/eep/v0/state":
                return 200, {"state": self.backend.state()}
            if method == "POST" and path == "/eep/v0/execute":
                return self._execute(body)
            if method == "POST" and path == "/eep/v0/observe":
                obs = self.backend.observe(camera=body.get("camera") or "head", location=body.get("location"))
                return 200, {"observation": obs.to_dict()}
            if method == "POST" and path == "/eep/v0/check":
                res = self.backend.check(body["criterion"], dict(body.get("args") or {}), bool(body.get("close_range")))
                return 200, {"result": res.to_dict()}
            if method == "POST" and path == "/eep/v0/stop":
                self.backend.stop()
                return 200, {"ok": True}
            if method == "POST" and path == "/eep/v0/resume":
                self.backend.resume()
                return 200, {"ok": True}
        except (KeyError, ValueError, SerdeError) as exc:
            return 400, {"error": {"code": "invalid_request", "message": str(exc)}}
        except Exception as exc:  # backend failure: report, keep serving
            log.exception("backend error")
            return 500, {"error": {"code": "backend_error", "message": str(exc)}}
        return 404, {"error": {"code": "not_found", "message": f"{method} {path}"}}

    def authorized(self, headers: dict[str, str] | None) -> bool:
        if not self.token:
            return True
        lowered = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        # constant-time comparison so that the token cannot be recovered from response timing
        return hmac.compare_digest(lowered.get("authorization", "").encode("utf-8"), f"Bearer {self.token}".encode())

    def as_transport(self):
        """In-process transport for :class:`HttpAdapter` (no sockets needed)."""

        def transport(method: str, url: str, body: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
            from urllib.parse import urlparse

            from .adapters import AdapterError

            status, payload = self.handle(method, urlparse(url).path, body, {"Authorization": f"Bearer {self.token}"} if self.token else None)
            if status >= 400:
                raise AdapterError(f"HTTP {status}: {payload}", status=status, payload=payload)
            return payload

        return transport


def make_server(service: RobotService, host: str = "127.0.0.1", port: int = 8765, *,
                max_body: int = MAX_BODY_BYTES) -> ThreadingHTTPServer:
    if not service.token and not _is_loopback(host):
        log.warning("serving %s on %s without a bearer token: anyone on the network can command this robot",
                    service.backend.robot_id, host)

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _dispatch(self, method: str) -> None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0:
                self._reply(400, {"error": {"code": "invalid_request", "message": "invalid Content-Length"}})
                return
            if length > max_body:
                self.close_connection = True
                self._reply(413, {"error": {"code": "payload_too_large", "message": f"body exceeds {max_body} bytes"}})
                return
            if length and not service.authorized(dict(self.headers.items())):
                # do not read (or parse) bodies from unauthenticated clients
                self.close_connection = True
                self._reply(401, {"error": {"code": "unauthorized", "message": "missing or invalid bearer token"}})
                return
            body = None
            if length:
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    self._reply(400, {"error": {"code": "invalid_json", "message": "body is not JSON"}})
                    return
            status, payload = service.handle(method, self.path.split("?", 1)[0], body, dict(self.headers.items()))
            self._reply(status, payload)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("%s - %s", self.address_string(), fmt % args)

    return ThreadingHTTPServer((host, port), Handler)


def _is_loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return host == "localhost"
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def serve(service: RobotService, host: str = "127.0.0.1", port: int = 8765) -> None:
    server = make_server(service, host, port)
    log.info("EEP robot service for %s on http://%s:%d", service.backend.robot_id, host, server.server_address[1])
    try:
        server.serve_forever()
    finally:
        server.server_close()
