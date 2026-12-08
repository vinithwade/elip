"""Provider-agnostic LLM access with schema validation, caching, retries and cost logging.

All model calls in the product go through `Gateway.json`. Route handlers never call a
provider directly, so switching models or adding a provider is a one-file change.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from .. import db
from ..config import settings
from .pricing import completion_cost

DEFAULT_MODELS = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-haiku-20241022",
}


class LLMUnavailable(RuntimeError):
    """Raised when no provider is configured and no local fallback was supplied."""


@dataclass
class LLMResult:
    data: dict[str, Any]
    model: str
    prompt_version: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    cached: bool = False
    latency_ms: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


class Gateway:
    def __init__(self) -> None:
        self.provider = settings.llm_provider
        self.model = settings.llm_model or DEFAULT_MODELS.get(self.provider, "")

    async def json(
        self,
        *,
        prompt_version: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        model: str | None = None,
        fake: Callable[[], dict[str, Any]] | None = None,
        use_cache: bool = True,
    ) -> LLMResult:
        model = model or self.model

        # Local deterministic path: no key, no cost, no cache. Used by tests and demos.
        if self.provider == "none":
            if fake is None:
                raise LLMUnavailable("LLM_PROVIDER=none and no local fallback was provided")
            return LLMResult(data=fake(), model="local-heuristic", prompt_version=prompt_version)

        key = self._key(prompt_version, model, system, user)
        if use_cache:
            cached = await self._read_cache(key)
            if cached is not None:
                return LLMResult(
                    data=cached, model=model, prompt_version=prompt_version, cached=True
                )

        started = time.monotonic()
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                raw, inp, out = await self._call(model, system, user, schema, attempt > 0)
                data = json.loads(raw)
                result = LLMResult(
                    data=data,
                    model=model,
                    prompt_version=prompt_version,
                    input_tokens=inp,
                    output_tokens=out,
                    cost_usd=completion_cost(model, inp, out),
                    latency_ms=int((time.monotonic() - started) * 1000),
                )
                if use_cache:
                    await self._write_cache(key, data, model)
                await self._log_usage(result)
                return result
            except (json.JSONDecodeError, ValueError, KeyError, httpx.HTTPError) as exc:
                last_error = exc
                if attempt == 0:
                    continue
                if settings.llm_fallback_model and model != settings.llm_fallback_model:
                    try:
                        return await self.json(
                            prompt_version=prompt_version,
                            system=system,
                            user=user,
                            schema=schema,
                            model=settings.llm_fallback_model,
                            fake=fake,
                            use_cache=use_cache,
                        )
                    except Exception as fallback_exc:  # noqa: BLE001
                        last_error = fallback_exc
        raise LLMUnavailable(f"LLM call failed for {prompt_version}: {last_error}")

    # ------------------------------------------------------------------ providers

    async def _call(
        self, model: str, system: str, user: str, schema: dict[str, Any], repair: bool
    ) -> tuple[str, int, int]:
        if repair:
            user = user + "\n\nYour previous reply was not valid JSON for the schema. Reply with JSON only."
        if self.provider == "openai":
            return await self._openai(model, system, user, schema)
        if self.provider == "anthropic":
            return await self._anthropic(model, system, user, schema)
        raise LLMUnavailable(f"unknown LLM_PROVIDER {self.provider!r}")

    async def _openai(
        self, model: str, system: str, user: str, schema: dict[str, Any]
    ) -> tuple[str, int, int]:
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {"name": "result", "strict": True, "schema": schema},
                    },
                    "temperature": 0,
                },
            )
            resp.raise_for_status()
            body = resp.json()
            usage = body.get("usage", {})
            return (
                body["choices"][0]["message"]["content"],
                usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0),
            )

    async def _anthropic(
        self, model: str, system: str, user: str, schema: dict[str, Any]
    ) -> tuple[str, int, int]:
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": settings.anthropic_api_key,
                    "anthropic-version": "2023-06-01",
                },
                json={
                    "model": model,
                    "max_tokens": 4096,
                    "system": system,
                    "messages": [{"role": "user", "content": user}],
                    "tools": [{"name": "emit", "description": "Return the result", "input_schema": schema}],
                    "tool_choice": {"type": "tool", "name": "emit"},
                },
            )
            resp.raise_for_status()
            body = resp.json()
            for block in body.get("content", []):
                if block.get("type") == "tool_use":
                    usage = body.get("usage", {})
                    return (
                        json.dumps(block["input"]),
                        usage.get("input_tokens", 0),
                        usage.get("output_tokens", 0),
                    )
            raise ValueError("no tool_use block in Anthropic response")

    # ------------------------------------------------------------------ cache/log

    @staticmethod
    def _key(prompt_version: str, model: str, system: str, user: str) -> str:
        digest = hashlib.sha256(f"{prompt_version}|{model}|{system}|{user}".encode()).hexdigest()
        return digest

    async def _read_cache(self, key: str) -> dict[str, Any] | None:
        try:
            row = await db.fetchrow("select response from llm_cache where key = $1", key)
        except RuntimeError:
            return None
        return row["response"] if row else None

    async def _write_cache(self, key: str, data: dict[str, Any], model: str) -> None:
        try:
            await db.execute(
                """insert into llm_cache (key, response, model) values ($1, $2, $3)
                   on conflict (key) do update set response = excluded.response,
                                                  model = excluded.model,
                                                  created_at = now()""",
                key,
                data,
                model,
            )
        except RuntimeError:
            return

    async def _log_usage(self, result: LLMResult) -> None:
        from ..observability import LLM_SPEND

        LLM_SPEND.inc(result.cost_usd)
        try:
            await db.execute(
                "insert into event (name, props) values ('llm_usage', $1)",
                {
                    "prompt_version": result.prompt_version,
                    "model": result.model,
                    "input_tokens": result.input_tokens,
                    "output_tokens": result.output_tokens,
                    "cost_usd": round(result.cost_usd, 6),
                    "latency_ms": result.latency_ms,
                },
            )
        except RuntimeError:
            return


gateway = Gateway()
