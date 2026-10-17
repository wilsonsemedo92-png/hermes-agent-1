"""wroom_dg — Réflexe DG déterministe + outil consult_dg pour Hermeson.

Contexte (sessions 460-462, mémoire clawdcodson-dg-vps) : le réflexe
« Hermeson consulte le DG (Clawdcodson) avant une demande non-triviale »
était porté par un script shell (`consult-dg.sh`) appelé par Mistral. Best-effort
LLM = trop fragile : Mistral fabrique une commande heredoc en français qui casse
le JSON du tool-call → l'appel est jeté → le DG ne reçoit rien.

Ce plugin remplace ce best-effort par deux mécanismes, dans le même plugin, sans
toucher au cœur du framework hermes-agent (survit aux upgrades) :

  (a) RÉFLEXE DÉTERMINISTE — hook `pre_gateway_dispatch` : à CHAQUE message entrant,
      un classifieur Python décide si le sujet est sensible (légal, pricing,
      annulation, reversement, prod, sécurité, archi, doctrine...). Si oui, le
      plugin appelle le DG LUI-MÊME (httpx/urllib direct, zéro shell, zéro heredoc),
      récupère l'avis et le FUSIONNE dans le texte du message (action "rewrite")
      avant qu'Hermeson/Mistral ne réponde. Mistral ne peut plus ni sauter ni
      casser le consult.

  (b) OUTIL PROPRE consult_dg(question, context) — args plain-string (pas de shell)
      que l'agent peut appeler de lui-même en cours de conversation. Remplace
      définitivement le script shell cassé.

Garde-fous : fail-open. Si le DG ne répond pas (timeout/erreur), le message passe
normalement (pas de rewrite) et l'échelle de secours SOUL §CONSULT-DG s'applique.

⚠️ Le hook pre_gateway_dispatch est SYNCHRONE dans l'event loop async de la gateway
(les coroutines ne sont pas awaitées pour ce hook — cf. hermes_cli/plugins.py).
Le handler bloque donc l'event loop le temps du consult (~40s). Acceptable :
Hermeson est mono-utilisateur (Wilson) et cette latence existe déjà aujourd'hui.
Timeout borné pour ne jamais wedger la gateway.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import unicodedata

logger = logging.getLogger(__name__)

# --- Configuration -----------------------------------------------------------

# Le DG est consulté via son profil Hermes (oneshot -p dg -z).
# Plus de serveur HTTP Codex — appel direct au CLI Hermes.
DG_HERMES_BIN = os.getenv("WROOM_DG_HERMES_BIN", "/home/hermes/.local/bin/hermes")
DG_TIMEOUT_SECS = int(os.getenv("WROOM_DG_TIMEOUT_SECS", "90"))

# Marqueur d'idempotence : si déjà présent dans le texte, on ne re-consulte pas
# (évite toute double-injection / boucle).
_INJECT_MARKER = "[AVIS DG"

# Domaines sensibles -> déclenchent le réflexe. Termes normalisés (sans accents,
# minuscules). Volontairement large : sur-déclencher = consulter le DG plus
# souvent (fail-safe), jamais l'inverse. Tunable.
_TRIGGER_TERMS = (
    # légal
    "legal", "juridique", "cgu", "cgp", "poa", "mandat", "mention legale",
    "contractuel", "contrat", "clause", "rgpd",
    # pricing / paiement / compta (stems pour couvrir les conjugaisons)
    "prix", "pricing", "tarif", "acompte", "commission",
    "paiement", "payment", "stripe", "rembours", "revers", "payout",
    "facture", "tva", "sasu", "compta", "comptab", "honoraire",
    # annulation (stem "annul" = annulation/annuler/annule/annulé)
    "annul", "no-show", "no show", "penalite", "palier",
    # archi / prod / sécurité / data
    "archi", "architecture", "migration", "rls", "supabase", "schema",
    "production", "securite", "secret", "deploy", "deploiement", "infra",
    # doctrine / produit / ops
    "doctrine", "notif", "notification", "wording", "onboarding", "invariant",
    # orchestration
    "dispatch", "multi-pole", "multi pole", "escalade",
)


# --- Helpers -----------------------------------------------------------------

def _normalize(text: str) -> str:
    """Minuscule + suppression des accents pour un matching robuste FR."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    no_accents = "".join(c for c in nfkd if not unicodedata.combining(c))
    return no_accents.lower()


def _is_non_trivial(text: str) -> bool:
    """True si le message touche un domaine sensible (déterministe, sans LLM)."""
    if not text or not text.strip():
        return False
    norm = _normalize(text)
    return any(term in norm for term in _TRIGGER_TERMS)


def _read_secret() -> str | None:
    return None  # Plus de secret nécessaire — appel direct Hermes CLI


def _build_consult_prompt(question: str, context: str = "") -> str:
    """Construit le prompt pour le DG Hermes en mode conseil."""
    ctx = f"\n\nContexte fourni par Hermeson :\n{context}" if context else ""
    return (
        "Tu es le DG de secours Wroom en MODE CONSEIL (advisory, lecture seule). "
        "Hermeson (routeur NL du groupe Telegram) te consulte AVANT de dispatcher "
        "une demande non-triviale. Tu NE dois RIEN executer : pas d'edition, pas de "
        "commit, pas de push, pas de dispatch, pas de Bash mutant. Tu peux uniquement "
        "LIRE (vault Obsidian, doctrine) pour etayer ton avis. Source-first.\n\n"
        "Tu signes 'DG'. N'emploie aucun autre nom ni prefixe (jamais '[Lex]').\n\n"
        "Rends un avis bref et actionnable, en francais, structure ainsi :\n"
        "- Pole recommande : <tech|ops|finance|juridique|strategy|perso ou 'reponse directe'>\n"
        "- Perimetre : <ce qu'il faut faire / ne pas faire>\n"
        "- Points de vigilance : <risques, invariants metier, sensibilites>\n"
        "- Prompt recommande pour le pole : <brief pret a dispatcher, ou 'aucun'>\n\n"
        f"Demande de Wilson a router :\n{question}{ctx}"
    )


def _consult_dg(question: str, context: str = "") -> str | None:
    """Appelle le DG via Hermes CLI (oneshot -p dg -z). Remplace l'ancien POST HTTP.

    Zéro shell dangereux : subprocess avec args list. Fail-open : si Hermes
    ne répond pas, retourne None et l'échelle de secours SOUL s'applique.
    """
    question = (question or "").strip()
    if not question:
        return None

    prompt = _build_consult_prompt(question, context)
    cmd = [DG_HERMES_BIN, "-p", "dg", "-z", prompt]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=DG_TIMEOUT_SECS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("wroom_dg: DG Hermes injoignable (%s) — fail-open", exc)
        return None

    answer = (proc.stdout or "").strip()
    if answer:
        return answer
    if proc.stderr:
        logger.warning("wroom_dg: DG Hermes stderr: %s", proc.stderr.strip())
    return None


# --- (a) Réflexe déterministe : hook pre_gateway_dispatch --------------------

def _reflex_pre_dispatch(event=None, **_kwargs):
    """Fired once par message entrant, AVANT auth + dispatch agent.

    Retourne {"action":"rewrite","text":...} pour fusionner l'avis du DG dans le
    message sur sujet sensible, sinon None (dispatch normal). Fail-open partout :
    aucune exception ne doit casser la gateway.
    """
    try:
        text = getattr(event, "text", "") or ""
        if not text.strip():
            return None
        # Idempotence : déjà enrichi (ré-entrée éventuelle) -> ne rien faire.
        if _INJECT_MARKER in text:
            return None
        if not _is_non_trivial(text):
            return None

        logger.info("wroom_dg: sujet sensible détecté -> consultation DG déterministe")
        advice = _consult_dg(
            question=text,
            context=(
                "Consultation AUTOMATIQUE déclenchée par le réflexe déterministe "
                "(pre_gateway_dispatch). Sujet métier sensible détecté dans le "
                "message d'un utilisateur du groupe Wroom Ia. Donne ton avis "
                "read-only en citant tes invariants."
            ),
        )
        if not advice:
            # DG injoignable -> on laisse passer ; SOUL §CONSULT-DG (échelle de
            # secours) prend le relais côté persona.
            return None

        enriched = (
            f"{text}\n\n---\n"
            f"{_INJECT_MARKER} — consulté automatiquement avant ta réponse]\n"
            f"{advice}\n"
            f"---\n"
            f"(Prends cet avis du DG en compte ; cite la source métier si tu t'en sers.)"
        )
        return {"action": "rewrite", "text": enriched}
    except Exception as exc:  # pragma: no cover - défensif : ne jamais casser la gateway
        logger.warning("wroom_dg: réflexe pre_dispatch a levé (%s) — fail-open", exc)
        return None


# --- (b) Outil propre consult_dg --------------------------------------------

CONSULT_DG_SCHEMA = {
    "name": "consult_dg",
    "description": (
        "Consulte le DG (Clawdcodson, agent senior read-only sur le VPS) AVANT de "
        "répondre ou de dispatcher une demande NON-TRIVIALE : légal, pricing, "
        "annulation, reversement, paiement, prod, sécurité, architecture, doctrine, "
        "ou demande multi-pôles / ambiguë. Renvoie l'avis du DG. N'appelle PAS pour "
        "du trivial (salutation, statut simple). Les arguments sont du texte simple : "
        "ne fabrique JAMAIS de commande shell."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "La demande/question à soumettre au DG, en français clair.",
            },
            "context": {
                "type": "string",
                "description": (
                    "Contexte utile pour le DG : extrait de la source Notion déjà "
                    "fetchée, état du dossier, contraintes. Optionnel mais recommandé."
                ),
            },
        },
        "required": ["question"],
        "additionalProperties": False,
    },
}


def _handle_consult_dg(args, **_kw) -> str:
    question = (args or {}).get("question", "")
    context = (args or {}).get("context", "")
    advice = _consult_dg(question=question, context=context)
    if advice:
        return advice
    return (
        "DG injoignable ou avis indisponible — applique l'échelle de secours "
        "(SOUL §CONSULT-DG : escalade pôle si Mac on, sinon best-effort source "
        "Notion/coffre avec flag provisoire)."
    )


# --- Enregistrement ----------------------------------------------------------

def register(ctx) -> None:
    """Appelé une fois par le plugin loader quand wroom_dg est dans plugins.enabled."""
    # (b) outil propre, exposé à la surface telegram via platform_toolsets.
    ctx.register_tool(
        name="consult_dg",
        toolset="wroom_dg",
        schema=CONSULT_DG_SCHEMA,
        handler=_handle_consult_dg,
        emoji="🧭",
    )
    # (a) réflexe déterministe — DÉSACTIVÉ (Option B : DG répond seulement sur @mention)
    # ctx.register_hook("pre_gateway_dispatch", _reflex_pre_dispatch)
    logger.info("wroom_dg: enregistré (réflexe pre_gateway_dispatch DÉSACTIVÉ + outil consult_dg uniquement)")
