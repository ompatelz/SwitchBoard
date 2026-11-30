"""Comparative replay checks with deterministic, stateful HTTP stand-ins."""

from contextlib import ExitStack
from typing import cast

import httpx
from prometheus_client import generate_latest

from switchboard.contracts import ChatCompletionRequest, ChatCompletionResponse
from switchboard.metrics import GatewayMetrics
from switchboard.mock_provider import build_mock_chat_completion
from switchboard.replay import replay_comparison
from switchboard.routing import ROUTED_MODEL, RoutingStrategy, select_route
from switchboard.semantic_policy import static_definition_subject


class ReplayGateway:
    def __init__(
        self, strategy: RoutingStrategy, *, exact: bool = False, semantic: bool = False
    ) -> None:
        self.strategy = strategy
        self.exact = exact
        self.semantic = semantic
        self.metrics = GatewayMetrics()
        self.exact_cache: dict[tuple[str, str], ChatCompletionResponse] = {}
        self.semantic_cache: dict[tuple[str, str | None], ChatCompletionResponse] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/metrics":
            return httpx.Response(200, content=generate_latest(self.metrics.registry))

        assert request.url.path == "/v1/chat/completions"
        body = ChatCompletionRequest.model_validate_json(request.content)
        assert body.model == ROUTED_MODEL
        decision = select_route(self.strategy, body, tenant_id="test")
        body = body.model_copy(update={"model": decision.model})
        headers = {
            "X-Switchboard-Routing-Policy": decision.policy_version,
            "X-Switchboard-Routed-Model": decision.model,
        }
        exact_key = (decision.model, body.messages[0].content)
        semantic_key = (decision.model, static_definition_subject(body))
        if self.exact and exact_key in self.exact_cache:
            self.metrics.cache.labels(result="hit").inc()
            headers["X-Switchboard-Cache"] = "exact"
            return httpx.Response(
                200, headers=headers, content=self.exact_cache[exact_key].model_dump_json()
            )

        self.metrics.cache.labels(result="miss" if self.exact else "bypass").inc()
        if self.semantic:
            self.metrics.semantic_eligibility.labels(reason="eligible").inc()
            if semantic_key in self.semantic_cache:
                self.metrics.semantic_operations.labels(result="hit").inc()
                headers["X-Switchboard-Cache"] = "semantic"
                return httpx.Response(
                    200,
                    headers=headers,
                    content=self.semantic_cache[semantic_key].model_dump_json(),
                )
        self.metrics.provider_duration.labels(provider="primary").observe(0.001)
        completion = build_mock_chat_completion(body)
        if self.exact:
            self.exact_cache[exact_key] = completion
            self.metrics.cache.labels(result="write").inc()
        if self.semantic:
            self.semantic_cache[semantic_key] = completion
        return httpx.Response(200, headers=headers, content=completion.model_dump_json())


def _client(stack: ExitStack, gateway: ReplayGateway) -> httpx.Client:
    return stack.enter_context(
        httpx.Client(base_url="http://fixture.invalid", transport=httpx.MockTransport(gateway))
    )


def test_comparison_measures_quality_and_cost_on_the_same_workload() -> None:
    with ExitStack() as stack:
        clients = {
            strategy: _client(stack, ReplayGateway(strategy)) for strategy in RoutingStrategy
        }
        report = replay_comparison(clients, runs=1)

    assert report["comparison_verified"] is True
    assert report["billed_cost"] is None
    strategies = cast(dict[str, dict[str, object]], report["strategies"])
    assert {name: row["acceptable_answers"] for name, row in strategies.items()} == {
        "fixed": 8,
        "cheapest": 4,
        "rules": 8,
        "quality": 8,
    }
    fixed_cost = cast(int, strategies["fixed"]["total_synthetic_cost"])
    cheapest_cost = cast(int, strategies["cheapest"]["total_synthetic_cost"])
    rules_cost = cast(int, strategies["rules"]["total_synthetic_cost"])
    assert 0 < cheapest_cost < rules_cost < fixed_cost
    assert all(row["answer_sources"] == {"provider": 8} for row in strategies.values())


def test_comparison_reconciles_exact_and_semantic_hits_including_warm_replays() -> None:
    with ExitStack() as stack:
        clients = {
            strategy: _client(stack, ReplayGateway(strategy)) for strategy in RoutingStrategy
        }
        cached = {
            "exact": _client(stack, ReplayGateway(RoutingStrategy.FIXED, exact=True)),
            "semantic": _client(
                stack, ReplayGateway(RoutingStrategy.FIXED, exact=True, semantic=True)
            ),
        }
        report = replay_comparison(clients, runs=1, cached_clients=cached)
        warm = replay_comparison(clients, runs=1, cached_clients=cached)

    assert report["comparison_verified"] is True
    assert warm["comparison_verified"] is True
    strategies = cast(dict[str, dict[str, object]], report["strategies"])
    warm_strategies = cast(dict[str, dict[str, object]], warm["strategies"])
    assert strategies["exact"]["answer_sources"] == {"provider": 6, "exact": 2}
    assert strategies["semantic"]["answer_sources"] == {"provider": 4, "semantic": 4}
    assert warm_strategies["exact"]["total_synthetic_cost"] == 0
    assert warm_strategies["exact"]["answer_sources"] == {"exact": 8}


def test_comparison_rejects_fixed_gateway_substituted_for_another_policy() -> None:
    with ExitStack() as stack:
        clients = {
            strategy: _client(stack, ReplayGateway(strategy)) for strategy in RoutingStrategy
        }
        clients[RoutingStrategy.QUALITY] = clients[RoutingStrategy.RULES]
        report = replay_comparison(clients, runs=1)

    assert report["comparison_verified"] is False
    strategies = cast(dict[str, dict[str, object]], report["strategies"])
    assert strategies["quality"]["policy_verified"] is False
    assert strategies["quality"]["errors"] == 8
    assert strategies["quality"]["total_synthetic_cost"] is None
