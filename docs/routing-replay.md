# Routing and replay evaluation

`switchboard-auto` is a buffered Chat Completions alias enabled by setting
`SWITCHBOARD_ROUTING_STRATEGY` to `fixed`, `cheapest`, `rules`, or `quality`. It uses the configured
primary mock provider. Authentication and rate limits run before the policy. A successful alias
response supplies `X-Switchboard-Routing-Policy` and `X-Switchboard-Routed-Model`.

| Strategy | Decision |
| --- | --- |
| Fixed | Use the capable model when eligible. |
| Cheapest | Minimize configured fixture cost over eligible models. |
| Rules | Prefer the fast model for basic definitions and the capable model for other prompts. |
| Quality | Choose the cheapest eligible model with a reviewed answer for the task. Requests outside the reviewed tasks return 422. |

The catalog recognizes stack and linked list as basic and heap and hash table as advanced.
The fast fixture returns correct basic definitions and deliberately incorrect advanced answers.
The capable fixture returns all four definitions. Per-tenant restrictions can filter the server's
eligible models and providers and set a minimum quality score or ceilings for estimated
fixture cost and latency. See `.env.example` for configuration. The estimates are policy inputs
for the mock catalog. A temporarily unavailable primary returns 503 and the circuit breaker
controls when a probe is allowed.

Alias responses bypass caching by default. Opting into routed caching scopes cache entries to
the selected model, tenant, and versioned routing policy. Exact lookup runs first. Semantic
reuse still requires the reviewed capable fixture and all existing semantic gates. On a hit,
`X-Switchboard-Cache` reports `exact` or `semantic` and response usage describes the source response.

## Run the comparison

Generate a fresh local development key using the [README](../README.md). From the repository root,
start the profiles for all seven paths:

```powershell
$profiles = @('--profile', 'benchmark', '--profile', 'routing', '--profile', 'routing-cache', '--profile', 'routing-semantic', '--profile', 'embedding', '--profile', 'semantic')
docker compose -f deploy/compose.yaml @profiles up --build --wait --wait-timeout 240
uv run python -m switchboard.replay --compare --exact-url http://127.0.0.1:8008 --semantic-url http://127.0.0.1:8009 --quality-cache-url http://127.0.0.1:8010
docker compose -f deploy/compose.yaml @profiles down --timeout 15
```

The cache-disabled and exact-only comparison in the README runs without the embedding image.
Run on idle, single-worker gateways so that the Prometheus counter deltas belong to the replay.
Use a fresh disposable Compose stack for cold-cache results. The three default passes send four
distinct definitions followed by four requests for two repeating paraphrases. Later passes warm
the same cache entries. The report identifies the policy, workload and pricing versions, labels
each answer source, and emits raw latency, cost and status for each observation. A nonzero exit
indicates that the runner could not verify the scenario or its accounting. Deliberately incorrect
fixture answers remain observations so the cheapest policy can show its quality loss.

## Verified in-process results

```powershell
uv run pytest -q -s tests/integration/test_semantic_gateway.py -k compare_all
```

The integration run exercised the real FastAPI request paths with in-memory Redis and
deterministic HTTP transports for the mock provider, embedder, and vector store. Each path
received 24 requests across two workload shapes and three passes. All seven paths had zero
request errors. Totals below are synthetic provider units. Cache hits contribute zero provider
units and exclude lookup and embedding work from cost accounting.

| Path | Accepted | Provider calls | Exact hits | Semantic hits | Synthetic cost |
| --- | ---: | ---: | ---: | ---: | ---: |
| Fixed | 24/24 | 24 | 0 | 0 | 2304 |
| Cheapest | 12/24 | 24 | 0 | 0 | 594 |
| Rules | 24/24 | 24 | 0 | 0 | 1539 |
| Quality | 24/24 | 24 | 0 | 0 | 1539 |
| Fixed + exact | 24/24 | 6 | 18 | 0 | 584 |
| Fixed + exact + semantic | 24/24 | 4 | 8 | 12 | 400 |
| Quality + exact + semantic | 24/24 | 5 | 13 | 6 | 278 |

Rules and quality made identical choices on this workload. The quality-plus-cache path had
fewer semantic hits because its fast-model responses are ineligible for semantic reuse.
Repeated canned answers establish request-path behavior. Model evaluation would require
independent held-out tasks, real model responses, and a priced provider. The synthetic timings
and hit counts do not estimate live latency, billing, or broad semantic accuracy.

A separate loopback test runs the four cache-disabled policies over real HTTP between Uvicorn
gateways and the mock provider, with in-memory rate-limit responses. Run it with
`uv run pytest -q tests/integration/test_streaming_network.py -k routing_replay`.

## Hosted Compose run

The [Phase 4 CI run](https://github.com/ompatelz/SwitchBoard/actions/runs/46414687655) ran the same
workload with real Redis, Qdrant, and the pinned embedding model. Its 168 requests had zero errors.
Acceptance, cache hits, and synthetic cost matched the in-process table. The per-path p95 from
that single hosted run is recorded below for reproduction. It measures the fixture stack and its
shared runner environment.

| Path | p95 (ms) |
| --- | ---: |
| Fixed | 4.411 |
| Cheapest | 4.655 |
| Rules | 4.337 |
| Quality | 5.544 |
| Fixed + exact | 6.013 |
| Fixed + exact + semantic | 27.625 |
| Quality + exact + semantic | 19.428 |

Both semantic paths traded fewer provider calls for higher p95 on this workload.

## Optional usage ledger

For a gateway started directly, set `SWITCHBOARD_USAGE_LEDGER_PATH` to a SQLite file in an existing
writable directory. The gateway creates a metadata-only ledger for selected alias requests.
Records include a unique server-generated event ID, timestamp, policy and pricing version,
model, outcome, and estimated token counts and fixture units when available. Cached and failed
requests without confirmed provider usage leave counts and cost empty. An event ID can be
inserted once. Initialization errors surface at startup, while a runtime write failure increments
`switchboard_usage_ledger_errors_total` and leaves the request outcome intact.
