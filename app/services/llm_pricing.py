"""Per-model token prices and the cost of one LLM call.

Every call through services/llm.py writes its provider-reported token usage
to llm_call_log (0152), and this module turns that usage into dollars so the
AI Monitor and the AI Estimating spend cap (services/ai_spend) can show and
enforce real spend instead of guesses.

Only prices verified against the provider's own pricing page live here. A
model without a row prices as None (the cost columns stay NULL) rather than
a made-up number: a wrong price would silently skew the daily cap, a NULL is
visibly "unknown". Today that means only gpt-6-astra (docs/PLANS_READER.md
section 1, checked 2026-10-17). The gpt-5.4 mini/nano models the older
features use, the Claude models and every self-hosted model have no row:
no official price is recorded in the repo, and self-hosted calls have no
per-token price at all.

Billing rules encoded per row:

- `input` is charged on the uncached part of the prompt, `cached_input` on
  the cached part. OpenAI reports usage.input_tokens INCLUDING the cached
  tokens, so uncached = input_tokens - cached_tokens.
- `output` is charged on usage.output_tokens, which already includes the
  reasoning tokens (reasoning is billed as output, never twice).
- Long context: when a request's input_tokens exceed the row's threshold
  (272,000 for gpt-6-astra) the WHOLE request bills at the long-context
  multipliers (2x input and cached input, 1.5x output), not just the tokens
  over the line. The plans reader packs groups under 240,000 tokens for
  exactly this reason.

Microsoft Foundry (2026-12-21): gpt-6.2-sol and gpt-6.3-astra rows are
STARTING values, not verified against Microsoft's price sheet (no official
Foundry page listed them on that date). gpt-6.2-sol uses the third-party
listed $2 input / $10 output and the higher of the two cached figures seen
($0.20), so cost errs high. gpt-6.3-astra uses Microsoft's published GPT-6
Astra Standard Global rates (the aggregators list 6.3 lower, at $8 / $40),
so the AI Estimating spend cap trips early rather than late. Correct either
from the Azure invoice with LLM_PRICES_JSON (no deploy): it is merged over
PRICES and keyed by model OR deployment name, so a deployment named
differently from its model still prices.

Model matching: exact id, or a dated snapshot of it (`gpt-6-astra-2026-09-03`
matches `gpt-6-astra`). The longest matching prefix wins. A suffix that is
not a date (`gpt-6-astra-mini`) does NOT match, because a sibling model is a
different price, and pricing it as its parent would be silently wrong.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Mapping

_PER_MILLION = Decimal(1_000_000)
# llm_call_log.cost_usd and plans_reader_calls.cost_usd are numeric(12, 6).
_QUANT = Decimal("0.000001")


@dataclass(frozen=True)
class ModelPrice:
    """USD per 1M tokens, plus the optional long-context rule."""

    input: Decimal
    cached_input: Decimal
    output: Decimal
    # input_tokens strictly above this bill the whole request at the
    # multipliers below. None = no long-context tier.
    long_context_threshold: int | None = None
    long_input_multiplier: Decimal = Decimal(1)
    long_output_multiplier: Decimal = Decimal(1)


PRICES: dict[str, ModelPrice] = {
    "gpt-6-astra": ModelPrice(
        input=Decimal("10"),
        cached_input=Decimal("1"),
        output=Decimal("50"),
        long_context_threshold=272_000,
        long_input_multiplier=Decimal(2),
        long_output_multiplier=Decimal("1.5"),
    ),
    # Microsoft Foundry starting values (see the module docstring).
    "gpt-6.3-astra": ModelPrice(
        input=Decimal("10"),
        cached_input=Decimal("1"),
        output=Decimal("50"),
        long_context_threshold=272_000,
        long_input_multiplier=Decimal(2),
        long_output_multiplier=Decimal("1.5"),
    ),
    "gpt-6.2-sol": ModelPrice(
        input=Decimal("2"),
        cached_input=Decimal("0.2"),
        output=Decimal("10"),
    ),
}

_PRICE_KEYS = frozenset({
    "input", "cached_input", "output",
    "long_context_threshold", "long_input_multiplier", "long_output_multiplier",
})


def _decimal(value: Any, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{name} must be a number")
    try:
        d = Decimal(str(value))
    except Exception:  # noqa: BLE001 - InvalidOperation and friends
        raise ValueError(f"{name} must be a number") from None
    if not d.is_finite() or d < 0:
        raise ValueError(f"{name} must be a number of 0 or more")
    return d


def parse_price_overrides(raw: str) -> dict[str, ModelPrice]:
    """LLM_PRICES_JSON -> {lowercased model or deployment name: ModelPrice}.
    Raises ValueError with a short reason on anything malformed (the config
    validator turns that into a boot refusal)."""
    import json

    if not (raw or "").strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"not valid JSON ({exc.msg})") from None
    if not isinstance(data, dict):
        raise ValueError("must be a JSON object keyed by model name")
    out: dict[str, ModelPrice] = {}
    for name, row in data.items():
        key = str(name).strip().lower()
        if not key:
            raise ValueError("a model name is empty")
        if not isinstance(row, dict):
            raise ValueError(f"{name}: must be an object")
        unknown = set(row) - _PRICE_KEYS
        if unknown:
            raise ValueError(f"{name}: unknown key(s) {', '.join(sorted(unknown))}")
        for required in ("input", "output"):
            if required not in row:
                raise ValueError(f"{name}: {required} is required")
        threshold = row.get("long_context_threshold")
        if threshold is not None and (
            isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 1
        ):
            raise ValueError(f"{name}: long_context_threshold must be a positive whole number")
        out[key] = ModelPrice(
            input=_decimal(row["input"], f"{name}.input"),
            cached_input=_decimal(row.get("cached_input", row["input"]), f"{name}.cached_input"),
            output=_decimal(row["output"], f"{name}.output"),
            long_context_threshold=threshold,
            long_input_multiplier=_decimal(row.get("long_input_multiplier", 1), f"{name}.long_input_multiplier"),
            long_output_multiplier=_decimal(row.get("long_output_multiplier", 1), f"{name}.long_output_multiplier"),
        )
    return out


_overrides_cache: tuple[str, dict[str, ModelPrice]] | None = None


def _price_table() -> dict[str, ModelPrice]:
    """PRICES with LLM_PRICES_JSON merged over it (parsed once per value).
    A settings or parse problem falls back to PRICES: the validator already
    refused to boot on a malformed value, so this only guards tests and
    odd environments."""
    global _overrides_cache
    try:
        from app.core.config import get_settings

        raw = get_settings().llm_prices_json or ""
    except Exception:  # noqa: BLE001
        return PRICES
    if not raw.strip():
        return PRICES
    if _overrides_cache is None or _overrides_cache[0] != raw:
        try:
            _overrides_cache = (raw, parse_price_overrides(raw))
        except ValueError:
            _overrides_cache = (raw, {})
    return {**PRICES, **_overrides_cache[1]}


def price_for(model: str | None) -> ModelPrice | None:
    """The price row for `model` (exact id or a dated snapshot), or None.
    LLM_PRICES_JSON rows win over the built-in ones."""
    m = (model or "").strip().lower()
    if not m:
        return None
    table = _price_table()
    best: str | None = None
    for prefix in table:
        if m == prefix or (
            m.startswith(prefix + "-") and m[len(prefix) + 1 : len(prefix) + 2].isdigit()
        ):
            if best is None or len(prefix) > len(best):
                best = prefix
    return table[best] if best is not None else None


def _field(usage: Any, name: str) -> int:
    """Read one token count from an LlmUsage-like object or a mapping."""
    if isinstance(usage, Mapping):
        value = usage.get(name)
    else:
        value = getattr(usage, name, None)
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def cost_for(model: str | None, usage: Any) -> Decimal | None:
    """Dollar cost of one call, rounded to 6 decimals, or None when the model
    has no price row or no usage was reported.

    `usage` is a services.llm.LlmUsage, or anything with the same attributes
    or keys: input_tokens (including cached), cached_tokens, output_tokens
    (including reasoning). reasoning_tokens is accepted and ignored for
    pricing because it is already inside output_tokens.
    """
    if usage is None:
        return None
    price = price_for(model)
    if price is None:
        return None
    input_tokens = _field(usage, "input_tokens")
    cached = min(_field(usage, "cached_tokens"), input_tokens)
    output_tokens = _field(usage, "output_tokens")
    return estimate_cost(
        price, input_tokens=input_tokens, cached_tokens=cached, output_tokens=output_tokens
    )


def estimate_cost(
    price: ModelPrice | str,
    *,
    input_tokens: int,
    output_tokens: int = 0,
    cached_tokens: int = 0,
) -> Decimal | None:
    """Cost of a planned or finished request from raw counts (used by the
    run cost preview as well as cost_for). `price` is a row or a model id;
    an unknown model id returns None."""
    row = price_for(price) if isinstance(price, str) else price
    if row is None:
        return None
    input_tokens = max(0, int(input_tokens))
    cached_tokens = min(max(0, int(cached_tokens)), input_tokens)
    output_tokens = max(0, int(output_tokens))
    in_mult = out_mult = Decimal(1)
    if row.long_context_threshold is not None and input_tokens > row.long_context_threshold:
        in_mult = row.long_input_multiplier
        out_mult = row.long_output_multiplier
    uncached = input_tokens - cached_tokens
    total = (
        Decimal(uncached) * row.input * in_mult
        + Decimal(cached_tokens) * row.cached_input * in_mult
        + Decimal(output_tokens) * row.output * out_mult
    ) / _PER_MILLION
    return total.quantize(_QUANT, rounding=ROUND_HALF_UP)
