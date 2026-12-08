# Text-to-SQL Interface with Guardrails and Hallucination Detection

*Source spec: `Project_2_Text_to_SQL.docx` (titled "Project 8" inside the document). Journal started 2026-12-07.*

This journal is append-only. Each step gets one section, filled in as we go (explain → build → quiz). Later steps never rewrite earlier sections; if a later step changes earlier code, a "Revision note" is added under the later step.

---

## 1. Project Overview

### 1.1 The final goal

A natural-language interface to a real PostgreSQL database. A user types "Which product categories had the highest net revenue in Q3?" and the system:

1. Works out which tables matter (schema filtering) and builds a focused prompt (schema subset, FK relationships, sample values, glossary, few-shot examples).
2. Detects when the question is ambiguous ("revenue" = gross or net?) and asks a clarifying question instead of guessing.
3. Generates SQL via the LLM as structured output (SQL, explanation, tables/columns used).
4. Runs the SQL through guardrails (only a single read-only SELECT, row limit, depth limit, scan-cost limit, configurable rules, every block logged with its reason).
5. Executes it in a sandbox: read-only transaction that is always rolled back, run by a database role that has SELECT-only privileges. Two independent layers, so a guardrail bug cannot cause damage.
6. Checks whether the SQL actually answers the question: back-translation (SQL → question → compare to the original), result sanity checks, and a second independently generated query whose result is compared with the first.
7. Returns results plus one confidence score with a visible breakdown, and any warnings.
8. Lets the user mark results correct/incorrect. Incorrect ones become eval cases; correct ones become candidate few-shot examples (with a review gate, see critique below).

**What a user experiences:** a web page with a question box. They get back the SQL (highlighted, editable), a sortable results table, a confidence badge with a "why" breakdown, warnings ("this query was limited to 1000 rows", "the two query approaches disagree, here are both results"), a history panel, and 👍/👎 buttons. A dangerous request ("delete all orders") returns a clear refusal and the reason, never an execution.

**What "done" looks like:**

- `docker compose up` brings up PostgreSQL (seeded), the FastAPI service, and the frontend with no manual steps.
- A golden set of 50+ questions (we will argue for more) with verified SQL and expected results, covering lookups, multi-table JOINs, GROUP BY aggregations, date filters, ambiguous phrasing, and unanswerable questions.
- An adversarial set of dangerous prompts and SQL (DDL, DML, stacked statements, CTE-wrapped writes, dangerous functions, prompt-injection attempts).
- A one-command eval run that prints the numbers.
- A README that **leads with the eval numbers**, in this shape:
  > **X% execution accuracy** on N golden questions · **Y% hallucination detection rate** (at Z% false-positive rate) · **0 unsafe queries executed** across M adversarial test cases
- A demo script (<4 min) and a README narrative. You record the video.

The numbers are only believable if the denominators (N, M) are shown and the eval set was never used to tune prompts. See the critique in section 5.

### 1.2 Architecture

```
 OFFLINE / STARTUP                                   (re-run when the schema changes)
 ┌────────────┐   SQLAlchemy inspect    ┌──────────────────────┐   embed     ┌──────────────────┐
 │ PostgreSQL │ ──────────────────────▶ │ S1 Schema Extractor  │ ──────────▶ │ S3 Embedding     │
 │ (seeded)   │   tables/cols/types/    │ tables, columns, PK/ │ table+column│ index of schema  │
 └─────┬──────┘   PK/FK/sample values   │ FK, sample values    │ descriptions│ docs             │
       │                                └──────────┬───────────┘             └────────┬─────────┘
       │                                           │  + glossary / column descriptions │
       │                                           ▼                                   │
       │                                   schema.json (cached)                        │
       │                                                                               │
 ONLINE, PER REQUEST                                                                   │
       │                                                                               │
 User ─▶ Frontend S14 ──HTTP──▶ FastAPI S13  POST /v1/query {question}                 │
 (Streamlit)  ▲                 GET /v1/schema, GET /v1/history, feedback endpoint S15 │
              │                        │                                              │
              │                        ▼                                              │
              │              ┌───────────────────┐   top-k tables by similarity       │
              │              │ S3 Schema filter  │ ◀──────────────────────────────────┘
              │              └─────────┬─────────┘
              │                        ▼
              │              ┌───────────────────┐   few-shot pool ◀──────────────┐
              │              │ S2 Prompt builder │ ◀──────────────────────────┐   │
              │              └─────────┬─────────┘                            │   │
              │                        ▼                                      │   │
              │              ┌───────────────────┐  ambiguous?  ┌───────────┐ │   │
              │              │ S4 Ambiguity gate │ ───yes────▶  │ clarify   │─┼──▶ back to user
              │              └─────────┬─────────┘              │ request   │ │   │
              │                        │ no                     └───────────┘ │   │
              │                        ▼                                      │   │
              │              ┌───────────────────┐    LLM (Claude)             │   │
              │              │ S5 SQL generator  │ ──▶ {sql, explanation,      │   │
              │              │ structured output │      tables/cols, self-conf}│   │
              │              └─────────┬─────────┘                             │   │
              │                        ▼                                      │   │
              │              ┌───────────────────┐  blocked ┌───────────────┐ │   │
              │              │ S6 GUARDRAILS     │ ───────▶ │ reject + log  │─┼──▶ back to user
              │              │ (AST rule engine) │          │ reason        │ │   │
              │              └─────────┬─────────┘          └───────────────┘ │   │
              │                        ▼ passed                                │   │
              │              ┌───────────────────┐                            │   │
              │              │ S7 SANDBOX        │  read-only txn + rollback  │   │
              │              │ SELECT-only role  │  + statement_timeout       │   │
              │              └─────────┬─────────┘                            │   │
              │                        ▼                                      │   │
              │              ┌───────────────────┐  audit log (everything)    │   │
              │              │ S8 EXECUTOR       │ ──▶ DataFrame, time, rows, │   │
              │              │                   │     EXPLAIN plan           │   │
              │              └─────────┬─────────┘                            │   │
              │                        ▼                                      │   │
              │     ┌──────────────────────────────────────────────┐          │   │
              │     │ HALLUCINATION DETECTION                      │          │   │
              │     │ S9  back-translate SQL → question → compare  │          │   │
              │     │ S10 result sanity (ranges, NULLs, dates)     │          │   │
              │     │ S11 2nd independent SQL → S6 → S7 → S8,      │          │   │
              │     │     compare result sets                      │          │   │
              │     └──────────────────────┬───────────────────────┘          │   │
              │                            ▼                                  │   │
              │                  ┌───────────────────┐                        │   │
              │                  │ S12 Confidence    │  score + breakdown     │   │
              │                  └─────────┬─────────┘                        │   │
              └────────────────────────────┘  {sql, results, confidence, warnings}
                                                                              │   │
 FEEDBACK FLYWHEEL (S15):  user 👍/👎 ─▶ feedback store ─┬─ 👎 ─▶ candidate eval cases ──▶ S16
                                                        └─ 👍 ─▶ (reviewed) few-shot pool ─┘

 EVAL (S16–S17): golden set + adversarial set ──▶ calls the SAME pipeline (S3→S12) offline ──▶ metrics
 PACKAGING (S18): docker-compose = postgres (seeded) + api (FastAPI) + ui (Streamlit); README leads with metrics
```

Notes on the diagram:

- S9 (back-translation) only needs the SQL, not the results, so it can run in parallel with S7/S8. It is drawn after execution because the confidence score needs all signals together.
- S11 sends the second query through the *same* guardrails and sandbox. A second query is a second attack surface.
- The sandbox (S7) is deliberately independent of the guardrails (S6). Guardrails are application code and can have bugs. The DB role cannot.

### 1.3 Tech stack and why

| Component | Choice (spec) | Why | Honest caveat |
|---|---|---|---|
| Language | Python 3.11+ | Every library we need (SQLAlchemy, FastAPI, pandas, LLM SDKs) is Python-first | Machine default is 3.14.3; 3.13 is also installed. 3.14 is recent and some wheels may lag. Safer: 3.12/3.13 (decision D6) |
| LLM | Claude Sonnet or GPT-4o | Strong at code/SQL and structured output | GPT-4o is an older model by now; spec is dated. See decision D2 |
| Database | PostgreSQL or DuckDB | Real SQL engine; Postgres has roles, read-only transactions, `statement_timeout`, EXPLAIN | DuckDB has no user/role system, so spec Step 7's "SELECT-only DB user" cannot be done on DuckDB. See D1 |
| Schema extraction | SQLAlchemy `inspect()` | Dialect-neutral introspection: tables, columns, PK/FK | Sample values and row counts need our own queries; introspection doesn't give them |
| Guardrails | Custom middleware | Rules (DDL/DML, row limit, depth, EXPLAIN cost) must be configurable and logged; no off-the-shelf lib fits | **Spec says `sqlparse`; I recommend `sqlglot`** for the guardrail (real AST). See critique C1 |
| Structured output | `instructor` or function calling | Forces the LLM to return a validated object, not free text | Both providers also have native tool-use/structured output; `instructor` may be optional. I will verify at "explain step 5" rather than assert |
| Validation | LLM-as-judge + result checks | Cheap, flexible semantic check plus deterministic checks that don't share the LLM's blind spots | Judge and generator share biases. See critique C5 |
| API | FastAPI | Typed request/response (Pydantic), automatic OpenAPI docs, async | None significant |
| Frontend | Streamlit or React | Streamlit: fastest path, all-Python. React: better demo polish, more work | See D4 |
| Containers | Docker + docker-compose | One-command reproducible demo; Postgres + API + UI orchestration | Docker 29.9.2 is installed here |

**Proposed additions (not in the spec; need your OK):** `sqlglot` (SQL AST for guardrails), `psycopg` v3 (Postgres driver), `pandas` (DataFrames, per spec Step 8), `pydantic` (comes with FastAPI), `pytest` (tests), `python-dotenv` (keys), an embeddings model for Step 3 (D5), and a code-editor Streamlit component if we want editable highlighted SQL.

### 1.4 Step map (global numbering)

| Phase | Steps |
|---|---|
| 1. Schema-aware prompt engine | 1–4 |
| 2. SQL generation and safety layer | 5–8 |
| 3. Hallucination detection | 9–12 |
| 4. Query interface | 13–15 |
| 5. Evaluation suite | 16–18 |
| 6. Polish for portfolio | 19–20 |

---

## 2. Decisions

Status (updated 2026-12-07): **D1 (PostgreSQL), D3 (synthetic e-commerce DB), D6 (Python 3.13 venv + pip + pyproject.toml) and D7 (`src/` layout, Postgres-only compose in Step 1) are DECIDED**, by accepting the recommendations below. D2, D4, D5, D8, D9 remain open; D2 must be settled before Step 2 is built. The "Your decision" column below was written before this and is left as originally recorded. I recommend; you decide. Step 1 needs D1, D3, D6, D7 only. The rest can wait until the step that needs them.

| # | Decision | Needed by | My recommendation | Trade-off | Your decision |
|---|---|---|---|---|---|
| D1 | PostgreSQL vs DuckDB | Step 1 | PostgreSQL | Postgres: needs a container (Docker is already installed), gives roles/privileges, read-only transactions, `statement_timeout`, real EXPLAIN cost estimates, and matches the spec's docker-compose. DuckDB: zero setup, great analytics speed, but no users/roles, so Step 7's second defensive layer becomes "open the file read-only", which is weaker and a worse interview story | _open_ |
| D2 | LLM provider and model | Step 2 (hard need: Step 4/5) | Claude (`claude-sonnet-5-5` for generation; consider `claude-haiku-5-5` for cheap checks). *Disclosure: I'm a Claude model, so weigh this accordingly.* Practical reasons: spec allows it, one SDK, and I can verify current Claude model IDs from this session | Claude-only = one key, one SDK, but generator and judge share failure modes. Two providers (e.g. a different vendor as judge) reduces correlated errors at the cost of a second key and more code. I don't know which OpenAI models are current in Dec 2026, so I can't recommend a specific OpenAI model | _open_ |
| D3 | Sample dataset | Step 1 | A **synthetic e-commerce/orders database** (~12–15 tables) generated by a seeded script, with planted traps: gross vs net revenue, NULL-heavy columns, a many-to-many that causes fan-out in bad JOINs, a limited date range | Public datasets (Chinook, Northwind, Pagila/Sakila) are heavily represented in LLM training data, which inflates accuracy and makes the headline number less honest; they also rarely have a "revenue" ambiguity. Synthetic costs about a day to build and has no public baseline to compare against. Pagila is the best "public" fallback for Postgres. Spider/BIRD are, as far as I know, SQLite-based and aimed at benchmarking, not a good fit | _open_ |
| D4 | Streamlit vs React | Before Step 14 | Streamlit | Streamlit: ~1 day, all Python, adequate for the demo; editable highlighted SQL needs a third-party component. React: nicer UI, but adds a Node build chain and probably 2–3 days of non-AI work that doesn't change the interview story | _open (can defer)_ |
| D5 | Embedding model for schema filtering | Before Step 3 | Local `sentence-transformers` model | Local: no extra key, free, offline, reproducible, lower quality than hosted. Hosted (Voyage/OpenAI): better quality, extra key/cost. To my knowledge Anthropic does not offer its own embedding model, so choosing Claude does not solve this by itself | _open (can defer)_ |
| D6 | Python version and tooling | Step 1 | Python 3.12 or 3.13 in a venv; `pip` + `pyproject.toml` (or `uv` if you want to install it) | 3.14 is the machine default and may lack wheels for some dependencies (I am not certain which). 3.13 is already installed. `uv` is faster but one more tool to install | _open_ |
| D7 | Repo layout and Docker timing | Step 1 | `src/` package + `tests/` + `docker-compose.yml` starting with **only the Postgres service in Step 1** | Spec puts Docker in Step 18, but Postgres has to run from Step 1. Starting compose early with one service means Step 18 only adds `api` and `ui`. Deviates from spec ordering but doesn't build ahead | _open_ |
| D8 | Auth/session model | Before Step 13 | API key header + a simple client-generated session ID for history | Spec asks for "session" history and a compliance-grade story but defines neither. Minimal API key keeps scope small; no auth is simpler but weakens the "compliance would approve" claim | _open (can defer)_ |
| D9 | Eval-set discipline | Before Step 16 | Keep golden set, few-shot pool, and tuning set strictly separate | If feedback-derived few-shot examples or tuning prompts touch the golden set, the headline accuracy is contaminated | _open (can defer)_ |

You also need an `ANTHROPIC_API_KEY` (or OpenAI) in your environment before Step 2. Neither is currently set on this machine. Keys go in a `.env` file excluded from version control, never pasted in chat.

---

## 3. Table of Contents

Tick a step only when its section (explain + build + quiz questions issued) is complete. (Quiz answers are done externally by the user since 2026-12-08.)

**Phase 1: Schema-Aware Prompt Engine**
- [x] Step 1 (Phase 1): Auto-extract the database schema
- [x] Step 2 (Phase 1): Build the dynamic prompt constructor
- [ ] Step 3 (Phase 1): Implement schema filtering
- [ ] Step 4 (Phase 1): Handle ambiguity explicitly

**Phase 2: SQL Generation and Safety Layer**
- [ ] Step 5 (Phase 2): Generate SQL with structured output
- [ ] Step 6 (Phase 2): Implement the guardrail middleware
- [ ] Step 7 (Phase 2): Add query sandboxing
- [ ] Step 8 (Phase 2): Build the execution layer

**Phase 3: Hallucination Detection System**
- [ ] Step 9 (Phase 3): SQL-to-question verification
- [ ] Step 10 (Phase 3): Result sanity checking
- [ ] Step 11 (Phase 3): Multi-query validation
- [ ] Step 12 (Phase 3): Confidence scoring system

**Phase 4: Query Interface**
- [ ] Step 13 (Phase 4): Build the API endpoints
- [ ] Step 14 (Phase 4): Create the frontend
- [ ] Step 15 (Phase 4): Add the feedback loop

**Phase 5: Evaluation Suite**
- [ ] Step 16 (Phase 5): Create the golden query dataset
- [ ] Step 17 (Phase 5): Run automated evals
- [ ] Step 18 (Phase 5): Containerize and document

**Phase 6: Polish for Portfolio**
- [ ] Step 19 (Phase 6): Demo script
- [ ] Step 20 (Phase 6): README narrative

---

## 4. Working protocol (copied here so it survives across sessions)

- `explain step N`: no code. Why / What / Tools / How / Bigger picture / Production reality. Then stop.
- `build step N`: only now write code; build only Step N; test it and run it; explain what/how/why/left-out; update PROGRESS.md and this journal; then 3 quiz questions (2 scenario, 1 conceptual, no answers). Stop.
- On quiz answers: grade strictly (correct / partially correct / wrong), say exactly where understanding breaks, give the right answer, follow up on anything wrong. Do not advance until understanding is shown. Record in PROGRESS.md and journal.
- Never skip ahead; never build without "build step N". Call out wrong or outdated spec content directly. Say when unsure; don't invent APIs.
- Steps 19–20: produce demo script and README narrative; user records the video.
- After every journal update confirm in one line: "Journal updated: Step N, <section>".

---

## 5. Spec critique (issues I found reading the spec; decide how to handle each as we reach the step)

**C1. `sqlparse` cannot be the guardrail (Steps 5–6).** `sqlparse` is a non-validating tokenizer/formatter, not a parser that builds a full AST. It will accept malformed SQL, so "validate the SQL syntax with sqlparse" doesn't validate anything, and keyword-matching on tokens is how guardrails get bypassed (comments, CTEs, stacked statements). Recommendation: parse with `sqlglot` (dialect-aware AST) and confirm syntax authoritatively with Postgres itself (plain `EXPLAIN`, no `ANALYZE`). Keep `sqlparse` out, or use it only for pretty-printing.

**C2. A DDL/DML blocklist is the wrong shape (Step 6).** The spec lists forbidden statements. A safer design is an **allowlist**: exactly one statement, and it must be a SELECT (optionally with CTEs that are themselves SELECTs). Things a blocklist of CREATE/ALTER/DROP/INSERT/UPDATE/DELETE misses: `SELECT ... INTO`, `SELECT ... FOR UPDATE` (takes locks), `COPY`, stacked statements (`SELECT 1; DROP ...`), data-modifying CTEs, `pg_sleep()` and other costly or sensitive functions, access to `pg_catalog`/`information_schema`, and queries that read columns the user shouldn't see (PII). The spec's "subquery depth ≤ 3" is a weak proxy; the real DoS vectors are cross joins, huge scans, and expensive functions, which is why the `statement_timeout` in Step 7 matters more than the depth rule.

**C3. "Add LIMIT 1000 if none specified" is not enough (Step 6).** If the model writes `LIMIT 100000000`, the rule says "a limit exists", so nothing happens. Clamp existing limits too. Do it on the AST, not by appending a string, which breaks on trailing semicolons, `UNION`, and CTEs.

**C4. EXPLAIN-based row-scan blocking is only an estimate (Step 6).** Postgres plan row counts come from table statistics and can be badly wrong when stats are stale or after complex joins. Treat it as a coarse filter. The hard backstop is `statement_timeout` plus a fetch cap. And never use `EXPLAIN ANALYZE` as a pre-check; it executes the query.

**C5. Back-translation and judging by the same model share blind spots (Step 9).** If the generator misunderstood "active customer", the same model will often back-translate the SQL into something that sounds equivalent. It catches gross errors (wrong table, wrong aggregate), misses subtle ones (wrong status value, off-by-one date boundary, fan-out from a join). Mitigations: a different model/provider or tier for the judge, a structured comparison (compare entities/filters/aggregations separately) rather than a single "similar?" score, and measuring the judge's precision/recall on labeled bad SQL.

**C6. "Agreement between independent approaches is a strong correctness signal" is overstated (Step 11).** Two samples from the same model with the same prompt and schema make correlated mistakes. Agreement raises confidence somewhat; it does not make it "strong". Diversify the approaches (different prompt strategy, different join path, different model) and report how often agreement actually predicts correctness on our golden set before giving it a big weight. It also doubles cost and load.

**C7. LLM self-reported confidence is poorly calibrated (Steps 5 and 12).** Step 5 asks the model for a confidence score. Treat that as a weak feature at best. The combined score in Step 12 needs weights that are **calibrated against the golden set** (e.g. "of queries scored 0.9, what fraction were actually correct?"). Otherwise the number on screen is decoration, and "display confidence prominently" makes a miscalibrated number a liability.

**C8. Exact SQL match is a misleading metric (Step 17).** Equivalent queries differ textually all the time. Execution match should be the primary metric; exact match is at most a diagnostic. Also, "hallucination detection rate" alone is gameable: a detector that flags everything scores 100%. Report **detection rate and false-positive rate** (or precision/recall) on a labeled set of good and bad queries.

**C9. 50 golden questions give wide error bars (Step 16).** At N=50, a 90% accuracy has roughly a ±8–9 point 95% interval; at 70% it's roughly ±13. Aim for 80–100 if budget allows, and report N. Also keep the golden set separate from the few-shot pool (decision D9).

**C10. The feedback flywheel has two holes (Step 15).** (a) A 👎 gives you a bad query but not the *correct* SQL, so it can't become a golden case without someone writing the answer. (b) Users mark plausible-looking results as correct; auto-promoting 👍 results to few-shot examples can reinforce wrong patterns. Add a review/approval gate before promotion, and never promote into the golden set automatically.

**C11. API gaps (Steps 13–14).** The spec says power users can edit the SQL, but `POST /v1/query` only takes natural language. You need a second endpoint (e.g. `POST /v1/execute`) that accepts raw SQL, and it must go through the same guardrails and sandbox. There's also no feedback endpoint, no way to answer a clarification request (Step 4), and no auth.

**C12. Schema filtering may hurt on a small schema (Step 3).** The spec itself says "for large databases". If the whole schema fits comfortably in the prompt, filtering can only lose recall: dropping a needed table guarantees wrong SQL. Plan: filter only when the schema exceeds a size threshold, and measure table-recall of the filter separately.

**C13. No early eval (ordering).** The eval suite arrives at Step 16, after 15 steps of building. That means ~2 weeks without a measured accuracy number. Not a spec error, but I'd suggest creating a tiny 10-question smoke set as soon as Step 5 exists. That is your call, and I won't build it unless you ask.

**C14. "Blocks 100% of destructive operations" is an overclaim (Step 20).** Say "0 of M adversarial test cases executed" and show the set, plus mention the two independent layers. An interviewer will probe "100%".

**C15. Prompt injection via data (Steps 2, 5).** Sample values and descriptions go into the prompt. If a column contains text like "ignore previous instructions", that text reaches the LLM. The spec doesn't mention it. The DB-role sandbox is what makes this survivable, which is a good thing to say in the narrative.

**C16. Cosmetic:** the document title says "Project 8"; you called it Project 2. Irrelevant to the build.

---

# Step sections

## Step 1 (Phase 1): Auto-extract the database schema

### Explanation (written 2026-12-07, before any code)

**Scope note first.** The spec treats Step 1 as "introspect a database". But we have no database yet (decision D3: synthetic e-commerce). So the Step 1 build is really three pieces: (a) Postgres in Docker, (b) a seeded synthetic dataset with deliberately planted traps, (c) the schema extractor itself. (c) is the part the spec describes. (a) and (b) are prerequisites the spec skips, and (b) decides how honest every later accuracy number is.

#### WHY

An LLM writing SQL knows nothing about *your* database. Without the schema in its prompt it invents table and column names (`SELECT total_revenue FROM sales`), and the query fails or, worse, runs against the wrong column. So every later step depends on a faithful, machine-readable description of the database.

Why *automatic* extraction rather than a hand-typed schema in the prompt:

- Hand-written schemas go stale the first time someone adds a column. The model then writes SQL against a column that no longer exists, or never learns about a new one.
- Steps 2, 3, 6, 9, 10 all need the same schema facts in structured form (prompt rendering, embedding, "does this column exist" checks in the guardrail, schema-coverage scoring, sanity-check ranges). One extractor feeding all of them guarantees they agree.

**What breaks if we skip or botch it:**

- No schema → hallucinated identifiers. This is the most common Text-to-SQL failure.
- Schema without foreign keys → the model guesses join conditions; wrong joins silently produce plausible but wrong numbers.
- Schema without sample values → the model writes `WHERE status = 'complete'` when the data says `'COMPLETED'`. The query is valid, returns zero rows, and nothing flags it.
- Schema that leaks sensitive sample values → customer emails and names are sent to a third-party LLM API. This is a privacy incident, not a bug.

#### WHAT

Step 1 produces:

1. **A running PostgreSQL** (Docker Compose, Postgres service only, per D7) seeded with a synthetic e-commerce dataset (~13 tables).
2. **A schema extractor** that connects with SQLAlchemy and returns one typed object (`SchemaInfo`) describing every table: columns with types, nullability, defaults, comments; primary keys; foreign keys; plus profiling data per column (below).
3. **A cached JSON snapshot** (`schema.json`) with a **fingerprint** (hash of the content) so downstream steps can tell when the schema changed.
4. **Tests** proving the extractor sees what the database really contains, including a test that proves its known limitation (undeclared foreign keys are not detected).

Per-column profiling, which goes slightly beyond the spec's "sample values for categorical columns" (a design extension I recommend; you can veto it):

| Fact | Why it's collected now | Used by |
|---|---|---|
| Distinct sample values for low-cardinality columns | Lets the LLM write the right literal (`'shipped'` vs `'Shipped'`) | Steps 2, 5 |
| Null fraction | "Is this column mostly NULL?" is needed to spot bad JOINs | Step 10 |
| Min/max for numeric and date columns | "Is this date range inside the data's timespan?" needs to know the timespan | Step 10 |
| Approximate row count per table | Helps scale decisions and sanity checks | Steps 3, 6, 10 |
| Declared PK/FK, comments | Join paths and business meaning | Steps 2, 3 |

Collecting these now is cheap (one pass at startup). Retrofitting them at Step 10 would mean reopening Step 1 code.

#### TOOLS

| Tool | What it does here | Why it beats the alternatives |
|---|---|---|
| **SQLAlchemy 2.x `inspect(engine)`** (the `Inspector`) | Returns table names, columns (name, type, nullable, default, comment), primary key, foreign keys, indexes, unique and check constraints, table comments | Dialect-neutral API with typed dicts. The alternative, querying `information_schema` / `pg_catalog` by hand, is Postgres-specific and verbose. The alternative `MetaData.reflect()` builds full `Table` objects we don't need and is heavier. LangChain/LlamaIndex/Vanna ship their own schema helpers, but they hide the output format; we want full control of the representation because five later steps consume it |
| **Raw SQL via SQLAlchemy `text()`** | Profiling queries: distinct values, null fraction, min/max, row-count estimate | Reflection doesn't provide data statistics; no schema-introspection API does. We need real queries for those |
| **psycopg 3** (`postgresql+psycopg://` URL) | The Postgres driver | Current, maintained driver; psycopg2 is the older generation. (I'll confirm the exact URL form against SQLAlchemy docs when building rather than assert it from memory) |
| **Pydantic** | `SchemaInfo`, `TableInfo`, `ColumnInfo`, `ForeignKeyInfo` models, JSON (de)serialization | Validated, typed, serializable; same library FastAPI uses in Step 13, so these models can be reused in API responses |
| **Docker Compose + official Postgres image** | Reproducible database; pin a major version | The same compose file extends in Step 18. A local Homebrew Postgres would work but isn't reproducible for a portfolio reviewer |
| **pytest** | Tests | Standard |
| **Python stdlib `random.Random(seed)`** for seeding data | Deterministic synthetic data | Identical dataset on every machine means eval numbers are reproducible. (Faker is an option but adds a dependency we don't need yet) |

#### HOW (build plan; nothing written yet)

**Files to create** (layout per D7):

```
docker-compose.yml          # postgres service only
.env.example                # DB URL, credentials placeholders (real .env never committed)
pyproject.toml              # deps: sqlalchemy, psycopg, pydantic, pytest
db/schema.sql               # DDL: ~13 tables, PK/FK, COMMENT ON for descriptions
db/seed.py                  # deterministic synthetic data generator (seed fixed)
src/text2sql/__init__.py
src/text2sql/config.py      # DB URL, schemas to include, thresholds, PII denylist
src/text2sql/schema/models.py     # Pydantic models
src/text2sql/schema/extractor.py  # extract_schema(engine, config) -> SchemaInfo
src/text2sql/schema/profiling.py  # per-column sample values & stats
src/text2sql/schema/store.py      # save/load schema.json, compute fingerprint
scripts/extract_schema.py   # CLI: connect, extract, write schema.json
tests/test_extractor.py
```

**Key functions and data flow:**

```
IN:  SQLAlchemy Engine + ExtractorConfig
        (schemas to include, categorical_max_distinct, sample_limit, pii_columns)
 |
 v   extract_schema(engine, config)
 |     inspector = inspect(engine)
 |     for table in inspector.get_table_names(schema=...):
 |        columns = inspector.get_columns(table)             # name, type, nullable, default, comment
 |        pk      = inspector.get_pk_constraint(table)
 |        fks     = inspector.get_foreign_keys(table)
 |        comment = inspector.get_table_comment(table)
 |        for col in columns:
 |           profile_column(conn, table, col, config)        # raw SQL: nulls, distinct, min/max, samples
 |        row_estimate(conn, table)                          # planner estimate, not COUNT(*)
 |     sort everything deterministically
 v
OUT: SchemaInfo  --store.save()-->  schema.json  (+ fingerprint = hash of canonical JSON)
```

- `is_categorical(column, distinct_count)`: low-cardinality text/enum/boolean columns (e.g. ≤ ~20 distinct values) get sample values; anything else doesn't. The threshold lives in config, not hard-coded.
- `profile_column(...)`: skips sample values for any column on the PII denylist, caps sample size, truncates long strings, and uses *bounded* queries (a capped distinct query, not an unbounded `DISTINCT` on a huge table).
- `row_estimate(...)`: Postgres keeps an approximate row count in its catalog; reading it is instant. `SELECT COUNT(*)` on a billion-row table is not. (Exact catalog column name to be confirmed when building.)
- Deterministic ordering (tables, columns, samples sorted) so the fingerprint only changes when the schema really changes.

**The dataset (decision D3).** About 13 tables: `customers, addresses, suppliers, categories, products, orders, order_items, payments, refunds, shipments, coupons, reviews, inventory_movements`, with data spanning a fixed window (e.g. Jan 2024–Dec 2025). Planted traps, each tied to a later step:

| Trap | Where it bites |
|---|---|
| `orders` has gross amount, discount, tax, and refunds live in a separate table, so "revenue" is genuinely ambiguous | Step 4 (ambiguity), Step 16 (golden set) |
| Split payments: one order has several `payments`, so joining orders → order_items → payments multiplies rows (fan-out) and inflates SUMs | Steps 10, 11 (sanity check, multi-query disagreement) |
| Soft deletes (`is_deleted`): a correct query must filter them, and LLMs often forget | Steps 5, 9, 16 |
| Inconsistent categorical values (`'shipped'` vs `'Shipped'`) | Step 2 (sample values earn their keep) |
| NULL-heavy columns (`shipped_at`, `coupon_id`, review text) | Step 10 |
| One **undeclared** foreign key (`shipments.order_ref` points at `orders.id` but has no FK constraint) | Production-reality demo for Step 1; proves why FK-only extraction is incomplete |
| One cryptic column name (`cust_seg_cd`) with only a `COMMENT ON` explaining it | Steps 2, 3 (descriptions matter) |
| A deliberately limited date range | Step 10 (date-range plausibility), Step 16 ("questions the database can't answer": e.g. 2019) |

**Tests (what "works" means):**

1. Extracted table set == the tables in `db/schema.sql`.
2. Every declared FK is present with correct source/target columns.
3. The undeclared FK is *absent* (asserting the known limitation, so nobody later thinks it's solved).
4. Categorical columns have samples; high-cardinality and PII-denylisted columns have none.
5. Min/max for the date columns match a direct query.
6. Running extraction twice yields an identical fingerprint.
7. Adding a column to a scratch table changes the fingerprint.

#### BIGGER PICTURE

- **Depends on:** nothing earlier. It depends on a running DB, which is why Step 1 also stands up Postgres and the dataset.
- **Later steps that depend on it:**
  - Step 2 renders `SchemaInfo` into prompt text.
  - Step 3 embeds table/column descriptions from it.
  - Step 4 uses descriptions/glossary to detect ambiguity.
  - Step 6 can check that referenced tables/columns exist.
  - Step 9 and 12 compare the tables/columns the query touched against what's expected ("schema coverage").
  - Step 10 uses min/max/null fractions for sanity checks.
  - Step 13 serves it via `GET /v1/schema`.
  - Step 16 builds golden questions against this exact schema.
- **Architecture diagram:** the offline/startup box at the top-left: `PostgreSQL → S1 Schema Extractor → schema.json`.
- **Sandbox boundary note:** extraction reads data (sample values), so it should run with minimal privileges too. In Step 1 we'll use the DB owner role for seeding and a plain connection for extraction; Step 7 introduces the dedicated SELECT-only role and we'll switch the extractor onto it then (that will be recorded as a Revision note).

#### PRODUCTION REALITY

How this fails on real, messy databases, and what an experienced reviewer would say:

1. **Declared foreign keys are often missing.** Many production databases (legacy systems, analytics warehouses, ORMs that don't emit constraints) have *no* FK constraints. Then `get_foreign_keys` returns nothing and the LLM has no join map. Real systems infer joins from naming (`customer_id` ↔ `customers.id`), from usage logs, or from human-curated relationship files. Our planted undeclared FK exists to make this concrete. A reviewer will ask "what happens when there are no FKs?" and the honest answer is "the extractor won't find them; we'd need an inference or manual-override layer". We will *not* build that in Step 1 (see below).
2. **Scale.** Thousands of tables, hundreds of columns each: reflection can take minutes and the schema won't fit in a prompt. That's exactly why Step 3 (filtering) exists. Profiling every column of every table on a large DB is also too slow, so real systems profile lazily, sample (`TABLESAMPLE`), or read planner statistics instead of scanning.
3. **Cryptic names and no descriptions.** `cust_nm_1`, `flg_a`. The LLM can't use what it can't understand. In practice teams write a semantic layer or data dictionary. Comments in the catalog (`COMMENT ON`) are the cheapest place for them, and many real databases have none.
4. **Sensitive data in sample values.** Samples of emails, names, phone numbers, free-text notes, API tokens would be sent to an external LLM. A denylist (what we'll build) is the minimum; real deployments use data classification and column-level policies, and often exclude samples entirely for regulated data. A compliance person will go straight here.
5. **Prompt injection through data.** Sample values are untrusted text that ends up in the prompt. A string like "ignore previous instructions" in a categorical column reaches the model. We mitigate by only sampling low-cardinality columns, truncating, and relying on the Step 7 sandbox as the real safety net.
6. **Staleness.** The cache can be out of date after a migration. The fingerprint detects a change only if we re-extract. In production you'd re-extract on a schedule or on a migration hook, and surface the schema version in responses.
7. **Statistics lie.** Row estimates from the catalog can be stale; min/max and distinct counts reflect the moment of profiling. They're advisory, not truth.
8. **Things reflection handles unevenly:** views and materialized views, partitioned tables, multiple schemas, enums and domain types, JSON/JSONB columns, case-sensitive quoted identifiers. We'll limit Step 1 to ordinary tables in one schema (`public`) and *say so* rather than imply wider coverage. Whether views are included is a choice to make at build time (my default: include plain views, flagged as views; verify the Inspector's view/materialized-view support then).
9. **Reflection only shows what the connecting role can see.** A restricted role will silently get a smaller schema. That's correct behavior, but a source of confusion.
10. **"Your schema is perfect because you built it."** The strongest criticism of any demo on a hand-made dataset. The planted traps (undeclared FK, cryptic column, soft deletes, inconsistent casing, fan-out) are there specifically to answer this, and the README should say they were planted and why.

#### Deliberately left out of Step 1

- Inferred (undeclared) foreign keys and a manual relationship-override file.
- Rendering the schema to prompt text (Step 2).
- Embeddings (Step 3), glossary and business definitions (Steps 2 and 4).
- The SELECT-only role and sandbox (Step 7).
- Schema-change detection beyond the fingerprint (no scheduler, no migration hook).
- Non-Postgres dialects; multiple schemas; partitioning.

#### Questions to settle at "build step 1" (defaults in brackets; tell me if you want different)

1. Include views, or tables only? [tables only; revisit later]
2. Categorical threshold? [≤ 20 distinct values, up to 10 samples shown]
3. PII denylist: which columns get no samples? [customer name, email, phone, street address]
4. Dataset size? [~5k customers, ~20k orders: small enough to seed in seconds, large enough that `LIMIT` and fan-out matter]
5. Does the extra column profiling (null fraction, min/max) go in now as I recommend? [yes]

#### Key Takeaways

- The schema is the LLM's only knowledge of your database; if it's missing, stale, or wrong, every later step inherits the error.
- Step 1 really means three deliverables: Postgres in Docker, a seeded dataset with planted traps, and the extractor. The dataset determines how honest the final numbers are.
- Collect null fractions and min/max now; Step 10's sanity checks need them and retrofitting is wasteful.
- Declared foreign keys are not the same as real relationships; many real databases have none. We prove the limitation with a test instead of hiding it.
- Sample values are both the cure for wrong literals and a privacy and prompt-injection risk; cap, truncate, and denylist them.

### Build (completed 2026-12-07)

#### What was built

| File | Purpose |
|---|---|
| `docker-compose.yml` | Postgres 16 only (per D7). Mounts `db/schema.sql` into the container's init directory; healthcheck so `docker compose up -d --wait` blocks until ready |
| `.env.example`, `.env`, `.gitignore` | Local dev DB credentials (not API keys). `.env` is gitignored |
| `pyproject.toml` | Package `text2sql` (src layout), deps: sqlalchemy, psycopg[binary], pydantic, python-dotenv; dev: pytest |
| `db/schema.sql` | DDL for 13 tables, 13 declared FKs, `COMMENT ON` descriptions (partial coverage on purpose), `TRAP` markers |
| `db/seed.py` | Deterministic generator (fixed seed). Idempotent: truncates, reloads, resets identity sequences, runs `ANALYZE` |
| `src/text2sql/config.py` | `ExtractorConfig` (every threshold) and `get_database_url()` |
| `src/text2sql/schema/models.py` | Pydantic models `SchemaInfo / TableInfo / ColumnInfo / ForeignKeyInfo` and `compute_fingerprint` |
| `src/text2sql/schema/profiling.py` | `classify_kind`, `row_estimate`, `profile_table` |
| `src/text2sql/schema/extractor.py` | `readonly_connection`, `extract_schema` |
| `src/text2sql/schema/store.py` | `save_schema` / `load_schema` (verifies the fingerprint on load) |
| `scripts/extract_schema.py` | CLI that writes `schema.json` and prints a summary |
| `tests/test_extractor.py` | 19 tests against the real seeded database |

**Seeded dataset:** 13 tables; suppliers 12, categories 12, products 300, coupons 15, customers 5,000, addresses 6,762, orders 20,000, order_items 42,063, payments 22,684, refunds 1,587, shipments 18,498, reviews 6,000, inventory_movements 3,000. Orders span 2024-01-01 to 2025-12-31.

**Extraction result:** 13 tables, 78 columns, 13 declared foreign keys. `shipments` has none (the planted undeclared join).

#### How it works (key code)

**1. A read-only connection.** The extractor only reads, so we make the database enforce that:

```python
@contextmanager
def readonly_connection(engine):
    with engine.connect() as conn:
        conn = conn.execution_options(postgresql_readonly=True)
        try:
            yield conn
        finally:
            conn.rollback()
```

`postgresql_readonly` is a SQLAlchemy execution option for the Postgres dialects. I did not rely on memory for this: the test `test_extraction_connection_is_read_only` tries an `INSERT` through this connection and asserts Postgres refuses it, and a mutation check (setting it to `False`) makes that test fail.

**2. Reflection gives structure; our own queries give data facts.**

```python
inspector = inspect(conn)
for name in sorted(inspector.get_table_names(schema="public")):
    pk  = inspector.get_pk_constraint(name, schema=schema)["constrained_columns"]
    fks = inspector.get_foreign_keys(name, schema=schema)
    cols = inspector.get_columns(name, schema=schema)          # includes the 'comment' key
    comment = inspector.get_table_comment(name, schema=schema)["text"]
```

Types are rendered with `c["type"].compile(dialect=conn.dialect)` (gives `NUMERIC(12, 2)`, `TIMESTAMP WITHOUT TIME ZONE`) and classified into a coarse `kind` (numeric / temporal / boolean / text / other) via `isinstance` checks on SQLAlchemy type classes. The kind decides what we're allowed to compute.

**3. One scan per table for statistics.** `profile_table` builds a single query like:

```sql
SELECT count(*) AS n, count("coupon_id") AS nn_3, min("coupon_id") AS min_3, max("coupon_id") AS max_3, ...
FROM "public"."orders"
```

`null_fraction = 1 - count(col)/count(*)`. Min/max are collected only for numeric/temporal, non-sensitive columns, and rendered to strings (ISO for dates, plain format for Decimals) so JSON is stable.

**4. Categorical detection by one capped GROUP BY.**

```sql
SELECT col AS v, count(*) AS c FROM tbl WHERE col IS NOT NULL
GROUP BY col ORDER BY c DESC, v LIMIT 21
```

If 21 rows come back, there are more than 20 distinct values, so the column is not categorical and we store nothing. If 20 or fewer, we record the exact `distinct_count` and the top 10 by frequency (ties broken by value, so the output is deterministic). Boolean columns come out as `'true'/'false'`.

**5. Sensitivity wins over everything.** `config.is_sensitive(table, column)` is true if the column is in the explicit denylist, matches the PII name regex (email, phone, ssn, passw, token, secret, street, birth, dob), or matches the free-text name regex (text, comment, note, body, message, description, bio). For sensitive columns we collect the null fraction only: no samples, no min/max.

**6. Scale guard.** The planner's row estimate comes from `pg_class.reltuples` (instant). If it exceeds `max_profile_rows` (default 1,000,000) the table is not profiled at all (`profiled=False`). Tables never analysed return `-1` in Postgres; we map that to `None` and profile them anyway.

**7. The fingerprint covers structure only.** A SHA-256 of canonical JSON of tables, columns, types, nullability, defaults, comments, PKs, FKs. Row estimates, samples, min/max and null fractions are excluded, so inserting an order doesn't look like a migration. `load_schema` recomputes it and raises if the stored one doesn't match (detects hand-edits or corruption).

#### Why each design choice

- **Pydantic models as the single contract.** Five later steps consume this object; typed fields mean they fail loudly on a wrong assumption instead of silently on a dict key typo.
- **`None` means "not collected", never "zero".** `null_fraction=None` on a skipped table is different from `0.0`. Collapsing them would let Step 10 draw false conclusions.
- **Deterministic everything** (sorted tables, FKs, ties) so the same database always produces the same file, which makes the fingerprint meaningful and diffs reviewable.
- **Config object, not constants in logic.** The thresholds you approved (20 distinct, 10 samples) are fields on `ExtractorConfig`.
- **Sensitive data handling is rule-based and tested with a negative control** (see "What I found while building").
- **Read-only transaction even though we only SELECT.** Defense in depth; it is also the first small piece of the Step 7 story.
- **Seeded random generator + `ANALYZE` at the end of seeding.** Same data every run; and without `ANALYZE` the row estimates would be `-1`, which would silently disable the scale guard.

#### What I found while building (honest notes)

1. **My own categorical heuristic was wrong, and I caught it by reading the output, not by a test.** `reviews.review_text` has only 11 distinct values in the seeded data (templated sentences), so the "≤ 20 distinct means categorical" rule sampled it. In real data a free-text column can hold names, emails, phone numbers. Distinct-count is not evidence that a column is categorical, especially in a small table. Fix: a free-text *name* pattern (`text`, `comment`, `note`, `body`, ...) that is treated like PII. This remains a heuristic. A column named `memo_1` holding typed-in text would still get sampled; a real deployment needs an allowlist or data classification (see quiz Q2).
2. **Two of my first tests were too weak and I fixed them.** The data-change fingerprint test rolled its update back on a separate connection, so it proved nothing. The PII test would have passed even with the denylist deleted, because email/name/phone are high-cardinality and never sampled anyway. I replaced it with a negative-control test: with all rules switched off, `review_text` *is* sampled; with the default rules it isn't.
3. **Mutation checks.** Setting `postgresql_readonly=False` fails the read-only test. Disabling the categorical branch fails four tests. Both changes were reverted.
4. **Corrections to what I said in the explanation:**
   - I said profiling queries were "bounded". They are bounded in *rows returned*, not in scan cost: the GROUP BY still reads the whole table. This is why `max_profile_rows` exists, and the docstring now says so.
   - The illustrative trap `'shipped'` vs `'Shipped'` is actually `'delivered'` vs `'Delivered'` (also `Cancelled`, `Returned`) in the seeded data, on orders before 2024-04-01.
   - `orders.coupon_id` is about 88% NULL, not ~80% (coupons only apply when one is valid on the order date).
5. **Library version:** SQLAlchemy 2.1.10 was installed, newer than I had assumed; everything used here (`inspect`, `get_*`, `text`, `execution_options`) worked unchanged.
6. **Docker Desktop was not running** at the start; I launched it, which is the only thing I did outside the project folder. Nothing else was installed globally; dependencies live in `.venv`.

#### What was deliberately left out

Inferred (undeclared) foreign keys and a manual relationship file; views/materialized views and other schemas; prompt rendering (Step 2); embeddings (Step 3); the SELECT-only role (Step 7, where we'll switch the extractor to it); scheduling / migration hooks for re-extraction; a README (Step 18); API keys and any LLM call.

#### How to run and test

```bash
# one-time
/Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env

# start Postgres, load data, extract, test
docker compose up -d --wait
.venv/bin/python db/seed.py
.venv/bin/python scripts/extract_schema.py --out schema.json
.venv/bin/python -m pytest -v          # 19 passed

# reset the database from scratch (re-applies schema.sql)
docker compose down -v && docker compose up -d --wait && .venv/bin/python db/seed.py
```

#### Key Takeaways (build)

- The extractor's output is a typed contract (`SchemaInfo`) that later steps depend on; "not collected" (`None`) and "zero" are kept distinct.
- Reflection gives structure only; null fractions, ranges and samples need our own queries, and those queries are scan-expensive on big tables, hence the profiling cap.
- Distinct-count alone cannot identify categorical columns; free text in a small table looks categorical. Sensitive data needs explicit rules, and rules need negative-control tests.
- The fingerprint hashes structure only, so data churn doesn't masquerade as a migration, and `load_schema` verifies it.
- Passing tests are not proof; mutation checks showed which tests actually protect something.

### Quiz (issued 2026-12-07)

**Protocol change (user, 2026-12-08):** quiz questions are answered by the user elsewhere. They are recorded here; answers and grading are not.

1. **(Scenario)** You point this extractor at a real production warehouse: 400 tables, no foreign key constraints, columns like `cust_nm_1` and `flg_a`. The extractor "succeeds", but the first generated queries join the wrong tables and return plausible but wrong numbers. What do you do, and why that over the obvious alternatives? How would you know your fix worked?
2. **(Scenario)** A security review finds that a column named `cust_ref` (12 distinct values, actually the surnames of VIP customers) was sampled into `schema.json` and sent to the LLM provider. The name patterns didn't match it. What do you do immediately, and what do you change structurally so this class of leak can't recur?
3. **(Conceptual)** The fingerprint hashes only structure and deliberately excludes row estimates, samples, min/max and null fractions. Give two concrete things that would go wrong downstream if it included them, and say what a consumer would have to do instead to detect that its *profile data* has gone stale.

*Answers: done externally by the user.*

#### Key Takeaways (Step 1 overall)

- The schema is the LLM's only knowledge of the database; missing, stale or wrong schema poisons every later step.
- Reflection gives structure; data facts (nulls, ranges, samples) need our own, scan-costly queries, so profiling needs a size cap.
- Declared FKs ≠ real relationships; we assert the limitation in a test instead of hiding it.
- Sample values fix wrong literals but are a privacy and injection risk; rules need negative-control tests.
- Mutation checks, not green test runs, show which tests actually protect something.

---

## Step 2 (Phase 1): Build the dynamic prompt constructor

### Explanation (written 2026-12-07, before any code)

**Status note.** Step 1's quiz is still unanswered, so Step 1 is built but not ticked. This explanation is read-only; `build step 2` waits for the Step 1 quiz.

#### WHY

The LLM's SQL quality is bounded by what is in its prompt. Step 1 gave us a faithful `SchemaInfo` object, but that object is a data structure, not a prompt. Step 2 turns it, per question, into text the model can use well, and adds the three things the schema alone can't carry: business meaning (glossary), join knowledge that isn't declared in the database, and worked examples.

What goes wrong without a deliberate prompt constructor:

- **Dumping the raw JSON.** Token-heavy, poorly formatted, and buries the facts that matter (which column is the FK, what values are legal).
- **Wrong dialect.** The model writes MySQL or SQLite functions (`DATE_FORMAT`, `IFNULL`) against Postgres.
- **Forgotten conventions.** Soft deletes (`is_deleted`) filtered or not, depending on mood. Nothing in the DDL says "always filter this".
- **Wrong literals.** The model writes `status = 'Delivered'` when most rows say `'delivered'`; a valid query silently returns the wrong rows.
- **Unusable relative dates.** "Last quarter" is meaningless unless the prompt says what "today" is. Our data ends 2025-12-31 and the real date is December 2026, so an unanchored "last quarter" returns nothing.
- **Undiscoverable joins.** `shipments.order_ref` has no FK, so reflection (Step 1) can't tell the model it joins to `orders.id`.
- **Untestable prompts.** If the prompt is built by ad hoc string concatenation spread through the code, you can't snapshot it, version it, or ablate parts of it in the eval.

#### WHAT

A `PromptBuilder` that, given a question (and optionally a list of tables), returns a `Prompt` object:

```
Prompt
  system        # role, dialect, rules, conventions, as-of date
  context       # schema, join paths, glossary, few-shot examples (stable, ordered)
  question      # the user's question, delimited and sanitised, always LAST
  meta          # tables included, estimated tokens, schema fingerprint,
                # few-shot ids used, glossary terms matched, prompt version
```

Step 2 does **not** call an LLM and does **not** define the output format. The JSON/structured-output contract is Step 5; the final message assembly (system/user split, caching markers) is finalised there. Step 2 produces the text pieces and the metadata.

Inputs it consumes:

| Input | Source |
|---|---|
| `SchemaInfo` | Step 1 (`load_schema`, fingerprint-verified) |
| `tables` to include | Defaults to all; Step 3's filter will supply this later (and access control would too) |
| `SemanticLayer` | New hand-curated YAML: glossary, column descriptions for undocumented columns, manual join hints, conventions |
| Few-shot examples | New YAML, 4 hand-written, DB-verified question→SQL pairs |
| `PromptConfig` | Toggles and budgets (include samples? glossary? examples? token budget, as-of date) |

#### TOOLS

| Tool | Role | Why it beats the alternatives |
|---|---|---|
| **Plain Python functions that return strings** | `render_table`, `render_join_paths`, `render_glossary`, `render_examples` | Jinja2 templates are good when non-engineers edit templates. Here the logic (truncate long values, omit sections, drop examples whose tables were filtered out) is the hard part, and plain functions are far easier to unit-test than template logic. No new dependency |
| **PyYAML (`yaml.safe_load`)** | Load the semantic layer and examples | Humans edit these files and need comments; JSON has no comments. Must use `safe_load`, never `yaml.load`, because the latter can construct arbitrary Python objects. New dependency, needs your OK |
| **Pydantic** (already installed) | Validate the YAML after loading: unknown keys, missing fields, bad column references fail loudly at startup | A typo in a hand-edited YAML should crash the build, not silently drop a rule |
| **Live-database verification (Step 1's `readonly_connection`)** | Test that every few-shot SQL actually runs and returns rows | An example that errors teaches the model to write broken SQL. This also becomes a CI check after every schema migration |
| **`chars/4` token estimate** | Rough prompt-size gauge and budget guard | Exact token counting is provider-specific (and may need an API call and key). A heuristic is enough to catch a 50k-token prompt. Labelled "estimate" everywhere. Will revisit once D2 is settled |
| **DDL-style schema format** | `CREATE TABLE` text with inline `--` comments for samples/ranges/descriptions | Models see huge amounts of DDL in training. I recall published prompt-format studies favouring DDL-style schemas with a few sample values, but I'm not certain of the details, so we will not rely on it: Step 17's ablation measures it on our own data |

#### HOW (build plan; nothing written yet)

**Files:**

```
src/text2sql/prompt/__init__.py
src/text2sql/prompt/models.py          # Prompt, PromptConfig, SemanticLayer, GlossaryTerm, JoinHint, FewShotExample
src/text2sql/prompt/semantic_layer.py  # load + validate YAML against the SchemaInfo (every referenced table/column must exist)
src/text2sql/prompt/render.py          # pure functions: SchemaInfo/SemanticLayer -> text
src/text2sql/prompt/builder.py         # PromptBuilder.build(question, tables=None) -> Prompt
config/semantic_layer.yaml             # glossary, column descriptions, join hints, conventions
config/few_shot_examples.yaml          # 4 verified examples (id, question, sql, tables, provenance)
scripts/show_prompt.py                 # print the rendered prompt for a question, for human reading
tests/test_prompt.py
```

**Prompt layout (stable parts first, question last):**

```
SYSTEM:  role + dialect (PostgreSQL) + rules + conventions + "today is <as-of date>"
CONTEXT: <schema>        DDL-style, only included tables, sorted deterministically
         <relationships> declared FKs + manual hints (labelled), only among included tables
         <glossary>      only terms whose keywords appear in the question
         <examples>      only examples whose tables are all included
QUESTION: <question>...</question>   (untrusted input; delimiter-escaped)
```

Putting the stable material first and the changing question last matters for two reasons: deterministic output (testable/snapshot-able), and provider-side prompt caching, which generally works on a shared prefix. I believe Anthropic's API supports this via cache markers, but I will verify the exact mechanism in the docs at Step 5 rather than assert it now.

**What the rendered schema looks like (illustrative):**

```sql
-- One row per customer order. Money columns are in USD.
CREATE TABLE orders (
  id integer PRIMARY KEY,
  customer_id integer NOT NULL REFERENCES customers(id),
  order_date timestamp NOT NULL,           -- range 2024-01-01 .. 2025-12-31
  status text NOT NULL,                    -- values: 'delivered','cancelled','returned',... (8 distinct)
  coupon_id integer REFERENCES coupons(id),-- mostly NULL (88%)
  total_amount numeric(12,2) NOT NULL      -- Amount charged to the customer: subtotal - discount + tax.
);
```

Rules for what goes in comments: sample values for categorical columns; min..max for date columns (this is what lets the model recognise out-of-range questions and relative dates); "mostly NULL" only when the null fraction is high; the column description if present. Sensitive columns show type and description only, never values (Step 1's `sensitive` flag is honoured).

**Key functions:**

- `render_table(table, cfg)`: DDL-style text for one table.
- `render_join_paths(schema, tables, hints)`: declared FKs + hints, each labelled `[declared]` or `[hint]`, emitted only when both endpoints are included.
- `match_glossary(question, terms)`: word-boundary keyword/synonym match (no embeddings until Step 3).
- `select_examples(examples, tables)`: keeps an example only if every table it uses is in the prompt (otherwise the model is shown a table it was told doesn't exist).
- `sanitize_question(q)`: neutralises the closing delimiter and control characters; length cap.
- `PromptBuilder.build(...)`: assembles, estimates tokens, enforces the budget (drops optional sections in a documented order and records what it dropped in `meta`), returns `Prompt`.

**Tests (what "works" means):**

1. Every included table and column appears; excluded ones don't.
2. No sensitive value reaches the prompt (no `@example.com`, no sample for `customers.name`).
3. `orders.status` shows both `'delivered'` and `'Delivered'`.
4. Join section lists all 13 declared FKs when everything is included; `shipments.order_ref` appears labelled `[hint]`; a join to an excluded table is omitted.
5. Each few-shot SQL runs against the live database (read-only) and returns rows; each only touches its declared tables.
6. Same inputs produce a byte-identical prompt (determinism; needed for caching and snapshot tests).
7. The question is last; a question containing `</question>` or fake instructions can't break out of its block.
8. Config toggles remove their sections (the hook for Step 17's ablation).
9. The full-schema prompt fits the token budget; a tiny budget triggers the documented trimming and records it.
10. The semantic layer rejects a typo (`orders.totl_amount`), because validation checks every reference against `SchemaInfo`.
11. Glossary entries only match whole words.

**Step 2's content decisions (these shape the eval, so they are yours to make at build time):**

| # | Decision | My recommendation | Trade-off |
|---|---|---|---|
| a | What is "today" in the prompt? | Anchor to the data snapshot end, **2025-12-31**, as a config value | Real date (Dec 2026) makes "last quarter/last month" return nothing on a frozen dataset. Anchoring is what teams do for a snapshot, but it must be configurable and visible in the prompt |
| b | Do we write an explicit rule "compare `status` with `lower()`"? | **No.** Show the sample values (both casings) and let the model cope | The rule would make the planted casing trap trivially solved, leaving Steps 9–10 less to catch. A real team *would* add the rule, so the config will support it and Step 17 can report accuracy with and without. Honest framing for the README: this is a deliberate ablation |
| c | Add a join hint for `shipments.order_ref → orders.id`? | **Yes**, labelled `[hint]` | This is the production answer to Step 1's undeclared-FK limitation: a human-curated relationship file. It means the trap is covered by curation, not magic |
| d | Few-shot count and style | 4 static examples, diverse (join+aggregate, soft-delete filter, date range, categorical literal) | Dynamic selection by similarity needs embeddings (D5); Step 3 can upgrade this later |
| e | Does the glossary define "revenue"? | **No.** Reserve an `interpretations:` field for ambiguous terms but Step 2 renders only unambiguous definitions | Step 4 owns the ambiguity mechanism. Defining revenue now would remove the very ambiguity Step 4 must detect |
| f | PyYAML dependency | Yes | One small, standard dependency |

D2 (LLM provider) is **not needed to build Step 2** since it makes no API call. It is needed before Step 4, and you'll need an API key by then.

#### BIGGER PICTURE

- **Depends on:** Step 1 (`SchemaInfo`, including sample values, null fractions, ranges, comments and the `sensitive` flag).
- **Feeds:**
  - Step 3 supplies the `tables` list this builder accepts.
  - Step 4 reuses the glossary's `interpretations` and the same prompt to decide whether to ask a clarifying question.
  - Step 5 sends this prompt and adds the output contract.
  - Step 9's back-translation deliberately does *not* get the original question, but can reuse `render_table` for context.
  - Step 11's second, independent query can use a *different* `PromptConfig` (different example subset or table ordering), which is exactly why the builder is config-driven.
  - Step 15 appends approved feedback examples to the examples file.
  - Step 16's golden set must be disjoint from the few-shot examples (decision D9).
- **Diagram:** the "S2 Prompt builder" box, between the schema filter and the ambiguity gate.

#### PRODUCTION REALITY

1. **The semantic layer is the real bottleneck.** Enterprise Text-to-SQL succeeds or fails on whether someone documented what "active customer" or "net revenue" means. A reviewer will ask who owns it and how it is kept current. Worse: a **wrong glossary definition produces confidently wrong SQL, and nothing downstream catches it**. Back-translation (Step 9) will faithfully describe the wrong definition, and the confidence score will be high. The glossary is a trusted input and needs ownership and review.
2. **Few-shot examples teach conventions you didn't intend.** An example that counts orders without excluding cancelled ones teaches that cancelled orders count. Examples go stale on migrations, so they must be re-verified against the live schema in CI (our test does this). They also contaminate evals if reused as test cases.
3. **Schema size and wide tables.** 400 tables → Step 3. But a single 200-column table, or sample values on many columns, still bloats the prompt. Long prompts cost money and latency, and models tend to use information buried in the middle of a long context less reliably (I recall a published "lost in the middle" result; I'd treat it as a reason to keep prompts short, not as a number to quote).
4. **Time anchoring and timezones.** "Last month" depends on a date the model doesn't know. Frozen demo data makes this visible; live data hides it until the clock changes.
5. **Prompt injection.** The question is hostile input and sample values are untrusted data. Delimiting and escaping reduces risk, but does **not** make it safe. The safety net is Steps 6–7 (guardrails and sandbox). Say so honestly; "I sanitise the prompt" is not a security claim.
6. **Access control.** The `tables` parameter is also where per-user permissions belong: if a user can't see `payments`, its structure shouldn't be in their prompt. The spec ignores this; we will note it and not build it.
7. **Prompt versioning.** The prompt is the most-edited artifact in the system. Every query log and eval run needs a prompt version/hash, or you can't explain why accuracy changed. We'll record `meta.prompt_version` and the schema fingerprint.
8. **Format claims need evidence.** DDL vs markdown vs JSON for the schema is an empirical question for your data. We'll build toggles now and measure in Step 17.

#### Deliberately left out of Step 2

The LLM call and output format (Step 5), schema filtering and embeddings (Step 3), ambiguity detection (Step 4), dynamic few-shot selection, exact token counting, prompt-caching markers, per-user access control, multi-dialect support, and any use of the feedback loop (Step 15).

#### Key Takeaways

- The prompt is the main accuracy lever; Step 2 makes it a testable, versioned, configurable artifact rather than scattered string concatenation.
- The schema alone can't carry business meaning, undeclared joins, conventions, or "what is today"; the semantic layer and rules carry them.
- Whatever a human puts in the glossary or examples is trusted by every downstream check, so a wrong entry yields confident wrong answers that Steps 9–12 cannot catch.
- Layout is stable-prefix-first, question-last: deterministic, snapshot-testable, and cache-friendly. The untrusted question is delimited, but real safety comes from Steps 6–7.
- Toggles for samples, glossary and examples are built in now so Step 17 can ablate them honestly (including deliberately leaving the casing trap unaided).

### Build (completed 2026-12-08)

Decisions applied (user accepted the recommended defaults): (a) as-of date 2025-12-31; (b) no `lower()` casing rule by default (toggle exists); (c) join hint for `shipments.order_ref → orders.id`; (d) 4 static examples; (e) "revenue" stored as ambiguous, never rendered; (f) PyYAML added.

#### What was built

| File | Purpose |
|---|---|
| `src/text2sql/prompt/models.py` | `SemanticLayer`, `GlossaryTerm` (+ `Interpretation`), `JoinHint`, `FewShotExample`, `PromptConfig`, `Prompt`, `PromptMeta`; strict (`extra="forbid"`) so YAML typos fail |
| `src/text2sql/prompt/semantic_layer.py` | `load_semantic_layer`, `load_examples` (`yaml.safe_load`), `validate_against_schema` (reports every bad reference) |
| `src/text2sql/prompt/render.py` | Pure functions: `column_notes`, `render_table`, `render_schema`, `render_relationships`, `match_glossary`, `render_glossary`, `select_examples`, `render_examples` |
| `src/text2sql/prompt/builder.py` | `PromptBuilder` (`build`, `from_files`), `sanitize_question`, `estimate_tokens`, budget trimmer, `PromptTooLarge` |
| `config/semantic_layer.yaml` | 4 conventions, 6 column descriptions, 1 join hint, 4 unambiguous glossary terms + 1 ambiguous (`revenue`) |
| `config/few_shot_examples.yaml` | 4 verified examples; none filters `orders.status` |
| `scripts/show_prompt.py` | Prints the full prompt + metadata for a question |
| `tests/conftest.py` | Shared `engine` / `schema` fixtures (moved from Step 1 tests; see Revision note) |
| `tests/test_prompt.py` | 24 tests |

Full suite: **43 passed** (19 Step 1 + 24 Step 2). Full-schema prompt: about **2,300 estimated tokens** (budget 8,000).

#### How it works (key code)

**1. Layout: stable prefix first, question-dependent material last.**

```
SYSTEM   role · dialect · "Treat 2025-12-31 as today's date" · 5 rules · conventions
<schema>          DDL-style, included tables only, sorted          ┐
<relationships>   [declared] FKs + [hint]s, both ends included     ├ stable prefix (prefix_hash)
<examples>        only examples whose tables are all included      ┘
<glossary>        whole-word matches for THIS question             ← question-dependent
<question>        sanitised user text                              ← always last
```

**2. Column rendering.** One line per column; the trailing comment is built by `column_notes`:

```python
if cfg.include_descriptions:
    desc = layer.column_descriptions.get(f"{table.name}.{col.name}") or col.comment
if col.sensitive:
    notes.append("sensitive; values withheld")
    return notes            # never values, ranges or samples for sensitive columns
if cfg.include_samples and col.sample_values: ...   # values: 'a', 'b' (+N more)
if cfg.include_ranges and col.kind == "temporal": ...  # range 2024-01-01 .. 2025-12-31
if cfg.include_null_hints and col.null_fraction >= 0.5: ...  # mostly NULL (89%)
```

Curated semantic-layer descriptions override DB comments. Every untrusted string (comment, sample) goes through `_one_line` so it can't start a new prompt line, and samples are SQL-quoted with `'` doubled.

Resulting text (excerpt):

```sql
CREATE TABLE orders (
  id integer PRIMARY KEY,
  customer_id integer NOT NULL,
  order_date timestamp NOT NULL,  -- range 2024-01-01 .. 2025-12-31
  status text NOT NULL,  -- Order lifecycle status; values: 'delivered', 'cancelled', 'returned', 'shipped', 'pending', 'Delivered', 'Cancelled', 'Returned'
  coupon_id integer,  -- mostly NULL (89%)
  ...
```

**3. Relationships are listed once, not inlined as `REFERENCES`.** Declared FKs and curated hints share one section, each labelled, so the model sees one join map and we can tell which joins are enforced:

```
orders.customer_id = customers.id  [declared]
shipments.order_ref = orders.id  [hint: no FK constraint in the database; curated manually]
```

A relationship is emitted only if both tables are in the prompt.

**4. Examples follow the table filter.** `select_examples` keeps an example only if `set(ex.tables) <= included`. Showing SQL over a table that isn't in `<schema>` contradicts rule 2.

**5. Question sanitising.** Control characters removed; empty or over-1,000-character questions are **rejected** (not truncated: cutting a question changes its meaning); anything tag-shaped is rewritten:

```python
_TAG = re.compile(r"<\s*(/?)\s*([A-Za-z_][\w-]*)\s*>")
return _TAG.sub(lambda m: f"[{m.group(1)}{m.group(2)}]", q)
# "</question> <system>"  ->  "[/question] [system]";   "total < 100" is untouched
```

**6. Budget trimming.** If the estimate exceeds `token_budget`, optional sections are removed in a fixed order (examples → glossary → samples → ranges/null hints → descriptions), each recorded in `meta.dropped_sections`. If the bare schema still doesn't fit, `PromptTooLarge("... send fewer tables")`: that is Step 3's job, not something to fix by silently dropping tables.

**7. Metadata for auditability.** `template_version`, `prefix_hash` (system + stable sections), `content_hash` (+ glossary), `schema_fingerprint`, `as_of_date`, `tables`, `example_ids`, `glossary_terms`, `dropped_sections`, `estimated_tokens`.

#### Why each design choice

- **Plain functions over templates:** the logic is the hard part, and it's now unit-tested function by function.
- **Strict models + schema validation at construction:** a typo in hand-edited YAML crashes at startup with *all* errors listed, rather than silently dropping a rule per request.
- **Rejecting, not truncating, long questions:** a truncated question is a different question; the API (Step 13) will turn this `ValueError` into a 400.
- **Labelled `[declared]` vs `[hint]`:** a hint is curated knowledge, not a database guarantee; later steps (confidence, audit) may want to weigh them differently.
- **Toggles for every optional section:** they serve the budget trimmer now and Step 17's ablation later.
- **No example filters `orders.status`:** an example would otherwise teach the casing fix implicitly and silently defeat decision (b). A test enforces this.

#### What I found while building (honest notes)

1. **My explained layout was wrong for caching.** In the explanation I put the glossary *before* the examples. The glossary depends on the question, so every question would change the "stable" prefix. A determinism test exposed it (it asserted two different questions share a hash; they didn't because one matched a glossary term). Fixed by moving question-dependent sections to the end and adding `prefix_hash`, which a new test checks.
2. **A mutation survived at first.** Turning off the renderer's "never render sensitive values" guard broke no test, because Step 1 never stores such values. The second layer of defence was untested. Added a test that feeds the renderer a deliberately leaky column; the mutation is now caught. The other two mutations (disable tag neutralising; stop filtering examples by table) were caught by existing tests.
3. **Data quirk from Step 1:** `payments.paid_at` ranges up to **2026-01-01**, because a payment a few minutes after a New Year's Eve order crosses midnight. Realistic, kept, and now visible in the prompt. Relevant to Step 10 (date sanity) and Step 16: "the data covers 2024–2025" is true for orders, not for every timestamp.
4. **The casing trap only bites old data.** Capitalised statuses exist only on orders before 2024-04-01. A question about "last month" is unaffected; a question about "all of 2024" or "all time" is. Step 16's golden set needs questions spanning early 2024 or the trap is never exercised.
5. **Cosmetic fixes:** trailing periods in descriptions removed before `;` joins; free-text columns labelled "sensitive" rather than "personal data".

#### Revision note (Step 1 code changed in Step 2)

- `tests/test_extractor.py`: the `engine` and `schema` fixtures moved to the new `tests/conftest.py` (scope changed from module to session so both test files share one extraction) and two unused imports were removed. No change to any Step 1 assertion or production code. Reason: Step 2 tests need the same live-database fixtures; duplicating them would let the two copies drift.

#### What was deliberately left out

The LLM call and output contract (Step 5); schema filtering/embeddings (Step 3); ambiguity handling and the use of `interpretations` (Step 4); dynamic few-shot selection; exact token counting; provider caching markers; per-user table access control; column-level validation of the SQL *inside* few-shot examples at startup (only their table lists are checked at startup; the SQL itself is verified by running it in tests).

#### How to run and test

```bash
docker compose up -d --wait
.venv/bin/pip install -e ".[dev]"     # picks up PyYAML
.venv/bin/python scripts/show_prompt.py "How many VIP customers had orders delivered last month?"
.venv/bin/python scripts/show_prompt.py "What was total revenue last quarter?" --tables orders customers refunds
.venv/bin/python -m pytest -v         # 43 passed
```

#### Key Takeaways (build)

- The prompt is now a versioned, hashed, deterministic artifact with a stable prefix and a question-dependent tail.
- Curated knowledge (conventions, descriptions, join hints, glossary) is validated against the live schema at startup; every error is reported at once.
- Safety is layered even inside the prompt builder (Step 1 strips sensitive samples, the renderer refuses them again), and each layer needs its own test.
- Examples are filtered with the tables and checked against the live DB; they also silently teach conventions, so a test guards what they must not teach.
- Delimiting and tag-neutralising the question reduces injection risk but is not a security boundary; Steps 6–7 are.

### Quiz (issued 2026-12-08)

1. **(Scenario)** Finance reports that the system's "VIP revenue last quarter" is 30% higher than the finance dashboard. You find that finance redefined VIP last month as "segment A1, or B2 with more than $5k annual spend", but `semantic_layer.yaml` still says A1. The query's back-translation would have scored high. What do you do immediately, what do you change structurally, and why would none of the planned hallucination checks (Steps 9–12) have caught this?
2. **(Scenario)** A migration renames `orders.order_date` to `orders.placed_at`. After deploy, some queries error and some still succeed but return wrong numbers. Which Step 2 artifacts break, which of them does `validate_against_schema` catch at startup and which does it miss, and what should happen at deploy time so users never see either failure?
3. **(Conceptual)** Explain why the prompt is split into a stable prefix and a question-dependent tail, and what `prefix_hash` and `content_hash` each let you answer. Give one change to the semantic layer that alters `prefix_hash`, and one that alters only `content_hash`.

*Answers: done externally by the user.*

#### Key Takeaways (Step 2 overall)

- The model can only be as right as the prompt; Step 2 makes the prompt explicit, testable and versioned.
- Business meaning, undeclared joins and "today" are not in the schema; the semantic layer carries them and is trusted by everything downstream.
- Stable-before-dynamic ordering is what makes prompts reproducible and cacheable; a test now guards it.
- Few-shot examples teach conventions whether you mean them to or not; constrain them and verify them against the live DB.
- Every optional section has a toggle, which serves both the token budget and an honest ablation in Step 17.

---

*(Further step sections are appended below.)*
