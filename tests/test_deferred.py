import json
import time

import pytest
from fakeredis import FakeAsyncRedis, FakeServer
from fastapi.testclient import TestClient
from test_metrics import scrape

from gateway.app import create_app
from gateway.health import connect
from gateway.providers import ErrorKind

URL = "/v1/chat/completions"
NAMES = ("openai", "anthropic", "gemini")


@pytest.fixture(autouse=True)
def quick_retries(monkeypatch):
    monkeypatch.setenv("GATEWAY_QUEUE_BASE_DELAY_SECONDS", "0.1")
    monkeypatch.setenv("GATEWAY_QUEUE_MAX_DELAY_SECONDS", "0.2")


@pytest.fixture
def defer(client, metadata_headers):
    def defer(key="key-1", client=client, headers=None, **fields):
        body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]} | fields
        mode = {"X-Request-Mode": "deferrable", "Idempotency-Key": key}
        return client.post(URL, json=body, headers=metadata_headers | mode | (headers or {}))

    return defer


@pytest.fixture
def degrade(providers):
    def degrade(kind: ErrorKind | None = ErrorKind.SERVER_ERROR) -> None:
        for provider in providers:
            provider.failure = kind

    return degrade


def provider_calls(client) -> int:
    samples = scrape(client)
    return sum(v for key, v in samples.items() if key[0] == "gateway_provider_calls_total")


def wait_for(client, location: str, *statuses: str) -> dict:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        job = client.get(location).json()
        if job["status"] in statuses:
            return job
        time.sleep(0.02)
    raise AssertionError(f"still {job}")


def test_a_deferrable_request_is_answered_at_once_when_it_can_be(defer):
    response = defer()

    assert response.status_code == 200
    assert response.json()["object"] == "chat.completion"
    assert response.headers["X-Gateway-Provider"] == "openai"
    assert response.headers["X-Request-ID"] == "req-1"


def test_an_outage_postpones_the_request_instead_of_failing_it(client, defer, degrade):
    degrade()

    response = defer()

    assert response.status_code == 202
    assert int(response.headers["Retry-After"]) >= 1
    job = response.json()
    assert response.headers["Location"] == f"/v1/jobs/{job['id']}"
    assert (job["status"], job["attempts"], job["response"]) == ("queued", 1, None)

    degrade(None)
    job = wait_for(client, response.headers["Location"], "succeeded")
    assert job["response"]["choices"][0]["message"]["role"] == "assistant"
    assert job["provider"] in NAMES
    assert job["error"] is None


def test_interactive_requests_still_fail_fast(client, degrade, metadata_headers):
    degrade()
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}

    response = client.post(URL, json=body, headers=metadata_headers)

    assert response.status_code == 503


def test_a_repeated_request_gets_the_same_answer_without_a_new_call(client, defer):
    first = defer()

    again = defer(headers={"X-Request-ID": "req-2"})

    assert again.json() == first.json()
    assert again.headers["X-Gateway-Provider"] == first.headers["X-Gateway-Provider"]
    assert again.headers["X-Request-ID"] == "req-2"
    assert provider_calls(client) == 1


def test_a_request_repeated_during_an_outage_joins_the_same_job(client, defer, degrade):
    degrade()
    first = defer()
    again = defer()

    assert again.status_code == 202
    assert again.json()["id"] == first.json()["id"]

    degrade(None)
    job = wait_for(client, first.headers["Location"], "succeeded")
    assert defer().json() == job["response"]
    assert scrape(client)["gateway_provider_calls_total", "success", job["provider"]] == 1


def test_a_key_cannot_be_reused_for_another_request(defer):
    defer()

    response = defer(temperature=1)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "idempotency_key_reused"


def test_tenants_can_use_the_same_key(client, defer):
    defer()

    assert defer(headers={"X-Tenant": "globex"}, temperature=1).status_code == 200
    assert provider_calls(client) == 2


@pytest.mark.parametrize("kind", [ErrorKind.INVALID_REQUEST, ErrorKind.CONTENT_FILTER])
def test_a_request_that_can_never_work_is_not_retried(client, defer, degrade, kind):
    degrade(kind)

    responses = [defer(), defer()]

    for response in responses:
        assert response.status_code == 400
        assert response.json()["error"]["code"] == kind
    assert provider_calls(client) == 1


@pytest.mark.parametrize(
    ("headers", "code"),
    [
        ({"X-Request-Mode": "later"}, "invalid_request_mode"),
        ({"Idempotency-Key": ""}, "missing_idempotency_key"),
        ({"Idempotency-Key": "k" * 256}, "invalid_idempotency_key"),
    ],
)
def test_mistakes_in_the_headers_are_rejected(client, defer, headers, code):
    response = defer(headers=headers)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == code
    assert provider_calls(client) == 0


def test_bad_requests_do_not_use_up_the_key(defer):
    assert defer(model="nope").status_code == 404
    assert defer(stream=True).status_code == 400

    assert defer().status_code == 200


def test_unknown_jobs_are_a_404(client):
    response = client.get("/v1/jobs/job_nope")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "job_not_found"


def test_the_gateway_gives_up_after_the_last_attempt(providers, defer, degrade, monkeypatch):
    monkeypatch.setenv("GATEWAY_QUEUE_MAX_ATTEMPTS", "3")
    degrade()
    # Not the one of the `client` fixture, whose workers would help with other settings.
    redis = FakeAsyncRedis(decode_responses=True)

    with TestClient(create_app(providers, redis)) as client:
        response = defer(client=client)
        job = wait_for(client, response.headers["Location"], "failed")
        again = defer(client=client)

    assert job["attempts"] == 3
    assert job["error"]["code"] == "all_providers_failed"
    assert "simulated failure" not in json.dumps(job)
    assert again.status_code == 503
    assert again.json()["error"] == job["error"]


def test_a_restarted_gateway_finishes_what_the_old_one_queued(
    providers, defer, degrade, monkeypatch
):
    server = FakeServer()
    degrade()
    monkeypatch.setenv("GATEWAY_QUEUE_WORKERS", "0")
    redis = FakeAsyncRedis(server=server, decode_responses=True)
    with TestClient(create_app(providers, redis)) as client:
        location = defer(client=client).headers["Location"]

    degrade(None)
    monkeypatch.setenv("GATEWAY_QUEUE_WORKERS", "1")
    redis = FakeAsyncRedis(server=server, decode_responses=True)
    with TestClient(create_app(providers, redis)) as client:
        assert wait_for(client, location, "succeeded")["attempts"] == 2


def test_nothing_is_promised_without_redis(providers, defer, broken_redis_url):
    with TestClient(create_app(providers, connect(broken_redis_url))) as client:
        response = defer(client=client)
        calls = provider_calls(client)
        status = client.get("/v1/jobs/job_1").status_code

    assert response.status_code == status == 503
    assert response.json()["error"]["code"] == "queue_unavailable"
    assert calls == 0


def test_an_outage_and_its_recovery_show_in_the_metrics(client, defer, degrade):
    def jobs() -> dict[str, float]:
        samples = scrape(client)
        results = ("succeeded", "retried", "failed")
        return {result: samples["gateway_job_attempts_total", result] for result in results} | {
            "depth": samples["gateway_queue_depth",],
            "repeats": samples["gateway_job_repeats_total",],
        }

    assert set(jobs().values()) == {0}
    degrade()
    locations = [defer(key).headers["Location"] for key in ("key-1", "key-2", "key-3")]
    defer("key-1")
    during = jobs()
    assert (during["depth"], during["succeeded"], during["repeats"]) == (3, 0, 1)
    assert during["retried"] >= 3

    degrade(None)
    for location in locations:
        wait_for(client, location, "succeeded")
    # The attempt is counted a moment after its answer can be read.
    time.sleep(0.05)
    after = jobs()
    assert (after["depth"], after["succeeded"], after["failed"]) == (0, 3, 0)

    degrade(ErrorKind.INVALID_REQUEST)
    defer("key-4")
    assert jobs()["failed"] == 1
