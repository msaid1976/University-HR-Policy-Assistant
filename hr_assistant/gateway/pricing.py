"""LLM prices, in USD per 1M tokens, and the cost of one call from its token usage.

The built-in table holds Groq's list prices for the models this app uses, as published in
late 2025 (gpt-oss-20b and gpt-oss-safeguard-20b $0.075 in / $0.30 out; gpt-oss-120b $0.15 in /
$0.60 out). Prices change: check the provider's pricing page and override with ``LLM_PRICES``
(JSON). A model without a price is counted as an "unpriced call" with cost 0, so the dashboard
shows that its cost figures are incomplete.
"""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_PRICES: dict[str, tuple[float, float]] = {
    "openai/gpt-oss-20b": (0.075, 0.30),
    "openai/gpt-oss-safeguard-20b": (0.075, 0.30),
    "openai/gpt-oss-120b": (0.15, 0.60),
}


@dataclass(frozen=True)
class PriceTable:
    prices: dict[str, tuple[float, float]]

    @classmethod
    def build(cls, overrides: dict[str, tuple[float, float]] | None = None) -> PriceTable:
        merged = {**DEFAULT_PRICES, **{k: (float(v[0]), float(v[1])) for k, v in (overrides or {}).items()}}
        return cls(merged)

    def price(self, model: str) -> tuple[float, float] | None:
        """Exact name first, then the name without its provider prefix ("openai/...")."""
        if not model:
            return None
        if model in self.prices:
            return self.prices[model]
        bare = model.rsplit("/", 1)[-1]
        for name, price in self.prices.items():
            if name.rsplit("/", 1)[-1] == bare:
                return price
        return None

    def cost(self, model: str, prompt_tokens: int, completion_tokens: int) -> float | None:
        price = self.price(model)
        if price is None:
            return None
        return (prompt_tokens * price[0] + completion_tokens * price[1]) / 1_000_000
