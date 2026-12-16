"""Garde pure contre le rejeu d'un appel à effet externe d'issue inconnue."""

from __future__ import annotations

import json
from typing import Any

from tools.results import tool_may_have_side_effect


REPLAY_REFUSED_CONTENT = (
    "Non rejoué : une exécution précédente de cet appel dans ce tour a une issue inconnue "
    "(<raison>). Vérifie l’état réel avant de répéter."
)


def canonical_args(arguments: Any) -> str:
    """Retourne la même forme JSON compacte et triée que la déduplication du tour."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (TypeError, ValueError):
            return arguments
    try:
        return json.dumps(arguments, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError):
        return str(arguments)


def _call_parts(call: Any) -> tuple[str, str, str]:
    function = call.get("function", {}) if isinstance(call, dict) else getattr(call, "function", None)
    identifier = call.get("id", "") if isinstance(call, dict) else getattr(call, "id", "")
    if isinstance(function, dict):
        return str(identifier), str(function.get("name", "")), canonical_args(function.get("arguments", ""))
    return str(identifier), str(getattr(function, "name", "")), canonical_args(getattr(function, "arguments", ""))


def uncertain_effect_calls(messages: list[Any], since_index: int) -> set[tuple[str, str]]:
    """Liste les appels à effet externe dont le résultat du tour reste inconnu."""
    calls: dict[str, tuple[str, str]] = {}
    unknown_ids: set[str] = set()
    for message in messages[max(0, since_index):]:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                ident, name, args = _call_parts(call)
                calls[ident] = (name, args)
        elif message.get("role") == "tool" and message.get("effect_disposition") == "unknown":
            unknown_ids.add(str(message.get("tool_call_id", "")))
    return {calls[ident] for ident in unknown_ids if ident in calls and tool_may_have_side_effect(calls[ident][0])}


def is_uncertain_replay(tool_call: Any, messages: list[Any], since_index: int) -> bool:
    """Indique si ce même appel ne doit pas être exécuté une seconde fois dans ce tour."""
    _ident, name, args = _call_parts(tool_call)
    return (name, args) in uncertain_effect_calls(messages, since_index)


def refusal_result_data(name: str, reason: str) -> dict[str, str]:
    """Construit le résultat persistable d'un rejeu refusé."""
    return {
        "content": REPLAY_REFUSED_CONTENT.replace("<raison>", reason),
        "effect_disposition": "unknown",
        "tool_name": name,
    }
