# self-healing-llm-gateway

One service in front of several LLM providers. It tracks the health of each provider, reroutes
traffic when one degrades and sends traffic back once it recovers.

> **Status:** early development. Providers can be configured and are covered by tests, but no
> endpoint calls them yet. The full brief is in [definition.txt](definition.txt).

## Request metadata

Every model call has to carry three headers, so that its cost and its failures can always be
attributed. A call without them is rejected with a 400.

| Header | Meaning | Max length |
| --- | --- | --- |
| `X-Tenant` | who is paying for the call | 64 |
| `X-Feature` | which product feature makes it | 64 |
| `X-Request-ID` | the caller's id for this request | 128 |

Values are identifiers: letters, digits, `.`, `_`, `:` and `-`, starting with a letter or digit.

## Configuration

Settings come from environment variables or a `.env` file. Copy [.env.example](.env.example) to
start with simulated providers, which need no API keys.

| Variable | Default | Meaning |
| --- | --- | --- |
| `GATEWAY_MODE` | `live` | `live` calls real providers, `simulated` answers with canned text |
| `GATEWAY_PROVIDERS` | `openai,anthropic,gemini` | providers to load, in order |
| `GATEWAY_REQUEST_TIMEOUT_SECONDS` | `60` | limit for one whole provider call |
| `<NAME>_API_KEY` | | required in live mode for every provider in the list |
| `<NAME>_MODEL` | see `.env.example` | model to use on that provider |
| `<NAME>_BASE_URL` | the provider's own | useful for proxies and tests |

Live is the default on purpose: a deployment without keys refuses to start instead of answering
real users with simulated text.

## Provider errors

Providers are called through LiteLLM and every failure is reduced to one of these kinds: rate
limit, timeout, connection, server error, content filter, auth, invalid request or unknown. The kind
comes from the original HTTP error, because LiteLLM's exception classes differ between providers for
the same failure. LiteLLM's own retries are turned off, since they would make a failing provider look
slow but healthy.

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
