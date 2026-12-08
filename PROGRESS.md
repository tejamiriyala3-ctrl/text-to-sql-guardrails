# PROGRESS

**Read this file first at the start of every session, before doing anything else.**
Companion file: `PROJECT_JOURNAL.md` (append-only, full detail). Spec: `Project_2_Text_to_SQL.docx`.

Last updated: 2026-12-08 (Steps 1–2 complete; 43 tests passing; next: explain step 3)

## Working protocol
- `explain step N` → no code, full explanation, then stop.
- `build step N` → code + test + run + walkthrough, update this file and the journal, give 3 quiz questions (2 scenario, 1 conceptual), then stop.
- Quiz (changed by user 2026-12-08): give the 3 questions only. The user answers them elsewhere. Do NOT ask for answers, grade, or gate the next step on them. A step is ticked when explained + built + questions issued.
- Never skip ahead, never build without "build step N", flag wrong spec content, don't invent APIs.
- Steps 19–20: produce demo script + README narrative only; user records the video.

## Environment (checked 2026-12-07)
- macOS (Darwin 25.6.0). Python default 3.14.3; 3.13 at /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13. No 3.11/3.12.
- Docker 29.9.2 installed. No `uv`, no `psql`.
- `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` not set.
- Not a git repository.

## Decisions
| # | Decision | Status |
|---|---|---|
| D1 | PostgreSQL vs DuckDB | DECIDED 2026-12-07: PostgreSQL (user accepted recommendation) |
| D2 | LLM provider/model | OPEN, needed before Step 4 build (rec: Claude). Not yet answered. API key needed then |
| D3 | Sample dataset | DECIDED 2026-12-07: synthetic e-commerce, ~12–15 tables, planted traps |
| D4 | Streamlit vs React | OPEN, can defer to before Step 14 (rec: Streamlit) |
| D5 | Embedding model for schema filter | OPEN, can defer to before Step 3 (rec: local sentence-transformers) |
| D6 | Python version / tooling | DECIDED 2026-12-07: Python 3.12/3.13 venv + pip + pyproject.toml (3.13 is installed; will use it) |
| D7 | Repo layout; Postgres-only compose from Step 1 | DECIDED 2026-12-07: `src/` package + `tests/` + compose with only Postgres in Step 1 |
| D8 | Auth/session model | OPEN, can defer to before Step 13 |
| D9 | Eval-set separation discipline | OPEN, can defer to before Step 16 |

## Steps
Legend: E = explained, B = built, Q = quiz questions issued.

| Step | Phase | Name | E | B | Q |
|---|---|---|---|---|---|
| 1 | 1 | Auto-extract the database schema | x | x | issued (answered externally) |
| 2 | 1 | Dynamic prompt constructor | x | x | issued (answered externally) |
| 3 | 1 | Schema filtering | | | |
| 4 | 1 | Handle ambiguity explicitly | | | |
| 5 | 2 | Generate SQL with structured output | | | |
| 6 | 2 | Guardrail middleware | | | |
| 7 | 2 | Query sandboxing | | | |
| 8 | 2 | Execution layer | | | |
| 9 | 3 | SQL-to-question verification | | | |
| 10 | 3 | Result sanity checking | | | |
| 11 | 3 | Multi-query validation | | | |
| 12 | 3 | Confidence scoring | | | |
| 13 | 4 | API endpoints | | | |
| 14 | 4 | Frontend | | | |
| 15 | 4 | Feedback loop | | | |
| 16 | 5 | Golden query dataset | | | |
| 17 | 5 | Automated evals | | | |
| 18 | 5 | Containerize and document | | | |
| 19 | 6 | Demo script | | | |
| 20 | 6 | README narrative | | | |

## Files created
| File | Purpose | Step |
|---|---|---|
| PROGRESS.md | This tracker | setup |
| PROJECT_JOURNAL.md | Append-only journal: overview, architecture, stack, decisions, spec critique, per-step sections | setup |
| pyproject.toml, .env.example, .env, .gitignore | Package config, local DB creds (gitignored .env) | 1 |
| docker-compose.yml | Postgres 16 service (api/ui added in Step 18) | 1 |
| db/schema.sql | 13-table e-commerce DDL, comments, planted traps | 1 |
| db/seed.py | Deterministic synthetic data (20k orders), runs ANALYZE | 1 |
| src/text2sql/config.py | ExtractorConfig, get_database_url | 1 |
| src/text2sql/schema/models.py | SchemaInfo/TableInfo/ColumnInfo/ForeignKeyInfo + fingerprint | 1 |
| src/text2sql/schema/profiling.py | Column kind, row estimate, null/min/max/samples | 1 |
| src/text2sql/schema/extractor.py | readonly_connection, extract_schema | 1 |
| src/text2sql/schema/store.py | save/load schema.json with fingerprint check | 1 |
| scripts/extract_schema.py | CLI to write schema.json | 1 |
| tests/test_extractor.py | 19 tests against the live DB | 1 |
| config/semantic_layer.yaml | Conventions, column descriptions, join hint, glossary (+ ambiguous 'revenue' for Step 4) | 2 |
| config/few_shot_examples.yaml | 4 DB-verified few-shot examples | 2 |
| src/text2sql/prompt/models.py | SemanticLayer, GlossaryTerm, JoinHint, FewShotExample, PromptConfig, Prompt, PromptMeta | 2 |
| src/text2sql/prompt/semantic_layer.py | YAML loading (safe_load) + validation against schema | 2 |
| src/text2sql/prompt/render.py | Pure rendering functions | 2 |
| src/text2sql/prompt/builder.py | PromptBuilder, sanitize_question, budget trimming | 2 |
| scripts/show_prompt.py | Print the prompt for a question | 2 |
| tests/conftest.py | Shared engine/schema fixtures (moved from Step 1 tests) | 2 |
| tests/test_prompt.py | 24 tests for Step 2 | 2 |
| .venv/ | Python 3.13.7 virtualenv (SQLAlchemy 2.1.10, psycopg 3.3.9, pydantic 2.14.4, PyYAML 6.0.4) | 1–2 |

## Quiz results
Answered externally by the user (protocol change 2026-12-08). Questions are recorded in PROJECT_JOURNAL.md under each step.
- Step 1: 3 questions issued 2026-12-07
- Step 2: 3 questions issued 2026-12-08

## Run state (for the next session)
- Postgres container `text2sql-db` may need `docker compose up -d --wait` (Docker Desktop must be running). Data persists in the `pgdata` volume; reseed with `.venv/bin/python db/seed.py`.
- Tests: `.venv/bin/python -m pytest -v` (43 pass).
- Inspect a prompt: `.venv/bin/python scripts/show_prompt.py "<question>"`.

## Open issues / revision notes
- Step 7 revision to do: switch the extractor onto the SELECT-only role and log a Revision note in the journal.
- Known gap: sensitivity detection is name/denylist based, so an oddly named free-text column (e.g. `memo_1`) would be sampled. Discussed in Step 1 quiz Q2.
- D2 (LLM provider) + API key needed before Step 4 is built. D5 (embedding model) needed before Step 3 is built.
- Step 2 decisions a–f applied with defaults (as-of 2025-12-31, no casing rule, shipments hint, 4 static examples, revenue ambiguous, PyYAML).
- Step 16 note: golden set must include questions spanning early 2024 (casing trap) and payments.paid_at reaches 2026-01-01.
- Spec critique C1–C16 is recorded in PROJECT_JOURNAL.md section 5. Revisit each at its step.
