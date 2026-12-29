# self-healing-llm-gateway

One service in front of several LLM providers. It tracks the health of each provider, reroutes
traffic when one degrades and sends traffic back once it recovers.

> **Status:** early development. The service starts and validates request metadata, but it does not
> call any model yet. The full brief is in [definition.txt](definition.txt).

## Request metadata

Every model call has to carry three headers, so that its cost and its failures can always be
attributed. A call without them is rejected with a 400.

| Header | Meaning | Max length |
| --- | --- | --- |
| `X-Tenant` | who is paying for the call | 64 |
| `X-Feature` | which product feature makes it | 64 |
| `X-Request-ID` | the caller's id for this request | 128 |

Values are identifiers: letters, digits, `.`, `_`, `:` and `-`, starting with a letter or digit.

## Development

Requires Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run uvicorn --factory gateway.app:create_app --reload
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

## Planned stack

Python, FastAPI, LiteLLM, Redis, Prometheus, Grafana

## Roadmap

- [ ] **Single entry point:** OpenAI compatible API over at least three providers, with tenant, feature and request id required on every call
- [ ] **Provider health:** success rate, latency percentiles and error types in a sliding window, exposed to Prometheus
- [ ] **Automatic failover:** a circuit breaker per provider, half open probes, preference lists per request class and hedged requests
- [ ] **Deferrable work:** Redis queue with backoff, jitter and idempotency keys
- [ ] **Dashboard and chaos test:** Grafana board, plus fault injection to prove that failover works

## Done when

A provider can be degraded live while traffic keeps flowing, and the dashboard shows the trip,
the reroute and the automatic recovery.
