# self-healing-llm-gateway

One service in front of several LLM providers. It tracks the health of each provider, reroutes
traffic when one degrades and sends traffic back once it recovers.

> **Status:** planning. Nothing is implemented yet; this README describes the intended design.
> The full brief is in [definition.txt](definition.txt).

```mermaid
graph LR
    client([client]) --> gateway[FastAPI gateway]
    gateway --> breaker{circuit breakers}
    breaker --> a[provider A]
    breaker --> b[provider B]
    breaker --> c[provider C]
    gateway <-->|health windows, queue| redis[(Redis)]
    gateway -->|/metrics| prometheus[Prometheus]
    prometheus --> grafana[Grafana]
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
