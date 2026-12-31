# tests/unit/test_rate_limiter.py
import pytest
from ash.providers.rate_limiter import TokenBucketRateLimiter


@pytest.mark.parametrize(
    ("capacity", "fill_rate"),
    [
        (True, 1.0),
        (10.0, 1.0),
        (10, True),
        (10, float("nan")),
        (10, float("inf")),
    ],
)
def test_constructor_rejects_invalid_numeric_values(capacity, fill_rate):
    with pytest.raises(ValueError):
        TokenBucketRateLimiter(capacity=capacity, fill_rate=fill_rate)


@pytest.mark.parametrize("tokens_needed", [-1, True, 1.0])
def test_consume_rejects_invalid_token_requests(tokens_needed):
    limiter = TokenBucketRateLimiter(capacity=10, fill_rate=1.0)

    with pytest.raises(ValueError, match="non-negative integer"):
        limiter.consume(tokens_needed)
