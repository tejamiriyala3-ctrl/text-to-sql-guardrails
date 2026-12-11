"""LLM access layer (introduced in Step 4, shared by later steps)."""
from text2sql.llm.base import (
    LLM,
    Attempt,
    AvoidingLLM,
    FakeLLM,
    LLMAuthError,
    LLMError,
    LLMResult,
    QuotaExhausted,
    RateLimitedEverywhere,
    parse_json_reply,
)
from text2sql.llm.cache import ResponseCache, cache_key
from text2sql.llm.discovery import FreeModel, discover_free_models, select_free_models
from text2sql.llm.openrouter import OpenRouterLLM, get_openrouter_key

__all__ = [
    "LLM", "Attempt", "AvoidingLLM", "FakeLLM", "LLMAuthError", "LLMError", "LLMResult", "QuotaExhausted", "RateLimitedEverywhere",
    "parse_json_reply", "ResponseCache", "cache_key", "FreeModel", "discover_free_models",
    "select_free_models", "OpenRouterLLM", "get_openrouter_key",
]
