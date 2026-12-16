import pytest

from hermes_cli.go_authorization import SpendRefus, require_spend_authorization


DECLARATION = {
    "scope": {"capacity": {
        "schema_version": 1,
        "policy_revision": "cap-v1-2026-12-04",
        "required_capability": "reasoning",
        "allowed_capacity_ids": ["codex", "openrouter"],
        "estimated_max_consumption": [
            {"pool_id": "pot-openrouter", "limit_id": "jetons", "unit": "token", "max": 300000}
        ],
        "max_incremental_cost": {"amount_minor": 0, "currency": "EUR"},
    }}
}
CAPACITY = DECLARATION["scope"]["capacity"]
GO = {"go_ref": "go-12345", "granted_by": "Wilson", "at": "2026-12-16T12:00", "action": "test", "amount_minor_max": 5000, "currency": "EUR"}
PAID_COST_TYPES = {"pot-openrouter": "paiement_a_usage"}


def _code(*, requested_amount_minor=20, **kwargs):
    with pytest.raises(SpendRefus) as refused:
        require_spend_authorization(CAPACITY, requested_amount_minor=requested_amount_minor, **kwargs)
    return refused.value.code


def test_real_paid_declaration_requires_go_even_for_a_requested_amount():
    assert _code(autorisation=None, cost_types=PAID_COST_TYPES, requested_amount_minor=0) == "GO_REQUIRED"
    assert _code(autorisation=None, cost_types=PAID_COST_TYPES, requested_amount_minor=20) == "GO_REQUIRED"


def test_real_subscription_declaration_without_marginal_cost_is_exempt():
    assert require_spend_authorization(
        CAPACITY, autorisation=None, cost_types={"pot-openrouter": "abonnement"}, requested_amount_minor=20,
    ) == "CONFORME"


def test_missing_cost_registry_is_closed_by_default():
    assert _code(autorisation=None) == "GO_REQUIRED"
    assert _code(autorisation=None, cost_types="invalid") == "GO_REQUIRED"


def test_go_required_and_budget():
    assert require_spend_authorization(CAPACITY, autorisation=GO, requested_amount_minor=2000, cost_types=PAID_COST_TYPES) == "CONFORME"
    assert _code(autorisation={**GO, "amount_minor_max": 1000}, requested_amount_minor=2000, cost_types=PAID_COST_TYPES) == "GO_BUDGET_EXCEEDED"


def test_go_identity_types_and_currency():
    assert _code(autorisation={**GO, "granted_by": "Autre"}, cost_types=PAID_COST_TYPES) == "GO_NOT_NOMINATIVE"
    assert _code(autorisation={**GO, "amount_minor_max": 20.0}, cost_types=PAID_COST_TYPES) == "GO_MALFORMED"
    assert _code(autorisation={**GO, "amount_minor_max": True}, cost_types=PAID_COST_TYPES) == "GO_MALFORMED"
    assert _code(autorisation={**GO, "at": "2026/12/16"}, cost_types=PAID_COST_TYPES) == "GO_MALFORMED"
    assert _code(autorisation={**GO, "currency": "USD"}, cost_types=PAID_COST_TYPES) == "GO_CURRENCY_MISMATCH"
    malformed = {key: value for key, value in GO.items() if key != "action"}
    assert _code(autorisation=malformed, cost_types=PAID_COST_TYPES) == "GO_MALFORMED"


def test_unknown_amount_uses_the_capacity_maximum_for_the_go_budget():
    capacity = {**CAPACITY, "max_incremental_cost": {"amount_minor": 2000, "currency": "EUR"}}
    with pytest.raises(SpendRefus) as refused:
        require_spend_authorization(
            capacity, autorisation={**GO, "amount_minor_max": 1000}, cost_types=PAID_COST_TYPES,
        )
    assert refused.value.code == "GO_BUDGET_EXCEEDED"
