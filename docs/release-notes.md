# Switchboard 0.1.0

Switchboard exposes the text-only Chat Completions subset through a FastAPI gateway with an OpenAI
SDK example. It includes tenant keys, request limits, upstream retry and circuit controls, exact
Redis caching, and opt-in semantic reuse for reviewed fixture answers.

The `switchboard-auto` alias compares fixed, cheapest-eligible, rules-based, and quality-floor
routing. The replay reports answer acceptance, upstream attempts, cache hits, latency percentiles,
and synthetic provider cost. An optional SQLite ledger records routed usage estimates and their
pricing versions.

Run the [quickstart](../README.md#quickstart) for the short SDK and routing demo, or follow
the [full replay guide](routing-replay.md) to verify all seven configurations. The mock fixtures
and synthetic pricing let the demo run without vendor credentials or paid inference.
