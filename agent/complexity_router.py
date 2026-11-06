"""Complexity router (PILOT) — per-message cheap/premium escalation.

Gated by env HERMES_COMPLEXITY_ROUTER=1 (set only on the Tech gateway service).
The cheap default model stays for simple messages; hard messages escalate to a
premium model for that turn, then the next simple message restores cheap.

Hybrid classifier:
  1. fast rules (length + keywords)       -> free, instant
  2. cheap Groq judge on the ambiguous middle
  3. any doubt / error                    -> cheap (never burn premium blindly)

FAIL-OPEN: every path is wrapped so an exception can never break a turn. On any
failure the agent simply stays on its current model.

Author: Clawdcodson (pilot, 2026-07-08). Remove by unsetting the env flag.
"""

from __future__ import annotations

import logging
import os
import re

logger = logging.getLogger(__name__)

# ── Escalation target (verified wired on Tech: custom provider "mistral-wroom",
#    base https://api.mistral.ai/v1, key_env CUSTOM_API_KEY). Overridable via env. ──
PREMIUM_MODEL = os.environ.get("HERMES_ROUTER_PREMIUM_MODEL", "mistral-large-latest")
# Candidate provider slugs tried in order until model_switch resolves one.
_PREMIUM_PROVIDER_CANDIDATES = [
    os.environ.get("HERMES_ROUTER_PREMIUM_PROVIDER", "mistral-wroom"),
    "custom:mistral-wroom",
    "",  # last resort: let the resolver auto-detect
]

# Cheap-side judge (free Groq).
_JUDGE_MODEL = os.environ.get("HERMES_ROUTER_JUDGE_MODEL", "llama-3.3-70b-versatile")
_JUDGE_BASE = "https://api.groq.com/openai/v1"

# ── Rule thresholds ──
_LONG_CHARS = 280
_SHORT_CHARS = 120

# Strong signals of a hard / analytical request (FR + a little EN).
_PREMIUM_KW = re.compile(
    r"\b("
    r"analys\w*|compar\w*|pourquoi|explique\w*|strat[ée]g\w*|d[ée]cision|d[ée]cide|"
    r"arbitr\w*|l[ée]gal|juridi\w*|contrat|clause|cgv|cgu|calcul\w*|estim\w*|"
    r"architect\w*|refacto\w*|d[ée]bug\w*|debug\w*|optimis\w*|migration|d[ée]montre|"
    r"r[ée]dige\w*|r[ée]dac\w*|roadmap|audit|risqu\w*|conformit[ée]|factcheck|v[ée]rifie\w*"
    r")",
    re.IGNORECASE,
)

# Cheap acks / chit-chat at the start of the message.
_CHEAP_KW = re.compile(
    r"^\s*(ok|okay|merci|thx|salut|hello|coucou|bonjour|bonsoir|ca marche|"
    r"parfait|super|top|nickel|oui|non|yep|ya|relance|statut|status|ping|go)\b",
    re.IGNORECASE,
)


def _rule_verdict(msg: str):
    """Return 'premium', 'cheap', or None (ambiguous) from fast free rules."""
    if not msg or not msg.strip():
        return "cheap"
    text = msg.strip()
    if "```" in text or text.count("?") >= 2:
        return "premium"
    if _PREMIUM_KW.search(text):
        return "premium"
    if len(text) >= _LONG_CHARS:
        return "premium"
    if _CHEAP_KW.search(text) or len(text) <= _SHORT_CHARS:
        return "cheap"
    return None


def _judge_verdict(msg: str) -> str:
    """Cheap Groq judge for the ambiguous middle. Any failure -> 'cheap'."""
    try:
        key = os.environ.get("GROQ_API_KEY", "").strip()
        if not key:
            return "cheap"
        from openai import OpenAI

        client = OpenAI(api_key=key, base_url=_JUDGE_BASE)
        prompt = (
            "Classe ce message d'un utilisateur a un assistant. Reponds UNIQUEMENT "
            "par 'premium' (analyse, raisonnement, redaction, code, decision, calcul, "
            "juridique, factcheck) ou 'cheap' (bavardage, accuse de reception, question "
            "factuelle simple, commande courte).\n\nMessage: "
            + msg[:1000]
            + "\n\nReponse:"
        )
        resp = client.chat.completions.create(
            model=_JUDGE_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=3,
            temperature=0,
        )
        out = (resp.choices[0].message.content or "").strip().lower()
        return "premium" if "premium" in out else "cheap"
    except Exception as exc:  # noqa: BLE001 - fail-open
        logger.warning("[cx_router] judge failed: %s", exc)
        return "cheap"


def classify(msg: str):
    """Return (tier, reason) with tier in {'cheap', 'premium'}."""
    v = _rule_verdict(msg)
    if v in ("premium", "cheap"):
        return v, "rule"
    return _judge_verdict(msg), "judge"


def _load_providers():
    """Load (user_providers, custom_providers) from the active config."""
    try:
        import hermes_yaml as yaml  # Wroom v0.23: PyYAML dropped upstream (ruamel shim)
        from hermes_cli.config import get_config_path
        try:  # v0.22 moved it out of hermes_cli.config
            from hermes_cli.config import get_compatible_custom_providers
        except ImportError:
            from hermes_cli.config_providers import get_compatible_custom_providers

        with open(get_config_path(), "r") as fh:
            data = yaml.safe_load(fh) or {}
        try:
            custom = get_compatible_custom_providers(data)
        except Exception:
            custom = data.get("custom_providers")
        return (data.get("providers") or {}), custom
    except Exception as exc:  # noqa: BLE001
        logger.warning("[cx_router] config load failed: %s", exc)
        return {}, None


def _resolve_premium(agent):
    """Resolve the premium ModelSwitchResult once, cache it on the agent."""
    cached = getattr(agent, "_cx_premium", None)
    if cached is not None:
        return cached or None  # cached False means "gave up"
    from hermes_cli.model_switch import switch_model as _resolve
    user_provs, custom_provs = _load_providers()
    for slug in _PREMIUM_PROVIDER_CANDIDATES:
        try:
            result = _resolve(
                raw_input=PREMIUM_MODEL,
                current_provider=getattr(agent, "provider", "") or "",
                current_model=getattr(agent, "model", "") or "",
                current_base_url=getattr(agent, "base_url", "") or "",
                current_api_key=getattr(agent, "api_key", "") or "",
                is_global=False,
                explicit_provider=slug,
                user_providers=user_provs,
                custom_providers=custom_provs,
            )
            if getattr(result, "success", False):
                agent._cx_premium = result
                logger.info(
                    "[cx_router] premium resolved: %s via %s",
                    result.new_model,
                    result.target_provider,
                )
                return result
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cx_router] premium resolve slug=%r failed: %s", slug, exc)
    agent._cx_premium = False  # give up; stay cheap forever (fail-open)
    logger.warning("[cx_router] premium %s unresolved; staying cheap", PREMIUM_MODEL)
    return None


def _snapshot_cheap(agent) -> None:
    """Capture the cheap baseline once, before any escalation."""
    if not hasattr(agent, "_cx_cheap"):
        agent._cx_cheap = {
            "new_model": getattr(agent, "model", ""),
            "new_provider": getattr(agent, "provider", ""),
            "api_key": getattr(agent, "api_key", ""),
            "base_url": getattr(agent, "base_url", ""),
            "api_mode": getattr(agent, "api_mode", ""),
        }


def route(agent, user_message: str) -> None:
    """Set the agent's model to cheap/premium for this turn. Fail-open."""
    _snapshot_cheap(agent)
    tier, reason = classify(user_message or "")

    if tier == "premium":
        result = _resolve_premium(agent)
        if result is None:
            tier = "cheap"  # could not resolve premium -> stay cheap
        else:
            target = {
                "new_model": result.new_model,
                "new_provider": result.target_provider,
                "api_key": result.api_key,
                "base_url": result.base_url,
                "api_mode": result.api_mode,
            }

    if tier == "cheap":
        target = agent._cx_cheap

    # Only switch if actually changing the model (avoid needless client rebuilds).
    if getattr(agent, "model", None) != target["new_model"]:
        try:
            agent.switch_model(
                new_model=target["new_model"],
                new_provider=target["new_provider"],
                api_key=target["api_key"],
                base_url=target["base_url"],
                api_mode=target["api_mode"],
            )
        except Exception as exc:  # noqa: BLE001 - fail-open
            logger.warning("[cx_router] switch failed (staying put): %s", exc)
            return

    logger.info(
        "[cx_router] tier=%s reason=%s model=%s", tier, reason, target["new_model"]
    )
