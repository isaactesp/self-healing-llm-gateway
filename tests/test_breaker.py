import pytest

from gateway.breaker import BreakerPolicy, CircuitBreaker, CircuitState, TripReason
from gateway.health import OVERTAKEN, SUCCESS, ProviderHealth

POLICY = BreakerPolicy(
    error_rate=0.5,
    min_calls=10,
    p95_seconds=5,
    open_seconds=30,
    probe_ratio=0.1,
    probe_successes=3,
)
BROKEN = ProviderHealth(outcomes={"server_error": 10})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def breaker(clock) -> CircuitBreaker:
    return CircuitBreaker(POLICY, clock=clock)


@pytest.fixture
def half_open(breaker, clock) -> CircuitBreaker:
    breaker.judge(BROKEN)
    clock.now += POLICY.open_seconds
    return breaker


@pytest.mark.parametrize(
    ("health", "reason"),
    [
        (ProviderHealth(), None),
        (ProviderHealth(outcomes={SUCCESS: 5, "rate_limit": 5}), TripReason.ERROR_RATE),
        (ProviderHealth(outcomes={SUCCESS: 6, "rate_limit": 4}), None),
        # Too few calls to tell.
        (ProviderHealth(outcomes={"server_error": 9}), None),
        # Errors of the caller are neither failures nor calls to judge by.
        (ProviderHealth(outcomes={"server_error": 9, "invalid_request": 50}), None),
        # Losing half of the calls to a faster provider is being too slow.
        (ProviderHealth(outcomes={SUCCESS: 5, OVERTAKEN: 5}, p95=0.5), TripReason.LATENCY),
        (ProviderHealth(outcomes={SUCCESS: 6, OVERTAKEN: 4}, p95=0.5), None),
        (ProviderHealth(outcomes={OVERTAKEN: 9}, p95=0.5), None),
        (ProviderHealth(outcomes={SUCCESS: 20}, p95=5.1), TripReason.LATENCY),
        (ProviderHealth(outcomes={SUCCESS: 20}, p95=5), None),
        (ProviderHealth(outcomes={SUCCESS: 19}, p95=60), None),
    ],
)
def test_when_the_circuit_opens(breaker, health, reason):
    assert breaker.judge(health) == reason
    assert breaker.state == (CircuitState.OPEN if reason else CircuitState.CLOSED)


def test_the_error_rate_threshold_is_inclusive(clock):
    breaker = CircuitBreaker(BreakerPolicy(error_rate=0.1), clock=clock)

    assert breaker.judge(ProviderHealth(outcomes={SUCCESS: 9, "timeout": 1}))


def test_an_open_circuit_becomes_half_open_after_a_while(breaker, clock):
    breaker.judge(BROKEN)

    assert not breaker.try_probe(has_alternative=False)
    assert breaker.retry_after_seconds == 30
    clock.now += 29.5
    assert breaker.state == CircuitState.OPEN
    assert breaker.retry_after_seconds == 1
    clock.now += 0.5
    assert breaker.state == CircuitState.HALF_OPEN


def test_only_a_share_of_the_calls_are_probes(half_open):
    granted = []
    for _ in range(20):
        granted.append(half_open.try_probe(has_alternative=True))
        if granted[-1]:
            half_open.finish_probe(None)

    assert [index for index, probe in enumerate(granted) if probe] == [0, 10]


def test_a_call_without_alternatives_does_not_wait_its_turn(half_open):
    half_open.try_probe(has_alternative=True)
    half_open.finish_probe(None)

    assert not half_open.try_probe(has_alternative=True)
    assert half_open.try_probe(has_alternative=False)


def test_probes_run_one_at_a_time(half_open):
    assert half_open.try_probe(has_alternative=False)
    assert not half_open.try_probe(has_alternative=False)

    half_open.finish_probe(None)

    assert half_open.try_probe(has_alternative=False)


def test_enough_good_probes_close_the_circuit(half_open):
    for _ in range(3):
        assert half_open.state == CircuitState.HALF_OPEN
        half_open.try_probe(has_alternative=False)
        assert half_open.finish_probe(True) is None

    assert half_open.state == CircuitState.CLOSED


def test_one_bad_probe_reopens_and_starts_over(half_open, clock):
    for healthy in (True, True, False):
        half_open.try_probe(has_alternative=False)
        reason = half_open.finish_probe(healthy)

    assert reason == TripReason.PROBE_FAILED
    assert half_open.state == CircuitState.OPEN
    clock.now += POLICY.open_seconds
    half_open.try_probe(has_alternative=False)
    half_open.finish_probe(True)
    assert half_open.state == CircuitState.HALF_OPEN
