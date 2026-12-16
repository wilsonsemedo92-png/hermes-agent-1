"""Garde-fou pur pour les dépenses à coût marginal."""

from __future__ import annotations

import re


class SpendRefus(ValueError):
    """Refus explicite d'une dépense non autorisée."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _incremental_amount(capacity: dict | None) -> int:
    if not isinstance(capacity, dict):
        return 0
    incremental = capacity.get("max_incremental_cost")
    amount = incremental.get("amount_minor") if isinstance(incremental, dict) else 0
    return amount if _strict_int(amount) and amount >= 0 else 0


def _requires_spend(capacity: dict | None, cost_types: dict[str, str] | None) -> bool:
    """Indique si la capacité exige un GO selon son registre de coûts.

    Le schéma cap-v1 ne porte pas le type de coût : un pool absent ou inconnu du
    registre est donc payant par défaut. Seul un pool d'abonnement/sans coût et
    sans coût marginal maximal est exempté.
    """
    if not isinstance(capacity, dict):
        return False
    if _incremental_amount(capacity) > 0:
        return True
    consumptions = capacity.get("estimated_max_consumption")
    if not isinstance(consumptions, list):
        return False
    registry = cost_types if isinstance(cost_types, dict) else {}
    for consumption in consumptions:
        if not isinstance(consumption, dict):
            continue
        pool_id = consumption.get("pool_id")
        cost_type = registry.get(pool_id) if isinstance(pool_id, str) else None
        if cost_type not in {"abonnement", "aucun"}:
            return True
    return False


def require_spend_authorization(
    capacity: dict | None, *, autorisation: dict | None,
    requested_amount_minor: int = 0, currency: str = "EUR",
    cost_types: dict[str, str] | None = None,
) -> str:
    """Valide le GO nominatif d'une dépense.

    Un plafond de capacité décrit une limite de montant : il n'autorise jamais, à lui
    seul, une dépense. Cette fonction ne fait ni I/O ni lecture de configuration.
    """
    if not _strict_int(requested_amount_minor) or requested_amount_minor < 0:
        raise SpendRefus("GO_MALFORMED", "Le montant demandé doit être un entier positif.")
    if not _requires_spend(capacity, cost_types):
        return "CONFORME"
    if not isinstance(autorisation, dict):
        raise SpendRefus("GO_REQUIRED", "Une autorisation nominative est requise pour cette dépense.")
    required = {"go_ref", "granted_by", "at", "action", "amount_minor_max", "currency"}
    if not required.issubset(autorisation):
        raise SpendRefus("GO_MALFORMED", "L'autorisation est incomplète.")
    amount_max = autorisation["amount_minor_max"]
    if not _strict_int(amount_max) or amount_max < 0 or not all(isinstance(autorisation[k], str) for k in required - {"amount_minor_max"}):
        raise SpendRefus("GO_MALFORMED", "L'autorisation est mal formée.")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", autorisation["at"]):
        raise SpendRefus("GO_MALFORMED", "La date de l'autorisation est mal formée.")
    go_ref = autorisation["go_ref"]
    if not go_ref.startswith("go-") or len(go_ref) < 8 or autorisation["granted_by"] != "Wilson":
        raise SpendRefus("GO_NOT_NOMINATIVE", "L'autorisation doit être nominative à Wilson.")
    if autorisation["currency"] != currency:
        raise SpendRefus("GO_CURRENCY_MISMATCH", "La devise de l'autorisation ne correspond pas à la demande.")
    amount_to_authorize = requested_amount_minor or _incremental_amount(capacity)
    if amount_to_authorize == 0:
        raise SpendRefus(
            "GO_REQUIRED",
            "Un plafond nul ne permet pas d'autoriser une dépense à coût marginal inconnu.",
        )
    if amount_to_authorize > amount_max:
        raise SpendRefus("GO_BUDGET_EXCEEDED", "Le montant demandé dépasse le GO accordé.")
    return "CONFORME"
