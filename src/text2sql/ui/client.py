"""A thin client for the HTTP API. The UI talks to the API over HTTP only: it holds no database
credentials, no LLM key and no pipeline, so it can be a different container (Step 18)."""
from __future__ import annotations

import os
from typing import Any

import httpx

OVERRIDE: Any = None      # tests (and embedders) can inject any object with .get/.post, e.g. a FastAPI TestClient


class ApiError(RuntimeError):
    def __init__(self, status: int, detail: str):
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


class ApiClient:
    def __init__(self, http: Any, session_id: str, api_key: str | None = None):
        self.http = http
        self.headers = {"X-Session-Id": session_id, **({"X-API-Key": api_key} if api_key else {})}

    def _call(self, method: str, path: str, **kw: Any) -> dict[str, Any]:
        try:
            r = getattr(self.http, method)(path, headers=self.headers, **kw)
        except httpx.HTTPError as exc:
            raise ApiError(0, f"cannot reach the API (if the app has just started, give it a few minutes): {exc}") from exc
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except Exception:  # noqa: BLE001
                detail = r.text
            raise ApiError(r.status_code, str(detail))
        return r.json()

    def query(self, question: str) -> dict[str, Any]:
        return self._call("post", "/v1/query", json={"question": question})

    def clarify(self, question: str, query_id: str, choice: int) -> dict[str, Any]:
        return self._call("post", "/v1/query", json={"question": question, "clarify_query_id": query_id, "choice": choice})

    def run_sql(self, sql: str, question: str | None = None) -> dict[str, Any]:
        return self._call("post", "/v1/sql", json={"sql": sql, "question": question})

    def history(self, limit: int = 30) -> list[dict[str, Any]]:
        return self._call("get", "/v1/history", params={"limit": limit})["queries"]

    def history_item(self, query_id: str) -> dict[str, Any]:
        return self._call("get", f"/v1/history/{query_id}")

    def schema(self) -> dict[str, Any]:
        return self._call("get", "/v1/schema")

    def feedback(self, query_id: str, verdict: str, comment: str | None = None, corrected_sql: str | None = None) -> dict[str, Any]:
        return self._call("post", "/v1/feedback", json={"query_id": query_id, "verdict": verdict, "comment": comment or None,
                                                         "corrected_sql": corrected_sql or None})


def get_client(session_id: str) -> ApiClient:
    key = os.environ.get("TEXT2SQL_API_KEY") or None
    if OVERRIDE is not None:
        return ApiClient(OVERRIDE, session_id, key)
    base = os.environ.get("TEXT2SQL_API_URL", "http://localhost:8000")
    return ApiClient(httpx.Client(base_url=base, timeout=httpx.Timeout(180.0, connect=5.0)), session_id, key)
