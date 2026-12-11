"""OpenRouter client: one key, a fallback chain over free models, validated JSON replies.

Account policy (decision D2): exactly ONE OpenRouter key is used. OpenRouter's terms
(section 7(3)) forbid multiple accounts to get around use limits, and their docs say extra
accounts/keys do not change limits. This client therefore never switches accounts; when
models are rate-limited it moves to the next MODEL, and when every model is exhausted it
raises instead of trying another key.
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

import openai
from dotenv import load_dotenv

from text2sql.llm.base import (
    Attempt,
    RateLimitedEverywhere,
    LLMAuthError,
    LLMError,
    LLMResult,
    QuotaExhausted,
    T,
    parse_json_reply,
)
from text2sql.llm.cache import ResponseCache, cache_key
from text2sql.llm.discovery import FreeModel, discover_free_models

BASE_URL = "https://openrouter.ai/api/v1"


class CallDeadlineExceeded(Exception):
    """One model call took longer than the hard deadline."""


def get_openrouter_key() -> str:
    """OPENROUTER_API_KEY, else OPENROUTER_API_KEY_1. Never any other account's key."""
    load_dotenv()
    key = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPENROUTER_API_KEY_1")
    if not key:
        raise LLMAuthError("No OpenRouter key: set OPENROUTER_API_KEY (or OPENROUTER_API_KEY_1) in .env")
    return key


class OpenRouterLLM:
    def __init__(
        self,
        models: list[FreeModel] | None = None,
        api_key: str | None = None,
        cache: ResponseCache | None = None,
        max_tokens: int = 4096,  # reasoning models spend tokens before answering
        timeout: float = 90.0,  # httpx timeout: applies BETWEEN bytes, not to the whole call
        # Hard wall-clock limit for one model call. Needed because the per-read timeout
        # above never fires while the server keeps the connection alive (observed: a call
        # stalled for ~30 minutes in the Step 5 live run). Exceeding it moves to the next model.
        call_deadline_s: float = 60.0,
        min_interval_s: float = 3.1,  # free tier: 20 requests/minute
        client: Any | None = None,  # injectable for tests
        # The free DAILY cap is per account, so once it is hit every model returns 429.
        # After this many consecutive rate-limited models, stop instead of sleeping through
        # the whole chain. Trade-off: may stop early if only a few models are throttled.
        max_consecutive_rate_limits: int = 3,
    ):
        self.models = models if models is not None else discover_free_models()
        if not self.models:
            raise LLMError("No free OpenRouter models with structured output are available")
        self.cache = cache if cache is not None else ResponseCache()
        self.max_tokens = max_tokens
        self.min_interval_s = min_interval_s
        self.max_consecutive_rate_limits = max_consecutive_rate_limits
        self.call_deadline_s = call_deadline_s
        # One worker per client; a timed-out call keeps running in its thread until the server
        # gives up, so a fresh pool is made after a timeout to keep the next call unblocked.
        self._pool = ThreadPoolExecutor(max_workers=1)
        self._last_call = 0.0
        self._client = client or openai.OpenAI(
            base_url=BASE_URL, api_key=api_key or get_openrouter_key(), timeout=timeout,
            max_retries=0,  # WE decide what happens on failure: move to the next model
            default_headers={"X-OpenRouter-Title": "text-to-sql-guardrails"},
        )

    # ------------------------------------------------------------------ public
    def complete(self, *, purpose: str, system: str, user: str, schema: type[T],
                 avoid_models: frozenset[str] = frozenset()) -> LLMResult[T]:
        """`avoid_models` (Step 11): try every other model first and the avoided ones last. A cached
        reply that an avoided model gave is treated as a miss, otherwise the preference would be
        silently defeated by the cache (the cache key does not include the model)."""
        schema_json = schema.model_json_schema()
        key = cache_key(purpose, system, user, schema_json)
        hit = self.cache.get(key)
        if hit is not None and hit.get("model") not in avoid_models:
            try:
                value = schema.model_validate(hit["value"])
                return LLMResult(value=value, model=hit["model"], cached=True)
            except Exception:  # noqa: BLE001 - stale entry for an old schema: treat as a miss
                pass

        attempts: list[Attempt] = []
        consecutive_429 = 0
        chain = sorted(self.models, key=lambda m: m.id in avoid_models) if avoid_models else self.models  # stable
        for m in chain:
            try:
                text, served_by = self._call(m, system, user, schema, schema_json)
            except openai.AuthenticationError as exc:
                raise LLMAuthError("OpenRouter rejected the API key", attempts) from exc
            except openai.RateLimitError as exc:
                attempts.append(Attempt(m.id, m.mode, "rate_limited", _short(exc)))
                consecutive_429 += 1
                if consecutive_429 >= self.max_consecutive_rate_limits:
                    raise RateLimitedEverywhere(
                        f"{consecutive_429} free models in a row were rate-limited: the account's "
                        f"daily free limit (50/day, or 1000/day after $10 of credits on THIS "
                        f"account) is the likely cause. Wait for the UTC reset.", attempts) from exc
                continue
            except openai.APIStatusError as exc:
                if exc.status_code == 402:
                    raise QuotaExhausted("OpenRouter: payment required / quota exhausted", attempts) from exc
                attempts.append(Attempt(m.id, m.mode, "error", f"HTTP {exc.status_code}: {_short(exc)}"))
                continue
            except (openai.APIConnectionError, openai.APITimeoutError) as exc:
                attempts.append(Attempt(m.id, m.mode, "error", _short(exc)))
                continue
            except CallDeadlineExceeded:
                attempts.append(Attempt(m.id, m.mode, "error",
                                        f"no reply within {self.call_deadline_s:.0f}s (hard deadline)"))
                continue
            consecutive_429 = 0
            if not text or not text.strip():
                attempts.append(Attempt(m.id, m.mode, "empty", "no content (reasoning may have used max_tokens)"))
                continue
            try:
                value = parse_json_reply(text, schema)
            except ValueError as exc:
                attempts.append(Attempt(m.id, m.mode, "invalid_json", str(exc)[:200]))
                continue
            attempts.append(Attempt(served_by, m.mode, "ok"))
            self.cache.put(key, value.model_dump(mode="json"), served_by)
            return LLMResult(value=value, model=served_by, cached=False, attempts=attempts)

        rate_limited = sum(a.outcome == "rate_limited" for a in attempts)
        raise LLMError(
            f"All {len(self.models)} free models failed for '{purpose}' "
            f"({rate_limited} rate-limited). If this is the daily free limit, wait for the "
            f"UTC reset or add credits to the SAME account.",
            attempts,
        )

    # ------------------------------------------------------------------ internals
    def _throttle(self) -> None:
        wait = self.min_interval_s - (time.monotonic() - self._last_call)
        if wait > 0:
            time.sleep(wait)
        self._last_call = time.monotonic()

    def _call(self, m: FreeModel, system: str, user: str, schema: type[T],
              schema_json: dict[str, Any]) -> tuple[str | None, str]:
        """Returns (reply text, model id that served it)."""
        instructions = (
            f"{system}\n\nRespond with ONLY a JSON object that matches this JSON schema "
            f"(no prose, no code fences):\n{json.dumps(schema_json)}"
        )
        kwargs: dict[str, Any] = {
            "model": m.id,
            "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": user}],
            "max_tokens": self.max_tokens,
            "temperature": 0,
        }
        if m.mode == "json_schema":
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": schema.__name__, "strict": True, "schema": schema_json},
            }
            kwargs["extra_body"] = {"provider": {"require_parameters": True}}
        elif m.mode == "json_object":
            kwargs["response_format"] = {"type": "json_object"}
        else:  # tool mode: the "arguments" of one forced function call are our JSON
            kwargs["tools"] = [{"type": "function", "function": {
                "name": "submit", "description": f"Submit the {schema.__name__}.",
                "parameters": schema_json}}]
            kwargs["tool_choice"] = {"type": "function", "function": {"name": "submit"}}

        self._throttle()
        future = self._pool.submit(self._client.chat.completions.create, **kwargs)
        try:
            resp = future.result(timeout=self.call_deadline_s)
        except FutureTimeout:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = ThreadPoolExecutor(max_workers=1)
            raise CallDeadlineExceeded(m.id) from None
        served_by = getattr(resp, "model", None) or m.id
        if not resp.choices:
            return None, served_by
        msg = resp.choices[0].message
        if m.mode == "tool" and getattr(msg, "tool_calls", None):
            return msg.tool_calls[0].function.arguments, served_by
        return msg.content, served_by


def _short(exc: Exception) -> str:
    return str(exc).replace("\n", " ")[:200]
