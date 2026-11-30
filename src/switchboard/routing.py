"""Deterministic, versioned routing for the local fixture model catalog."""

from dataclasses import dataclass
from enum import StrEnum

from pydantic import ConfigDict

from switchboard.contracts import ChatCompletionRequest
from switchboard.semantic_policy import STATIC_FIXTURE_MODEL, static_definition_subject

ROUTED_MODEL = "switchboard-auto"
FAST_FIXTURE_MODEL = "fast-definition-fixture-v1"
POLICY_VERSION = "fixture-routing-v1"
PRICING_VERSION = "fixture-pricing-v1"
_RESERVED_COMPLETION_TOKENS = 16
_BASIC_SUBJECTS = frozenset({"stack", "linked list"})


class RoutingStrategy(StrEnum):
    FIXED = "fixed"
    CHEAPEST = "cheapest"
    RULES = "rules"
    QUALITY = "quality"


class RoutingTask(StrEnum):
    BASIC_DEFINITION = "basic-definition"
    ADVANCED_DEFINITION = "advanced-definition"
    OTHER = "other"


class NoEligibleRoute(Exception):
    """The configured policy cannot route this request to an eligible model."""


@dataclass(frozen=True)
class RoutingConstraints:
    """Server-owned restrictions for the authenticated tenant and current provider state."""

    __pydantic_config__ = ConfigDict(extra="forbid")

    allowed_models: frozenset[str] | None = None
    allowed_providers: frozenset[str] | None = None
    unavailable_models: frozenset[str] = frozenset()
    max_estimated_cost: int | None = None
    max_estimated_latency_ms: int | None = None
    minimum_quality: int = 0

    def __post_init__(self) -> None:
        if self.max_estimated_cost is not None and self.max_estimated_cost < 0:
            raise ValueError("estimated cost limit must be nonnegative")
        if self.max_estimated_latency_ms is not None and self.max_estimated_latency_ms < 0:
            raise ValueError("estimated latency limit must be nonnegative")
        if not 0 <= self.minimum_quality <= 100:
            raise ValueError("minimum quality must be between 0 and 100")


_DEFAULT_CONSTRAINTS = RoutingConstraints()


@dataclass(frozen=True)
class RouteDecision:
    model: str
    provider: str
    policy_version: str
    task: RoutingTask


@dataclass(frozen=True)
class _FixtureModel:
    name: str
    provider: str
    input_unit_cost: int
    output_unit_cost: int
    estimated_latency_ms: int
    supports_streaming: bool
    validated_tasks: frozenset[RoutingTask]

    def cost(self, prompt_tokens: int, completion_tokens: int) -> int:
        return prompt_tokens * self.input_unit_cost + completion_tokens * self.output_unit_cost

    def quality(self, task: RoutingTask) -> int:
        return 100 if task in self.validated_tasks else 0


# Prices and latency estimates describe synthetic fixture policy inputs.
_MODELS = (
    _FixtureModel(
        name=STATIC_FIXTURE_MODEL,
        provider="primary",
        input_unit_cost=4,
        output_unit_cost=8,
        estimated_latency_ms=20,
        supports_streaming=True,
        validated_tasks=frozenset({RoutingTask.BASIC_DEFINITION, RoutingTask.ADVANCED_DEFINITION}),
    ),
    _FixtureModel(
        name=FAST_FIXTURE_MODEL,
        provider="primary",
        input_unit_cost=1,
        output_unit_cost=2,
        estimated_latency_ms=5,
        supports_streaming=False,
        validated_tasks=frozenset({RoutingTask.BASIC_DEFINITION}),
    ),
)


def estimate_fixture_cost(model: str, prompt_tokens: int, completion_tokens: int) -> int | None:
    """Price known mock token counts in synthetic units using the versioned fixture catalog."""
    if min(prompt_tokens, completion_tokens) < 0:
        raise ValueError("token counts must be nonnegative")
    for candidate in _MODELS:
        if candidate.name == model:
            return candidate.cost(prompt_tokens, completion_tokens)
    return None


def classify_task(request: ChatCompletionRequest) -> RoutingTask:
    subject = static_definition_subject(request)
    if subject in _BASIC_SUBJECTS:
        return RoutingTask.BASIC_DEFINITION
    if subject is not None:
        return RoutingTask.ADVANCED_DEFINITION
    return RoutingTask.OTHER


def select_route(
    strategy: RoutingStrategy,
    request: ChatCompletionRequest,
    *,
    tenant_id: str,
    provider_healthy: bool = True,
    constraints: RoutingConstraints = _DEFAULT_CONSTRAINTS,
) -> RouteDecision:
    """Select from preapproved mock models after applying trusted eligibility restrictions."""
    if not tenant_id.strip() or not provider_healthy:
        raise NoEligibleRoute

    task = classify_task(request)
    prompt_tokens = sum(len(message.content.split()) for message in request.messages)
    minimum_quality = 100 if strategy is RoutingStrategy.QUALITY else constraints.minimum_quality
    eligible = []
    for model in _MODELS:
        if constraints.allowed_models is not None and model.name not in constraints.allowed_models:
            continue
        if (
            constraints.allowed_providers is not None
            and model.provider not in constraints.allowed_providers
        ):
            continue
        if model.name in constraints.unavailable_models:
            continue
        if request.stream and not model.supports_streaming:
            continue
        if model.quality(task) < minimum_quality:
            continue
        estimated_cost = model.cost(prompt_tokens, _RESERVED_COMPLETION_TOKENS)
        if (
            constraints.max_estimated_cost is not None
            and estimated_cost > constraints.max_estimated_cost
        ):
            continue
        if (
            constraints.max_estimated_latency_ms is not None
            and model.estimated_latency_ms > constraints.max_estimated_latency_ms
        ):
            continue
        eligible.append((estimated_cost, model))

    if strategy is RoutingStrategy.FIXED:
        eligible = [(cost, model) for cost, model in eligible if model.name == STATIC_FIXTURE_MODEL]
    if not eligible:
        raise NoEligibleRoute

    preferred = FAST_FIXTURE_MODEL if task is RoutingTask.BASIC_DEFINITION else STATIC_FIXTURE_MODEL
    _, selected = min(
        eligible,
        key=lambda entry: (
            strategy is RoutingStrategy.RULES and entry[1].name != preferred,
            entry[0],
            entry[1].name,
        ),
    )
    return RouteDecision(
        model=selected.name,
        provider=selected.provider,
        policy_version=f"{POLICY_VERSION}:{strategy.value}",
        task=task,
    )
