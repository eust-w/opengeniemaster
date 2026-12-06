"""Model Context Protocol server (stdio, JSON-RPC 2.0) exposing EEP as tools.

GenieMaster's EEP is described as inspired by MCP's tool abstraction; here
EEP is served *over* MCP so that any MCP-capable coding agent (Claude Code,
Codex, ...) can act as the harness's coding agent. Implemented with the
standard library only: newline-delimited JSON-RPC messages on stdin/stdout,
logs on stderr.

``serve`` answers tool calls concurrently. Each robot has its own ordering
lane (see :meth:`ToolRegistry.lane`): calls for different robots run at the
same time, calls for one robot run in the order they arrived, and stop /
resume never wait behind a running action. A call that carries a
``progressToken`` gets ``notifications/progress`` while it waits and runs,
which also keeps clients from timing it out. ``notifications/cancelled``
drops a call that has not started; for an ``eep_execute`` that is already
running it stops the robot (``on_cancel="stop"``, the default), because an
interrupted action should not keep moving unattended.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import IO, TYPE_CHECKING, Any

from .. import __version__
from ..eep.errors import EEPError
from .prompts import OPERATOR_PROMPT, REFLECTION_PROMPT, SERVER_INSTRUCTIONS
from .tools import ToolRegistry

if TYPE_CHECKING:  # pragma: no cover
    from ..harness.harness import Harness

log = logging.getLogger(__name__)

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LATEST = SUPPORTED_VERSIONS[0]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class RPCError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass
class _Call:
    """A tools/call that is waiting in its lane or running."""

    msg_id: Any
    name: str
    arguments: dict[str, Any]
    lane: str
    progress_token: Any = None
    submitted: float = field(default_factory=time.monotonic)
    started: float | None = None
    cancelled: bool = False
    last_progress: float = -1.0


class MCPServer:
    def __init__(self, harness: "Harness", *, name: str = "opengeniemaster", on_cancel: str = "stop",
                 progress_interval: float = 5.0) -> None:
        if on_cancel not in ("stop", "ignore"):
            raise ValueError("on_cancel must be 'stop' or 'ignore'")
        self.harness = harness
        self.registry = ToolRegistry(harness)
        self.name = name
        self.protocol_version = LATEST
        self.initialized = False
        self.on_cancel = on_cancel
        self.progress_interval = max(0.05, float(progress_interval))
        self._out: IO[str] | None = None
        self._write_lock = threading.Lock()
        self._closed = False
        self._calls: dict[str, _Call] = {}  # keyed by the JSON form of the request id
        self._calls_lock = threading.Lock()
        self._lanes: dict[str, ThreadPoolExecutor] = {}
        self._done = threading.Event()

    # ------------------------------------------------------------- dispatch

    def handle(self, message: Any) -> Any:
        """Handle one decoded JSON-RPC message (or batch); returns the response or None."""
        if isinstance(message, list):
            if not message:
                return _error(None, INVALID_REQUEST, "empty batch")
            responses = [r for r in (self.handle(m) for m in message) if r is not None]
            return responses or None
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, INVALID_REQUEST, "expected a JSON-RPC 2.0 object")
        method = message.get("method")
        msg_id = message.get("id")
        is_notification = "id" not in message
        if method is None:
            if "result" in message or "error" in message:
                return None  # a response to a server-initiated request; nothing to do
            return _error(msg_id, INVALID_REQUEST, "missing method")
        if not isinstance(method, str):
            return None if is_notification else _error(msg_id, INVALID_REQUEST, "method must be a string")
        params = message.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return None if is_notification else _error(msg_id, INVALID_PARAMS, "params must be an object")
        try:
            result = self._dispatch(method, params)
        except RPCError as exc:
            return None if is_notification else _error(msg_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # pragma: no cover - defensive
            log.error("internal error in %s: %s\n%s", method, exc, traceback.format_exc())
            return None if is_notification else _error(msg_id, INTERNAL_ERROR, str(exc))
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            requested = str(params.get("protocolVersion") or LATEST)
            self.protocol_version = requested if requested in SUPPORTED_VERSIONS else LATEST
            return {
                "protocolVersion": self.protocol_version,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                    "logging": {},
                },
                "serverInfo": {"name": self.name, "title": "OpenGenieMaster EEP", "version": __version__},
                "instructions": SERVER_INSTRUCTIONS,
            }
        if method == "notifications/initialized":
            self.initialized = True
            return None
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return {}
        if method == "logging/setLevel":
            level = str(params.get("level", "info")).upper()
            logging.getLogger("opengeniemaster").setLevel(getattr(logging, level, logging.INFO))
            return {}
        if method == "tools/list":
            return {"tools": [t.mcp() for t in self.registry.list()]}
        if method == "tools/call":
            return self._call_tool(params)
        if method == "resources/list":
            return {"resources": self._resources()}
        if method == "resources/templates/list":
            return {"resourceTemplates": [{"uriTemplate": "ogm://tasks/{task_id}", "name": "task", "title": "Task continuity state",
                                           "mimeType": "application/json"}]}
        if method == "resources/read":
            return self._read_resource(str(params.get("uri", "")))
        if method == "prompts/list":
            return {"prompts": [
                {"name": "geniemaster_operator", "title": "Operate robots through EEP",
                 "description": "Operating procedure for a coding agent driving the harness.",
                 "arguments": [{"name": "goal", "description": "What the robots should accomplish", "required": False}]},
                {"name": "geniemaster_reflect", "title": "Reflect into long-term memory",
                 "description": "Review recent execution records and propose evidence-backed instructions.", "arguments": []},
            ]}
        if method == "prompts/get":
            return self._get_prompt(str(params.get("name", "")), params.get("arguments") or {})
        if method == "completion/complete":
            return {"completion": {"values": [], "hasMore": False}}
        raise RPCError(METHOD_NOT_FOUND, f"method not found: {method}")

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str):
            raise RPCError(INVALID_PARAMS, "tools/call needs a tool name")
        if name not in self.registry.tools:
            raise RPCError(INVALID_PARAMS, f"unknown tool: {name}")
        arguments = params.get("arguments")
        if arguments is not None and not isinstance(arguments, dict):
            raise RPCError(INVALID_PARAMS, "tool arguments must be an object")
        try:
            result = self.registry.call(name, arguments)
        except EEPError as exc:
            payload = {"error": exc.to_dict()}
            return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "structuredContent": payload,
                    "isError": True}
        text = json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)
        out: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": False}
        if isinstance(result, dict):
            out["structuredContent"] = result
        return out

    def _resources(self) -> list[dict[str, Any]]:
        with self.harness._lock:
            return self._resources_locked()

    def _resources_locked(self) -> list[dict[str, Any]]:
        res = [
            {"uri": "ogm://capabilities", "name": "capabilities", "title": "Capability contract", "mimeType": "application/json"},
            {"uri": "ogm://memory/long-term", "name": "long-term-memory", "title": "Long-term memory", "mimeType": "application/json"},
            {"uri": "ogm://tasks", "name": "tasks", "title": "Tasks", "mimeType": "application/json"},
        ]
        for task in self.harness.list_tasks():
            res.append({"uri": f"ogm://tasks/{task.task_id}", "name": task.task_id, "title": task.goal[:80], "mimeType": "application/json"})
        return res

    def _read_resource(self, uri: str) -> dict[str, Any]:
        with self.harness._lock:
            return self._read_resource_locked(uri)

    def _read_resource_locked(self, uri: str) -> dict[str, Any]:
        h = self.harness
        if uri == "ogm://capabilities":
            data: Any = h.capabilities()
        elif uri == "ogm://memory/long-term":
            data = {"version": h.memory.long_term.version, "entries": [e.brief() for e in h.memory.long_term.admitted()]}
        elif uri == "ogm://tasks":
            data = {"tasks": [t.summary() for t in h.list_tasks()]}
        elif uri.startswith("ogm://tasks/"):
            try:
                task = h.get_task(uri.rsplit("/", 1)[-1])
            except EEPError as exc:
                raise RPCError(INVALID_PARAMS, exc.message) from None
            data = task.to_dict()
        else:
            raise RPCError(INVALID_PARAMS, f"unknown resource: {uri}")
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, ensure_ascii=False, default=str)}]}

    def _get_prompt(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "geniemaster_operator":
            text = OPERATOR_PROMPT
            if arguments.get("goal"):
                text += f"\n\nGoal: {arguments['goal']}"
            return {"description": "Operate robots through EEP", "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
        if name == "geniemaster_reflect":
            return {"description": "Reflect into long-term memory",
                    "messages": [{"role": "user", "content": {"type": "text", "text": REFLECTION_PROMPT}}]}
        raise RPCError(INVALID_PARAMS, f"unknown prompt: {name}")

    # ---------------------------------------------------------------- serve

    def serve(self, stdin: IO[str] | None = None, stdout: IO[str] | None = None) -> None:
        inp = stdin or sys.stdin
        self._out = stdout or sys.stdout
        ticker = threading.Thread(target=self._tick, name="mcp-progress", daemon=True)
        ticker.start()
        try:
            for line in inp:
                if self._closed:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError as exc:
                    self._send(_error(None, PARSE_ERROR, f"parse error: {exc}"))
                    continue
                self._receive(message)
        except KeyboardInterrupt:
            # The server is being shut down (Ctrl-C, or SIGTERM from `ogm mcp`) while robots may be acting:
            # nobody will read their results, so stop them instead of letting them move unattended.
            self.halt_acting("MCP server interrupted")
            raise
        finally:
            # The client closed stdin: finish what is queued or running and send its answers, then stop.
            for lane in list(self._lanes.values()):
                lane.shutdown(wait=True)
            self._done.set()
            ticker.join(timeout=5)

    def halt_acting(self, reason: str) -> list[str]:
        """Stop every robot that is performing an action right now; returns their ids."""
        stopped = []
        for robot_id in sorted(self.harness.busy_robots()):
            log.warning("%s while %s was acting: stopping it", reason, robot_id)
            try:
                self.harness.stop_robot(robot_id, reason)
                stopped.append(robot_id)
            except Exception as exc:  # pragma: no cover - keep stopping the others
                log.error("could not stop %s: %s", robot_id, exc)
        return stopped

    def _receive(self, message: Any) -> None:
        if isinstance(message, dict) and message.get("jsonrpc") == "2.0":
            method = message.get("method")
            if method == "tools/call" and "id" in message and isinstance(message.get("params"), dict):
                self._submit(message)
                return
            if method == "notifications/cancelled":
                params = message.get("params")
                self._cancel(params if isinstance(params, dict) else {})
                return
        self._send(self.handle(message))

    def _send(self, payload: Any) -> None:
        if payload is None or self._closed:
            return
        text = json.dumps(payload, ensure_ascii=False, default=str) + "\n"
        with self._write_lock:
            try:
                assert self._out is not None
                self._out.write(text)
                self._out.flush()
            except BrokenPipeError:  # the client went away: nobody is left to answer
                log.info("client closed the connection")
                self._closed = True

    def _submit(self, message: dict[str, Any]) -> None:
        params = message["params"]
        arguments = params.get("arguments")
        meta = params.get("_meta")
        call = _Call(
            msg_id=message["id"],
            name=str(params.get("name")),
            arguments=arguments if isinstance(arguments, dict) else {},
            lane=self.registry.lane(str(params.get("name")), arguments if isinstance(arguments, dict) else {}),
            progress_token=meta.get("progressToken") if isinstance(meta, dict) else None,
        )
        key = json.dumps(call.msg_id)
        with self._calls_lock:
            self._calls[key] = call
            lane = self._lanes.get(call.lane)
            if lane is None:
                lane = self._lanes[call.lane] = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"mcp-{call.lane}")
        lane.submit(self._run, key, call, message)

    def _run(self, key: str, call: _Call, message: dict[str, Any]) -> None:
        try:
            with self._calls_lock:
                if call.cancelled:  # cancelled while it waited in its lane: never run it
                    return
                call.started = time.monotonic()
            self._progress(call, f"{self._describe(call)} started")
            response = self.handle(message)
            if not call.cancelled:
                self._send(response)
        except Exception as exc:  # pragma: no cover - handle() already turns errors into responses
            log.error("tools/call failed: %s\n%s", exc, traceback.format_exc())
        finally:
            with self._calls_lock:
                self._calls.pop(key, None)

    def _cancel(self, params: dict[str, Any]) -> None:
        key = json.dumps(params.get("requestId"))
        with self._calls_lock:
            call = self._calls.get(key)
            if call is None:
                return  # already answered, or never seen: nothing to do
            call.cancelled = True
            running = call.started is not None
        reason = str(params.get("reason") or "cancelled by the client")
        robot_id = call.arguments.get("robot_id")
        if running and call.name == "eep_execute" and self.on_cancel == "stop" and isinstance(robot_id, str):
            # The client gave up on an action that is still moving the robot: halt it rather than let it run unattended.
            log.warning("eep_execute on %s cancelled while running (%s): stopping the robot", robot_id, reason)
            stop = {"jsonrpc": "2.0", "id": None, "method": "tools/call",
                    "params": {"name": "eep_robot_stop", "arguments": {"robot_id": robot_id, "reason": f"request cancelled: {reason}"}}}
            with self._calls_lock:
                lane = self._lanes.get("safety")
                if lane is None:
                    lane = self._lanes["safety"] = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcp-safety")
            lane.submit(self.handle, stop)  # the answer goes nowhere: the stop shows in the robot state and the event log

    # progress ---------------------------------------------------------------

    @staticmethod
    def _describe(call: _Call) -> str:
        args = call.arguments
        if call.name == "eep_execute":
            return f"{args.get('skill')} on {args.get('robot_id')}"
        if args.get("robot_id"):
            return f"{call.name} on {args.get('robot_id')}"
        return call.name

    def _progress(self, call: _Call, message: str) -> None:
        if call.progress_token is None or call.cancelled:
            return
        now = time.monotonic()
        value = round(now - call.submitted, 1)
        with self._calls_lock:
            if value <= call.last_progress:  # progress must increase with every notification
                value = round(call.last_progress + 0.1, 1)
            call.last_progress = value
        self._send({"jsonrpc": "2.0", "method": "notifications/progress",
                    "params": {"progressToken": call.progress_token, "progress": value, "message": message}})

    def _tick(self) -> None:
        while not self._done.wait(self.progress_interval):
            with self._calls_lock:
                calls = [c for c in self._calls.values() if c.progress_token is not None and not c.cancelled]
            for call in calls:
                if call.started is None:
                    self._progress(call, f"{self._describe(call)} waiting for the previous request on its lane")
                else:
                    self._progress(call, f"{self._describe(call)} running for {time.monotonic() - call.started:.0f}s")


def _error(msg_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}
