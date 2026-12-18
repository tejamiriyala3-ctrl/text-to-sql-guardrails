# PROGRESS

**Read this file first at the start of every session, before doing anything else.**
Companion file: `PROJECT_JOURNAL.md` (append-only, full detail). Spec: `Project_2_Text_to_SQL.docx`.

Last updated: 2026-12-16 (ALL 20 STEPS COMPLETE; 762 offline tests; live golden run 70/70 cases, 41/45 execution accuracy (36/45 as first scored), 60/60 adversarial SQL blocked, database unchanged; Steps 1–20 pushed to GitHub)

## Working protocol
- `explain step N` → no code, then stop. FORMAT FROM STEP 4 ONWARD (user, 2026-12-08): only (1) Why this step, (2) How this step works, (3) Important steps in this step, (4) Key words to remember, (5) Tools used. Nothing else (no Bigger Picture / Production Reality sections). Journal uses the same format.
- `build step N` → code + test + run + walkthrough, update this file and the journal, give 3 quiz questions (2 scenario, 1 conceptual), then stop.
- Quiz (changed by user 2026-12-08): give the 3 questions only. The user answers them elsewhere. Do NOT ask for answers, grade, or gate the next step on them. A step is ticked when explained + built + questions issued.
- Never skip ahead, never build without "build step N", flag wrong spec content, don't invent APIs.
- Steps 19–20: produce demo script + README narrative only; user records the video (the silent clips were later recorded by Claude at the user's request, see DEMO VIDEO below).

## Environment (checked 2026-12-07)
- macOS (Darwin 25.6.0). Python default 3.14.3; 3.13 at /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13. No 3.11/3.12.
- Docker 29.9.2 installed. No `uv`, no `psql`.
- `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` not set.
- Git repo (branch `main`), pushed 2026-12-08 to PUBLIC GitHub repo https://github.com/tejamiriyala3-ctrl/text-to-sql-guardrails (first commit 3d12637, Steps 1–2). The spec .docx is gitignored (course material); `.env` is gitignored.

## Decisions
| # | Decision | Status |
|---|---|---|
| D1 | PostgreSQL vs DuckDB | DECIDED 2026-12-07: PostgreSQL (user accepted recommendation) |
| D2 | LLM provider/model | DECIDED 2026-12-08 by user: OpenRouter (https://openrouter.ai/api/v1, OpenAI-compatible, Bearer key) using FREE `:free` models with OpenRouter's built-in `models` fallback array. ONE account, ONE key (`OPENROUTER_API_KEY` in .env). The user's two-account idea was not adopted: OpenRouter terms §7(3) forbid multiple accounts to bypass use limits, and their limits page says extra accounts/keys don't change limits. Exact free models chosen at Step 4/5 build from GET /api/v1/models (free + structured-output support). Sarvam was considered and dropped the same day |
| D3 | Sample dataset | DECIDED 2026-12-07: synthetic e-commerce, ~12–15 tables, planted traps |
| D4 | Streamlit vs React | OPEN, can defer to before Step 14 (rec: Streamlit) |
| D5 | Embedding model for schema filter | DECIDED 2026-12-08: fastembed 0.9.1 + BAAI/bge-small-en-v1.5 (local ONNX, 64 MB, cached in .cache/fastembed) |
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
| 3 | 1 | Schema filtering | x | x | issued (answered externally) |
| 4 | 1 | Handle ambiguity explicitly | x | x | issued (answered externally) |
| 5 | 2 | Generate SQL with structured output | x | x | issued (answered externally) |
| 6 | 2 | Guardrail middleware | x | x | issued (answered externally) |
| 7 | 2 | Query sandboxing | x | x | issued (answered externally) |
| 8 | 2 | Execution layer | x | x | issued (answered externally) |
| 9 | 3 | SQL-to-question verification | x | x | issued (answered externally) |
| 10 | 3 | Result sanity checking | x | x | issued (answered externally) |
| 11 | 3 | Multi-query validation | x | x | issued (answered externally) |
| 12 | 3 | Confidence scoring | x | x | issued (answered externally) |
| 13 | 4 | API endpoints | x | x | issued (answered externally) |
| 14 | 4 | Frontend | x | x | issued (answered externally) |
| 15 | 4 | Feedback loop | x | x | issued (answered externally) |
| 16 | 5 | Golden query dataset | x | x | issued (answered externally) |
| 17 | 5 | Automated evals | x | x | issued (answered externally) |
| 18 | 5 | Containerize and document | x | x | issued (answered externally) |
| 19 | 6 | Demo script | x | x | issued (answered externally) |
| 20 | 6 | README narrative | x | x | issued (answered externally) |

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
| config/table_recall_set.yaml | 26 labeled questions + 4 off-topic (TUNING set, not golden) | 3 |
| src/text2sql/retrieval/documents.py | Schema documents for embedding | 3 |
| src/text2sql/retrieval/embedder.py | FastEmbedEmbedder + content-addressed CachedEmbedder | 3 |
| src/text2sql/retrieval/join_graph.py | FK+hint graph, bridge closure | 3 |
| src/text2sql/retrieval/filter.py | SchemaFilter, FilterConfig, TableSelection | 3 |
| scripts/show_selection.py | Inspect a table selection (--distractors for scale demo) | 3 |
| tests/distractors.py, tests/__init__.py | 154 in-memory distractor tables; tests as a package | 3 |
| tests/test_retrieval.py | 16 tests for Step 3 | 3 |
| src/text2sql/llm/ (base, discovery, cache, openrouter) | Shared LLM client: one OpenRouter key, all free models fallback, validation, cache, FakeLLM | 4 |
| src/text2sql/ambiguity/ (models, rules, sql_check, gate) | Triage gate: date rule, glossary rule, LLM triage, EXPLAIN-checked options | 4 |
| config/triage_set.yaml | 15 labeled triage questions (live check) | 4 |
| scripts/triage.py | Run the triage gate on a question | 4 |
| tests/test_llm.py, tests/test_ambiguity.py, tests/test_live_triage.py | 19 + 24 offline tests, 1 live (pytest -m live) | 4 |
| src/text2sql/generation/ (models, sql_analysis, generator) | GeneratedSQL contract, sqlglot analysis, SQLGenerator with one repair | 5 |
| scripts/generate_sql.py | Generate + check SQL for a question | 5 |
| tests/test_sql_analysis.py, tests/test_generation.py, tests/test_live_generation.py | 20 + 13 offline tests, 1 live | 5 |
| config/guardrails.yaml | Guardrail policy (row limit 1000, depth 3, joins 8, cost 1M / 5M rows, function denylist) | 6 |
| src/text2sql/guardrails/ (config, rules, engine) | Rule engine over the sqlglot AST, cost rule, JSON-lines audit log | 6 |
| tests/data/adversarial_sql.yaml, tests/data/benign_sql.yaml | 60 hostile queries / 21 legit queries (+7 from config) | 6 |
| tests/test_guardrails.py | 116 tests | 6 |
| scripts/check_sql.py | Check SQL by hand; --adversarial runs the set | 6 |
| logs/guardrail_audit.jsonl (gitignored) | Audit log of every guardrail decision | 6 |
| src/text2sql/sandbox/ (roles, connection) | Role SQL generator, sandboxed_connection, verify_sandbox | 7 |
| db/apply_roles.py, db/roles.sql | Create/refresh text2sql_reader (password to .env); password-free reviewable SQL | 7 |
| tests/test_sandbox.py | 12 tests incl. guardrail-bypass run with data fingerprint | 7 |
| src/text2sql/execution/ (executor, serialize, plan, models, pipeline) | execute_query (capped, classified errors), JSON-safe serialiser, plan renderer, QueryResponse, QueryPipeline + audit line | 8 |
| tests/test_execution.py | 70 tests (executor, serialisation, pipeline outcomes, repair path, audit) | 8 |
| src/text2sql/verification/ (verifier, facts, models, mutations) | Blind back-translation + similarity + deterministic fact checks + judge; mutation generator | 9 |
| config/verification.yaml, config/verification_set.yaml | Thresholds (0.88 / 0.60) and the labelled calibration set (12 pairs) | 9 |
| scripts/verify_set.py | LIVE measurement (detection / false-alarm / judge calls); results in logs/verify_set_results.json | 9 |
| tests/test_verification.py | 70 tests | 9 |
| src/text2sql/sanity/ (lineage, checks, checker, models) | 9 deterministic result checks against the Step 1 profile; SanityReport with pass rate | 10 |
| config/sanity.yaml, config/sanity_set.yaml | Tolerances; 16 extra correct queries for false-alarm measurement | 10 |
| scripts/sanity_set.py | FREE measurement (no LLM): false alarms on all known-correct queries, detection per mutation kind | 10 |
| tests/test_sanity.py | 101 tests | 10 |
| src/text2sql/validation/ (compare, alternative, validator, structure, models) | Independent second query (different model, blind prompt), result comparator, trigger rule, AgreementReport | 11 |
| config/validation.yaml | Trigger kinds, model avoidance, comparison tolerance | 11 |
| scripts/validate_set.py | LIVE measurement (~12 calls): second-candidate correctness and detection per mutation kind, always-run vs trigger rule | 11 |
| tests/test_validation.py | 74 tests | 11 |
| src/text2sql/confidence/ (scorer, models) | Votes per signal + band rules (veto, missing is not a pass), schema coverage, ordinal score | 12 |
| config/confidence.yaml | Rule switches (divergence mapping, verification required for high, coverage voting, score bases) | 12 |
| scripts/confidence_set.py | Collect (live, resumable) signals for every labelled answer, then evaluate offline through the same pure functions; records in logs/confidence_records.json | 12 |
| tests/test_confidence.py | 57 tests incl. exhaustive monotonicity over 768 states | 12 |
| src/text2sql/api/ (app, store, services, models) | FastAPI: query, sql, schema, history, feedback; SQLite history; reader credentials only | 13 |
| src/text2sql/ui/ (app, client, format) | Streamlit frontend; talks to the API over HTTP only | 14 |
| src/text2sql/feedback/, scripts/export_feedback.py | Review candidates from verdicts; never edits live files | 15 |
| config/golden_set.yaml, config/golden_expected.json, scripts/build_golden.py | 70-question golden set, verified, with result digests | 16 |
| src/text2sql/evaluation/, scripts/run_eval.py, eval/results/ | Metrics, resumable runner, report, committed results (run dirs in eval_runs/, gitignored) | 17 |
| Dockerfile, docker-compose.stack.yml, scripts/stack_setup.py, .dockerignore, .env.stack.example | Full stack in containers (separate from the dev compose file) | 18 |
| DEMO.md, scripts/demo_hallucination.py | Timed demo script; injected-error scenarios | 19 |
| README.md, scripts/update_readme.py, tests/test_readme.py | Narrative with numbers generated from the results | 20 |
| render.yaml, scripts/hosted_start.py, DEPLOY.md, tests/test_deploy.py | Render free-plan deployment (one container, password gate, managed-database role mode) | after 20 |
| scripts/ask.py | End-to-end demo; --pick N for clarification; --json for the API shape | 8 |
| logs/query_audit.jsonl (gitignored) | One audit line per question | 8 |
| .venv/ | Python 3.13.7 virtualenv (SQLAlchemy 2.1.10, psycopg 3.3.9, pydantic 2.14.4, PyYAML 6.0.4, fastembed 0.9.1, onnxruntime 1.32.0, numpy 2.5.5, openai 3.66.0, sqlglot 30.39.0, pandas 3.1.2, fastapi 0.168.1, uvicorn 0.57.0, streamlit 1.68.0) | 1–5 |

## Quiz results
Answered externally by the user (protocol change 2026-12-08). Questions are recorded in PROJECT_JOURNAL.md under each step.
- Step 1: 3 questions issued 2026-12-07
- Step 2: 3 questions issued 2026-12-08
- Step 3: 3 questions issued 2026-12-08
- Step 4: 3 questions issued 2026-12-08
- Step 5: 3 questions issued 2026-12-09
- Step 6: 3 questions issued 2026-12-09
- Step 7: 3 questions issued 2026-12-09
- Step 8: 3 questions issued 2026-12-10
- Step 9: 3 questions issued 2026-12-10
- Step 10: 3 questions issued 2026-12-11
- Step 11: 3 questions issued 2026-12-11
- Step 12: 3 questions issued 2026-12-15
- Steps 13-20: 3 questions each issued 2026-12-16

## Run state (for the next session)
- Postgres container `text2sql-db` may need `docker compose up -d --wait` (Docker Desktop must be running). Data persists in the `pgdata` volume; reseed with `.venv/bin/python db/seed.py`, then `.venv/bin/python db/apply_roles.py` (creates the sandbox role text2sql_reader; also after any schema change).
- The DB owner `text2sql` is a SUPERUSER (Docker image default). Use it only for seeding/extraction; all generated SQL runs as text2sql_reader (DATABASE_URL_READONLY in .env).
- Tests: `.venv/bin/python -m pytest -q` (762 pass offline; requires `python db/apply_roles.py` once after seeding; first run downloads the 64 MB embedding model). Live LLM test: `pytest -m live -s` (uses free quota; cached on rerun). LLM replies cached in .cache/llm/.
- Inspect a prompt: `.venv/bin/python scripts/show_prompt.py "<question>"`.
- Run the app: `uvicorn text2sql.api.app:app` + `streamlit run src/text2sql/ui/app.py`; full stack: `docker compose -f docker-compose.stack.yml up --build`.
- Eval: `scripts/run_eval.py --run-id main` (resumable); numbers into README: copy summary/results to eval/results/ then `scripts/update_readme.py`.
- Measure the confidence bands (live collect is resumable; evaluation is free): `.venv/bin/python -u scripts/confidence_set.py` or `--evaluate-only`.
- Measure multi-query validation (live, ~12 calls, cached after): `.venv/bin/python -u scripts/validate_set.py`.
- Measure the sanity checks (free, offline): `.venv/bin/python scripts/sanity_set.py`.
- Measure the verifier (live, ~65 LLM calls first time, cached after): `.venv/bin/python -u scripts/verify_set.py`.
- Ask end to end: `.venv/bin/python scripts/ask.py "<question>"` (live LLM; cached replies cost no quota).

## Open issues / revision notes
- OPEN business decision (from Step 4 live run): which order statuses count toward revenue (exclude cancelled/pending? delivered only?). Not defined in semantic_layer.yaml; the LLM asks about it. Settle before Step 16 golden set.
- Carry-over to Step 17: LLM response cache key excludes the model list; eval runs need a cache bypass or run-scoped key, or they replay answers from models that no longer exist.
- Carry-over to Steps 6–7: psycopg runs multi-statement strings as one batch (EXPLAIN 'a; b' executed b). Reject inner ';' before the driver.
- DONE in Step 6: data-modifying CTEs and multi-statement SQL are blocked by the guardrails (adversarial cases cte-delete, cte-update, stacked-*).
- DONE in Step 7: statement_timeout (5 s) + temp_file_limit are the hard backstop for cost estimates. Extractor intentionally stays on the owner (needs sensitive-column null fractions); Step 1 plan reversed, see journal revision note.
- DONE in Step 8: generator -> guardrail -> sandboxed_connection(reader) -> execute decision.sql_out only (QueryPipeline). Guardrail LIMIT rewrite is now cap+1 (1001) so truncation is detectable; GuardrailDecision has plan_tree and row_cap; check() takes request_id; SQLGenerator.repair() added.
- Carry-over to Steps 10-11: use QueryResponse.frame (exact Decimals; ints with NULLs stay Int64) and result_sha256 for comparisons. Carry-over to Step 13: JSON = response.model_dump(mode="json") (frame and plan_tree excluded).
- DONE in Step 9: verification is a signal on QueryResponse (status aligned/partial/diverged/unverified, ordinal score, similarity, conflicts, mismatches). Carry-over to Step 12: consume verification.status/score/similarity; treat `unverified` as a missing signal, not a pass.
- Open (Step 9 findings): (1) add an 'order value' glossary entry (judge accepted AVG(subtotal_amount)); (2) build a way to prefer a different LLM for verification (muse-ember wrote, read and judged nearly everything); (3) thresholds are provisional, recheck on the Step 16 golden set; (4) a live question now costs ~4 free-tier calls (triage, generate, back-translate, judge).
- DONE in Step 10: QueryResponse.sanity (SanityReport: findings kind impossible/suspicious, checks_run/passed/flagged/skipped, pass_rate = passed/checks run, status clean/flagged/not_checked). Carry-over to Step 12: use pass_rate and status; None / not_checked is a MISSING signal, not a pass. Carry-over to Step 11: the 72 wrong answers sanity cannot see (flip_order, swap_agg, swap_column, change_limit, dropped bounds, COUNT(*) fan-out) are what a second independent query must catch.
- Open (Step 10 findings): (1) the Step 1 profile is a snapshot: new data (e.g. 2026 orders) would make valid filters look 'impossible' until the schema is re-extracted; (2) COUNT(*) fan-out and wrong join keys are not detected; (3) planner-estimate vs actual rows was measured and dropped (27% of correct queries >10x off).
- DONE in Step 11: QueryResponse.agreement (AgreementReport: status agree/partial/diverge/not_compared/skipped, level, description, same_model, same_structure, alt_sql, alt_model, alt_rows only on a problem). Carry-over to Step 12: treat `agree` as MODERATE evidence (shared misreadings survive), `diverge` as 'check this' (3 of 3 divergences on correct references were interpretation/convention differences), and `not_compared` / `skipped` as MISSING signals, never agreement; `same_model` or `same_structure` agreement is weaker.
- Open (Step 11 findings): (1) the Step 9 reference for `signups-2024` counts soft-deleted customers, against the semantic-layer convention (the second query followed the convention); decide and fix the reference, which shifts Step 9's measurement base; (2) 'units sold' is ambiguous (order_items vs inventory_movements): consider a glossary entry; (3) the second query took ~23 s live; (4) the trigger rule alone misses single-table wrong answers (11/25), it relies on Step 9's flag to reach 22/25; (5) the few-shot-free second prompt (config switch) is unmeasured.
- DONE in Step 12: QueryResponse.confidence (band high/medium/low, ordinal score, reason, per-signal votes, caps; `unknown` only if computing it crashed; only ok outcomes). Carry-over to Step 13: expose `confidence` in POST /v1/query; the score is ORDINAL, label it so. Carry-over to Step 14: show the band prominently with the per-signal breakdown; low is display-only (rows are still returned). Carry-over to Steps 15-17: this is a TUNING set (11 correct, 36 wrong, 4 questionable); calibrate the bands against the golden set and user feedback.
- Open (Step 12 findings): (1) 1 false-high in tuning: AVG(subtotal_amount) for 'average order value' (undefined in the semantic layer; add a glossary entry for 'order value' and 'units sold'); (2) 35 of 36 wrong answers are low only because of the two LLM signals: with the quota gone nothing can be high (46 medium, 5 low); (3) divergence mapping was switched to weak_then_escalate after seeing 2/11 correct answers marked low (tuning on a small set); (4) coverage is informational: it flagged 3 of 36 wrong, none correct, and changed no band; (5) the Step 9 'signups-2024' reference still breaks the soft-delete convention.
- DECIDED by default in Steps 13-20 (user did not choose; change if wanted): D4 = Streamlit; D8 = no accounts (session id header, optional API_KEY); D9 = golden set disjoint from every other labelled set (tested).
- OPEN after Step 20: (1) revenue order-status scope (no golden answer depends on it); (2) over-asking: 3 answerable golden questions got a clarification; (3) 'order value' / 'units sold' undefined in the semantic layer; (4) thresholds and confidence bands tuned on small self-written sets, not calibrated; (5) demo video: the three silent clips are RECORDED (2026-12-17/18, see the DEMO VIDEO line below); still open: voice-over, and the clips are not published anywhere; (6) DONE: Steps 12-20 pushed.
- DEPLOYMENT (user chose Render, 2026-12-16): files ready and tested locally at 512 MB / 0.1 CPU; pushed to GitHub 2026-12-17 and DEPLOYED on Render (free plan) the same day: the first deploy went live in about a minute and the hosted page answered. A 16-case browser tour of the hosted page (scripts/ui_tour.py; screenshots in docs/test-screenshots/, summary in TESTING.md): answers, clarifications, plain-English delete/drop requests refused, typed DELETE/UPDATE/ALTER/DROP/personal-data/pg_sleep all blocked, 20,000 orders still present afterwards. Still unverified on Render: the 30-day database expiry, and behaviour with several simultaneous visitors. The user creates the Render account and types APP_PASSWORD and OPENROUTER_API_KEY there. Open: at 0.1 CPU the page shows in ~50 s but answers only after ~3 min (4.5 on first boot); memory peak 430/512 MB; free database expires after 30 days.
- DEMO VIDEO (2026-12-17/18): three separate silent clips recorded, each as .webm and .mp4, in demo_video/ (gitignored, on the user's Mac only, NOT in the repository): clip 1 = live page, scenes 1-2 (1:37, a real headless-browser session); clips 2 and 3 = scenes 3 and 4 (0:40 and 0:37), a REPLAY of the real captured output of scripts/demo_hallucination.py wrong-year / fan-out in a terminal-style window titled as a replay, not a live screen capture. The clips are deliberately NOT joined. No voice-over yet (user adds it). README 'See it working' also has docs/demo.gif and screenshot tables; DEMO.md has a 'Recording status' section. ffmpeg was installed with Homebrew for the MP4 conversion.
- Known quirk (Step 8): the executor's server-side cursor turns DML into syntax errors (sqlstate 42601 -> classified sql_error -> repairable). The guardrail blocks DML first; if it ever failed, one repair call would be spent, and the repair is re-checked.
- Step 5 revision note: llm/openrouter.py gained call_deadline_s (hard 60 s per-call deadline) after a 30-min stall in a live run.
- Step 4 revision notes: prompt.models.Interpretation gained aliases + example_sql; revenue entries in semantic_layer.yaml extended; pytest 'live' marker.
- Step 7 plan reversed (DONE, journal revision note): the extractor stays on the owner; it needs sensitive-column null fractions.
- Known gap: sensitivity detection is name/denylist based, so an oddly named free-text column (e.g. `memo_1`) would be sampled. Discussed in Step 1 quiz Q2.
- D2 update 2026-12-08: user put two keys in .env (`OPENROUTER_API_KEY_1`, `OPENROUTER_API_KEY_2`, said to be from two accounts) and asked to use both. Agreed plan: use ONLY `OPENROUTER_API_KEY_1`; never switch to the second account's key on rate limits (OpenRouter terms §7(3)). Fallback = ALL currently available `:free` models that support structured output (fetched from GET /api/v1/models at startup), OpenRouter `models` array + our own loop over the rest. Code should read OPENROUTER_API_KEY, falling back to OPENROUTER_API_KEY_1.
- D2 = OpenRouter free models (see table). Before Step 4 build: user pastes OPENROUTER_API_KEY into .env. Constraints: free models 20 req/min; 50 req/day if < $10 credits ever purchased, 1000 req/day at >= $10 (UTC days); 429 on limit; 402 possible on negative balance. Structured output is model/endpoint-dependent: use `provider.require_parameters: true`. Fallbacks to a paid model are billed, so list only `:free` models. Eval honesty: log `response.model` (the model that actually answered) for every call and report eval results per model; free models come and go, so pin and record the model list per eval run. Privacy: free-model providers may train on prompts (account setting); fine for our synthetic data.
- Step 3 results (tuning set): recall 1.000 on 13 tables; 0.959 (24/26 complete) with 154 distractors; misses are implicit tables (orders for 'last month', order_items for 'units sold'). Off-topic threshold 0.57 is calibrated for bge-small-en-v1.5 only.
- Step 3 revision notes: render.match_glossary gained include_ambiguous (default unchanged); tests/ became a package.
- Step 2 decisions a–f applied with defaults (as-of 2025-12-31, no casing rule, shipments hint, 4 static examples, revenue ambiguous, PyYAML).
- Step 16 note: golden set must include questions spanning early 2024 (casing trap) and payments.paid_at reaches 2026-01-01.
- Spec critique C1–C16 is recorded in PROJECT_JOURNAL.md section 5. Revisit each at its step.
