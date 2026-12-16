"""Provider-neutral pieces of the LLM layer: results, errors, JSON parsing, a fake for tests.

Every LLM call in the project goes through an object with this method:

    complete(purpose=..., system=..., user=..., schema=SomePydanticModel) -> LLMResult

The reply is ALWAYS validated against `schema`. A reply that is not valid JSON for the
schema is treated exactly like a failed call (the next model is tried).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Generic, Literal, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)

Outcome = Literal["ok", "rate_limited", "invalid_json", "empty", "error"]


@dataclass(frozen=True)
class Attempt:
    """One try against one model. Kept for the audit log and for debugging fallbacks."""

    model: str
    mode: str
    outcome: Outcome
    detail: str = ""


@dataclass(frozen=True)
class LLMResult(Generic[T]):
    value: T
    model: str  # the model that actually produced the answer
    cached: bool
    attempts: list[Attempt] = field(default_factory=list)


class LLMError(RuntimeError):
    """Every model in the chain failed. `attempts` says how each one failed."""

    def __init__(self, message: str, attempts: list[Attempt] | None = None):
        super().__init__(message)
        self.attempts = attempts or []


class LLMAuthError(LLMError):
    """The API key was rejected. Retrying other models would not help."""


class RateLimitedEverywhere(LLMError):
    """Several models in a row returned 429: almost certainly the account-wide daily cap."""


class QuotaExhausted(LLMError):
    """Out of credits / daily quota (HTTP 402). Retrying other models would not help."""


class LLM(Protocol):
    def complete(self, *, purpose: str, system: str, user: str, schema: type[T]) -> LLMResult[T]: ...


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def parse_json_reply(text: str | None, schema: type[T]) -> T:
    """Parse a model reply into `schema`. Tolerates ```json fences and prose around the
    object, because free models often add them. Raises ValueError on anything invalid."""
    if not text or not text.strip():
        raise ValueError("empty reply")
    cleaned = _FENCE.sub("", text.strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in reply")
    try:
        data = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc
    try:
        return schema.model_validate(data)
    except ValidationError as exc:
        raise ValueError(f"JSON does not match {schema.__name__}: {exc.error_count()} error(s)") from exc


class FakeLLM:
    """Scripted LLM for tests: no network, no cost, fully deterministic.

    `responder(purpose, system, user)` returns a dict (validated against the schema like a
    real reply), a raw string (parsed like a real reply), or raises an exception."""

    def __init__(self, responder: Callable[[str, str, str], Any], model: str = "fake/model"):
        self.responder = responder
        self.model = model
        self.calls: list[dict[str, str]] = []

    def complete(self, *, purpose: str, system: str, user: str, schema: type[T],
                 avoid_models: frozenset[str] = frozenset()) -> LLMResult[T]:
        self.calls.append({"purpose": purpose, "system": system, "user": user,
                           "avoid_models": frozenset(avoid_models)})
        reply = self.responder(purpose, system, user)
        text = reply if isinstance(reply, str) else json.dumps(reply)
        try:
            value = parse_json_reply(text, schema)
        except ValueError as exc:
            raise LLMError(str(exc), [Attempt(self.model, "fake", "invalid_json", str(exc))]) from exc
        return LLMResult(value=value, model=self.model, cached=False,
                         attempts=[Attempt(self.model, "fake", "ok")])


class UnconfiguredLLM:
    """Stands in when no API key is set: the service still starts, edited SQL, history and the schema work, and a
    question gets the typed outcome `llm_unavailable` that says what is missing."""

    def complete(self, **kwargs: Any) -> LLMResult:
        raise LLMAuthError("No OpenRouter key is configured: set OPENROUTER_API_KEY to ask questions in English")


class AvoidingLLM:
    """Wraps an LLM so every call asks it to prefer models OTHER than `avoid_models` (Step 11: the
    second, independent SQL candidate should come from a different model than the first when the
    chain allows it). It is a preference, not a guarantee: if only the avoided model is left it
    is used, and the caller can see which model answered (LLMResult.model)."""

    def __init__(self, inner: Any, avoid_models: set[str] | frozenset[str]):
        self.inner = inner
        self.avoid_models = frozenset(avoid_models)

    def complete(self, **kwargs: Any) -> LLMResult:
        return self.inner.complete(**kwargs, avoid_models=self.avoid_models)
