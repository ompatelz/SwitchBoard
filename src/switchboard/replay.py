"""Replay the fixed-model baseline or compare gateway routing and cache policies."""

import argparse
import json
import math
import os
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from typing import Literal

import httpx
from prometheus_client.parser import text_string_to_metric_families
from pydantic import ValidationError

from switchboard.contracts import ChatCompletionRequest, ChatCompletionResponse, ChatMessage
from switchboard.routing import (
    FAST_FIXTURE_MODEL,
    PRICING_VERSION,
    ROUTED_MODEL,
    RouteDecision,
    RoutingStrategy,
    estimate_fixture_cost,
    select_route,
)
from switchboard.semantic_policy import STATIC_FIXTURE_MODEL

BASELINE_POLICY = "fixed-model-no-cache-v1"
DATASET_VERSION = "static-definitions-replay-v1"
COMPARISON_DATASET_VERSION = "static-definitions-comparison-v1"


@dataclass(frozen=True)
class ReplayCase:
    id: str
    prompt: str
    expected: str


# Keep the labels independent of the provider implementation so answer regressions fail replay.
CASES = (
    ReplayCase("stack", "What is a stack?", "A stack is a last-in, first-out data structure."),
    ReplayCase(
        "linked-list",
        "What is a linked list?",
        "A linked list is a sequence of nodes connected by references.",
    ),
    ReplayCase(
        "heap",
        "What is a heap?",
        "A heap is a tree-based data structure ordered by a heap property.",
    ),
    ReplayCase(
        "hash-table",
        "What is a hash table?",
        "A hash table stores key-value pairs using a hash function.",
    ),
)

STACK_PARAPHRASE = replace(CASES[0], id="stack-paraphrase", prompt="Define a stack?")
HEAP_PARAPHRASE = replace(CASES[2], id="heap-paraphrase", prompt="Define a heap?")
COMPARISON_WORKLOADS = {
    "unique": CASES,
    "repeated": (STACK_PARAPHRASE, HEAP_PARAPHRASE, STACK_PARAPHRASE, HEAP_PARAPHRASE),
}
BASELINE_METRICS = ("bypass", "cache_activity", "primary_attempts", "other_attempts")

CacheMode = Literal["off", "exact", "semantic"]
AnswerSource = Literal["provider", "exact", "semantic"]


@dataclass(frozen=True)
class ReplayScenario:
    strategy: RoutingStrategy
    cache: CacheMode


CACHED_SCENARIOS = {
    "exact": ReplayScenario(RoutingStrategy.FIXED, "exact"),
    "semantic": ReplayScenario(RoutingStrategy.FIXED, "semantic"),
    "quality-cache": ReplayScenario(RoutingStrategy.QUALITY, "semantic"),
}


@dataclass(frozen=True)
class Observation:
    case_id: str
    status: int | None
    outcome: Literal["accepted", "incorrect", "error"]
    latency_ms: float
    selected_model: str | None = None
    policy_version: str | None = None
    policy_verified: bool = False
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    synthetic_cost: int | None = None
    answer_source: AnswerSource | None = None


def _baseline_metrics(client: httpx.Client) -> dict[str, float]:
    response = client.get("/metrics")
    response.raise_for_status()
    metrics = dict.fromkeys(
        (
            "bypass",
            "cache_activity",
            "exact_hit",
            "exact_miss",
            "exact_error",
            "semantic_lookups",
            "semantic_hit",
            "semantic_errors",
            "primary_attempts",
            "other_attempts",
        ),
        0.0,
    )
    for family in text_string_to_metric_families(response.text):
        for sample in family.samples:
            if sample.name == "switchboard_cache_operations_total":
                result = sample.labels["result"]
                metrics["bypass" if result == "bypass" else "cache_activity"] += sample.value
                if result in {"hit", "miss", "error"}:
                    metrics[f"exact_{result}"] += sample.value
            if sample.name == "switchboard_semantic_eligibility_total":
                metrics["semantic_lookups"] += sample.value
            if sample.name == "switchboard_semantic_operations_total":
                result = sample.labels["result"]
                if result == "hit":
                    metrics["semantic_hit"] += sample.value
                if result in {"embedding_error", "vector_error"}:
                    metrics["semantic_errors"] += sample.value
            if sample.name == "switchboard_provider_duration_seconds_count":
                key = (
                    "primary_attempts"
                    if sample.labels["provider"] == "primary"
                    else "other_attempts"
                )
                metrics[key] += sample.value
    return metrics


def _replay_case(
    client: httpx.Client, case: ReplayCase, *, strategy: RoutingStrategy | None = None
) -> Observation:
    request = ChatCompletionRequest(
        model=STATIC_FIXTURE_MODEL if strategy is None else ROUTED_MODEL,
        messages=[ChatMessage(role="user", content=case.prompt)],
    )
    expected_route = (
        select_route(strategy, request, tenant_id="replay") if strategy is not None else None
    )
    expected_model = expected_route.model if expected_route is not None else STATIC_FIXTURE_MODEL
    status: int | None = None
    started = time.perf_counter()
    try:
        response = client.post("/v1/chat/completions", json=request.model_dump(mode="json"))
        status = response.status_code
        latency_ms = (time.perf_counter() - started) * 1000
        if status == 200:
            completion = ChatCompletionResponse.model_validate_json(response.content)
            return _record_completion(
                case, response, completion, latency_ms, expected_model, expected_route
            )
        return Observation(case.id, status, "error", latency_ms)
    except (httpx.TransportError, ValidationError):
        return Observation(case.id, status, "error", (time.perf_counter() - started) * 1000)


def _record_completion(
    case: ReplayCase,
    response: httpx.Response,
    completion: ChatCompletionResponse,
    latency_ms: float,
    expected_model: str,
    expected_route: RouteDecision | None,
) -> Observation:
    policy_version = response.headers.get("X-Switchboard-Routing-Policy")
    cache_header = response.headers.get("X-Switchboard-Cache")
    answer_source: AnswerSource | None
    match cache_header:
        case None:
            answer_source = "provider"
        case "exact":
            answer_source = "exact"
        case "semantic":
            answer_source = "semantic"
        case _:
            answer_source = None
    routing_matches = expected_route is None or (
        policy_version == expected_route.policy_version
        and response.headers.get("X-Switchboard-Routed-Model") == expected_model
    )
    model_matches = completion.model == expected_model
    outcome: Literal["accepted", "incorrect", "error"]
    if not model_matches or not routing_matches or answer_source is None:
        outcome = "error"
    else:
        outcome = (
            "accepted" if completion.choices[0].message.content == case.expected else "incorrect"
        )
    usage = completion.usage
    upstream_usage = (
        answer_source == "provider"
        and usage.total_tokens == usage.prompt_tokens + usage.completion_tokens
    )
    cost = None
    if expected_route is not None and outcome != "error":
        if answer_source in {"exact", "semantic"}:
            cost = 0
        elif upstream_usage:
            cost = estimate_fixture_cost(
                completion.model, usage.prompt_tokens, usage.completion_tokens
            )
    return Observation(
        case.id,
        response.status_code,
        outcome,
        latency_ms,
        selected_model=completion.model,
        policy_version=policy_version,
        policy_verified=expected_route is not None and routing_matches and model_matches,
        prompt_tokens=usage.prompt_tokens if upstream_usage else None,
        completion_tokens=usage.completion_tokens if upstream_usage else None,
        synthetic_cost=cost,
        answer_source=answer_source,
    )


def _latency_percentiles(observations: Sequence[Observation]) -> dict[str, float]:
    timings = sorted(item.latency_ms for item in observations)
    return {
        f"p{rank}": round(timings[math.ceil(len(timings) * rank / 100) - 1], 3)
        for rank in (50, 95, 99)
    }


def _cache_disabled_verified(deltas: dict[str, float], count: int) -> bool:
    expected = dict.fromkeys(deltas, 0)
    expected.update(
        {
            "bypass": count,
            "primary_attempts": count,
        }
    )
    return deltas == expected


def _cache_verified(
    mode: CacheMode, deltas: dict[str, float], observations: Sequence[Observation]
) -> bool:
    if mode == "off":
        return _cache_disabled_verified(deltas, len(observations))
    sources = Counter(item.answer_source for item in observations)
    exact_hits = sources["exact"]
    semantic_hits = sources["semantic"]
    upstream = sources["provider"]
    exact_misses = upstream + semantic_hits
    return (
        deltas["bypass"] == deltas["exact_error"] == deltas["other_attempts"] == 0
        and deltas["exact_hit"] == exact_hits
        and deltas["exact_miss"] == exact_misses
        and deltas["semantic_hit"] == semantic_hits
        and deltas["primary_attempts"] == upstream
        and deltas["semantic_lookups"] == (exact_misses if mode == "semantic" else 0)
        and (mode == "semantic" or semantic_hits == 0)
        and deltas["semantic_errors"] == 0
    )


def replay_fixed_baseline(client: httpx.Client, *, runs: int = 3) -> dict[str, object]:
    """Record mock answer quality and timings and check the observed gateway path."""
    if runs < 1:
        raise ValueError("runs must be positive")
    before = _baseline_metrics(client)
    observations = [_replay_case(client, case) for _ in range(runs) for case in CASES]
    after = _baseline_metrics(client)
    deltas = {key: after[key] - value for key, value in before.items()}
    count = len(observations)
    return {
        "policy": BASELINE_POLICY,
        "dataset": DATASET_VERSION,
        "model": STATIC_FIXTURE_MODEL,
        "provider": "local deterministic fixture",
        "runs": runs,
        "concurrency": 1,
        "requests": count,
        "acceptable_answers": sum(item.outcome == "accepted" for item in observations),
        "incorrect_answers": sum(item.outcome == "incorrect" for item in observations),
        "errors": sum(item.outcome == "error" for item in observations),
        "latency_ms": _latency_percentiles(observations),
        "cache_and_provider_deltas": {key: deltas[key] for key in BASELINE_METRICS},
        "baseline_verified": _cache_disabled_verified(deltas, count),
        "billed_cost": None,
        "observations": [
            {
                "case_id": item.case_id,
                "status": item.status,
                "outcome": item.outcome,
                "latency_ms": round(item.latency_ms, 3),
            }
            for item in observations
        ],
    }


def _comparison_summary(observations: Sequence[Observation]) -> dict[str, object]:
    accepted = sum(item.outcome == "accepted" for item in observations)
    errors = sum(item.outcome == "error" for item in observations)
    count = len(observations)
    costs = [item.synthetic_cost for item in observations if item.synthetic_cost is not None]
    known_cost = sum(costs)
    unknown = count - len(costs)
    return {
        "requests": count,
        "acceptable_answers": accepted,
        "incorrect_answers": count - accepted - errors,
        "errors": errors,
        "acceptance_rate": accepted / count,
        "error_rate": errors / count,
        "statuses": dict(Counter(str(item.status or "transport_error") for item in observations)),
        "selected_models": dict(Counter(item.selected_model or "unknown" for item in observations)),
        "answer_sources": dict(Counter(item.answer_source or "unknown" for item in observations)),
        "latency_ms": _latency_percentiles(observations),
        "known_synthetic_cost": known_cost,
        "unknown_synthetic_cost_requests": unknown,
        "total_synthetic_cost": known_cost if unknown == 0 else None,
        "synthetic_cost_per_acceptable": known_cost / accepted
        if unknown == 0 and accepted
        else None,
    }


def replay_comparison(
    clients: Mapping[RoutingStrategy, httpx.Client],
    *,
    runs: int = 3,
    cached_clients: Mapping[str, httpx.Client] | None = None,
) -> dict[str, object]:
    """Compare all routing strategies using the same labeled workload and order."""
    if runs < 1:
        raise ValueError("runs must be positive")
    if set(clients) != set(RoutingStrategy):
        raise ValueError("comparison requires an explicit gateway for every routing strategy")
    if cached_clients and not cached_clients.keys() <= CACHED_SCENARIOS.keys():
        raise ValueError("unknown cached comparison scenario")

    scenarios = {
        strategy.value: (ReplayScenario(strategy, "off"), clients[strategy])
        for strategy in RoutingStrategy
    }
    for name, client in (cached_clients or {}).items():
        scenarios[name] = (CACHED_SCENARIOS[name], client)
    comparisons = {}
    all_verified = True
    for name, (scenario, client) in scenarios.items():
        before = _baseline_metrics(client)
        observations = []
        by_workload: dict[str, list[Observation]] = {name: [] for name in COMPARISON_WORKLOADS}
        run_records = []
        for run in range(1, runs + 1):
            for workload, cases in COMPARISON_WORKLOADS.items():
                samples = [_replay_case(client, case, strategy=scenario.strategy) for case in cases]
                observations.extend(samples)
                by_workload[workload].extend(samples)
                run_records.append(
                    {
                        "run": run,
                        "workload": workload,
                        **_comparison_summary(samples),
                        "observations": [
                            {
                                "case_id": item.case_id,
                                "status": item.status,
                                "outcome": item.outcome,
                                "model": item.selected_model,
                                "policy": item.policy_version,
                                "policy_verified": item.policy_verified,
                                "answer_source": item.answer_source,
                                "prompt_tokens": item.prompt_tokens,
                                "completion_tokens": item.completion_tokens,
                                "synthetic_cost": item.synthetic_cost,
                                "latency_ms": round(item.latency_ms, 3),
                            }
                            for item in samples
                        ],
                    }
                )
        after = _baseline_metrics(client)
        deltas = {key: after[key] - value for key, value in before.items()}
        metrics_verified = _cache_verified(scenario.cache, deltas, observations)
        policy_verified = all(item.policy_verified for item in observations)
        accounting_verified = all(item.synthetic_cost is not None for item in observations)
        all_verified = all_verified and metrics_verified and policy_verified and accounting_verified
        comparisons[name] = {
            **_comparison_summary(observations),
            "strategy": scenario.strategy.value,
            "cache_mode": scenario.cache,
            "cache_and_provider_deltas": deltas,
            "request_path_verified": metrics_verified,
            "policy_verified": policy_verified,
            "accounting_verified": accounting_verified,
            "workloads": {
                workload: _comparison_summary(samples) for workload, samples in by_workload.items()
            },
            "run_records": run_records,
        }
    return {
        "dataset": COMPARISON_DATASET_VERSION,
        "provider": "local deterministic fixture",
        "runs": runs,
        "concurrency": 1,
        "cache_state": "existing state; repeated runs reuse prompt text",
        "latency_percentiles": "nearest rank over all requests in the reported group",
        "pricing_version": PRICING_VERSION,
        "pricing_snapshot": {
            model: {
                "input_per_token": estimate_fixture_cost(model, 1, 0),
                "output_per_token": estimate_fixture_cost(model, 0, 1),
            }
            for model in (STATIC_FIXTURE_MODEL, FAST_FIXTURE_MODEL)
        },
        "cost_unit": "synthetic provider units computed from observed fixture token counts",
        "cost_scope": "provider attempts with observed usage; cache hits incur zero provider units",
        "billed_cost": None,
        "comparison_verified": all_verified,
        "strategies": comparisons,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8002")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--compare", action="store_true", help="compare all configured policies")
    comparison_urls = {
        RoutingStrategy.FIXED: "http://127.0.0.1:8002",
        RoutingStrategy.CHEAPEST: "http://127.0.0.1:8005",
        RoutingStrategy.RULES: "http://127.0.0.1:8006",
        RoutingStrategy.QUALITY: "http://127.0.0.1:8007",
    }
    for strategy, url in comparison_urls.items():
        parser.add_argument(f"--{strategy.value}-url", default=url, help="comparison gateway URL")
    for scenario in CACHED_SCENARIOS:
        parser.add_argument(f"--{scenario}-url", help="optional cached comparison gateway URL")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("runs must be positive")
    key = os.environ.get("SWITCHBOARD_API_KEY")
    if not key:
        parser.error("set SWITCHBOARD_API_KEY to the local development key")
    headers = {"Authorization": f"Bearer {key}"}
    if args.compare:
        with ExitStack() as stack:
            clients = {
                strategy: stack.enter_context(
                    httpx.Client(
                        base_url=getattr(args, f"{strategy.value}_url"), headers=headers, timeout=10
                    )
                )
                for strategy in RoutingStrategy
            }
            cached_clients = {}
            for scenario in CACHED_SCENARIOS:
                url = getattr(args, f"{scenario.replace('-', '_')}_url")
                if url:
                    cached_clients[scenario] = stack.enter_context(
                        httpx.Client(base_url=url, headers=headers, timeout=10)
                    )
            report = replay_comparison(clients, runs=args.runs, cached_clients=cached_clients)
        print(json.dumps(report, indent=2))
        return int(not report["comparison_verified"])
    with httpx.Client(base_url=args.url, headers=headers, timeout=10) as client:
        report = replay_fixed_baseline(client, runs=args.runs)
    print(json.dumps(report, indent=2))
    return int(
        not report["baseline_verified"] or report["acceptable_answers"] != report["requests"]
    )


if __name__ == "__main__":
    raise SystemExit(main())
