import asyncio
import time

import pytest
from fake_upstream import FakeUpstream

from gateway.providers import ErrorKind, ProviderError, SimulatedProvider
from gateway.providers.live import LiteLLMProvider

PARAMS = {"messages": [{"role": "user", "content": "hi"}]}

ANSWERS = {
    "openai": {
        "id": "1",
        "object": "chat.completion",
        "created": 1,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    },
    "anthropic": {
        "id": "1",
        "type": "message",
        "role": "assistant",
        "model": "m",
        "content": [{"type": "text", "text": "hello"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 3, "output_tokens": 2},
    },
    "gemini": {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": "hello"}]},
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2, "totalTokenCount": 5},
    },
}


@pytest.fixture
def upstream():
    server = FakeUpstream()
    yield server
    server.close()


def make_provider(upstream: FakeUpstream, name: str = "openai", timeout: float = 5):
    return LiteLLMProvider(
        name, "test-model", "test-key", base_url=upstream.url, timeout_seconds=timeout
    )


@pytest.mark.parametrize("name", list(ANSWERS))
def test_every_provider_answers_in_the_openai_shape(upstream, name):
    upstream.body = ANSWERS[name]

    answer = asyncio.run(make_provider(upstream, name).complete(PARAMS))

    assert answer["object"] == "chat.completion"
    assert answer["choices"][0]["message"]["role"] == "assistant"
    assert answer["choices"][0]["message"]["content"] == "hello"
    assert answer["choices"][0]["finish_reason"] == "stop"
    assert answer["usage"]["prompt_tokens"] == 3
    assert answer["usage"]["completion_tokens"] == 2


@pytest.mark.parametrize("name", list(ANSWERS))
@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (400, ErrorKind.INVALID_REQUEST),
        (401, ErrorKind.AUTH),
        (402, ErrorKind.AUTH),
        (403, ErrorKind.AUTH),
        (429, ErrorKind.RATE_LIMIT),
        (500, ErrorKind.SERVER_ERROR),
        (502, ErrorKind.SERVER_ERROR),
        (503, ErrorKind.SERVER_ERROR),
        (529, ErrorKind.SERVER_ERROR),
        (404, ErrorKind.UNKNOWN),
    ],
)
def test_upstream_failures_are_classified_and_never_retried(upstream, name, status, kind):
    upstream.status = status
    upstream.body = {"error": {"message": "nope", "type": "error", "code": status}}

    with pytest.raises(ProviderError) as caught:
        asyncio.run(make_provider(upstream, name).complete(PARAMS))

    assert caught.value.kind == kind
    assert caught.value.provider == name
    assert len(upstream.requests) == 1


def test_openai_content_filter_is_told_apart_from_a_bad_request(upstream):
    upstream.status = 400
    upstream.body = {
        "error": {
            "message": "Rejected by our safety system",
            "type": "invalid_request_error",
            "code": "content_policy_violation",
        }
    }

    with pytest.raises(ProviderError) as caught:
        asyncio.run(make_provider(upstream).complete(PARAMS))

    assert caught.value.kind == ErrorKind.CONTENT_FILTER


def test_gemini_reports_a_bad_key_as_a_400(upstream):
    upstream.status = 400
    upstream.body = {
        "error": {
            "code": 400,
            "message": "API key not valid. Please pass a valid API key.",
            "status": "INVALID_ARGUMENT",
        }
    }

    with pytest.raises(ProviderError) as caught:
        asyncio.run(make_provider(upstream, "gemini").complete(PARAMS))

    assert caught.value.kind == ErrorKind.AUTH


@pytest.mark.parametrize("name", list(ANSWERS))
def test_slow_upstream_is_a_timeout(upstream, name):
    upstream.body = ANSWERS[name]
    upstream.delay_seconds = 1

    started = time.monotonic()
    with pytest.raises(ProviderError) as caught:
        asyncio.run(make_provider(upstream, name, timeout=0.2).complete(PARAMS))

    assert caught.value.kind == ErrorKind.TIMEOUT
    assert time.monotonic() - started < 1


@pytest.mark.parametrize("name", list(ANSWERS))
def test_unreachable_upstream_is_a_connection_error(upstream, name):
    provider = make_provider(upstream, name)
    upstream.close()

    with pytest.raises(ProviderError) as caught:
        asyncio.run(provider.complete(PARAMS))

    assert caught.value.kind == ErrorKind.CONNECTION


def test_simulated_provider_can_be_degraded_and_recovered():
    provider = SimulatedProvider("openai", "test-model")

    provider.failure = ErrorKind.RATE_LIMIT
    with pytest.raises(ProviderError) as caught:
        asyncio.run(provider.complete(PARAMS))
    assert caught.value.kind == ErrorKind.RATE_LIMIT

    provider.failure = None
    answer = asyncio.run(provider.complete(PARAMS))
    assert answer["model"] == "openai/test-model"
    assert "openai" in answer["choices"][0]["message"]["content"]
