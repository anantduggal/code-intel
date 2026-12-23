"""What a review costs at the makers' API prices, from the tokens that its model calls say they took.

It is the price of the tokens, also where nobody is billed for them: a login on a plan has none of its own. Every call of
the review is in it, a second answer, a retry and the check by another model too (:func:`counted`)."""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

PRICES = Path(__file__).with_name("prices.toml")


class Price(TypedDict):
    """What a model's maker takes, in dollars for a million tokens (prices.toml says what each one is)."""

    input: float
    cached_input: float
    cache_write: float
    output: float
    context: int
    source: str
    as_of: str


@dataclass(frozen=True)
class Use:
    """What one call took, as the service itself counted it. None: it did not say."""

    model: str
    input: int | None = None  # tokens, those read from a cache or written to one included
    cached: int = 0  # of the input: read from a cache
    written: int | None = None  # of the input: written to a cache
    output: int = 0  # tokens, the model's thinking included
    dollars: float | None = None  # the price, where the program that made the call works it out itself


class Reply(str):
    """A model's answer, with what it took."""

    use: Use

    def __new__(cls, text: str, use: Use) -> Reply:
        reply = super().__new__(cls, text)
        reply.use = use
        return reply


class Cost(TypedDict):
    """The price of a review's calls (:func:`api_price`)."""

    dollars: list[float] | None  # the lowest and the highest that it can be; None when a call or a model has no price
    input: int  # tokens, as in :class:`Use`, of the calls that said them
    cached: int
    output: int
    calls: int
    silent: int  # how many of the calls did not say what they took
    no_price: list[str]  # the models that the price list does not have


def counted(complete: Callable[[str, str], str], calls: list[Use]) -> Callable[[str, str], str]:
    """*complete*, with what each call took added to *calls*, also when it fails: it may have been billed."""

    def call(prompt: str, model: str) -> str:
        use = Use(model)
        try:
            text = complete(prompt, model)
            use = getattr(text, "use", use)
        finally:
            calls.append(use)
        return text

    return call


def load_prices(path: Path = PRICES) -> dict[str, Price]:
    """The price list by model; a model that is not in it has no price (never a guess)."""
    return tomllib.loads(path.read_text(encoding="utf-8")).get("models") or {}


def api_price(calls: list[Use]) -> Cost:
    """The price of these calls. The lowest and the highest differ where a service does not say how much of the input went
    into a cache: OpenAI bills that higher, and codex reports none on a ChatGPT login."""
    told = [c for c in calls if c.input is not None]
    table = load_prices()
    no_price = sorted({c.model for c in told if c.dollars is None and c.model not in table})
    silent = len(calls) - len(told)
    both = [(c.dollars, c.dollars) if c.dollars is not None else _dollars(c, table[c.model]) for c in told if c.model not in no_price]
    sums = [round(sum(one[i] for one in both), 6) for i in (0, 1)]
    return Cost(
        dollars=None if no_price or silent or not told else sums,
        input=sum(c.input or 0 for c in told),
        cached=sum(c.cached for c in told),
        output=sum(c.output for c in told),
        calls=len(calls),
        silent=silent,
        no_price=no_price,
    )


def _dollars(call: Use, price: Price) -> tuple[float, float]:
    fresh = (call.input or 0) - call.cached
    rest = call.cached * price["cached_input"] + call.output * price["output"]
    writes = (0, fresh) if call.written is None else (call.written,) * 2
    low, high = ((rest + (fresh - n) * price["input"] + n * price["cache_write"]) / 1e6 for n in writes)
    return low, high


def price_line(p: Cost) -> str:
    """The price in one line, for the end of a review."""
    took = f"{p['input']:,} tokens in, {p['cached']:,} of them cached, {p['output']:,} out"
    if p["dollars"]:
        low, high = (f"{d:.2f}" if d >= 0.1 else f"{d:.3f}" for d in p["dollars"])
        return f"Estimated API price: {low if low == high else f'{low} to {high}'} dollars ({took})"
    why = [f"{p['silent']} of {p['calls']} call(s) did not say what they took"] if p["silent"] else []
    why += [f"no price is known for {', '.join(p['no_price'])}"] if p["no_price"] else []
    return f"Estimated API price: not known, {' and '.join(why)}" + (f" ({took})" if p["input"] else "")
