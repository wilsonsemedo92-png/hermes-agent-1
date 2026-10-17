"""wroom_sante — outil consult_sante pour les Heads Hermes (Perso + Wilhelm).

Miroir de `wroom_dg` mais côté santé : rend **Dr Robot** (Head perso-sante,
consult server `src.cli consult`) consultable par les autres agents. Le Head appelant
récupère la réponse de Dr Robot — ancrée sur les vraies données Garmin/Apple de
Wilson — et la **relaie** dans sa réponse Telegram.

Volontairement OUTIL SEUL (pas de réflexe pre_gateway_dispatch, décision Wilson
2026-07-13) : l'agent appelle `consult_sante(question)` de lui-même quand la question
touche santé/sport/récup/sommeil. Zéro latence sur les autres messages, pas
d'injection intrusive.

Zéro shell : payload JSON en Python, requête urllib stdlib. Fail-open : si le consult
server est injoignable, l'outil renvoie un message clair au lieu de casser la gateway.
Survit aux upgrades hermes-agent (plugin isolé, ne touche pas le cœur).
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)

# Consult server de Dr Robot (src/consult_server.py) — loopback VPS.
SANTE_CONSULT_URL = os.getenv("WROOM_SANTE_CONSULT_URL", "http://127.0.0.1:8792/consult")
SANTE_SECRET_FILE = os.getenv("WROOM_SANTE_SECRET_FILE", "/home/hermes/.hermes/.consult-sante-secret")
# LLM DeepSeek possible côté Dr Robot -> timeout large ; repli déterministe = instantané.
SANTE_TIMEOUT_SECS = int(os.getenv("WROOM_SANTE_TIMEOUT_SECS", "90"))


def _read_secret() -> str | None:
    try:
        with open(SANTE_SECRET_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError as exc:
        logger.warning("wroom_sante: secret illisible (%s): %s", SANTE_SECRET_FILE, exc)
        return None


def _consult_sante(question: str, context: str = "") -> str | None:
    """POST synchrone vers le consult server Dr Robot. Renvoie la réponse ou None."""
    question = (question or "").strip()
    if not question:
        return None
    secret = _read_secret()
    if not secret:
        return None

    payload = json.dumps({"question": question, "context": context or ""}).encode("utf-8")
    req = urllib.request.Request(
        SANTE_CONSULT_URL,
        data=payload,
        method="POST",
        headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=SANTE_TIMEOUT_SECS) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        logger.warning("wroom_sante: Dr Robot injoignable (%s) — fail-open", exc)
        return None

    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        logger.warning("wroom_sante: réponse Dr Robot illisible — fail-open")
        return None

    answer = data.get("answer")
    if isinstance(answer, str) and answer.strip():
        return answer.strip()
    logger.warning("wroom_sante: réponse Dr Robot sans 'answer' — fail-open")
    return None


CONSULT_SANTE_SCHEMA = {
    "name": "consult_sante",
    "description": (
        "Consulte Dr Robot (agent santé & sport perso de Wilson, données Garmin + Apple "
        "Santé locales) pour toute question de santé, forme, récupération, sommeil, "
        "fatigue, stress, HRV, entraînement, charge ou reco de séance. Renvoie sa "
        "réponse ancrée sur les vraies données du jour — relaie-la. N'invente jamais un "
        "chiffre santé toi-même : passe par cet outil. Arguments = texte simple, jamais "
        "de commande shell. Repère bien-être, pas un avis médical."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "La question santé/sport à poser à Dr Robot, en français clair.",
            },
            "context": {
                "type": "string",
                "description": "Contexte optionnel (ce que Wilson prévoit, contrainte du jour…).",
            },
        },
        "required": ["question"],
        "additionalProperties": False,
    },
}


def _handle_consult_sante(args, **_kw) -> str:
    question = (args or {}).get("question", "")
    context = (args or {}).get("context", "")
    answer = _consult_sante(question=question, context=context)
    if answer:
        return answer
    return (
        "Dr Robot injoignable pour l'instant — ne fabrique pas de chiffre santé. "
        "Dis à Wilson que le service santé ne répond pas et réessaie plus tard."
    )


def register(ctx) -> None:
    """Appelé une fois par le plugin loader quand wroom_sante est dans plugins.enabled."""
    ctx.register_tool(
        name="consult_sante",
        toolset="wroom_sante",
        schema=CONSULT_SANTE_SCHEMA,
        handler=_handle_consult_sante,
        emoji="🩺",
    )
    logger.info("wroom_sante: enregistré (outil consult_sante uniquement, pas de réflexe)")
