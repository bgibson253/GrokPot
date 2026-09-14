from __future__ import annotations

import pytest

from agentdesk.providers.route import (
    RouteAvailability,
    RouteSpec,
    discover_candidates,
    model_identity,
    models_equivalent,
    parse_spec,
)


def test_parse_spec_preserves_model_identity_and_normalizes_route_ids() -> None:
    parsed = parse_spec(" OpenAI@WORK:llama3.2:11b ")

    assert parsed.provider == "openai"
    assert parsed.account == "work"
    assert parsed.model == "llama3.2:11b"
    assert parsed.spec == "openai@work:llama3.2:11b"
    assert parse_spec("openai:gpt-5").account == "default"
    assert parse_spec(RouteSpec("OpenAI", "WORK", "gpt-5")).spec == "openai@work:gpt-5"
    assert parse_spec("corp.proxy:model-v1").provider == "corp.proxy"


@pytest.mark.parametrize(
    ("direct", "gateway"),
    [
        ("openai:gpt-5", "openrouter:openai/gpt-5"),
        ("openai@paid:gpt-5", "vercel@team:openai/gpt-5"),
        ("anthropic:claude-sonnet-4-5", "openrouter:anthropic/claude-sonnet-4-5"),
        ("gemini:gemini-2.5-pro", "vercel:google/gemini-2.5-pro"),
        ("xai:grok-4", "openrouter:x-ai/grok-4"),
    ],
)
def test_conservative_direct_gateway_equivalence(direct: str, gateway: str) -> None:
    assert models_equivalent(direct, gateway)
    assert model_identity(direct) == model_identity(gateway)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("openai:gpt-5", "openrouter:openai/gpt-5:free"),
        ("openai:gpt-5", "openrouter:openai/GPT-5"),
        ("anthropic:claude-sonnet-4-5", "vercel:anthropic/claude-sonnet-4.5"),
        ("openrouter:meta/llama", "vercel:meta/llama"),
        ("openrouter:openai/gpt-5", "openrouter:anthropic/gpt-5"),
    ],
)
def test_conservative_equivalence_rejects_aliases_and_unknown_namespaces(
    left: str,
    right: str,
) -> None:
    assert not models_equivalent(left, right)


def test_pinned_account_other_accounts_and_equivalent_routes_keep_inventory_order() -> None:
    inventory = [
        RouteAvailability("ollama:llama3.2"),
        RouteAvailability("openai:gpt-5"),
        RouteAvailability("openai@backup:gpt-5"),
        RouteAvailability("openai@work:gpt-5"),
        RouteAvailability("openrouter:openai/gpt-5"),
        RouteAvailability("openrouter@second:openai/gpt-5"),
        RouteAvailability("vercel:openai/gpt-5"),
    ]

    plan = discover_candidates("openai@work:gpt-5", inventory)

    assert [candidate.spec for candidate in plan.candidates] == [
        "openai@work:gpt-5",
        "openai:gpt-5",
        "openai@backup:gpt-5",
        "openrouter:openai/gpt-5",
        "openrouter@second:openai/gpt-5",
        "vercel:openai/gpt-5",
    ]
    assert [candidate.relation for candidate in plan.candidates] == [
        "requested",
        "requested_other_account",
        "requested_other_account",
        "equivalent_model",
        "equivalent_model",
        "equivalent_model",
    ]


def test_configured_economy_fallback_is_appended_with_accounts_and_equivalents() -> None:
    inventory = [
        RouteAvailability("openai:gpt-5"),
        RouteAvailability("gemini:gemini-2.5-flash"),
        RouteAvailability("gemini@economy:gemini-2.5-flash"),
        RouteAvailability("openrouter:google/gemini-2.5-flash"),
        RouteAvailability("vercel:google/gemini-2.5-flash"),
    ]

    plan = discover_candidates(
        "openai:gpt-5",
        inventory,
        economy_fallback="gemini@economy:gemini-2.5-flash",
    )

    assert [candidate.spec for candidate in plan.candidates] == [
        "openai:gpt-5",
        "gemini@economy:gemini-2.5-flash",
        "gemini:gemini-2.5-flash",
        "openrouter:google/gemini-2.5-flash",
        "vercel:google/gemini-2.5-flash",
    ]
    assert [candidate.relation for candidate in plan.candidates[1:]] == [
        "economy_fallback",
        "economy_other_account",
        "economy_equivalent_model",
        "economy_equivalent_model",
    ]


def test_unconfigured_missing_credentials_and_unhealthy_routes_are_explained_safely() -> None:
    inventory = [
        RouteAvailability(
            "openai:gpt-5",
            configured=False,
            credential_available=False,
            health="unhealthy",
        ),
        RouteAvailability("openai@backup:gpt-5", health="unhealthy"),
        RouteAvailability("openrouter:openai/gpt-5", credential_available=False),
        RouteAvailability("vercel:openai/gpt-5", health="degraded"),
    ]

    plan = discover_candidates("openai:gpt-5", inventory)
    reasons = {candidate.spec: candidate.reason for candidate in plan.candidates}

    assert [candidate.spec for candidate in plan.eligible] == ["vercel:openai/gpt-5"]
    assert reasons["openai:gpt-5"].endswith("provider account is not configured")
    assert reasons["openai@backup:gpt-5"].endswith("provider account is temporarily unhealthy")
    assert reasons["openrouter:openai/gpt-5"].endswith("credential is unavailable")
    assert reasons["vercel:openai/gpt-5"].endswith("provider health is degraded")
    assert set(plan.as_dict()) == {"requested", "economy_fallback", "candidates", "eligible_specs"}
    assert plan.candidates[0].execution_spec == "openai@default:gpt-5"
    assert plan.candidates[-1].as_dict()["execution_spec"] == "vercel@default:openai/gpt-5"
    assert all("key" not in candidate.as_dict() for candidate in plan.candidates)


def test_absent_requested_and_fallback_routes_remain_as_unconfigured_explanations() -> None:
    plan = discover_candidates(
        "openai@missing:gpt-5",
        [RouteAvailability("vercel:openai/gpt-5")],
        economy_fallback="gemini:gemini-2.5-flash",
    )

    assert [candidate.spec for candidate in plan.candidates] == [
        "openai@missing:gpt-5",
        "vercel:openai/gpt-5",
        "gemini:gemini-2.5-flash",
    ]
    assert plan.candidates[0].eligible is False
    assert plan.candidates[-1].eligible is False
    assert "not configured" in plan.candidates[0].reason
    assert "not configured" in plan.candidates[-1].reason


def test_duplicate_inventory_is_rejected_instead_of_ambiguously_merged() -> None:
    with pytest.raises(ValueError, match="Duplicate route availability"):
        discover_candidates(
            "openai:gpt-5",
            [RouteAvailability("openai:gpt-5"), RouteAvailability("OPENAI:gpt-5")],
        )


def test_invalid_health_state_does_not_echo_the_inventory_in_route_reasons() -> None:
    with pytest.raises(ValueError, match="Unknown health state") as invalid:
        RouteAvailability("openai:gpt-5", health="offline")  # type: ignore[arg-type]
    assert "offline" not in str(invalid.value)


def test_non_boolean_availability_flags_are_rejected() -> None:
    with pytest.raises(ValueError, match="flags must be booleans"):
        RouteAvailability("openai:gpt-5", configured="yes")  # type: ignore[arg-type]


@pytest.mark.parametrize("account", ["bad_name", "x" * 33])
def test_account_ids_match_the_runtime_registry_contract(account: str) -> None:
    with pytest.raises(ValueError, match="invalid account id"):
        parse_spec(f"openai@{account}:gpt-5")


def test_unknown_health_is_eligible_but_explicitly_explained() -> None:
    plan = discover_candidates(
        "openai:gpt-5",
        [RouteAvailability("openai:gpt-5", health="unknown")],
    )

    assert [candidate.spec for candidate in plan.eligible] == ["openai:gpt-5"]
    assert plan.candidates[0].reason.endswith("provider health has not been checked")
