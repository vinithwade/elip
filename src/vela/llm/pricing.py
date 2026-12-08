"""Example provider rates, USD per 1M tokens.

These are planning defaults, not billing truth. Update from the provider's price page and
keep the keys as model-family prefixes so fallback models resolve.
"""

from __future__ import annotations

PRICES: dict[str, tuple[float, float]] = {
    # small / cheap defaults
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1-mini": (0.40, 1.60),
    "claude-3-5-haiku": (0.80, 4.00),
    "claude-haiku": (0.80, 4.00),
    # frontier
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1": (2.00, 8.00),
    "claude-sonnet": (3.00, 15.00),
    "claude-opus": (15.00, 75.00),
    "default": (1.00, 4.00),
}

EMBEDDING_PRICES: dict[str, float] = {
    "text-embedding-3-small": 0.02,
    "text-embedding-3-large": 0.13,
    "default": 0.02,
}


def _lookup(table: dict[str, float] | dict[str, tuple[float, float]], model: str):
    for prefix in sorted(table, key=len, reverse=True):
        if prefix != "default" and model.startswith(prefix):
            return table[prefix]
    return table["default"]


def completion_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    inp, out = _lookup(PRICES, model)  # type: ignore[assignment]
    return input_tokens * inp / 1_000_000 + output_tokens * out / 1_000_000


def embedding_cost(model: str, tokens: int) -> float:
    price = _lookup(EMBEDDING_PRICES, model)  # type: ignore[assignment]
    return tokens * price / 1_000_000
