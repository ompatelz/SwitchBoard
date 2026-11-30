"""Exercise the local fixture policy without gateway, cache, or provider I/O."""

import pytest

from switchboard.contracts import ChatCompletionRequest, ChatMessage
from switchboard.routing import (
    FAST_FIXTURE_MODEL,
    ROUTED_MODEL,
    NoEligibleRoute,
    RoutingConstraints,
    RoutingStrategy,
    RoutingTask,
    estimate_fixture_cost,
    select_route,
)
from switchboard.semantic_policy import STATIC_FIXTURE_MODEL


def request(prompt: str, *, stream: bool = False) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model=ROUTED_MODEL, messages=[ChatMessage(role="user", content=prompt)], stream=stream
    )


@pytest.mark.parametrize(
    ("strategy", "basic_model", "advanced_model"),
    [
        (RoutingStrategy.FIXED, STATIC_FIXTURE_MODEL, STATIC_FIXTURE_MODEL),
        (RoutingStrategy.CHEAPEST, FAST_FIXTURE_MODEL, FAST_FIXTURE_MODEL),
        (RoutingStrategy.RULES, FAST_FIXTURE_MODEL, STATIC_FIXTURE_MODEL),
        (RoutingStrategy.QUALITY, FAST_FIXTURE_MODEL, STATIC_FIXTURE_MODEL),
    ],
)
def test_policy_selection(strategy: RoutingStrategy, basic_model: str, advanced_model: str) -> None:
    basic = select_route(strategy, request("Define a linked list?"), tenant_id="tenant-a")
    advanced = select_route(strategy, request("What is a heap?"), tenant_id="tenant-a")

    assert basic.model == basic_model
    assert advanced.model == advanced_model
    assert basic.task is RoutingTask.BASIC_DEFINITION
    assert advanced.task is RoutingTask.ADVANCED_DEFINITION
    assert basic.provider == advanced.provider == "primary"
    assert basic.policy_version == advanced.policy_version == f"fixture-routing-v1:{strategy.value}"


def test_streaming_removes_the_buffered_only_model() -> None:
    route = select_route(
        RoutingStrategy.CHEAPEST, request("What is a stack?", stream=True), tenant_id="tenant-a"
    )
    assert route.model == STATIC_FIXTURE_MODEL


@pytest.mark.parametrize(
    "constraints",
    [
        RoutingConstraints(allowed_models=frozenset({STATIC_FIXTURE_MODEL})),
        RoutingConstraints(unavailable_models=frozenset({FAST_FIXTURE_MODEL})),
        RoutingConstraints(minimum_quality=100),
    ],
)
def test_model_restrictions_exclude_the_cheaper_model(constraints: RoutingConstraints) -> None:
    route = select_route(
        RoutingStrategy.CHEAPEST,
        request("What is a hash table?"),
        tenant_id="tenant-a",
        constraints=constraints,
    )
    assert route.model == STATIC_FIXTURE_MODEL


@pytest.mark.parametrize(
    "constraints",
    [
        RoutingConstraints(allowed_models=frozenset()),
        RoutingConstraints(allowed_providers=frozenset({"other"})),
        RoutingConstraints(max_estimated_cost=35),
        RoutingConstraints(max_estimated_latency_ms=4),
    ],
)
def test_deny_when_no_candidate_meets_constraints(constraints: RoutingConstraints) -> None:
    with pytest.raises(NoEligibleRoute):
        select_route(
            RoutingStrategy.CHEAPEST,
            request("What is a stack?"),
            tenant_id="tenant-a",
            constraints=constraints,
        )


def test_fixed_does_not_silently_change_models() -> None:
    with pytest.raises(NoEligibleRoute):
        select_route(
            RoutingStrategy.FIXED,
            request("What is a stack?"),
            tenant_id="tenant-a",
            constraints=RoutingConstraints(max_estimated_cost=36, max_estimated_latency_ms=5),
        )

    route = select_route(
        RoutingStrategy.QUALITY,
        request("What is a stack?"),
        tenant_id="tenant-a",
        constraints=RoutingConstraints(max_estimated_cost=36, max_estimated_latency_ms=5),
    )
    assert route.model == FAST_FIXTURE_MODEL


def test_quality_does_not_treat_unknown_prompts_as_validated() -> None:
    body = request("Write a Python sort function.")
    with pytest.raises(NoEligibleRoute):
        select_route(RoutingStrategy.QUALITY, body, tenant_id="tenant-a")

    route = select_route(RoutingStrategy.RULES, body, tenant_id="tenant-a")
    assert route.task is RoutingTask.OTHER
    assert route.model == STATIC_FIXTURE_MODEL


@pytest.mark.parametrize(("tenant_id", "provider_healthy"), [("", True), ("tenant-a", False)])
def test_requires_tenant_identity_and_available_provider(
    tenant_id: str, provider_healthy: bool
) -> None:
    with pytest.raises(NoEligibleRoute):
        select_route(
            RoutingStrategy.CHEAPEST,
            request("What is a stack?"),
            tenant_id=tenant_id,
            provider_healthy=provider_healthy,
        )


def test_estimate_prices_only_known_models() -> None:
    assert estimate_fixture_cost(STATIC_FIXTURE_MODEL, 4, 8) == 80
    assert estimate_fixture_cost(FAST_FIXTURE_MODEL, 4, 8) == 20
    assert estimate_fixture_cost("unknown", 4, 8) is None
    with pytest.raises(ValueError, match="nonnegative"):
        estimate_fixture_cost(FAST_FIXTURE_MODEL, 4, -1)
