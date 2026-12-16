"""What the API needs, built once. The API process holds the SANDBOX reader only: the schema comes
from a snapshot file written by a setup job that held the owner credentials (scripts/extract_schema.py)."""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from typing import Any

from text2sql.api.store import HistoryStore
from text2sql.schema.models import SchemaInfo

log = logging.getLogger(__name__)


@dataclass
class Services:
    pipeline: Any                       # QueryPipeline
    schema: SchemaInfo
    store: HistoryStore
    join_hints: list[dict] = field(default_factory=list)
    api_key: str | None = None          # when set, every /v1 request must send it as X-API-Key
    # The pipeline is NOT thread-safe: the LLM client's throttle and its timeout-pool swap are shared
    # state. FastAPI runs sync endpoints in a thread pool, so queries are serialised here.
    lock: threading.Lock = field(default_factory=threading.Lock)


def build_services() -> Services:
    """Production wiring from the environment. Fails loudly, with the fix, when something is missing."""
    from text2sql.execution import build_pipeline
    from text2sql.llm import LLMAuthError, OpenRouterLLM, get_openrouter_key
    from text2sql.llm.base import UnconfiguredLLM
    from text2sql.prompt import load_semantic_layer
    from text2sql.sandbox import create_reader_engine
    from text2sql.schema import load_schema

    snapshot = os.environ.get("SCHEMA_SNAPSHOT", "schema.json")
    if not os.path.exists(snapshot):
        raise RuntimeError(f"schema snapshot {snapshot!r} not found. Run `python scripts/extract_schema.py` "
                           f"(a setup step that needs the owner credentials) and set SCHEMA_SNAPSHOT.")
    schema = load_schema(snapshot)
    reader = create_reader_engine()                     # verifies it is really the restricted role
    try:
        get_openrouter_key()
        llm = OpenRouterLLM()
    except LLMAuthError:
        log.warning("no OpenRouter key: starting without a language model (questions will return llm_unavailable)")
        llm = UnconfiguredLLM()
    pipeline = build_pipeline(reader, schema, llm)
    layer = load_semantic_layer("config/semantic_layer.yaml")
    hints = [{"left": h.left, "right": h.right, "note": h.note} for h in layer.join_hints]
    return Services(pipeline=pipeline, schema=schema, store=HistoryStore(os.environ.get("APP_DB_PATH", "data/app.db")),
                    join_hints=hints, api_key=os.environ.get("API_KEY") or None)
