"""Disk cache of validated LLM replies, keyed by the exact request.

Why: the free tier allows ~50 requests/day. Re-running a question, a script or an eval
should not spend quota on an answer we already have; it also makes reruns repeatable.
The key does NOT include the model list (models come and go); the stored entry records
which model answered.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any


def cache_key(purpose: str, system: str, user: str, schema_json: dict[str, Any]) -> str:
    payload = json.dumps(
        {"purpose": purpose, "system": system, "user": user, "schema": schema_json},
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


class ResponseCache:
    def __init__(self, directory: str | Path = ".cache/llm/responses"):
        self.dir = Path(directory)

    def get(self, key: str) -> dict[str, Any] | None:
        path = self.dir / f"{key}.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            return None  # a corrupt entry is just a miss

    def put(self, key: str, value: dict[str, Any], model: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / f"{key}.tmp"
        tmp.write_text(json.dumps({"model": model, "value": value}))
        os.replace(tmp, self.dir / f"{key}.json")  # atomic
