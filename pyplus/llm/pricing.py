"""Model catalogue facts: display names and indicative prices in euros.

Two open sources, both fetched server-side at most once a day without a key and
without sending any user data:

- OpenRouter's public model list (``/api/v1/models``): display names and
  per-token list prices in USD for the major providers' models.
- The European Central Bank's daily euro reference rates
  (``eurofxref-daily.xml``): the official USD per EUR rate.

Only used to *estimate* costs: the provider's own invoice is authoritative. If
the exchange rate is unavailable, amounts are shown in dollars; if prices are
unavailable, none are shown.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Generic, TypeVar

import httpx

log = logging.getLogger(__name__)

_MODELS_URL = "https://openrouter.ai/api/v1/models"
_ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
_TTL_S = 24 * 3600
_RETRY_S = 15 * 60  # after a failed fetch, try again at most this often
_PREFIX = {"openai": "openai", "anthropic": "anthropic"}  # Ollama runs locally: free

T = TypeVar("T")


@dataclass(frozen=True)
class Price:
    input_per_m: float  # USD per million input tokens
    output_per_m: float  # USD per million output tokens
    name: str = field(default="", compare=False)  # OpenRouter's, e.g. "OpenAI: GPT-5.5"

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        """Cost in USD."""
        return (input_tokens * self.input_per_m + output_tokens * self.output_per_m) / 1e6


class _DailyCache(Generic[T]):
    """One value fetched over HTTP, kept for a day, with back-off after a failure."""

    def __init__(self, name: str, url: str, parse: Callable[[httpx.Response], T | None]):
        self.name, self.url, self.parse = name, url, parse
        self.value: T | None = None
        self.fetched_at = 0.0
        self.failed_at = 0.0
        self._lock = asyncio.Lock()

    def _fresh(self) -> bool:
        return self.value is not None and time.monotonic() - self.fetched_at < _TTL_S

    def _backing_off(self) -> bool:
        return bool(self.failed_at) and time.monotonic() - self.failed_at < _RETRY_S

    async def get(self) -> T | None:
        if self._fresh() or self._backing_off():
            return self.value
        async with self._lock:
            if self._fresh() or self._backing_off():
                return self.value
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    r = await client.get(self.url)
                    r.raise_for_status()
                    value = self.parse(r)
            except (httpx.HTTPError, ValueError) as exc:
                value, reason = None, str(exc)
            else:
                reason = "unexpected content"
            if value is None:
                log.info("%s unavailable: %s", self.name, reason)
                self.failed_at = time.monotonic()
            else:
                self.value, self.fetched_at, self.failed_at = value, time.monotonic(), 0.0
            return self.value

    def reset(self) -> None:
        self.value, self.fetched_at, self.failed_at = None, 0.0, 0.0


# ── Model prices (OpenRouter) ─────────────────────────────────────────────────


def parse_models(payload: dict) -> dict[str, Price]:
    """OpenRouter's model list → {id: Price}; skips variants and free/unpriced entries."""
    out: dict[str, Price] = {}
    for m in payload.get("data") or []:
        mid = m.get("id") or ""
        if ":" in mid:  # ":batch", ":free" and similar variants
            continue
        pricing = m.get("pricing") or {}
        try:
            pin = float(pricing.get("prompt") or 0) * 1e6
            pout = float(pricing.get("completion") or 0) * 1e6
        except (TypeError, ValueError):
            continue
        if pin > 0 or pout > 0:
            out[mid] = Price(pin, pout, str(m.get("name") or ""))
    return out


_prices: _DailyCache[dict[str, Price]] = _DailyCache(
    "Model prices", _MODELS_URL, lambda r: parse_models(r.json()) or None
)


async def price_table() -> dict[str, Price]:
    return await _prices.get() or {}


def _candidates(model: str) -> list[str]:
    """Provider model id → OpenRouter spellings.

    'claude-opus-5-5' → 'claude-opus-5.5'; dated snapshots such as
    'gpt-5.5-2026-08-07' or 'claude-haiku-4-5-20251001' lose their date.
    """
    base = re.sub(r"-(\d{4}-\d{2}-\d{2}|\d{8})$", "", model.strip())
    dotted = re.sub(r"(?<=\d)-(?=\d)", ".", base)
    return list(dict.fromkeys([model.strip(), base, dotted]))


def lookup(table: dict[str, Price], provider: str, model: str) -> Price | None:
    prefix = _PREFIX.get(provider)
    if not prefix or not model:
        return None
    for name in _candidates(model):
        price = table.get(f"{prefix}/{name}")
        if price is not None:
            return price
    return None


def display_name(table: dict[str, Price], provider: str, model: str) -> str:
    """'gpt-5.6-terra' → 'GPT-5.6 Terra'; the model id itself when not listed."""
    price = lookup(table, provider, model)
    name = price.name if price else ""
    if ": " in name:  # "OpenAI: GPT-5.6 Terra" — the provider is shown separately
        name = name.split(": ", 1)[1]
    return name.strip() or model


async def model_name(provider: str, model: str) -> str:
    """Display name for a model; local Ollama models keep their own name."""
    if provider == "ollama" or not model:
        return model
    return display_name(await price_table(), provider, model)


# ── Exchange rate (ECB) ───────────────────────────────────────────────────────

# Matched rather than XML-parsed: one attribute is all we need, and a regex
# cannot be made to expand entities.
_USD_RATE = re.compile(r"currency=['\"]USD['\"]\s+rate=['\"]([0-9.]+)['\"]")


def parse_ecb_usd(xml: str) -> float | None:
    """USD per EUR from the ECB daily reference rates; None if absent or implausible."""
    m = _USD_RATE.search(xml)
    if not m:
        return None
    rate = float(m.group(1))
    return rate if 0.5 <= rate <= 2.0 else None


_fx: _DailyCache[float] = _DailyCache(
    "ECB exchange rate", _ECB_URL, lambda r: parse_ecb_usd(r.text)
)


async def usd_per_eur() -> float | None:
    return await _fx.get()


# ── Formatting (Dutch) ────────────────────────────────────────────────────────


def _nl(amount: float, decimals: int = 2) -> str:
    s = f"{amount:,.{decimals}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_cost(usd: float, usd_per_eur: float | None) -> str:
    """'€ 0,38' (or '$0,42' without a rate); amounts under a cent as '€ ~0,01'."""
    amount, sign = (usd / usd_per_eur, "€\u00a0") if usd_per_eur else (usd, "$")
    if 0 < amount < 0.01:
        return f"{sign}~0,01"
    return f"{sign}{_nl(amount)}"


def _plain(amount: float) -> str:
    """Two decimals, but none when they are ',00': '2', '0,75', '4,50'."""
    r = round(amount, 2)
    return _nl(r, 0) if r == int(r) else _nl(r)


def fmt_rate(price: Price, usd_per_eur: float | None) -> tuple[str, str]:
    """(input, output) per million tokens: '€ 1,83 ($2)'; just '$2' without a rate."""

    def one(usd: float) -> str:
        if not usd_per_eur:
            return f"${_plain(usd)}"
        return f"€\u00a0{_plain(usd / usd_per_eur)} (${_plain(usd)})"

    return one(price.input_per_m), one(price.output_per_m)
