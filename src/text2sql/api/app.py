"""The HTTP API (Step 13).

    POST /v1/query     a question (or a clarification choice) -> SQL, rows, confidence, warnings
    POST /v1/sql       edited SQL -> the same guardrail + sandbox, no LLM, never 'high' confidence
    GET  /v1/schema    the schema; personal-data columns are listed as restricted, without values
    GET  /v1/history   this session's past queries (newest first); GET /v1/history/{id} for one
    POST /v1/feedback  correct / incorrect for a query of this session
    GET  /healthz

Design choices
  * Every typed pipeline outcome is HTTP 200 with the outcome in the body (a blocked query is an
    answer, not a transport error). 4xx is for malformed requests, 401 for a missing API key.
  * Sessions are an opaque client-chosen id in `X-Session-Id` (decision D8: no accounts). History and
    feedback are scoped to it; another session's id is a 404, never a 403, so ids cannot be probed.
  * Nothing the client sends is trusted as SQL except POST /v1/sql, which is guardrailed like model SQL.
"""
from __future__ import annotations

import hmac
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request

from text2sql.ambiguity.models import InterpretationOption
from text2sql.api.models import SESSION_ID, FeedbackRequest, QueryRequest, SqlRequest
from text2sql.api.services import Services, build_services


def describe_schema(services: Services) -> dict[str, Any]:
    tables = []
    for t in services.schema.tables:
        cols = []
        for c in t.columns:
            col: dict[str, Any] = {"name": c.name, "type": c.type, "nullable": c.nullable, "primary_key": c.is_primary_key,
                                   "comment": c.comment, "restricted": c.sensitive}
            if not c.sensitive:                      # personal-data columns: no samples, no ranges, no statistics
                col.update(sample_values=c.sample_values, min=c.min_value, max=c.max_value, null_fraction=c.null_fraction)
            cols.append(col)
        tables.append({"name": t.name, "comment": t.comment, "row_estimate": t.row_estimate, "primary_key": t.primary_key,
                       "foreign_keys": [fk.model_dump() for fk in t.foreign_keys], "columns": cols})
    return {"schema": services.schema.schema_name, "fingerprint": services.schema.structure_fingerprint,
            "tables": tables, "join_hints": services.join_hints}


def create_app(services: Services | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # In a container, build everything at startup: a bad credential or a missing snapshot should fail
        # the health check, not the first user's request. (Tests inject services and skip this.)
        if app.state.services is None and os.environ.get("API_EAGER_START") == "1":
            app.state.services = build_services()
        yield

    app = FastAPI(title="Text-to-SQL with guardrails and hallucination detection", version="1.0", lifespan=lifespan)
    app.state.services = services

    def svc(request: Request) -> Services:
        if request.app.state.services is None:
            try:
                request.app.state.services = build_services()
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(503, f"service not ready: {exc}") from exc
        return request.app.state.services

    def guard(request: Request, x_api_key: str | None = Header(default=None)) -> Services:
        s = svc(request)
        if s.api_key and not (x_api_key and hmac.compare_digest(x_api_key, s.api_key)):
            raise HTTPException(401, "missing or wrong X-API-Key")
        return s

    def session(x_session_id: str | None = Header(default=None)) -> str:
        if not x_session_id or not SESSION_ID.match(x_session_id):
            raise HTTPException(422, "send an X-Session-Id header: 8-64 characters from A-Z a-z 0-9 _ -")
        return x_session_id

    def package(s: Services, sid: str, kind: str, question: str | None, response) -> dict[str, Any]:
        body = response.model_dump(mode="json")
        body["query_id"] = s.store.add(sid, kind, question, body)
        return body

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/query", response_model=None)
    def query(req: QueryRequest, s: Services = Depends(guard), sid: str = Depends(session)) -> dict[str, Any]:
        if req.clarify_query_id is not None:
            prior = s.store.get(sid, req.clarify_query_id)
            if prior is None:
                raise HTTPException(404, "no such query in this session")
            options = prior["response"].get("clarification") or []
            if prior["outcome"] != "needs_clarification" or not options:
                raise HTTPException(409, "that query did not ask a clarifying question")
            if req.choice is None or req.choice >= len(options):
                raise HTTPException(422, f"choice must be 0..{len(options) - 1}")
            question = prior["question"]
            with s.lock:
                resp = s.pipeline.clarify(question, InterpretationOption.model_validate(options[req.choice]))
            return package(s, sid, "query", question, resp)
        with s.lock:
            resp = s.pipeline.run(req.question)
        return package(s, sid, "query", req.question, resp)

    @app.post("/v1/sql", response_model=None)
    def run_sql(req: SqlRequest, s: Services = Depends(guard), sid: str = Depends(session)) -> dict[str, Any]:
        with s.lock:
            resp = s.pipeline.run_user_sql(req.sql, req.question)
        return package(s, sid, "sql", req.question, resp)

    @app.get("/v1/schema", response_model=None)
    def schema(s: Services = Depends(guard)) -> dict[str, Any]:
        return describe_schema(s)

    @app.get("/v1/history", response_model=None)
    def history(limit: int = Query(default=50, ge=1, le=200), s: Services = Depends(guard), sid: str = Depends(session)) -> dict[str, Any]:
        return {"session_id": sid, "queries": s.store.list(sid, limit)}

    @app.get("/v1/history/{query_id}", response_model=None)
    def history_item(query_id: str, s: Services = Depends(guard), sid: str = Depends(session)) -> dict[str, Any]:
        rec = s.store.get(sid, query_id)
        if rec is None:
            raise HTTPException(404, "no such query in this session")
        return {"query_id": query_id, "created_at": rec["created_at"], "kind": rec["kind"], "verdict": rec["verdict"],
                "response": rec["response"]}

    @app.post("/v1/feedback", response_model=None)
    def feedback(req: FeedbackRequest, s: Services = Depends(guard), sid: str = Depends(session)) -> dict[str, Any]:
        if not s.store.set_feedback(sid, req.query_id, req.verdict, req.comment, req.corrected_sql):
            raise HTTPException(404, "no such query in this session")
        return {"ok": True, "query_id": req.query_id, "verdict": req.verdict}

    return app


app = create_app()          # `uvicorn text2sql.api.app:app` builds the services on the first request
