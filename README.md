# self-healing-llm-gateway

One service in front of several LLM providers. It tracks the health of each provider, reroutes
traffic when one degrades and sends traffic back once it recovers.

> **Status:** early development. Chat completions work through one endpoint over several providers.
> When a provider degrades its calls are rerouted to the next one, and it gets them back once it recovers.
> Requests that can wait are queued during an outage instead of failing.
> Faults can be injected on demand to see it happen. There is a Grafana dashboard whose queries are tested
> for syntax and metric names, but it still has to be checked with live data, and an automated chaos test is missing. The providers have been tested
> against local fakes of their APIs, not yet with real accounts. The full brief is in [definition.txt](definition.txt).

## Quick start

Requires Python 3.12 or newer, [uv](https://docs.astral.sh/uv/) and a Redis server. The included compose
file starts one, together with Prometheus and Grafana for the [dashboard](#dashboard). The example configuration uses simulated providers, so no API keys
are needed.

```sh
uv sync
cp .env.example .env
docker compose up -d
uv run uvicorn --factory gateway.app:create_app
```

```sh
curl http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "X-Tenant: acme" -H "X-Feature: search" -H "X-Request-ID: req-1" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}'
```

An existing OpenAI client only needs a new base URL and the metadata headers:

```python
client = OpenAI(
    base_url="http://localhost:8000/v1",
    api_key="unused",
    default_headers={"X-Tenant": "acme", "X-Feature": "search"},
)
client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "Hello"}],
    extra_headers={"X-Request-ID": "req-1"},
)
```

## API

| Endpoint | Purpose |
| --- | --- |
| `POST /v1/chat/completions` | OpenAI compatible chat completion |
| `GET /v1/models` | models that can be requested |
| `GET /v1/jobs/{id}` | state and answer of a [deferrable request](#deferrable-requests) |
| `GET /healthz` | whether the gateway process is up |
| `GET /metrics` | metrics for Prometheus |
| `/chaos` | [fault injection](#fault-injection), only if it is enabled |

`model` is `auto`, a [request class](#request-classes-and-failover), or the id of one model such as
`anthropic/claude-haiku-5-5`. `/v1/models` lists all of them. The `X-Gateway-Provider` response header
says who served the call. Errors use the OpenAI error body, with the kind of provider failure in `code`,
or `all_providers_failed` when several were tried.

Current limits:

- No streaming. `"stream": true` is rejected with a 400.
- Text and function tools only. Unknown request fields are rejected, because the body becomes arguments
  of a LiteLLM call and some of those, like `api_base`, must not be in the caller's hands.
- Optional parameters that a provider does not support are dropped for that provider.
- The gateway does not authenticate callers. It trusts the metadata headers, `/metrics` is open and a job
  can be read by anyone who has its id, so it belongs on a private network.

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

Settings come from environment variables or a `.env` file. See [.env.example](.env.example)
for a working starting point.

| Variable | Default | Meaning |
| --- | --- | --- |
| `GATEWAY_MODE` | `live` | `live` calls real providers, `simulated` answers with canned text |
| `GATEWAY_PROVIDERS` | `openai,anthropic,gemini` | providers to load, in order |
| `GATEWAY_CLASSES` | none | request classes and their providers, as JSON |
| `GATEWAY_REQUEST_TIMEOUT_SECONDS` | `60` | limit for one whole provider call |
| `GATEWAY_REDIS_URL` | `redis://localhost:6379/0` | where provider health and the job queue are kept |
| `GATEWAY_CHAOS_ENABLED` | `false` | adds the [endpoint that breaks providers](#fault-injection) |
| `GATEWAY_HEALTH_WINDOW_SECONDS` | `60` | how far back provider health looks |
| `GATEWAY_BREAKER_ERROR_RATE` | `0.5` | share of failed calls that opens a circuit |
| `GATEWAY_BREAKER_MIN_CALLS` | `10` | calls needed in the window before judging a provider |
| `GATEWAY_BREAKER_P95_SECONDS` | `30` | p95 latency above which a circuit opens |
| `GATEWAY_BREAKER_OPEN_SECONDS` | `30` | how long a provider is left alone |
| `GATEWAY_BREAKER_PROBE_RATIO` | `0.1` | share of calls that test a recovering provider |
| `GATEWAY_BREAKER_PROBE_SUCCESSES` | `3` | good probes in a row that close the circuit |
| `GATEWAY_QUEUE_WORKERS` | `4` | queued jobs that one gateway runs at once, 0 to leave them to others |
| `GATEWAY_QUEUE_MAX_ATTEMPTS` | `20` | attempts before a job fails for good |
| `GATEWAY_QUEUE_BASE_DELAY_SECONDS` | `5` | longest wait after the first attempt, doubled after each one |
| `GATEWAY_QUEUE_MAX_DELAY_SECONDS` | `600` | limit of that doubling |
| `GATEWAY_QUEUE_RESULT_TTL_SECONDS` | `86400` | how long finished jobs and their keys are remembered |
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

## Request classes and failover

A class is a kind of request with its own list of providers in order of preference, because a cheap
classification and a long text should not fail over the same way. Callers use its name as `model`.
In `.env` they go on one line of JSON:

```ini
GATEWAY_CLASSES={"classification": {"providers": ["gemini", "openai", "anthropic"], "hedge_after_ms": 1500}, "generation": {"providers": ["anthropic", "openai"]}}
```

`auto` is the class that always exists. It goes through every provider in the order of
`GATEWAY_PROVIDERS`, unless it is defined in `GATEWAY_CLASSES` as well.

- A request moves on to the next provider when one fails or when its circuit is open. The caller only
  notices the time that the failed attempt took.
- **Invalid requests and content filter rejections do not move on.** The provider worked, and looking
  for one with a laxer filter is not a decision for the gateway.
- **The id of a model never fails over.** Whoever names a model does not want the answer of another.
- When every provider in the list fails, the caller gets a 503 that says what happened to each one.
- A call that timed out may still be finished and billed by the provider that was given up on.

## Hedged requests

For classes where latency matters, `hedge_after_ms` puts a limit on how long a request depends on one
provider. If there is no answer by then, the next provider is asked too, the first answer wins and
the other call is cancelled. It is off unless a class sets it.

**What it costs.** A hedged request is paid up to twice, because a provider may bill a call that was
cancelled halfway. The delay decides how often that happens:

- Near the p95 latency of the class, about one request in twenty is hedged, which adds about 5% of calls.
- Near the median, half of them are, which adds about 50%.

`gateway_hedges_total` says how many second calls were made and how many were worth it. There is never more
than one per request. Take the delay from the latencies of your own providers: the value in the
example is only a starting point.

A provider that is overtaken did not fail, so its success rate stays the same, but it was too slow. When
overtaken and failed calls together reach the error rate limit, its circuit opens for every class.
Otherwise a provider that hangs would be hedged on every call for as long as the problem lasts. This
is also why a delay below the usual latency of a provider takes it out of service.

## Deferrable requests

By default a request is interactive: somebody is waiting, so it fails fast when no provider can answer.
Work that can wait, like a nightly summary, says so with two more headers and survives an outage:

| Header | Meaning |
| --- | --- |
| `X-Request-Mode` | `interactive`, the default, or `deferrable` |
| `Idempotency-Key` | required for deferrable requests: the caller's name for this piece of work, up to 255 characters |

```sh
curl -i http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "X-Tenant: acme" -H "X-Feature: summaries" -H "X-Request-ID: req-2" \
  -H "X-Request-Mode: deferrable" -H "Idempotency-Key: summary-2027-01-01" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}'
```

- **If a provider can answer,** the response is the usual 200.
- **If none can,** it is a 202 with a job. Its state and later its answer, in `response`, are at the address
  in `Location`. Sending the same request again works too: it returns the answer once there is one. Clients
  have to check for the 202, because its body is not a chat completion.
- **Invalid requests and content filter rejections** fail at once, as they would for an interactive request.

Retries wait twice as long each time, up to ten minutes. Half of each wait is random, so that the jobs of an
outage do not all come back at the same moment. With the default settings a job is given up after one to
two and a half hours, and then the job has the error of its last attempt.

**What the idempotency key guarantees.** A key belongs to one request of one tenant. However often that
request is sent, there is one job and everybody gets the same answer, including a failure. Work that failed for good
needs a new key to be tried again. Using a key for a different request is a 422.

**What it does not guarantee.** A provider can be called more than once for a job, and bill each call: after
a timeout, or when a gateway dies or loses Redis before it has stored the answer. Only one
of those answers is ever kept.

Worth knowing when operating it:

- Jobs are stored in Redis before the first attempt. If a gateway dies, another one takes over its jobs
  within 30 seconds or so. One that is stopped normally gives them back right away.
- Redis therefore holds prompts until a job is finished, and answers until they expire. Turn on its
  persistence, as the compose file does, and do not let it evict keys.
- The queue has no size limit, so watch `gateway_queue_depth`. It grows during an outage and has to fall after it.
- `gateway_queue_overdue_seconds` tells an outage from a lack of workers. Jobs that wait for their next
  attempt are not overdue. If it keeps growing, raise `GATEWAY_QUEUE_WORKERS` or start more gateways.
- Without Redis, deferrable requests are refused with a 503, since nothing could be promised.

## Provider health

Every provider call is recorded in Redis, in a window that covers the last minute by default.
Restarting the gateway does not reset it, and several gateways on the same Redis share one view.

- **Success rate** leaves out invalid requests and content filter rejections. The provider answered
  those correctly, and a caller sending broken requests should not make it look unhealthy.
- **p50, p95 and p99 latency** cover successful calls, timeouts and calls overtaken by a hedge, which
  count with the time they had taken until then. Other failures tend to be quick and would make a
  broken provider look fast.
- **Precision:** the window moves in twelfths of its length, and percentiles are at most 10% above the
  real value, with one millisecond as the minimum. In exchange, memory in Redis does not grow with traffic.
- **Without Redis** calls are still answered. Their health is not recorded, a warning is logged, and
  each call can take up to a quarter of a second longer if Redis hangs instead of refusing.

## Circuit breaker

Each provider has a circuit that decides whether it may be called.

- **Closed:** calls go through. The circuit opens when the error rate or the p95 latency in the health
  window goes over its limit, or when hedges overtake too many calls. Judging by p95 takes at least 20
  calls, because with fewer it is just the slowest one.
- **Open:** calls go to the next provider for 30 seconds by default. Where there is none, they are
  refused at once with a 503 and a `Retry-After` header.
- **Half open:** one in ten calls is used as a probe, one at a time, and the rest keep going to the next
  provider. If a probe fails its caller is still served by another provider. Calls that no other
  provider can answer do not wait their turn. Three good probes in a row close the circuit, one that
  fails or is slower than the p95 limit reopens it.

Things worth knowing when operating it:

- The state of a circuit belongs to each gateway process, while the health behind it is shared through
  Redis. A gateway restarted during an outage opens the circuit again at the first failure.
- After closing, failures from before the recovery no longer count against the provider.
- Without Redis there is no health to judge, so circuits do not open from the closed state.

## Fault injection

With `GATEWAY_CHAOS_ENABLED=true`, as in the example configuration, a provider can be broken while the
gateway is running. It works the same for simulated and for real providers.

```sh
# Every call to openai fails.
curl -X PUT http://localhost:8000/chaos/openai \
  -H "Content-Type: application/json" -d '{"error": "server_error"}'

# One in five is rate limited, and all of them take two seconds longer.
curl -X PUT http://localhost:8000/chaos/openai \
  -H "Content-Type: application/json" \
  -d '{"error": "rate_limit", "error_rate": 0.2, "latency_seconds": 2}'

# Back to normal. GET /chaos shows what is broken.
curl -X DELETE http://localhost:8000/chaos/openai
```

`error` is any of the [error kinds](#provider-errors). Health, circuits, failover, hedging and the queue
cannot tell an injected fault from a real one. A call that fails on purpose never reaches the provider, so it costs
nothing. Latency that goes over `GATEWAY_REQUEST_TIMEOUT_SECONDS` becomes a timeout.

Faults belong to one gateway process and end with it. The endpoint has no authentication, like the rest of
the gateway, so it is off unless it is asked for.

## Cost attribution

Every answer is counted for the tenant and the feature in its headers: its tokens as the provider reports
them, and their cost. The cost is an estimate from the price list that comes with LiteLLM, which
distinguishes cached tokens but knows nothing about negotiated prices.

- **Unknown prices are not free.** If LiteLLM has no price for a model, its tokens are still counted and
  `gateway_unpriced_answers_total` goes up. A newer LiteLLM usually knows newer models.
- **Only answers are counted.** A provider may also bill a call that timed out or was cancelled because of a
  hedge, but never says how much. Compare with the provider's invoice before charging anyone.
- **Sending a deferrable request again costs nothing**, because it gets the answer that is already there.
- Callers choose the headers, so one gateway keeps at most 1000 combinations of tenant and feature apart.
  The ones after that are counted together as `_other`.
- In simulated mode the prices are real but the tokens are made up, about one for every four characters.

## Metrics

| Metric | Labels | Meaning |
| --- | --- | --- |
| `gateway_provider_calls_total` | `provider`, `outcome` | calls made by this process |
| `gateway_provider_call_duration_seconds` | `provider` | histogram of successful calls, timeouts and overtaken calls |
| `gateway_provider_window_calls` | `provider`, `outcome` | calls within the health window |
| `gateway_provider_window_success_rate` | `provider` | from 0 to 1, absent without calls |
| `gateway_provider_window_latency_seconds` | `provider`, `quantile` | p50, p95 and p99, absent without calls |
| `gateway_circuit_state` | `provider` | 0 closed, 1 half open, 2 open |
| `gateway_circuit_trips_total` | `provider`, `reason` | times a circuit opened: `error_rate`, `latency` or `probe_failed` |
| `gateway_failovers_total` | `from_provider`, `to_provider`, `reason` | requests answered by another provider: `reason` is `circuit_open` or an error kind |
| `gateway_hedges_total` | `request_class`, `result` | second calls: `won` if their answer was used, `lost` if not |
| `gateway_cost_usd_total` | `provider`, `tenant`, `feature` | estimated cost of the answers |
| `gateway_tokens_total` | `provider`, `tenant`, `feature`, `type` | tokens of the answers: `type` is `prompt` or `completion` |
| `gateway_unpriced_answers_total` | `provider` | answers missing from the cost, because their price is not known |
| `gateway_queue_depth` | | unfinished deferrable requests, waiting or running |
| `gateway_queue_overdue_seconds` | | how long the next job has been waiting for a free worker |
| `gateway_job_attempts_total` | `result` | attempts at deferrable requests: `succeeded`, `retried` or `failed` for good |
| `gateway_job_repeats_total` | | deferrable requests sent again that did not become a second job |
| `gateway_fault_active` | `provider` | 1 while a [fault is injected](#fault-injection), absent unless that is enabled |
| `gateway_health_store_up` | | 0 when provider health and the queue could not be read from Redis |

`outcome` is `success`, `overtaken` or one of the error kinds above. A second call that is cancelled
because the first one answered has no outcome and only shows up as a lost hedge.

The window and queue metrics come from Redis, so every gateway reports the same values: aggregate them
with `max`, not `sum`. Counters live in the process, so run uvicorn with a single worker. To scale, start more gateways and scrape each one.

## Dashboard

`docker compose up -d` also starts Prometheus on port 9090 and Grafana on port 3000, both only reachable from
this machine. Open <http://localhost:3000/d/llm-gateway>, no login needed. It shows the state of every circuit and
the injected faults on a timeline, calls, error rate and p95 latency by provider, rerouted requests, queue
depth, and cost per hour by tenant and by feature.

Prometheus runs in a container and the gateway does not. With Docker on Linux the gateway has to listen on
more than the loopback address to be reached, which also opens it to your network:

```sh
uv run uvicorn --factory gateway.app:create_app --host 0.0.0.0
```

To watch a failover, send requests in a loop and [break a provider](#fault-injection) meanwhile:

```sh
while true; do
  curl -s -o /dev/null http://localhost:8000/v1/chat/completions \
    -H "Content-Type: application/json" \
    -H "X-Tenant: acme" -H "X-Feature: search" -H "X-Request-ID: demo" \
    -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}'
  sleep 0.1
done
```

The dashboard is [a file](monitoring/grafana/dashboards/gateway.json) and Grafana does not save changes to it. To
change it, edit a copy in Grafana, export it and replace the file. Gateways on other addresses go in
[prometheus.yml](monitoring/prometheus.yml).

## Development

```sh
uv run uvicorn --factory gateway.app:create_app --reload
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

## Planned stack

Python, FastAPI, LiteLLM, Redis, Prometheus, Grafana

## Roadmap

- [x] **Single entry point:** OpenAI compatible API over at least three providers, with tenant, feature and request id required on every call
- [x] **Provider health:** success rate, latency percentiles and error types in a sliding window, exposed to Prometheus
- [x] **Automatic failover:** a circuit breaker per provider, half open probes, preference lists per request class and hedged requests
- [x] **Deferrable work:** Redis queue with backoff, jitter and idempotency keys
- [ ] **Dashboard and chaos test:** Grafana board, plus fault injection to prove that failover works

## Done when

A provider can be degraded live while traffic keeps flowing, and the dashboard shows the trip,
the reroute and the automatic recovery.
