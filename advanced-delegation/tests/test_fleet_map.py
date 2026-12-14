"""Mixed-route contract and editor regressions for the optional fleet backend."""
import json

import pytest

pytest.importorskip("agent.delegation_provider")
from agent.delegation_provider import DelegationRouteError
from advanced_delegation_plugin import cli, fleet_map, store


MODEL = {"name": "fast", "description": "Quick lookups", "provider": "openrouter", "model": "m"}
LOCAL = {"name": "coder", "description": "Code", "profile": "local-coder"}
REMOTE = {"name": "research", "description": "Evidence review", "peer": "remote-host",
          "profile": "remote-worker", "trusted_leaf": True}


def config(options=None, default=""):
    return {"backend": "fleet_map", "backends": {"fleet_map": {
        "options": options if options is not None else [MODEL, LOCAL, REMOTE], "default": default}}}


@pytest.fixture
def provider():
    instance = fleet_map.FleetMapDelegationProvider()
    yield instance
    instance.close()


def test_schema_is_single_stable_option_with_no_transport_fields(provider):
    first = provider.task_parameters(config())
    assert list(first) == ["option"]
    assert first["option"]["enum"] == ["fast", "coder", "research"]
    assert json.dumps(first) == json.dumps(provider.task_parameters(config()))
    for hidden in ("remote-host", "remote-worker", "local-coder", "openrouter", "trusted_leaf", "api_key", "base_url"):
        assert hidden not in json.dumps(first)


def test_local_model_and_profile_preserve_native_routes(provider):
    assert provider.route_task({"option": "fast", "goal": "g"}, config()) == {
        "provider": "openrouter", "model": "m", "label": "fast"}
    assert provider.route_task({"option": "coder", "goal": "g"}, config()) == {
        "profile": "local-coder", "label": "coder"}
    assert provider.route_task({"goal": "g"}, config(default="coder")) == {
        "profile": "local-coder", "label": "coder"}


def test_remote_route_uses_only_proxy_and_trusted_configuration(provider, monkeypatch):
    seen = []
    target = object()
    def resolve(peer, profile):
        seen.append((peer, profile))
        return target
    def proxy_route(t, goal, path, timeout, *, context=None):
        assert t is target and goal == "g" and context == "explicit context"
        return {"model": "hermes-fleet-worker", "base_url": "http://127.0.0.1:1/v1",
                "api_key": "local-ticket", "fallback_providers": []}
    monkeypatch.setattr(fleet_map, "resolve_target", resolve)
    monkeypatch.setattr(provider.proxy, "route", proxy_route)
    result = provider.route_task({"option": "research", "goal": "g", "context": "explicit context"}, config())
    assert seen == [("remote-host", "remote-worker")]
    assert result["label"] == "research" and result["fallback_providers"] == []
    assert "profile" not in result and "peer" not in result


@pytest.mark.parametrize("entry", [
    {**LOCAL, "model": "m"},
    {**REMOTE, "api_key": "secret"},
    {**REMOTE, "trusted_leaf": False},
    {**REMOTE, "profile": "hermes"},
])
def test_conflicting_or_untrusted_routes_fail_closed(provider, entry):
    assert store.validate_fleet_route(entry, [])
    options = [MODEL, entry]
    assert list(provider.task_parameters(config(options))["option"]["enum"]) == ["fast"]
    with pytest.raises(DelegationRouteError):
        provider.route_task({"option": entry["name"]}, config(options))


def test_stale_alias_bad_default_and_duplicate_never_fall_back(provider):
    with pytest.raises(DelegationRouteError):
        provider.route_task({"option": "gone"}, config())
    with pytest.raises(DelegationRouteError):
        provider.route_task({}, config(default="gone"))
    assert list(fleet_map.configured_options({"options": [MODEL, {**MODEL, "model": "different"}, LOCAL]})) == ["coder"]


def test_profile_editor_keeps_destination_without_model_questions(monkeypatch):
    monkeypatch.setattr(cli, "_ask_name", lambda *_: "coder")
    monkeypatch.setattr(cli, "_ask", lambda *_: "Code updated")
    monkeypatch.setattr(cli, "_pick_where", lambda *_a, **_k: {"profile": "local-coder"})
    def unexpected(*_a, **_k):
        pytest.fail("Profile route asked a model-only question")
    for name in ("_pick_effort", "_pick_tier", "_pick_daybreak"):
        monkeypatch.setattr(cli, name, unexpected)
    assert cli._edit_route(LOCAL, [], fleet=True) == {**LOCAL, "description": "Code updated"}


def test_conversion_drops_model_credentials_and_overrides(monkeypatch):
    old = {**MODEL, "api_key": "old", "reasoning_effort": "high", "fallback_providers": [{"provider": "other"}]}
    monkeypatch.setattr(cli, "_ask_name", lambda *_: "fast")
    monkeypatch.setattr(cli, "_ask", lambda *_: "Code")
    monkeypatch.setattr(cli, "_pick_where", lambda *_a, **_k: {"profile": "local-coder"})
    assert cli._edit_route(old, [], fleet=True) == {"name": "fast", "description": "Code", "profile": "local-coder"}


def test_cancellation_returns_no_replacement(monkeypatch):
    monkeypatch.setattr(cli, "_ask_name", lambda *_: "research")
    monkeypatch.setattr(cli, "_ask", lambda *_: "Evidence review")
    monkeypatch.setattr(cli, "_pick_where", lambda *_a, **_k: None)
    assert cli._edit_route(REMOTE, [], fleet=True) is None


def test_store_separates_legacy_and_fleet_options():
    section = config()["backends"]
    section["model_map"] = {"options": [MODEL], "default": "fast"}
    delegation = {"backend": "fleet_map", "backends": section}
    assert store.routes(delegation) == [MODEL]
    assert store.routes(delegation, "fleet_map") == [MODEL, LOCAL, REMOTE]
    assert "remote: remote-host/remote-worker" in store.describe(delegation)
