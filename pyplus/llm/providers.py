"""LLM provider adapters: OpenAI, Anthropic and Ollama behind one interface.

Every provider does exactly two things:

* ``list_models()`` — live model discovery, so the Settings picker always offers
  what the account/server actually has (no hardcoded model names to go stale);
* ``generate(...)`` — one structured-output call that returns a validated
  Pydantic instance plus token usage.

Failures surface as :class:`LLMError` with a small, closed set of ``kind`` values
that the UI maps to a quiet Dutch explanation. Provider SDK exceptions never leak
past this module.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Generic, Literal, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)

ProviderName = Literal["openai", "anthropic", "ollama"]
Effort = Literal["low", "medium", "high"]
ErrorKind = Literal[
    "config", "auth", "quota", "unreachable", "timeout", "model", "refused", "output", "unknown"
]

PROVIDER_LABELS: dict[str, str] = {
    "anthropic": "Anthropic (Claude)",
    "openai": "OpenAI (GPT)",
    "ollama": "Ollama (lokaal)",
}

# Generation can legitimately take minutes on high-effort reasoning models or a
# local model on modest hardware; the UI shows progress and allows cancelling.
_CLOUD_TIMEOUT_S = 300.0
_OLLAMA_TIMEOUT_S = 900.0
_MAX_OUTPUT_TOKENS = 16_000

# Anthropic models that accept the server-side refusal fallback (beta). With
# ``fallbacks="default"`` a policy decline is re-run on a suitable model inside
# the same call instead of ending the request.
_ANTHROPIC_FALLBACK_MODELS = frozenset(
    {
        "claude-fable-5-2",
        "claude-fable-5-1",
        "claude-opus-5-5",
        "claude-opus-5",
        "claude-sonnet-5-5",
    }
)
_ANTHROPIC_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMError(Exception):
    """A provider failure, classified for the UI."""

    def __init__(self, kind: ErrorKind, detail: str = "") -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind: ErrorKind = kind
        self.detail = detail


@dataclass(frozen=True)
class ModelOption:
    id: str
    label: str


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class LLMResult(Generic[T]):
    value: T
    usage: Usage
    model: str
    seconds: float


class Provider(Protocol):
    name: ProviderName

    async def list_models(self) -> list[ModelOption]: ...

    async def generate(
        self, *, model: str, system: str, prompt: str, schema: type[T], effort: Effort
    ) -> LLMResult[T]: ...


def _validate(schema: type[T], raw: str | None) -> T:
    if not raw:
        raise LLMError("output", "empty response")
    try:
        return schema.model_validate_json(raw)
    except ValidationError as exc:
        raise LLMError("output", str(exc)[:300]) from exc


# ── Anthropic ──────────────────────────────────────────────────────────────────


def _cap(tree, *path: str) -> bool:
    """Walk a Models-API capability tree; True only if the leaf says supported."""
    node = tree
    for key in path:
        if not isinstance(node, dict):
            return False
        node = node.get(key)
    return bool(isinstance(node, dict) and node.get("supported"))


class AnthropicProvider:
    name: ProviderName = "anthropic"

    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise LLMError("config", "missing API key")
        from anthropic import AsyncAnthropic

        self._client = AsyncAnthropic(api_key=api_key, timeout=_CLOUD_TIMEOUT_S, max_retries=2)

    async def _capabilities(self, model: str) -> dict:
        info = await self._client.models.retrieve(model)
        return info.model_dump().get("capabilities") or {}

    async def list_models(self) -> list[ModelOption]:
        out: list[ModelOption] = []
        try:
            async for m in self._client.models.list(limit=100):
                caps = m.model_dump().get("capabilities") or {}
                # Only offer models that can return schema-constrained output.
                if caps and not _cap(caps, "structured_outputs"):
                    continue
                out.append(ModelOption(id=m.id, label=m.display_name or m.id))
        except Exception as exc:
            raise _map_anthropic_error(exc) from exc
        return out  # the API lists newest first

    async def generate(
        self, *, model: str, system: str, prompt: str, schema: type[T], effort: Effort
    ) -> LLMResult[T]:
        started = time.monotonic()
        try:
            caps = await self._capabilities(model)
            kwargs: dict = {
                "model": model,
                "max_tokens": _MAX_OUTPUT_TOKENS,
                "system": system,
                "messages": [{"role": "user", "content": prompt}],
                "output_format": schema,
            }
            if _cap(caps, "effort", effort):
                kwargs["output_config"] = {"effort": effort}
            if model in _ANTHROPIC_FALLBACK_MODELS:
                resp = await self._client.beta.messages.parse(
                    betas=[_ANTHROPIC_FALLBACK_BETA], fallbacks="default", **kwargs
                )
            else:
                resp = await self._client.messages.parse(**kwargs)
        except LLMError:
            raise
        except Exception as exc:
            raise _map_anthropic_error(exc) from exc

        if resp.stop_reason == "refusal":
            raise LLMError("refused")
        if resp.stop_reason == "max_tokens":
            raise LLMError("output", "max_tokens")
        value = resp.parsed_output
        if value is None:
            text = next((b.text for b in resp.content if getattr(b, "type", "") == "text"), "")
            value = _validate(schema, text)
        usage = Usage(resp.usage.input_tokens or 0, resp.usage.output_tokens or 0)
        return LLMResult(value, usage, resp.model or model, time.monotonic() - started)


def _map_anthropic_error(exc: Exception) -> LLMError:
    import anthropic

    if isinstance(exc, anthropic.AuthenticationError | anthropic.PermissionDeniedError):
        return LLMError("auth", str(exc)[:200])
    if isinstance(exc, anthropic.NotFoundError):
        return LLMError("model", str(exc)[:200])
    if isinstance(exc, anthropic.RateLimitError):
        return LLMError("quota", str(exc)[:200])
    if isinstance(exc, anthropic.APITimeoutError):
        return LLMError("timeout")
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMError("unreachable", str(exc)[:200])
    if isinstance(exc, anthropic.BadRequestError):
        msg = str(exc)
        kind: ErrorKind = "quota" if "credit" in msg.lower() else "model"
        return LLMError(kind, msg[:300])
    if isinstance(exc, ValidationError):
        return LLMError("output", str(exc)[:300])
    return LLMError("unknown", f"{type(exc).__name__}: {str(exc)[:200]}")


# ── OpenAI ─────────────────────────────────────────────────────────────────────

# Model ids that are not general text models (or predate structured outputs).
_OPENAI_EXCLUDE = (
    "audio", "realtime", "tts", "transcribe", "image", "search", "embedding",
    "instruct", "moderation", "dall-e", "whisper", "codex", "computer-use",
)  # fmt: skip
_OPENAI_PREFIXES = ("gpt-", "o1", "o3", "o4", "o5", "chatgpt-")


def _openai_chat_capable(model_id: str) -> bool:
    mid = model_id.lower()
    if not mid.startswith(_OPENAI_PREFIXES):
        return False
    if mid.startswith("gpt-3") or mid == "gpt-4" or mid.startswith("gpt-4-"):
        return False
    return not any(part in mid for part in _OPENAI_EXCLUDE)


# Models that rejected the ``reasoning`` parameter once; skip it from then on.
_OPENAI_NO_REASONING: set[str] = set()


class OpenAIProvider:
    name: ProviderName = "openai"

    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise LLMError("config", "missing API key")
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(api_key=api_key, timeout=_CLOUD_TIMEOUT_S, max_retries=2)

    async def list_models(self) -> list[ModelOption]:
        try:
            page = await self._client.models.list()
            models = [m async for m in page] if hasattr(page, "__aiter__") else list(page.data)
        except Exception as exc:
            raise _map_openai_error(exc) from exc
        models = [m for m in models if _openai_chat_capable(m.id)]
        models.sort(key=lambda m: getattr(m, "created", 0) or 0, reverse=True)
        return [ModelOption(id=m.id, label=m.id) for m in models]

    async def generate(
        self, *, model: str, system: str, prompt: str, schema: type[T], effort: Effort
    ) -> LLMResult[T]:
        import openai

        started = time.monotonic()
        kwargs: dict = {
            "model": model,
            "instructions": system,
            "input": prompt,
            "text_format": schema,
            "max_output_tokens": _MAX_OUTPUT_TOKENS * 2,  # reasoning tokens count here
        }
        try:
            if model not in _OPENAI_NO_REASONING:
                try:
                    resp = await self._client.responses.parse(
                        reasoning={"effort": effort}, **kwargs
                    )
                except openai.BadRequestError as exc:
                    if "reasoning" not in str(exc).lower():
                        raise
                    _OPENAI_NO_REASONING.add(model)
                    resp = await self._client.responses.parse(**kwargs)
            else:
                resp = await self._client.responses.parse(**kwargs)
        except Exception as exc:
            raise _map_openai_error(exc) from exc

        if getattr(resp, "status", "") == "incomplete":
            raise LLMError("output", "incomplete")
        for item in getattr(resp, "output", None) or []:
            for part in getattr(item, "content", None) or []:
                if getattr(part, "type", "") == "refusal":
                    raise LLMError("refused")
        value = resp.output_parsed
        if value is None:
            value = _validate(schema, getattr(resp, "output_text", ""))
        u = resp.usage
        usage = Usage(getattr(u, "input_tokens", 0) or 0, getattr(u, "output_tokens", 0) or 0)
        return LLMResult(value, usage, getattr(resp, "model", model), time.monotonic() - started)


def _map_openai_error(exc: Exception) -> LLMError:
    import openai

    if isinstance(exc, openai.AuthenticationError | openai.PermissionDeniedError):
        return LLMError("auth", str(exc)[:200])
    if isinstance(exc, openai.NotFoundError):
        return LLMError("model", str(exc)[:200])
    if isinstance(exc, openai.RateLimitError):
        # 429 covers both throttling and an exhausted balance ("insufficient_quota").
        return LLMError("quota", str(exc)[:200])
    if isinstance(exc, openai.APITimeoutError):
        return LLMError("timeout")
    if isinstance(exc, openai.APIConnectionError):
        return LLMError("unreachable", str(exc)[:200])
    if isinstance(exc, openai.BadRequestError):
        return LLMError("model", str(exc)[:300])
    if isinstance(exc, openai.LengthFinishReasonError | openai.ContentFilterFinishReasonError):
        return LLMError("output", type(exc).__name__)
    if isinstance(exc, ValidationError):
        return LLMError("output", str(exc)[:300])
    return LLMError("unknown", f"{type(exc).__name__}: {str(exc)[:200]}")


# ── Ollama ─────────────────────────────────────────────────────────────────────


# (base_url, model) → whether the model supports Ollama's ``think`` switch.
_OLLAMA_THINKING: dict[tuple[str, str], bool] = {}


class OllamaProvider:
    """Self-hosted models via Ollama's native API (``/api/tags``, ``/api/chat``)."""

    name: ProviderName = "ollama"

    def __init__(self, base_url: str) -> None:
        if not (base_url or "").strip():
            raise LLMError("config", "missing URL")
        self._base = base_url.strip().rstrip("/")

    async def _guard(self) -> None:
        from pyplus.security.net import UnsafeUrlError, assert_llm_url

        try:
            await assert_llm_url(self._base)
        except UnsafeUrlError as exc:
            raise LLMError("config", str(exc)) from exc

    async def _can_think(self, model: str) -> bool:
        """Whether the model declares thinking support (cached per server+model)."""
        import httpx

        key = (self._base, model)
        if key not in _OLLAMA_THINKING:
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    r = await client.post(f"{self._base}/api/show", json={"model": model})
                caps = r.json().get("capabilities") if r.status_code == 200 else None
                _OLLAMA_THINKING[key] = isinstance(caps, list) and "thinking" in caps
            except (httpx.HTTPError, ValueError):
                return False  # unknown: send nothing, let the server default apply
        return _OLLAMA_THINKING[key]

    async def list_models(self) -> list[ModelOption]:
        import httpx

        await self._guard()
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(f"{self._base}/api/tags")
                r.raise_for_status()
                data = r.json()
        except httpx.TimeoutException as exc:
            raise LLMError("timeout") from exc
        except httpx.HTTPError as exc:
            raise LLMError("unreachable", str(exc)[:200]) from exc
        except ValueError as exc:
            raise LLMError("unreachable", "not an Ollama server") from exc

        out: list[ModelOption] = []
        for m in data.get("models") or []:
            caps = m.get("capabilities")
            if isinstance(caps, list) and caps and "completion" not in caps:
                continue  # embedding-only models
            name = m.get("name") or m.get("model")
            if not name:
                continue
            size = (m.get("details") or {}).get("parameter_size") or ""
            out.append(ModelOption(id=name, label=f"{name} ({size})" if size else name))
        return out

    async def generate(
        self, *, model: str, system: str, prompt: str, schema: type[T], effort: Effort
    ) -> LLMResult[T]:
        import httpx

        await self._guard()
        started = time.monotonic()
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "format": schema.model_json_schema(),
            "stream": False,
            # The prompt carries the household's dish library; the default 2-4k
            # context window would silently truncate it.
            "options": {"num_ctx": 32_768},
        }
        if await self._can_think(model):
            # Thinking models reason before answering unless told otherwise; on
            # modest hardware that multiplies the wait. Only "Grondig" allows it.
            body["think"] = effort == "high"
        try:
            async with httpx.AsyncClient(timeout=_OLLAMA_TIMEOUT_S) as client:
                r = await client.post(f"{self._base}/api/chat", json=body)
        except httpx.TimeoutException as exc:
            raise LLMError("timeout") from exc
        except httpx.HTTPError as exc:
            raise LLMError("unreachable", str(exc)[:200]) from exc
        if r.status_code == 404:
            raise LLMError("model", r.text[:200])
        if r.status_code >= 400:
            raise LLMError("unknown", f"HTTP {r.status_code}: {r.text[:200]}")
        try:
            data = r.json()
        except ValueError as exc:
            raise LLMError("output", "invalid JSON envelope") from exc
        value = _validate(schema, (data.get("message") or {}).get("content"))
        usage = Usage(data.get("prompt_eval_count") or 0, data.get("eval_count") or 0)
        return LLMResult(value, usage, model, time.monotonic() - started)


# ── Factory ────────────────────────────────────────────────────────────────────


def make_provider(name: str, *, api_key: str = "", base_url: str = "") -> Provider:
    if name == "anthropic":
        return AnthropicProvider(api_key)
    if name == "openai":
        return OpenAIProvider(api_key)
    if name == "ollama":
        return OllamaProvider(base_url)
    raise LLMError("config", f"unknown provider {name!r}")
