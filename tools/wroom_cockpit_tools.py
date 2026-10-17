"""Wroom read-only cockpit tools for Hermes gateway."""

from __future__ import annotations

import json
import os
import socket
import subprocess
from pathlib import Path
from typing import Any, Dict

from tools.registry import registry, tool_error

COCKPIT_WRAPPER = Path("/home/hermes/.hermes/wroom-tools/wroom_cockpit_ro.py")
DOCKER_WRAPPER = Path("/home/hermes/.hermes/wroom-tools/docker_status_ro.py")
COCKPIT_SOCKET = "/run/wroom-cockpit/cockpit.sock"

_ALLOWED_COCKPIT_QUERIES = {
    "driver_verification_runs",
    "driver_signups_this_week",
    "driver_status_counts",
    "driver_pending_review",
    "driver_missing_documents",
    "verification_queue",
    "blocking_alerts",
}

COCKPIT_SCHEMA = {
    "name": "wroom_cockpit_ro",
    "description": (
        "Read-only Wroom cockpit data from allowlisted internal_cockpit Supabase views. "
        "Use driver_signups_this_week for French requests like etat inscriptions chauffeurs cette semaine. "
        "Never exposes database credentials and never writes data."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "enum": sorted(_ALLOWED_COCKPIT_QUERIES),
                "description": "Allowlisted read-only cockpit query to run.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "default": 20,
                "description": "Maximum number of rows returned for row queries.",
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    },
}

DOCKER_SCHEMA = {
    "name": "wroom_docker_status_ro",
    "description": (
        "Read-only sanitized Docker container status for the Wroom VPS. "
        "Reads only the exported cache; no Docker socket, inspect, logs, env, labels, mounts, or container IDs."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
}


def _available() -> bool:
    return COCKPIT_WRAPPER.exists() and DOCKER_WRAPPER.exists() and os.path.exists(COCKPIT_SOCKET)


def _run_json_command(cmd: list[str]) -> str:
    try:
        completed = subprocess.run(
            cmd,
            check=True,
            text=True,
            capture_output=True,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        return tool_error("wroom_cockpit_timeout")
    except subprocess.CalledProcessError as exc:
        return tool_error("wroom_cockpit_failed", returncode=exc.returncode)

    try:
        parsed: Any = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return tool_error("wroom_cockpit_invalid_json")
    return json.dumps(parsed, ensure_ascii=False, indent=2)


def _handle_cockpit(args: Dict[str, Any], **kwargs) -> str:
    query = str(args.get("query", ""))
    if query not in _ALLOWED_COCKPIT_QUERIES:
        return tool_error("query_not_allowed")
    try:
        limit = int(args.get("limit", 20))
    except (TypeError, ValueError):
        return tool_error("invalid_limit")
    if limit < 1 or limit > 100:
        return tool_error("invalid_limit")

    return _run_json_command([str(COCKPIT_WRAPPER), query, "--limit", str(limit)])


def _handle_docker_status(args: Dict[str, Any], **kwargs) -> str:
    return _run_json_command([str(DOCKER_WRAPPER)])


registry.register(
    name="wroom_cockpit_ro",
    toolset="wroom_cockpit",
    schema=COCKPIT_SCHEMA,
    handler=_handle_cockpit,
    check_fn=_available,
    emoji="📊",
    max_result_size_chars=60000,
)

registry.register(
    name="wroom_docker_status_ro",
    toolset="wroom_cockpit",
    schema=DOCKER_SCHEMA,
    handler=_handle_docker_status,
    check_fn=_available,
    emoji="🖥️",
    max_result_size_chars=40000,
)
