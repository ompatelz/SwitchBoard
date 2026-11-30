"""Tenant authentication and exact-cache request-path tests."""

import asyncio
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError

from switchboard.auth import TenantIdentity
from switchboard.config import GatewaySettings
from switchboard.contracts import ChatCompletionRequest
from switchboard.exact_cache import exact_cache_key
from switchboard.gateway import create_app
from switchboard.mock_provider import build_mock_chat_completion, build_mock_stream_chunks
from switchboard.replay import replay_fixed_baseline
from switchboard.routing import FAST_FIXTURE_MODEL, ROUTED_MODEL
from switchboard.semantic_policy import STATIC_FIXTURE_MODEL

KEY_A = "tenant-a-test-key-0123456789abcdef0123456789"
KEY_B = "tenant-b-test-key-0123456789abcdef0123456789"
REVOKED_KEY = "revoked-test-key-0123456789abcdef0123456789"
REQUEST = {"model": "mock-v1", "messages": [{"role": "user", "content": "private prompt"}]}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def settings(**overrides: object) -> GatewaySettings:
    return GatewaySettings.model_validate(
        {
            "tenant_key_hashes": {"tenant-a": digest(KEY_A), "tenant-b": digest(KEY_B)},
            "revoked_key_hashes": [digest(REVOKED_KEY)],
            "cache_ttl_seconds": 5,
            **overrides,
        }
    )


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


class MemoryRedis:
    """Awaited fake with controllable TTL and failure state."""

    def __init__(self) -> None:
        self.now = 0.0
        self.values: dict[str, tuple[bytes, float]] = {}
        self.fail = False
        self.closed = False
        self.get_count = 0
        self.set_count = 0
        self.rate_fail = False
        self.windows: dict[str, tuple[int, float]] = {}

    async def get(self, name: str) -> bytes | None:
        self.get_count += 1
        if self.fail:
            raise RedisConnectionError("private redis URL")
        entry = self.values.get(name)
        return entry[0] if entry is not None and self.now < entry[1] else None

    async def set(self, name: str, value: bytes, *, ex: int) -> bool:
        self.set_count += 1
        if self.fail:
            raise RedisConnectionError("private redis URL")
        self.values[name] = (value, self.now + ex)
        return True

    async def ping(self) -> bool:
        if self.fail:
            raise RedisConnectionError("private redis URL")
        return True

    async def eval(self, script: str, numkeys: int, *keys_and_args: object) -> list[int]:
        if self.rate_fail:
            raise RedisConnectionError("private redis URL")
        key = str(keys_and_args[0])
        duration = int(str(keys_and_args[1]))
        count, expiry = self.windows.get(key, (0, self.now + duration))
        if self.now >= expiry:
            count, expiry = 0, self.now + duration
        count += 1
        self.windows[key] = (count, expiry)
        return [count, int(expiry - self.now)]

    async def aclose(self) -> None:
        self.closed = True


class MockUpstream:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, upstream: httpx.Request) -> httpx.Response:
        self.calls += 1
        request = ChatCompletionRequest.model_validate_json(upstream.content)
        if request.stream:
            chunks = build_mock_stream_chunks(request)
            body = (
                b"".join(
                    f"data: {chunk.model_dump_json(exclude_none=True)}\n\n".encode()
                    for chunk in chunks
                )
                + b"data: [DONE]\n\n"
            )
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=build_mock_chat_completion(request).model_dump(mode="json"))


@pytest.mark.parametrize("cache_enabled", [False, True])
def test_fixed_baseline_verifies_cache_bypass(cache_enabled: bool) -> None:
    redis = MemoryRedis()
    upstream = MockUpstream()
    app = create_app(
        settings(
            exact_cache_enabled=cache_enabled,
            semantic_cache_enabled=not cache_enabled,
            provider_max_attempts=1,
        ),
        transport=httpx.MockTransport(upstream),
        redis_client=redis,
    )
    with TestClient(app, headers=auth(KEY_A)) as gateway:

        def send(request: httpx.Request) -> httpx.Response:
            response = gateway.request(
                request.method,
                request.url.path,
                content=request.content,
                headers=dict(request.headers),
            )
            return httpx.Response(response.status_code, content=response.content)

        with httpx.Client(
            base_url="http://gateway.local", transport=httpx.MockTransport(send)
        ) as client:
            report = replay_fixed_baseline(client, runs=2)

    assert report["acceptable_answers"] == report["requests"] == 8
    assert report["errors"] == report["incorrect_answers"] == 0
    assert report["billed_cost"] is None
    assert report["baseline_verified"] is (not cache_enabled)
    assert upstream.calls == (4 if cache_enabled else 8)
    assert redis.get_count == (8 if cache_enabled else 0)
    assert redis.set_count == (4 if cache_enabled else 0)


def test_rejected_keys_never_reach_provider_or_cache() -> None:
    redis = MemoryRedis()
    upstream = MockUpstream()
    with TestClient(
        create_app(settings(), transport=httpx.MockTransport(upstream), redis_client=redis)
    ) as client:
        responses = [
            client.post("/v1/chat/completions", json=REQUEST),
            client.post("/v1/chat/completions", json=REQUEST, headers=auth("wrong-key")),
            client.post("/v1/chat/completions", json=REQUEST, headers=auth(REVOKED_KEY)),
        ]
    assert [response.status_code for response in responses] == [401, 401, 401]
    assert {response.json()["error"]["code"] for response in responses} == {"invalid_api_key"}
    assert all(response.headers["www-authenticate"] == "Bearer" for response in responses)
    assert upstream.calls == redis.get_count == 0
    assert redis.closed


def test_routed_exact_cache_and_ledger_are_scoped(tmp_path: Path) -> None:
    redis = MemoryRedis()
    upstream = MockUpstream()
    ledger_path = tmp_path / "usage.sqlite3"
    app = create_app(
        settings(
            routing_strategy="quality",
            routed_cache_enabled=True,
            usage_ledger_path=ledger_path,
            routing_tenant_constraints={
                "tenant-b": {"allowed_models": [STATIC_FIXTURE_MODEL]},
            },
        ),
        transport=httpx.MockTransport(upstream),
        redis_client=redis,
    )
    payload = {
        "model": ROUTED_MODEL,
        "messages": [{"role": "user", "content": "What is a stack?"}],
    }
    with TestClient(app) as client:
        first = client.post("/v1/chat/completions", json=payload, headers=auth(KEY_A))
        cached = client.post("/v1/chat/completions", json=payload, headers=auth(KEY_A))
        restricted = client.post("/v1/chat/completions", json=payload, headers=auth(KEY_B))

    assert [item.status_code for item in (first, cached, restricted)] == [200, 200, 200]
    assert first.headers["x-switchboard-routing-policy"] == "fixture-routing-v1:quality"
    assert (
        first.headers["x-switchboard-routed-model"] == first.json()["model"] == FAST_FIXTURE_MODEL
    )
    assert cached.headers["x-switchboard-cache"] == "exact"
    assert cached.headers["x-switchboard-usage-status"] == "source-response"
    assert restricted.json()["model"] == STATIC_FIXTURE_MODEL
    assert "x-switchboard-cache" not in restricted.headers
    assert upstream.calls == 2
    with closing(sqlite3.connect(ledger_path)) as connection:
        rows = connection.execute(
            "SELECT model, usage_status, synthetic_cost_units, outcome FROM usage_events"
        ).fetchall()
    assert len(rows) == 3
    assert (FAST_FIXTURE_MODEL, "unknown", None, "success") in rows
    assert {(model, outcome) for model, _, _, outcome in rows} == {
        (FAST_FIXTURE_MODEL, "success"),
        (STATIC_FIXTURE_MODEL, "success"),
    }
    estimated_costs = [cost for _, status, cost, _ in rows if status == "estimated"]
    assert len(estimated_costs) == 2
    assert all(cost > 0 for cost in estimated_costs)


@pytest.mark.parametrize(
    ("strategy", "stream", "expected_code"),
    [
        (None, False, "routing_unavailable"),
        ("quality", True, "routing_unavailable"),
        ("quality", False, "no_eligible_route"),
    ],
)
def test_disallowed_alias_requests_do_not_reach_provider(
    strategy: str | None, stream: bool, expected_code: str
) -> None:
    upstream = MockUpstream()
    payload = {**REQUEST, "model": ROUTED_MODEL, "stream": stream}
    app = create_app(settings(routing_strategy=strategy), transport=httpx.MockTransport(upstream))
    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=payload, headers=auth(KEY_A))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == expected_code
    assert upstream.calls == 0


def test_routed_provider_failure_opens_circuit_and_records_unknown_usage(tmp_path: Path) -> None:
    calls = 0

    def fail(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    ledger_path = tmp_path / "usage.sqlite3"
    app = create_app(
        settings(
            routing_strategy="fixed",
            usage_ledger_path=ledger_path,
            provider_max_attempts=1,
            circuit_failure_threshold=1,
        ),
        transport=httpx.MockTransport(fail),
    )
    payload = {**REQUEST, "model": ROUTED_MODEL}
    with TestClient(app) as client:
        for _ in range(2):
            response = client.post("/v1/chat/completions", json=payload, headers=auth(KEY_A))
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "provider_unavailable"
    assert calls == 1
    with closing(sqlite3.connect(ledger_path)) as connection:
        rows = connection.execute(
            "SELECT outcome, usage_status, synthetic_cost_units FROM usage_events"
        ).fetchall()
    assert rows == [("error", "unknown", None)]


def test_tenant_isolation_exact_hit_and_input_change() -> None:
    redis = MemoryRedis()
    upstream = MockUpstream()
    with TestClient(
        create_app(settings(), transport=httpx.MockTransport(upstream), redis_client=redis)
    ) as client:
        first = client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
        second = client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
        other = client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_B))
        changed = client.post(
            "/v1/chat/completions",
            json={**REQUEST, "messages": [{"role": "user", "content": "different"}]},
            headers=auth(KEY_A),
        )
    assert all(response.status_code == 200 for response in (first, second, other, changed))
    assert first.json() == second.json() == other.json()
    assert changed.json() != first.json()
    assert upstream.calls == 3
    assert len(redis.values) == 3


def test_ttl_expiry_and_corrupt_entry_return_to_provider() -> None:
    redis = MemoryRedis()
    upstream = MockUpstream()
    with TestClient(
        create_app(settings(), transport=httpx.MockTransport(upstream), redis_client=redis)
    ) as client:
        client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
        redis.now = 5
        client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
        key = next(iter(redis.values))
        redis.values[key] = (b"{bad-json", 100)
        client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
        redis.values[key] = (b'{"schema":999,"response":{}}', 100)
        client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
        redis.values[key] = (b'{"schema":1,"response":{"invalid":true}}', 100)
        client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
        wrong_model = build_mock_chat_completion(ChatCompletionRequest.model_validate(REQUEST))
        redis.values[key] = (
            json.dumps(
                {
                    "schema": 1,
                    "response": wrong_model.model_copy(update={"model": "other"}).model_dump(),
                }
            ).encode(),
            100,
        )
        client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
    assert upstream.calls == 6
    assert redis.set_count == 6


def test_redis_outage_fails_open_and_health_is_separate() -> None:
    redis = MemoryRedis()
    redis.fail = True
    upstream = MockUpstream()
    with TestClient(
        create_app(settings(), transport=httpx.MockTransport(upstream), redis_client=redis)
    ) as client:
        response = client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
        cache_health = client.get("/cachez")
    assert response.status_code == 200
    assert upstream.calls == 1
    assert redis.get_count == redis.set_count == 1
    assert cache_health.status_code == 503
    assert cache_health.json() == {"status": "unavailable"}


def test_streaming_and_secondary_policy_bypass_cache() -> None:
    redis = MemoryRedis()
    upstream = MockUpstream()
    with TestClient(
        create_app(settings(), transport=httpx.MockTransport(upstream), redis_client=redis)
    ) as client:
        stream = client.post(
            "/v1/chat/completions", json={**REQUEST, "stream": True}, headers=auth(KEY_A)
        )
    assert stream.status_code == 200
    assert "data: [DONE]" in stream.text
    assert redis.get_count == redis.set_count == 0

    redis = MemoryRedis()
    upstream = MockUpstream()
    with TestClient(
        create_app(
            settings(secondary_mock_provider_url="http://secondary:8002"),
            transport=httpx.MockTransport(upstream),
            redis_client=redis,
        )
    ) as client:
        for _ in range(2):
            assert (
                client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A)).status_code
                == 200
            )
    assert upstream.calls == 2
    assert redis.get_count == redis.set_count == 0


def test_exact_key_is_deterministic_and_hides_prompt() -> None:
    request = ChatCompletionRequest.model_validate(REQUEST)
    tenant_a = TenantIdentity("tenant-a")
    tenant_b = TenantIdentity("tenant-b")
    first = exact_cache_key(tenant_a, request, provider_policy="policy-a")
    assert first == exact_cache_key(tenant_a, request, provider_policy="policy-a")
    assert first != exact_cache_key(tenant_b, request, provider_policy="policy-a")
    assert first != exact_cache_key(tenant_a, request, provider_policy="policy-b")
    assert first != exact_cache_key(
        tenant_a,
        ChatCompletionRequest.model_validate({**REQUEST, "model": "mock-v2"}),
        provider_policy="policy-a",
    )
    assert first != exact_cache_key(
        tenant_a,
        ChatCompletionRequest.model_validate({**REQUEST, "stream": True}),
        provider_policy="policy-a",
    )
    assert first != exact_cache_key(
        tenant_a,
        ChatCompletionRequest.model_validate(
            {**REQUEST, "messages": [{"role": "user", "content": "other"}]}
        ),
        provider_policy="policy-a",
    )
    assert "private prompt" not in first
    assert json.dumps(REQUEST) not in first


def test_rate_limit_counts_cache_hits_and_isolates_tenants() -> None:
    redis = MemoryRedis()
    upstream = MockUpstream()
    with TestClient(
        create_app(
            settings(rate_limit_requests=2),
            transport=httpx.MockTransport(upstream),
            redis_client=redis,
        )
    ) as client:
        first = client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
        hit = client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
        rejected = client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
        other = client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_B))
        metrics = client.get("/metrics").text
    assert [item.status_code for item in (first, hit, rejected, other)] == [200, 200, 429, 200]
    assert first.headers["x-ratelimit-remaining"] == "1"
    assert hit.headers["x-ratelimit-remaining"] == "0"
    assert rejected.headers["retry-after"] == "60"
    assert rejected.json()["error"]["code"] == "rate_limit_exceeded"
    assert upstream.calls == 2
    assert "switchboard_rate_limit_rejections_total 1.0" in metrics
    assert 'switchboard_cache_operations_total{result="hit"} 1.0' in metrics
    assert KEY_A not in metrics and "private prompt" not in metrics


def test_rate_enforcement_outage_fails_closed_before_cache_or_provider() -> None:
    redis = MemoryRedis()
    redis.rate_fail = True
    upstream = MockUpstream()
    with TestClient(
        create_app(settings(), transport=httpx.MockTransport(upstream), redis_client=redis)
    ) as client:
        response = client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "rate_limit_unavailable"
    assert upstream.calls == redis.get_count == 0


def test_metrics_record_retries_fallback_and_bounded_provider_labels() -> None:
    redis = MemoryRedis()
    calls: list[str] = []

    def provider(upstream: httpx.Request) -> httpx.Response:
        calls.append(upstream.url.host)
        if upstream.url.host == "127.0.0.1":
            return httpx.Response(503)
        request = ChatCompletionRequest.model_validate_json(upstream.content)
        return httpx.Response(200, json=build_mock_chat_completion(request).model_dump(mode="json"))

    with TestClient(
        create_app(
            settings(secondary_mock_provider_url="http://secondary:8002"),
            transport=httpx.MockTransport(provider),
            redis_client=redis,
        )
    ) as client:
        response = client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
        metrics = client.get("/metrics").text
    assert response.status_code == 200
    assert calls == ["127.0.0.1", "127.0.0.1", "secondary"]
    assert 'switchboard_retries_total{provider="primary"} 1.0' in metrics
    assert "switchboard_fallbacks_total 1.0" in metrics
    assert (
        'switchboard_provider_failures_total{category="server",provider="primary"} 2.0' in metrics
    )
    assert 'switchboard_circuit_state{provider="primary",state="closed"} 1.0' in metrics
    assert 'provider="secondary"' in metrics
    assert "private prompt" not in metrics and KEY_A not in metrics


@pytest.mark.anyio
async def test_concurrent_same_key_misses_can_duplicate_upstream_without_poisoning_cache() -> None:
    redis = MemoryRedis()
    both_started = asyncio.Event()
    calls = 0

    async def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=2)
        body = ChatCompletionRequest.model_validate_json(request.content)
        return httpx.Response(200, json=build_mock_chat_completion(body).model_dump(mode="json"))

    app = create_app(settings(), transport=httpx.MockTransport(upstream), redis_client=redis)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway") as client,
    ):
        first, second = await asyncio.gather(
            client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A)),
            client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A)),
        )
        cached = await client.post("/v1/chat/completions", json=REQUEST, headers=auth(KEY_A))
    assert first.status_code == second.status_code == cached.status_code == 200
    assert first.json() == second.json() == cached.json()
    assert calls == 2
    assert redis.get_count == 3
