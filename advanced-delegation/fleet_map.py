"""Opt-in mixed model/local-profile/remote-profile routes for the existing delegate_task tool.

The only model-facing parameter is option. Native model and local profile routes
keep their original dispatch. Remote routes compile to an authenticated local
proxy endpoint; the native child owns the local call, and the target gateway
executes a separate bounded task session.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import logging
from typing import Any, Mapping

from agent.delegation_provider import DelegationProvider, DelegationRouteError

from . import model_map, store
from .remote_proxy import RemoteProxy, Target, Refused

logger = logging.getLogger(__name__)
BACKEND = "fleet_map"


def configured_options(settings: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw = settings.get("options")
    if not isinstance(raw, list):
        return {}
    counts = Counter(
        entry["name"] for entry in raw
        if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
    )
    options = {}
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            continue
        name = entry.get("name")
        description = store._text(entry.get("description"))
        if (not isinstance(name, str) or not store._NAME_RE.fullmatch(name)
                or counts[name] != 1 or not description or len(description) > 240):
            model_map._warn_once("fleet_map option %d has an invalid or duplicate name or description; skipped.", index)
            continue
        if store.is_profile_destination(entry):
            problem = store.fleet_destination_problem(entry)
            if problem:
                model_map._warn_once("fleet_map option %d has an invalid profile destination; skipped.", index)
                continue
            route = {k: entry[k] for k in ("profile", "peer", "trusted_leaf") if k in entry}
            options[name] = {"description": description, "route": route, "daybreak": False}
        else:
            parsed = model_map.configured_options({"options": [dict(entry)]})
            if name in parsed:
                options[name] = parsed[name]
    return options


def resolve_target(peer, profile):
    """Read the registered peer in the current profile scope. No model-controlled URL or key."""
    from hermes_cli.config import load_config_readonly
    from agent.secret_scope import get_secret
    config = load_config_readonly() or {}
    peers = config.get("bot_peers")
    item = peers.get(peer) if isinstance(peers, Mapping) else None
    if not isinstance(item, Mapping):
        raise Refused("Configured peer is not registered")
    env_name = f"HERMES_PEER_{peer.upper().replace('-', '_')}_KEY"
    key = get_secret(env_name, "") or ""
    return Target.resolve(peer, profile, item.get("url"), key.strip())


class FleetMapDelegationProvider(DelegationProvider):
    def __init__(self):
        self.proxy = RemoteProxy()

    @property
    def name(self) -> str:
        return BACKEND

    @property
    def display_name(self) -> str:
        return "Unified Fleet Routes"

    @property
    def summary(self) -> str:
        return "One destination list for model, local profile and experimental remote leaf routes."

    @property
    def route_keys(self) -> tuple[str, ...]:
        return ("profile", "peer", "trusted_leaf", model_map.DAYBREAK_KEY)

    def snapshot_settings(self, config: Mapping[str, Any]) -> Mapping[str, Any]:
        settings = self.settings(config)
        return deepcopy({k: settings[k] for k in ("options", "default", "remote_timeout_seconds") if k in settings})

    def task_parameters(self, config: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        options = configured_options(self.settings(config))
        if not options:
            return {}
        description = "\n".join(["Choose a configured specialist; omit for the default route.",
                                 *(f"{name}: {o['description']}" for name, o in options.items())])
        return {"option": {"type": "string", "enum": list(options), "description": description}}

    def description(self, config: Mapping[str, Any]) -> str:
        return "Each task may set the configured destination option." if self.task_parameters(config) else ""

    def route_task(self, task: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        settings = self.settings(config)
        options = configured_options(settings)
        chosen = task.get("option")
        if chosen is None or chosen == "":
            chosen = settings.get("default")
        if chosen is None or chosen == "":
            # Inheritance is allowed only when no destination was requested or configured as default.
            return {}
        if not isinstance(chosen, str) or chosen not in options:
            raise DelegationRouteError("Selected fleet destination is unavailable or invalid; no fallback was started.")
        item = options[chosen]
        route = item["route"]
        if route.get("peer"):
            try:
                from hermes_constants import get_hermes_home
                from agent.delegation_provider import ROUTE_KEYS
                from pathlib import Path
                required = {"base_url", "model", "api_mode", "api_key", "fallback_providers"}
                if not required.issubset(ROUTE_KEYS):
                    raise Refused("This Hermes version cannot pin a remote proxy route without fallback")
                target = resolve_target(route["peer"], route["profile"])
                resolved = self.proxy.route(target, task.get("goal"), Path(get_hermes_home()) /
                                            "fleet-delegation-receipts",
                                            settings.get("remote_timeout_seconds", 300),
                                            context=task.get("context"))
            except Refused as exc:
                raise DelegationRouteError(str(exc)) from None
            except (OSError, ValueError, ImportError):
                raise DelegationRouteError("Remote fleet adapter unavailable; no local fallback was started.") from None
            return {**resolved, "label": chosen}
        if route.get("profile"):
            return {"profile": route["profile"], "label": chosen}
        if item["daybreak"]:
            route = model_map._daybreak_route(chosen, route)
        return {**route, "label": chosen}

    def close(self):
        self.proxy.close()
