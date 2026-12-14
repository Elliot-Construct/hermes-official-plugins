"""Offline integration tests: real local HTTP sockets, fake native Runs gateway."""
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

try:
    from advanced_delegation_plugin.remote_proxy import MODEL, RemoteProxy, Target, Refused, Ticket
except ModuleNotFoundError:
    from remote_proxy import MODEL, RemoteProxy, Target, Refused, Ticket


@contextmanager
def gateway(*, tools=("terminal",), durable=True, lose_admission=False, terminal=True, wrong_key=False):
    state = {"posts": [], "admitted": {}, "stops": [], "gets": [], "redirect": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, data, code=200):
            raw = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            state["gets"].append(self.path)
            if self.headers.get("Authorization") != "Bearer peer-secret" or wrong_key:
                return self.respond({}, 401)
            if not self.path.startswith("/p/worker/v1/"):
                return self.respond({}, 404)
            if self.path.endswith("/capabilities"):
                return self.respond({"features": {"runs_idempotency": {"supported": True, "durable": durable}, "run_stop": True}})
            if self.path.endswith("/toolsets"):
                return self.respond({"data": [{"enabled": True, "tools": list(tools)}]})
            if self.path.endswith("/runs/run_one"):
                status = "cancelled" if state["stops"] else "completed" if terminal else "running"
                return self.respond({"run_id": "run_one", "status": status, "output": "remote result", "usage": {"input_tokens": 5, "output_tokens": 3}})
            return self.respond({}, 404)

        def do_POST(self):
            if self.headers.get("Authorization") != "Bearer peer-secret" or wrong_key:
                return self.respond({}, 401)
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if self.path == "/p/worker/v1/runs":
                key = self.headers.get("Idempotency-Key")
                state["posts"].append((key, body))
                state["admitted"].setdefault(key, body)
                if lose_admission and len(state["posts"]) == 1:
                    self.close_connection = True
                    return
                return self.respond({"run_id": "run_one", "status": "started"}, 202)
            if self.path == "/p/worker/v1/runs/run_one/stop":
                state["stops"].append(self.path)
                return self.respond({"status": "stopping"})
            return self.respond({}, 404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Target.resolve("test", "worker", f"http://127.0.0.1:{server.server_port}", "peer-secret"), state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def task(text="inspect repository", *, stream=False):
    return {"model": MODEL, "messages": [{"role": "system", "content": "PRIVATE SYSTEM"},
              {"role": "user", "content": text}], "tools": [{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object", "properties": {}}}}],
              "stream": stream, "stream_options": {"include_usage": True}}


def invoke(route, request, key=None):
    req = Request(route["base_url"] + "/chat/completions", data=json.dumps(request).encode(),
                  headers={"Content-Type": "application/json", "Authorization": "Bearer " + (key or route["api_key"])})
    with urlopen(req, timeout=15) as response:
        return response.read().decode()


@pytest.mark.parametrize("stream", [False, True])
def test_proxy_uses_real_http_and_isolated_run(tmp_path, stream):
    with gateway() as (target, state):
        proxy = RemoteProxy()
        try:
            route = proxy.route(target, "inspect repository", tmp_path)
            assert route["api_key"] != target.key
            assert route["fallback_providers"] == []
            output = invoke(route, task(stream=stream))
            assert "remote result" in output
            assert "total_tokens" in output
            assert len(state["posts"]) == 1
            key, body = state["posts"][0]
            assert key == body["session_id"] and key.startswith("fleet-")
            assert body == {"input": "inspect repository", "session_id": key}
            assert "remote result" in invoke(route, task(stream=stream))
            assert len(state["posts"]) == 1
            receipt = json.loads(next(tmp_path.glob("*.json")).read_text())
            assert receipt["state"] == "completed" and receipt["run_id"] == "run_one"
            assert "peer-secret" not in json.dumps(receipt)
            with pytest.raises(HTTPError) as exc:
                invoke(route, task("inspect repository again"))
            assert exc.value.code == 409 and len(state["posts"]) == 1
            with pytest.raises(HTTPError) as exc:
                invoke(route, task(), key="wrong")
            assert exc.value.code == 401
        finally:
            proxy.close()


@pytest.mark.parametrize("kwargs", [{"tools": ("terminal", "delegate_task")}, {"tools": ("write_file",)}, {"durable": False}, {"wrong_key": True}])
def test_refuses_before_remote_admission(tmp_path, kwargs):
    with gateway(**kwargs) as (target, state):
        ticket = Ticket(target, "inspect repository", tmp_path, 1)
        with pytest.raises(Refused):
            ticket.execute(task())
        assert not state["posts"]


def test_lost_admission_response_replays_identical_key(tmp_path):
    with gateway(lose_admission=True) as (target, state):
        ticket = Ticket(target, "inspect repository", tmp_path, 2)
        assert ticket.execute(task())["output"] == "remote result"
        assert len(state["posts"]) == 2
        assert state["posts"][0] == state["posts"][1]
        assert len(state["admitted"]) == 1


def test_timeout_requests_stop_and_records_confirmed_state(tmp_path):
    with gateway(terminal=False) as (target, state):
        ticket = Ticket(target, "inspect repository", tmp_path, 1)
        with pytest.raises(Refused):
            ticket.execute(task())
        assert len(state["stops"]) == 1
        assert json.loads(next(tmp_path.glob("*.json")).read_text())["state"] == "cancelled"


@pytest.mark.parametrize("url", ["http://remote.example", "https://user:pw@remote.example", "https://remote.example/?secret=x"])
def test_refuses_insecure_or_credentialed_url(url):
    with pytest.raises(Refused):
        Target.resolve("test", "worker", url, "key")


def test_only_explicit_goal_and_context_cross_peer_boundary(tmp_path):
    with gateway() as (target, state):
        ticket = Ticket(target, "inspect repository", tmp_path, 2, context="Explicit brief")
        with pytest.raises(Refused):
            ticket.execute(task("CONTEXT:\nImplicit private workspace note\n\nTASK:\ninspect repository"))
        assert not state["posts"]
        brief = "CONTEXT:\nExplicit brief\n\nTASK:\ninspect repository"
        assert ticket.execute(task(brief))["output"] == "remote result"
        assert state["posts"][0][1]["input"] == brief


def test_unstarted_tickets_expire_without_admission(tmp_path):
    import time
    with gateway() as (target, state):
        proxy = RemoteProxy()
        try:
            first = proxy.route(target, "inspect repository", tmp_path)
            old = next(iter(proxy.tickets.values()))
            old.created = time.time() - 3601
            second = proxy.route(target, "inspect repository", tmp_path)
            assert first != second and len(proxy.tickets) == 1
            assert not state["posts"]
        finally:
            proxy.close()


def test_operator_can_reconcile_and_stop_only_original_target(tmp_path):
    from advanced_delegation_plugin.fleet_admin import list_receipts, remote_control
    with gateway(terminal=False) as (target, state):
        ticket = Ticket(target, "inspect repository", tmp_path, 2)
        ticket.run_id = "run_one"
        ticket.record("running")
        assert list_receipts(tmp_path)[0]["ticket"] == ticket.identity
        resolve = lambda *_: target
        assert remote_control(tmp_path, ticket.identity, resolver=resolve)["remote_status"] == "running"
        different = Target.resolve("test", "worker", "https://other.example", "peer-secret")
        with pytest.raises(Refused, match="destination changed"):
            remote_control(tmp_path, ticket.identity, stop=True, resolver=lambda *_: different)
        assert not state["stops"]
        stopped = remote_control(tmp_path, ticket.identity, stop=True, resolver=resolve)
        assert stopped["remote_status"] == "cancelled" and stopped["termination_confirmed"]
        assert len(state["stops"]) == 1
        assert "peer-secret" not in json.dumps(stopped)


def test_unknown_admission_does_not_replay(tmp_path):
    from advanced_delegation_plugin.fleet_admin import remote_control
    with gateway() as (target, state):
        ticket = Ticket(target, "inspect repository", tmp_path, 2)
        ticket.record("admission_unknown")
        with pytest.raises(Refused, match="No confirmed remote run ID"):
            remote_control(tmp_path, ticket.identity, stop=True, resolver=lambda *_: target)
        assert not state["posts"] and not state["stops"]


def test_core_resolves_proxy_to_native_openai_client(tmp_path):
    # The full plugin CI installs real Hermes. This exercises the actual core route
    # resolver and the OpenAI SDK against the loopback endpoint, not a mock client.
    pytest.importorskip("agent.delegation_provider")
    from agent.subagents.routes import _resolve_route
    from types import SimpleNamespace
    from openai import OpenAI
    with gateway() as (target, state):
        proxy = RemoteProxy()
        try:
            route = proxy.route(target, "inspect repository", tmp_path)
            native = _resolve_route(route, SimpleNamespace(request_overrides={}), "fleet_map")
            creds = native.creds
            assert creds["model"] == MODEL
            assert creds["base_url"] == route["base_url"]
            assert creds["api_key"] == route["api_key"]
            assert native.routing_cfg["fallback_providers"] == []
            with OpenAI(base_url=creds["base_url"], api_key=creds["api_key"], max_retries=0) as client:
                response = client.chat.completions.create(model=MODEL, messages=task()["messages"],
                    tools=task()["tools"])
                assert response.choices[0].message.content == "remote result"
            assert len(state["posts"]) == 1
        finally:
            proxy.close()
