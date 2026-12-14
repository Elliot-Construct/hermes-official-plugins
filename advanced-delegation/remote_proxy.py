"""Experimental, loopback-only model endpoint backed by native Hermes Runs.

A native child owns the local call; the gateway owns the real execution. No
remote credentials or tool schemas are passed to the model or remote prompt.
This is a bounded text-only, one-turn adapter, not a distributed lifecycle.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import select
import socket
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MODEL = "hermes-fleet-worker"
_LIMIT = 2 * 1024 * 1024
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_TERMINAL = {"completed", "failed", "cancelled", "interrupted"}


class Refused(Exception):
    """Sanitized adapter failure. Never include a peer's raw response or key."""


class Disconnected(Refused):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Target:
    peer: str
    profile: str
    base: str
    key: str = field(repr=False)

    @classmethod
    def resolve(cls, peer, profile, url, key):
        if not all(isinstance(v, str) and _NAME.fullmatch(v) for v in (peer, profile)):
            raise Refused("Invalid configured peer/profile name")
        if profile.lower() == "hermes":
            raise Refused("Use an explicit canonical profile name, not the hermes alias")
        try:
            p = urlsplit(url)
            valid = (p.scheme == "https" or (p.scheme == "http" and p.hostname in {"127.0.0.1", "::1", "localhost"}))
            if not valid or not p.hostname or p.username or p.password or p.query or p.fragment:
                raise ValueError()
            _ = p.port
        except (TypeError, ValueError):
            raise Refused("Peer must use HTTPS, or HTTP on loopback, without URL credentials") from None
        if not isinstance(key, str) or not key.strip() or any(ord(c) < 33 or ord(c) > 126 for c in key):
            raise Refused("Missing or invalid peer credential; configure the destination profile key")
        return cls(peer, profile, url.rstrip("/") + "/p/" + quote(profile, safe=""), key)

    @property
    def identity(self):
        # Bind reconciliation to the original configured destination, without persisting a URL or key.
        return hashlib.sha256(self.base.encode()).hexdigest()

    def request(self, path, method="GET", body=None, admission=None):
        headers = {"Authorization": "Bearer " + self.key, "Content-Type": "application/json"}
        if admission:
            headers["Idempotency-Key"] = admission
        req = Request(self.base + path, data=None if body is None else json.dumps(body).encode(), headers=headers, method=method)
        # Do not inherit environment proxies or follow redirects with credentials.
        try:
            with build_opener(ProxyHandler({}), _NoRedirect()).open(req, timeout=5) as response:
                raw = response.read(_LIMIT + 1)
        except HTTPError as exc:
            raise Refused(f"Peer refused {method} (HTTP {exc.code})") from None
        except (URLError, OSError, TimeoutError):
            raise Disconnected("Peer connection failed; remote state may be unknown") from None
        if len(raw) > _LIMIT:
            raise Refused("Peer response exceeds the adapter limit")
        try:
            result = json.loads(raw)
        except (UnicodeError, ValueError):
            raise Refused("Peer response is not valid JSON") from None
        if not isinstance(result, dict):
            raise Refused("Peer response is not a JSON object")
        return result

    def preflight(self, tools):
        features = self.request("/v1/capabilities").get("features", {})
        idem = features.get("runs_idempotency", {}) if isinstance(features, dict) else {}
        if not isinstance(idem, dict) or not idem.get("supported") or not idem.get("durable") or not features.get("run_stop"):
            raise Refused("Peer lacks durable Runs admission or stop support")
        catalog = self.request("/v1/toolsets").get("data")
        if not isinstance(catalog, list):
            raise Refused("Peer tool catalog unavailable")
        for entry in catalog:
            if not isinstance(entry, dict) or not isinstance(entry.get("enabled"), bool):
                raise Refused("Peer tool catalog invalid")
            if not entry["enabled"]:
                continue
            names = entry.get("tools")
            if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
                raise Refused("Peer enabled toolset cannot be verified")
            if "delegate_task" in names or not set(names).issubset(tools):
                raise Refused("Peer exposes tools outside the native child policy or permits nested delegation")


def _brief(request):
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        raise Refused("Remote proxy requires a text task")
    last = messages[-1]
    if not isinstance(last, dict) or last.get("role") != "user" or not isinstance(last.get("content"), str):
        raise Refused("Remote proxy supports only text user turns")
    text = last["content"]
    if not text.strip() or len(text.encode()) > _LIMIT // 2:
        raise Refused("Remote task is empty or too large")
    names = set()
    for tool in request.get("tools") or []:
        if not isinstance(tool, dict) or tool.get("type") != "function" or not isinstance(tool.get("function"), dict):
            raise Refused("Unrecognized child tool schema")
        name = tool["function"].get("name")
        if not isinstance(name, str):
            raise Refused("Unrecognized child tool name")
        names.add(name)
    return text, names


@dataclass
class Ticket:
    target: Target
    goal: str
    directory: Path
    timeout: float
    context: str | None = field(default=None, repr=False)
    identity: str = field(default_factory=lambda: secrets.token_hex(24))
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    cancelled: threading.Event = field(default_factory=threading.Event, repr=False)
    created: float = field(default_factory=time.time)
    digest: str | None = None
    run_id: str | None = None
    state: str = "new"
    result: dict | None = field(default=None, repr=False)

    def record(self, state):
        self.state = state
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = {"ticket": self.identity, "peer": self.target.peer, "profile": self.target.profile,
                "session_id": "fleet-" + self.identity, "idempotency_key": "fleet-" + self.identity,
                "run_id": self.run_id, "state": state, "updated": time.time(), "payload_sha256": self.digest,
                "target_sha256": self.target.identity}
        final = self.directory / (self.identity + ".json")
        temp = self.directory / (self.identity + ".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, final)

    def _record_best_effort(self, state):
        try:
            self.record(state)
        except OSError:
            # Losing the local receipt must never prevent a remote stop request.
            self.state = state

    def stop(self):
        if not self.run_id:
            self._record_best_effort("admission_unknown" if self.digest else "cancelled_before_admission")
            return
        self._record_best_effort("cancel_requested")
        try:
            path = "/v1/runs/" + quote(self.run_id, safe="")
            self.target.request(path + "/stop", "POST", {})
            status = self.target.request(path)
            if status.get("run_id") != self.run_id:
                raise Refused("Peer returned a different run identity")
            state = status.get("status")
            self._record_best_effort(state if state in _TERMINAL else "cancel_requested")
        except Refused:
            self._record_best_effort("cancel_unknown")

    def execute(self, request, connected=lambda: True, heartbeat=lambda: None):
        text, tools = _brief(request)
        # Reconstruct only the explicit goal and context passed by the native provider
        # contract, using core's child_task_message format. Do not forward extra local
        # worktree notes, attachment paths, output-schema retries, or auxiliary turns.
        brief = f"CONTEXT:\n{self.context}\n\nTASK:\n{self.goal}" if self.context and self.context.strip() else self.goal
        if text.strip() != brief.strip():
            raise Refused("Remote proxy only accepts the original text task and explicit context")
        payload = {"input": brief, "session_id": "fleet-" + self.identity}
        digest = hashlib.sha256(json.dumps([payload, sorted(tools)], sort_keys=True).encode()).hexdigest()
        with self.lock:
            if self.digest is not None and self.digest != digest:
                raise Refused("Remote proxy is one-turn only; changed requests are refused")
            if self.result is not None:
                return self.result
            if self.state != "new":
                raise Refused("Remote task already admitted or uncertain; inspect its receipt, do not resubmit")
            self.target.preflight(tools)
            if self.cancelled.is_set() or not connected():
                raise Refused("Child disconnected before admission")
            self.digest = digest
            self.record("admission_pending")
            try:
                # One exact retry is safe only because durable admission was verified.
                for attempt in range(2):
                    try:
                        admitted = self.target.request("/v1/runs", "POST", payload, "fleet-" + self.identity)
                        break
                    except Disconnected:
                        if attempt or self.cancelled.is_set() or not connected():
                            raise
                run_id = admitted.get("run_id")
                if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
                    raise Refused("Peer did not return a valid run identity")
                self.run_id = run_id
                self.record("running")
                deadline = time.monotonic() + self.timeout
                while True:
                    if self.cancelled.is_set() or not connected() or time.monotonic() >= deadline:
                        raise Disconnected("Remote task cancelled or timed out; inspect the receipt for confirmed state")
                    try:
                        status = self.target.request("/v1/runs/" + quote(run_id, safe=""))
                    except Disconnected:
                        heartbeat()
                        time.sleep(1)
                        continue
                    if status.get("run_id") != run_id:
                        raise Refused("Peer returned a different run identity")
                    state = status.get("status")
                    if state == "completed":
                        if not isinstance(status.get("output"), str) or not status["output"].strip():
                            self.record("failed")
                            raise Refused("Peer completed without a text result")
                        self.record("completed")
                        self.result = status
                        return status
                    if state in _TERMINAL:
                        self.record(state)
                        raise Refused(f"Remote run ended: {state}")
                    if state not in {"started", "pending", "queued", "running", "stopping"}:
                        raise Refused("Remote run requires human action or has an unknown state; no auto-approval")
                    heartbeat()
                    time.sleep(1)
            except (Refused, OSError, ValueError):
                if self.state not in _TERMINAL:
                    self.stop()
                raise


def _usage(status):
    usage = status.get("usage") or {}
    def count(key):
        value = usage.get(key, 0) if isinstance(usage, dict) else 0
        return value if type(value) is int and value >= 0 else 0
    i, o = count("input_tokens"), count("output_tokens")
    return {"prompt_tokens": i, "completion_tokens": o, "total_tokens": i + o}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def _ticket(self, suffix):
        match = re.fullmatch(r"/([0-9a-f]{48})/v1/" + suffix, self.path)
        ticket = self.server.proxy.lookup(match.group(1)) if match else None
        supplied = self.headers.get("Authorization", "")
        if not ticket or not hmac.compare_digest(supplied.encode(), ("Bearer " + ticket.token).encode()):
            return None
        return ticket

    def _json(self, value, code=200):
        data = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _error(self, code, message):
        self._json({"error": {"message": message, "type": "fleet_proxy_error", "code": "fleet_refused"}}, code)

    def _connected(self):
        try:
            ready, _, _ = select.select([self.connection], [], [], 0)
            return not ready or bool(self.connection.recv(1, socket.MSG_PEEK))
        except OSError:
            return False

    def _sse(self, value):
        data = value if isinstance(value, str) else json.dumps(value)
        self.wfile.write(("data: " + data + "\n\n").encode())
        self.wfile.flush()

    def do_GET(self):
        ticket = self._ticket(r"models(?:/" + MODEL + r")?")
        if not ticket:
            return self._error(401, "Unknown or unauthorized proxy route")
        model = {"id": MODEL, "object": "model", "created": 0, "owned_by": "hermes-fleet"}
        self._json(model if self.path.endswith("/" + MODEL) else {"object": "list", "data": [model]})

    def do_POST(self):
        ticket = self._ticket(r"chat/completions")
        if not ticket:
            return self._error(401, "Unknown or unauthorized proxy route")
        self.connection.settimeout(10)
        streaming = False
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= _LIMIT:
                raise Refused("Invalid request size")
            request = json.loads(self.rfile.read(size))
            if not isinstance(request, dict) or request.get("model") != MODEL:
                raise Refused("Invalid proxy model request")
            _brief(request)
            streaming = request.get("stream") is True
            base = {"id": "chatcmpl-" + ticket.identity, "model": MODEL, "created": int(ticket.created)}
            if streaming:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                def chunk(delta, finish=None):
                    return {**base, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                self._sse(chunk({"role": "assistant"}))
                def heartbeat():
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                result = ticket.execute(request, self._connected, heartbeat)
                self._sse(chunk({"content": result["output"]}))
                self._sse(chunk({}, "stop"))
                if (request.get("stream_options") or {}).get("include_usage"):
                    self._sse({**base, "object": "chat.completion.chunk", "choices": [], "usage": _usage(result)})
                self._sse("[DONE]")
            else:
                result = ticket.execute(request, self._connected)
                self._json({**base, "object": "chat.completion", "choices": [{"index": 0, "message": {"role": "assistant", "content": result["output"]}, "finish_reason": "stop"}], "usage": _usage(result)})
        except (Refused, ValueError, OSError, TypeError) as exc:
            message = str(exc) if isinstance(exc, Refused) else "Fleet proxy request failed; inspect the task receipt"
            try:
                if streaming:
                    self._sse({"error": {"message": message, "type": "fleet_proxy_error", "code": "fleet_refused"}})
                    self._sse("[DONE]")
                else:
                    self._error(409, message)
            except OSError:
                pass


class RemoteProxy:
    """Per-plugin instance. No listener until an explicitly configured route is used."""
    def __init__(self):
        self.lock = threading.Lock()
        self.tickets = {}
        self.server = None
        self.closed = False

    def lookup(self, identity):
        with self.lock:
            return self.tickets.get(identity)

    def route(self, target, goal, directory, timeout=300, *, context=None):
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 65536:
            raise Refused("Invalid task goal")
        if context is not None and (not isinstance(context, str) or len(context.encode()) > _LIMIT // 2):
            raise Refused("Invalid or oversized task context")
        if type(timeout) not in (int, float) or not 1 <= timeout <= 600:
            raise Refused("Remote timeout must be between 1 and 600 seconds")
        with self.lock:
            if self.closed:
                raise Refused("Remote proxy is unloaded")
            now = time.time()
            # Receipts survive eviction; abandoned tickets which never reached the
            # gateway must not permanently exhaust the in-process capacity.
            idle_states = _TERMINAL | {"new", "cancelled_before_admission", "admission_unknown", "cancel_unknown", "cancel_requested"}
            self.tickets = {k: v for k, v in self.tickets.items()
                            if v.state not in idle_states or v.lock.locked() or now - v.created < 3600}
            if len(self.tickets) >= 128:
                raise Refused("Remote proxy capacity reached; inspect outstanding task receipts")
            if self.server is None:
                self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
                self.server.proxy = self
                threading.Thread(target=self.server.serve_forever, name="fleet-proxy", daemon=True).start()
            ticket = Ticket(target, goal, Path(directory), timeout, context=context)
            self.tickets[ticket.identity] = ticket
            port = self.server.server_address[1]
        return {"base_url": f"http://127.0.0.1:{port}/{ticket.identity}/v1", "model": MODEL,
                "api_mode": "chat_completions", "api_key": ticket.token, "fallback_providers": []}

    def close(self):
        with self.lock:
            self.closed = True
            server, self.server = self.server, None
            for ticket in self.tickets.values():
                ticket.cancelled.set()
            self.tickets.clear()
        if server:
            server.shutdown()
            server.server_close()
