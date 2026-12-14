"""Operator-only recovery commands for remote receipts; never a model-facing tool.

Do not replay uncertain admissions. A receipt identifies the original endpoint
and remote run; if the peer was changed, the operator must reconcile manually.
No credential, task text, remote output, or full endpoint is printed.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import quote

from .remote_proxy import Refused

_TICKET = re.compile(r"[0-9a-f]{48}\Z")
_RUN = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_TERMINAL = {"completed", "failed", "cancelled", "interrupted"}


def receipt_directory():
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home()) / "fleet-delegation-receipts"


def read_receipt(directory, ticket):
    if not isinstance(ticket, str) or not _TICKET.fullmatch(ticket):
        raise Refused("Invalid fleet ticket")
    path = Path(directory) / (ticket + ".json")
    try:
        if path.is_symlink() or path.stat().st_size > 16384:
            raise ValueError()
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise Refused("Fleet receipt not found or invalid") from None
    if not isinstance(data, dict) or data.get("ticket") != ticket:
        raise Refused("Fleet receipt identity mismatch")
    if not all(isinstance(data.get(k), str) for k in ("peer", "profile", "state")):
        raise Refused("Fleet receipt is missing its destination or state")
    return data


def public_receipt(data):
    return {key: data.get(key) for key in ("ticket", "peer", "profile", "run_id", "state", "updated")}


def list_receipts(directory):
    results = []
    for path in sorted(Path(directory).glob("*.json")):
        try:
            results.append(public_receipt(read_receipt(directory, path.stem)))
        except Refused:
            continue
    return results


def remote_control(directory, ticket, *, stop=False, resolver=None):
    receipt = read_receipt(directory, ticket)
    run_id = receipt.get("run_id")
    if not isinstance(run_id, str) or not _RUN.fullmatch(run_id):
        raise Refused("No confirmed remote run ID. Inspect the target's logs; do not replay admission.")
    if resolver is None:
        from .fleet_map import resolve_target
        resolver = resolve_target
    target = resolver(receipt["peer"], receipt["profile"])
    if receipt.get("target_sha256") != target.identity:
        raise Refused("Peer destination changed or receipt predates endpoint binding; reconcile manually.")
    path = "/v1/runs/" + quote(run_id, safe="")
    status = target.request(path)
    if status.get("run_id") != run_id:
        raise Refused("Peer returned a different run identity")
    if stop and status.get("status") not in _TERMINAL:
        target.request(path + "/stop", "POST", {})
        status = target.request(path)
        if status.get("run_id") != run_id:
            raise Refused("Stop was requested, but remote state is unknown")
    # Do not modify the worker's receipt while it may still own the task.
    return {**public_receipt(receipt), "remote_status": status.get("status"),
            "termination_confirmed": status.get("status") in _TERMINAL}


def handle(args):
    command = getattr(args, "fleet_command", None)
    try:
        directory = receipt_directory()
        if command == "list":
            result = list_receipts(directory)
        elif command in ("status", "stop"):
            result = remote_control(directory, args.ticket, stop=command == "stop")
        else:
            print("usage: hermes delegation fleet {list,status TICKET,stop TICKET}", file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2))
        return 0
    except (Refused, OSError, ValueError) as exc:
        print(f"Fleet operation refused: {exc}", file=sys.stderr)
        return 1
