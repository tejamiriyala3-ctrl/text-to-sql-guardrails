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

Status (updated 2026-12-07): **D1 (PostgreSQL), D3 (synthetic e-commerce DB), D6 (Python 3.13 venv + pip + pyproject.toml) and D7 (`src/` layout, Postgres-only compose in Step 1) are DECIDED**, by accepting the recommendations below. D2, D4, D5, D8, D9 remain open; D2 must be settled before Step 2 is built. **Update 2026-12-08: D5 decided (fastembed + bge-small-en-v1.5, see Step 3). D2 decided by the user: **OpenRouter free models with a fallback chain, one account and one key** (Sarvam AI was considered and dropped the same day). This deviates from the spec's 'GPT-4o or Claude Sonnet'; what matters for the spec is tool calling / structured JSON output, which OpenRouter supports per model and endpoint (`require_parameters: true` enforces it). A proposed two-account setup was not adopted: OpenRouter's terms §7(3) forbid multiple accounts to circumvent use limits, and their docs state extra accounts or keys do not change limits.** The "Your decision" column below was written before this and is left as originally recorded. I recommend; you decide. Step 1 needs D1, D3, D6, D7 only. The rest can wait until the step that needs them.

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
- [x] Step 3 (Phase 1): Implement schema filtering
- [x] Step 4 (Phase 1): Handle ambiguity explicitly

**Phase 2: SQL Generation and Safety Layer**
- [x] Step 5 (Phase 2): Generate SQL with structured output
- [x] Step 6 (Phase 2): Implement the guardrail middleware
- [x] Step 7 (Phase 2): Add query sandboxing
- [x] Step 8 (Phase 2): Build the execution layer

**Phase 3: Hallucination Detection System**
- [x] Step 9 (Phase 3): SQL-to-question verification
- [x] Step 10 (Phase 3): Result sanity checking
- [x] Step 11 (Phase 3): Multi-query validation
- [x] Step 12 (Phase 3): Confidence scoring system

**Phase 4: Query Interface**
- [x] Step 13 (Phase 4): Build the API endpoints
- [x] Step 14 (Phase 4): Create the frontend
- [x] Step 15 (Phase 4): Add the feedback loop

**Phase 5: Evaluation Suite**
- [x] Step 16 (Phase 5): Create the golden query dataset
- [x] Step 17 (Phase 5): Run automated evals
- [x] Step 18 (Phase 5): Containerize and document

**Phase 6: Polish for Portfolio**
- [x] Step 19 (Phase 6): Demo script
- [x] Step 20 (Phase 6): README narrative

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

## Step 3 (Phase 1): Implement schema filtering

### Explanation (written 2026-12-08, before any code)

#### WHY

Step 2 renders every table it is given. For our 13-table database that is about 2,300 tokens, which fits easily. A real warehouse with 400 tables and thousands of columns does not fit, and even when it technically fits, a huge prompt costs more, is slower, and gives the model more wrong tables to pick from. The spec's answer: embed the question, embed descriptions of tables and columns, and send only the relevant tables.

**What breaks without it (at scale):** `PromptTooLarge` from Step 2's budget guard; or, if the budget is raised, slow and expensive requests where the model joins `orders_archive` instead of `orders` because both were in front of it.

**What breaks if you do it badly (at any scale):** filtering can only *remove* information. If it drops a table the query needs, the SQL is guaranteed wrong, or the model invents the missing table. That is why this step is mostly about **recall** (never miss a needed table), not precision.

**The honest position for this project (critique C12):** our schema fits, so on our data a filter can only hurt. I'll build it properly, measure it, and make it switch on automatically only when the full schema exceeds the budget. That gives a real, tested component for the portfolio without degrading our own accuracy numbers.

#### WHAT

A `SchemaFilter` that takes a question and returns a `TableSelection`:

```
TableSelection
  tables      sorted list to pass to PromptBuilder.build(question, tables=...)
  scores      per-table relevance score
  reasons     per-table why: lexical | semantic | glossary | bridge | full-schema
  mode        auto | always | never  (what actually ran)
  fell_back   True if it gave up and sent the full schema (low confidence / fits anyway)
```

Plus:

- An **embedding index** of schema "documents", cached on disk and rebuilt only when the documents change.
- A **join-path closure** that adds the bridge tables needed to connect the selected ones (see HOW; this is the part the spec misses).
- A **labeled table-recall set** (~25 questions → required tables), kept separate from Step 16's golden set, and a recall metric.
- A **scale test** using ~150 synthetic distractor tables built in memory (not in the database), so the filter is exercised where it matters.

#### TOOLS

| Tool | Role | Why / alternatives |
|---|---|---|
| **Local embedding model**, e.g. `BAAI/bge-small-en-v1.5` (384 dimensions) | Turns question and schema documents into vectors | Small, fast on CPU, no API key, reproducible (decision D5). `all-MiniLM-L6-v2` is the other common small choice. Hosted embeddings (Voyage, OpenAI) are higher quality but add a key, cost and a network dependency. To my knowledge Anthropic has no embedding endpoint of its own |
| **`fastembed`** (ONNX runtime) *or* **`sentence-transformers`** (PyTorch) | Runs the model locally | `sentence-transformers` is the most standard library but pulls in PyTorch (hundreds of MB, and the Docker image in Step 18 grows a lot). `fastembed` runs the same kind of model through ONNX with a much smaller footprint. I lean `fastembed`, but I have not verified its current API or Python 3.13 support in this environment; I'll check at build time and fall back to `sentence-transformers` if needed |
| **NumPy** | Cosine similarity over a few hundred vectors | Comes with either library. A vector database (pgvector, FAISS, Chroma) is unnecessary for ~100 vectors; pgvector is what I'd use at thousands of tables, since we already run Postgres |
| **Plain-Python BFS over the join graph** | Bridge tables between selected tables | Declared FKs + Step 2 join hints form a graph of 13 nodes. `networkx` would work but is a dependency for ~20 lines of code |
| **Lexical matching** (whole-word table/column names, synonyms, sample values) | Catches exact mentions embeddings can miss | Embeddings are fuzzy; a question saying "refunds" or "PayPal" should select `refunds` / `payments` deterministically |

#### HOW (build plan; nothing written yet)

**1. Build schema documents** (one per table plus one per column), from Step 1's `SchemaInfo` and Step 2's semantic layer:

```
table doc:  "orders: One row per customer order. Money columns are in USD.
             Columns: order_date, status, coupon_id, subtotal_amount, total_amount ..."
column doc: "orders.status: Order lifecycle status. Values: delivered, cancelled, returned ..."
column doc: "customers.cust_seg_cd: Customer segment code: A1 = VIP, B2 = regular ..."
```

Sensitive columns contribute their name and description only, never values (same rule as Steps 1–2).

**2. Embed and cache.** Vectors are cached keyed by a hash of *(model name + document text)*, not by the schema fingerprint. The fingerprint is structure-only, but documents also contain sample values and semantic-layer text, which can change without a migration (the Step 2 quiz Q3 idea applied).

**3. Score tables (hybrid):**

```
semantic(table) = max( sim(question, table_doc), max over its columns sim(question, column_doc) )
lexical(table)  = whole-word hit on the table name, a column name, a synonym, or a sample value
glossary(table) = a matched glossary term references one of its columns   (e.g. "VIP" -> customers)
```

**4. Select:** every lexical and glossary hit, plus the top-k by semantic score (k ≈ 4), plus anything within a relative margin of the best score. Relative rather than an absolute threshold, because cosine-similarity scales differ between models and absolute cut-offs don't transfer.

**5. Bridge closure (the gap in the spec).** "How many reviews did VIP customers write for Camping products?" selects `reviews`, `customers`, `categories`, but a valid query also needs `products` to connect reviews to categories. Similarity alone will often miss such pure link tables, because the question never mentions them. So after selection, compute shortest paths in the FK + hint graph between the selected tables and add the intermediate tables, reason `bridge`.

**6. Modes and fallback:**

- `never`: return all tables (Step 2 behaviour).
- `always`: always filter (used by tests and the Step 17 measurement).
- `auto` (default, my recommendation): render the full schema first; filter **only if it exceeds the token budget**. On our data this means the filter is normally inactive, by design.
- If the best semantic score is very low and there are no lexical hits (the question doesn't look like it's about this database at all), don't guess a subset: send the full schema if it fits, and record `fell_back=True`. Step 4/5 can then say "the database can't answer that".

**Files:**

```
src/text2sql/retrieval/__init__.py
src/text2sql/retrieval/documents.py   # build_table_docs / build_column_docs
src/text2sql/retrieval/embedder.py    # thin wrapper over the local model + disk cache
src/text2sql/retrieval/join_graph.py  # graph from FKs + hints, bridge closure (BFS)
src/text2sql/retrieval/filter.py      # SchemaFilter.select(question) -> TableSelection
config/table_recall_set.yaml          # ~25 labeled questions (NOT the golden set)
scripts/show_selection.py             # show chosen tables, scores and reasons for a question
tests/test_retrieval.py
```

**Data flow:**

```
question ──► lexical + glossary hits ─┐
         ──► embed ──► cosine vs docs ─┼─► top-k ∪ margin ∪ hits ─► bridge closure ─► TableSelection
                                       │                                              │
             SchemaInfo + semantic layer ─► docs ─► (cached) vectors                  ▼
                                                     PromptBuilder.build(question, tables=selection.tables)
```

**Tests (what "works" means):**

1. Table recall on the labeled set in `always` mode ≥ 0.95 (every required table selected), and the average number of tables selected is reported (precision is secondary).
2. The bridge case: reviews + customers + categories gets `products` added with reason `bridge`.
3. Lexical hits: "PayPal" selects `payments`; "refunds" selects `refunds`.
4. Glossary: "VIP" selects `customers` via the glossary reason.
5. Scale: with ~150 distractor tables added in memory, the filter still returns the right handful and the prompt fits the budget, whereas the unfiltered prompt raises `PromptTooLarge`.
6. `auto` mode on our real schema returns all 13 tables (it fits), with reason `full-schema`.
7. An off-topic question ("What's the weather in Paris?") falls back instead of returning a confident random subset.
8. Cache: a second run doesn't re-embed; changing one description re-embeds only that document.
9. Sensitive values never appear in any document.
10. Determinism: same question → same selection.

#### BIGGER PICTURE

- **Depends on:** Step 1 (`SchemaInfo`, descriptions, samples, `sensitive` flags), Step 2 (`PromptBuilder.build(tables=...)`, semantic layer: glossary, join hints, synonyms, `PromptTooLarge`).
- **Feeds:**
  - Step 2's `tables` argument (designed for this).
  - Step 4 can use `fell_back` / low scores as a sign the question may be out of scope.
  - Step 9 and Step 12 "schema coverage": compare tables the SQL actually used with tables selected; using a table outside the selection is a red flag.
  - Step 17 reports the filter's recall separately, and accuracy with the filter forced on vs off.
  - Step 15's few-shot pool could later use the same embedder for dynamic example selection (not built here).
- **Diagram:** the "S3 Schema filter" box, plus the "S3 Embedding index" box built offline from the extractor's output.

#### PRODUCTION REALITY

1. **Similarity is not SQL relevance.** "Which carriers are slowest?" matches `shipments` but the answer also needs `orders.order_date`. Link tables and implicit tables are the classic recall failures. Bridge closure fixes some; column-level documents fix some; a bigger k fixes some at the cost of tokens. Many production systems instead do a **two-stage LLM selection**: show the model a compact list of table names and descriptions, let it pick tables, then send full DDL for those. That costs an extra LLM call; I'd mention it in an interview as the next upgrade.
2. **Near-duplicate tables.** Real warehouses have `orders`, `orders_v2`, `stg_orders`, `orders_archive`. Embeddings can't tell which is canonical. That needs metadata: certified/deprecated flags, usage frequency, ownership.
3. **Thresholds don't transfer.** Change the embedding model and every threshold must be recalibrated against the recall set. Pin the model version; a silent model update shifts results.
4. **Silent failure mode.** When a table is filtered out, the model often doesn't say "I can't"; it invents a plausible table or column. Steps 6 and 9 must catch identifiers that don't exist in the schema.
5. **Operational cost.** A local model means a download at first start (bad in an air-gapped container unless baked into the image), memory, and CPU per request. Hosted embeddings move that to network latency and a third party seeing your questions.
6. **Cache invalidation.** If descriptions change and vectors don't, retrieval quietly uses stale meanings. Keying the cache by document hash prevents that.
7. **Filtering is not access control.** It decides relevance, not permission. A user who must not see `payments` must be blocked by role/permissions, not by hoping the filter skips it.
8. **Metric choice.** Report recall first, then tables-per-question. A filter with 100% recall that selects 12 of 13 tables is useless; one with 85% recall that selects 3 is dangerous.

#### Deliberately left out of Step 3

LLM-based two-stage table selection; column-level pruning inside a table; a vector database; hosted embeddings; dynamic few-shot selection; access control; any LLM call.

#### Decisions to settle at "build step 3" (defaults in brackets)

| # | Decision | Recommendation | Trade-off |
|---|---|---|---|
| a | **D5: embedding library and model** | [`fastembed` + `BAAI/bge-small-en-v1.5`, verified at build; fall back to `sentence-transformers` with the same model] | `fastembed`: small install and Docker image, but I haven't verified its API here. `sentence-transformers`: most standard, heavy PyTorch dependency. Hosted: better quality, needs a key and sends questions to a third party |
| b | Document granularity | [table + column documents; table score = max] | Column docs catch "PayPal"-style specifics; table-only is simpler and cheaper |
| c | Selection rule | [hybrid: lexical ∪ glossary ∪ top-4 ∪ relative margin, then bridge closure] | Pure embeddings are simpler but miss exact names and link tables |
| d | Default mode | [`auto`: filter only when the full schema exceeds the budget] | `always` makes the feature visible in the demo but can only lower accuracy on our small schema (C12) |
| e | Distractor tables for the scale test | [yes, ~150 synthetic tables in memory, tests only] | Without them the filter is never exercised on anything big; they never touch the real database |
| f | Recall set | [~25 hand-labeled questions in `config/table_recall_set.yaml`, separate from the Step 16 golden set] | Reusing golden questions here would leak the eval into tuning (D9) |

#### Key Takeaways

- Schema filtering exists for large schemas; on a schema that fits, it can only lose information, so it runs automatically only when the full schema exceeds the budget.
- Optimise for recall: a missing table guarantees a wrong answer, an extra table only costs tokens.
- Similarity search misses link tables; a join-graph bridge closure adds them back, and the spec omits this.
- Hybrid retrieval (exact names, glossary, embeddings) beats embeddings alone, and relative cut-offs beat absolute thresholds that don't transfer between models.
- Cache embeddings by document content, not by schema fingerprint; filtering is relevance, never permission.

### Build (completed 2026-12-08)

Decisions applied (recommended defaults): (a) **D5 = `fastembed` 0.9.1 + `BAAI/bge-small-en-v1.5`**, verified working on Python 3.13 before writing code; (b) table + column documents, table score = max; (c) hybrid selection then bridge closure; (d) default mode `auto`; (e) distractor tables in memory, tests only; (f) separate recall set.

#### What was built

| File | Purpose |
|---|---|
| `src/text2sql/retrieval/documents.py` | `build_documents`: one doc per table + one per non-key column (descriptions, glossary terms, safe sample values) |
| `src/text2sql/retrieval/embedder.py` | `FastEmbedEmbedder` (local ONNX model, lazy-loaded), `CachedEmbedder` (content-addressed `.npz` cache, atomic writes), `l2_normalize` |
| `src/text2sql/retrieval/join_graph.py` | `JoinGraph` from FKs + hints; `bridge_tables` (greedy multi-source BFS) |
| `src/text2sql/retrieval/filter.py` | `FilterConfig`, `TableSelection`, `SchemaFilter.select` |
| `config/table_recall_set.yaml` | 26 labeled questions (minimum required tables) + 4 off-topic questions. Tuning set, not the golden set |
| `scripts/show_selection.py` | Shows chosen tables, reasons, top scores and resulting prompt size; `--distractors` for the scale demo |
| `tests/distractors.py` | 154 synthetic distractor tables (13 domains + 6 near-duplicates like `orders_archive`, `stg_orders`) built in memory |
| `tests/test_retrieval.py` | 16 tests |
| `tests/__init__.py` | Makes `tests` a package so `tests.distractors` resolves in the IDE as well as in pytest |

Full suite: **59 passed** (~2 s with a warm cache). Model download: 64 MB into `.cache/fastembed` (gitignored). Virtualenv: 245 MB total, no PyTorch.

#### Measured results

Recall set, 26 questions, `always` mode:

| Configuration | Table recall | Questions with every table | Avg tables sent |
|---|---|---|---|
| Real schema (13 tables), full hybrid, k=4 | **1.000** | 26/26 | 4.8 |
| Real schema + 154 distractors (167 tables), k=4 | **0.959** | 24/26 | 4.6 |

Ablation on the real schema (what each route contributes):

| Configuration | Recall | Complete | Avg tables |
|---|---|---|---|
| Full hybrid | 1.000 | 26/26 | 4.8 |
| No bridge closure | 0.980 | 25/26 | 4.1 |
| Embeddings only (no lexical / glossary / bridge) | 0.918 | 23/26 | 4.0 |
| No embeddings (lexical + glossary + bridge only) | 0.816 | 19/26 | 1.7 |

At 167 tables, raising k: k=5 → 25/26, k=6 → 25/26, k=8 → 25/26. More top-k stops helping; the last miss needs a different mechanism.

Off-topic calibration (bge-small-en-v1.5): on-topic best scores ≥ 0.616; off-topic best scores ≤ 0.530. Threshold set at **0.57** (midpoint). These numbers are from the tuning set, so they are optimistic by construction; the honest test of the filter is Step 17 on the unseen golden set.

#### How it works (key code)

**1. Documents** (what gets embedded). Snake-case is humanised because the model reads words:

```
Table order items. Line items of an order. unit_price is the price at time of sale. Columns: order id, product id, quantity, unit price.
Column cust seg cd of table customers. Customer segment code: A1 = VIP, ... Business terms: VIP customer, dormant customer. Values: B2, C3, D4, A1.
```

Values only for non-sensitive text columns.

**2. Content-addressed cache.**

```python
def _key(self, text):  # sha256(model name + NUL + document text)
    return hashlib.sha256(f"{self.model_name}\0{text}".encode()).hexdigest()
```

Edit one description → exactly one document is re-embedded (tested). The cache file is written to a temp name then `os.replace`d, so a crash never leaves a half-written cache.

**3. Selection** (`SchemaFilter.select`):

```python
# 1 lexical: table names (+ singular), distinctive column names, sample values (len >= 3)
# 2 glossary: match_glossary(..., include_ambiguous=True) -> referenced tables
# 3 semantic: score(table) = max(sim(q, table doc), sim(q, each column doc))
#             keep top_k=4, plus anything >= best - 0.03
# 4 confidence: low_confidence = no lexical/glossary evidence and best < 0.57
# 5 auto mode + full schema fits  -> send everything, but keep scores + low_confidence
#   always mode + low_confidence  -> fall back to the full schema (don't guess a subset)
# 6 bridge closure: add tables that connect the selected ones
```

A column name counts as lexical evidence only if it is **distinctive**: owned by one table, not generic (`id`, `name`, `status`, `amount`, ...), not an `_id`/`_ref` key. Otherwise "status" would pull in every table that has a status.

**4. Bridge closure.** Greedy approximation of a minimum connecting tree: start from the first selected table, repeatedly BFS from everything connected so far to the nearest remaining selected table, add the path. Visiting order is sorted, so it is deterministic.

```python
g.bridge_tables({"reviews", "categories"})    == {"products"}
g.bridge_tables({"shipments", "customers"})   == {"orders"}        # through the curated hint
JoinGraph(..., use_hints=False).bridge_tables({"shipments", "customers"}) == set()  # island
```

#### Why each design choice

- **Recall over precision everywhere:** union of routes, generous k, bridging. An extra table costs ~100 tokens; a missing one costs the answer.
- **One absolute threshold only (off-topic), clearly labelled model-specific.** Everything else is relative.
- **`auto` never filters a schema that fits** (critique C12), but still computes the confidence signal.
- **Ambiguous glossary terms select all their tables** so Step 4 can offer every interpretation rather than only those the filter happened to keep.
- **Embedder behind a 2-method interface** so a hosted model or a test fake can be swapped in without touching the filter.
- **No vector database, no networkx:** ~1,000 vectors and a 13-node graph don't justify the dependencies.

#### What I found while building (honest notes)

1. **The scale result is the real one.** With 154 distractors, two questions lose an *implicit* table: "Camping products sold **last month**" loses `orders` (the date lives there); "supplier country that **sold the most units**" loses `order_items`. Distractors like `sales_ops_territories` take the top-k slots. Bridging can't help: the selected tables are already connected without the missing one. Raising k to 8 still leaves one miss. This is exactly production-reality item 1 from the explanation, now measured; the fix is a different mechanism (two-stage LLM table selection, or rules such as "a time phrase requires a table with a date column"), not more k.
2. **A design gap I found by running the demo.** In `auto` mode the first version skipped everything when the schema fitted, including the off-topic check, so "What is the capital of Australia?" looked like a normal question. Fixed: scoring always runs (one query embedding, milliseconds) and `low_confidence` / `best_score` are returned even when nothing is filtered. A test and a mutation check now guard it.
3. **My test assumption was wrong about stemming.** "refunded" is not a lexical hit for `refunds` (no stemming), but the semantic route still selects it (top score 0.668). The test now asserts exactly that, which documents why the selection is hybrid.
4. **Shortest path ≠ intended path.** Bridging `customers` → `categories` goes through `reviews` (3 hops), not `orders`/`order_items` (4 hops). Correct for connectivity, wrong for "units bought per category". Recorded as a test that documents the limitation.
5. **Same defense-in-depth blind spot as Step 2:** the documents' sensitivity guard was untested because Step 1 never stores sensitive samples. Added a leaky-column test.
6. **Mutation checks, all caught:** documents ignore the sensitive flag; bridge closure disabled; ambiguous glossary terms ignored; cache key ignores the text (6 tests fail); off-topic guard disabled; auto mode drops `low_confidence`.
7. **Similarity scores are compressed** (0.47–0.67 across all questions): another reason relative margins beat absolute thresholds.
8. **Count slip:** I first generated 138 distractor tables, not ~150; added two domains (154 now).

#### Revision notes (earlier code changed in Step 3)

- `src/text2sql/prompt/render.py` (Step 2): `match_glossary` gained `include_ambiguous: bool = False`. Default behaviour is unchanged (the prompt still never renders ambiguous terms; Step 2 tests unchanged and passing). Reason: table selection must see ambiguous terms so all interpretations' tables stay available for Step 4.
- `tests/__init__.py` added: `tests` is now a package. Step 1–2 tests are unaffected (all pass). Reason: the IDE could not resolve the helper module import.

#### What was deliberately left out

Two-stage LLM table selection (the measured fix for implicit tables); column pruning inside wide tables; hosted embeddings; a vector database; dynamic few-shot selection with the same embedder; stemming/lemmatisation for lexical matching; wiring the filter into an end-to-end pipeline (happens when Step 5 calls the LLM); access control.

#### How to run and test

```bash
.venv/bin/pip install -e ".[dev]"     # adds fastembed + numpy; first run downloads the model (~64 MB)
.venv/bin/python scripts/show_selection.py "How many shipments went to Toronto addresses?"
.venv/bin/python scripts/show_selection.py "How many units of Camping products were sold last month?" --distractors
.venv/bin/python scripts/show_selection.py "What is the capital of Australia?" --mode auto
.venv/bin/python -m pytest -v -s tests/test_retrieval.py   # prints the recall lines
.venv/bin/python -m pytest -q                              # 59 passed
```

#### Key Takeaways (build)

- Hybrid retrieval measurably beats any single route: embeddings alone 0.918, exact routes alone 0.816, together 1.000 on the tuning set.
- At scale, the failures are implicit tables (dates, line items), and more top-k does not fix them; that's the argument for two-stage LLM selection.
- Bridge closure guarantees connectivity, not the semantically right join path.
- The confidence signal (`best_score`, `low_confidence`) is worth computing even when nothing is filtered; Step 4 will use it.
- Numbers measured on a tuning set are optimistic by construction; report them as such.

### Quiz (issued 2026-12-08)

1. **(Scenario)** In production at 400 tables, users report that "monthly sales for Camping products" sometimes returns totals across *all time*. Logs show the selected tables were `products`, `categories`, `order_items`, and the SQL has no date filter. Walk through why the filter produced this selection, why bridge closure didn't add `orders`, and what you would change. Compare at least two fixes and their costs.
2. **(Scenario)** A data engineer edits the description of `orders.total_amount` in `semantic_layer.yaml` and redeploys. Retrieval for "average order value" gets noticeably worse. What does the cache do on redeploy, how would you detect this regression before users notice, and what process would you put around semantic-layer edits?
3. **(Conceptual)** The filter uses one absolute threshold (off-topic, 0.57) and otherwise only relative rules (top-k, margin). Explain why, what happens to each when you switch the embedding model, and why recall measured on `config/table_recall_set.yaml` overstates how well the filter will do on the Step 16 golden set.

*Answers: done externally by the user.*

#### Key Takeaways (Step 3 overall)

- Filtering is a recall problem: a missing table guarantees a wrong answer.
- On a schema that fits, don't filter; on one that doesn't, combine exact matching, glossary, embeddings and join-graph bridging.
- Implicit tables (the date, the line items) are the characteristic failure, and they are what to watch in Step 17.
- Cache by content, pin the model, and treat model-specific thresholds as configuration that must be recalibrated.
- The filter also produces a "does this question belong here?" signal, which the next step (ambiguity) will consume.

---

## Step 4 (Phase 1): Handle ambiguity explicitly

### Explanation (written 2026-12-08, before any code; format per user request: Why / How it works / Important steps / Key words / Tools)

#### Why this step

Some questions have more than one correct meaning. "What was revenue last quarter?" could mean gross (before discounts), charged (what customers paid), or net (after refunds). Our data gives three different numbers. If the system silently picks one, the user gets a confident, wrong-for-them answer and no hallucination check can catch it, because the SQL correctly answers *a* reading of the question. A short clarifying question ("Did you mean gross, charged or net revenue?") is cheaper than a wrong number in a finance meeting. The same gate also catches questions the database **cannot** answer ("profit by marketing channel", "sales in 2019") so the system says so instead of inventing SQL.

#### How this step works

Every question passes a **triage gate** before SQL generation. The gate returns one of three verdicts:

```
question ──► [1] glossary check (free, no LLM) ──► [2] LLM triage (one small call) ──► verdict
                                                                                    │
      clear        → continue to SQL generation (Step 5)                            │
      ambiguous    → return a ClarificationRequest: 2-4 interpretations, each with   │
                     a description and an example SQL query that has been checked    │
                     against the database; the user picks one                        │
      unanswerable → return the reason (data not in the schema, or outside the       │
                     2024-2025 date range); no SQL is generated                      ◄┘
```

When the user picks an interpretation, the question is rewritten into an explicit one ("What was **net revenue (charged amount minus refunds)** last quarter?") and goes through the pipeline again, now marked clear.

This is also the **first step that calls an LLM**, so it introduces the shared LLM client used by every later step: OpenRouter, one key (`OPENROUTER_API_KEY_1`), a fallback chain over all free models that support structured JSON output, strict validation of every reply, a response cache, and a fake LLM so tests cost nothing.

#### Important steps in this step

1. **LLM client (shared by Steps 4–12).**
   - Discover free models at startup from OpenRouter's model list; keep those that support structured output.
   - Send each request with OpenRouter's `models` fallback list; our own loop continues through the remaining free models on rate limits (429), outages, or invalid JSON.
   - Validate every reply against a Pydantic schema; a malformed reply counts as a failure and the next model is tried.
   - Record which model actually answered (from the response) for audit and per-model eval results.
   - Cache responses on disk by prompt hash, so re-running a question or a test does not spend the 50-requests-per-day free quota.
   - Provide a `FakeLLM` with scripted answers so `pytest` never makes a network call.
2. **Deterministic glossary check (no LLM).** If the question contains an ambiguous glossary term (`revenue`, `sales`, `income`, `earnings`) and does **not** already contain a qualifier that picks one interpretation ("net revenue", "gross sales"), it is ambiguous, with the interpretations taken straight from `semantic_layer.yaml`. Free, instant, and fully predictable.
3. **LLM triage for everything else.** One small call with the question, the (Step 3-filtered) schema and the as-of date. The model returns a structured verdict: `clear`, `ambiguous` (with interpretations), or `unanswerable` (with a reason). This catches ambiguity the glossary doesn't know about ("top customers": by number of orders or by spend?).
4. **Use the Step 3 signal.** If the schema filter flagged `low_confidence` (question doesn't look like it's about this database), lean towards `unanswerable`.
5. **Validate example SQL.** Each interpretation's example query is checked with `EXPLAIN` on the read-only connection from Step 1 (checks syntax and that tables/columns exist, without running it). Interpretations whose example doesn't compile are dropped; never show the user a broken option.
6. **Guard against over-asking.** Asking on every question is as bad as never asking. Rules: at most one clarification round per question; only ask when interpretations would give genuinely different answers; keep an explicit "assumed interpretation" option where one reading is clearly standard.
7. **Resolution.** Turn the user's choice into an explicit rewritten question and re-run the gate (it should now return `clear`).
8. **Tests.** Labeled set of clear / ambiguous / unanswerable questions run against `FakeLLM` (logic) plus a small opt-in live check against the real free models (quality), kept out of the default `pytest` run to protect the daily quota.

#### Key words to remember

- **Ambiguity** – a question with more than one valid meaning that leads to different answers.
- **Interpretation** – one concrete meaning, with a description and an example SQL query.
- **Clarification request** – the structured response asking the user to pick an interpretation.
- **Triage gate / verdict** – the check before SQL generation: clear, ambiguous, or unanswerable.
- **Unanswerable** – the data needed isn't in the database (or is outside its date range).
- **Glossary-driven detection** – deterministic ambiguity detection from the semantic layer.
- **Qualifier** – a word in the question that already picks an interpretation ("net", "gross").
- **Over-clarification** – asking when it isn't needed; a usability failure.
- **Resolved question** – the original question rewritten with the chosen interpretation made explicit.
- **Structured output / JSON schema** – forcing the LLM to answer in a validated format.
- **Fallback chain** – trying the next free model when one fails.
- **Response cache** – reusing earlier LLM answers to save quota and make runs repeatable.

#### Tools used

| Tool | Role |
|---|---|
| **OpenRouter** (OpenAI-compatible API, `https://openrouter.ai/api/v1`) | Access to free LLMs, with its built-in `models` fallback list |
| **`openai` Python SDK** (pointed at OpenRouter's base URL) | The HTTP client; OpenRouter documents it as a drop-in replacement |
| **Pydantic** | Schemas for the verdict and interpretations; validates every LLM reply |
| **`semantic_layer.yaml`** (Step 2) | Source of ambiguous terms and their interpretations |
| **Step 2 `PromptBuilder` + Step 3 `SchemaFilter`** | Schema context for the triage prompt, and the `low_confidence` signal |
| **PostgreSQL `EXPLAIN`** via Step 1's read-only connection | Checks example SQL compiles without running it |
| **Disk response cache** (stdlib `hashlib` + JSON files) | Saves the free daily quota; makes reruns deterministic |
| **pytest + `FakeLLM`** | Free, offline, deterministic tests |

### Build (completed 2026-12-08)

#### What was built

| File | Purpose |
|---|---|
| `src/text2sql/llm/base.py` | `LLMResult`, `Attempt`, errors (`LLMError`, `LLMAuthError`, `QuotaExhausted`), `parse_json_reply`, `FakeLLM` |
| `src/text2sql/llm/discovery.py` | `select_free_models` / `discover_free_models`: live list of `:free` models and how to ask each for JSON; cached 1 h |
| `src/text2sql/llm/cache.py` | `ResponseCache`: validated replies on disk, keyed by sha256 of the exact request |
| `src/text2sql/llm/openrouter.py` | `OpenRouterLLM`: one key, fallback over all usable free models, per-model JSON mode, throttle, validation |
| `src/text2sql/ambiguity/sql_check.py` | `check_example_sql`: single SELECT only, then `EXPLAIN` in the read-only connection |
| `src/text2sql/ambiguity/rules.py` | Deterministic rules: ambiguous glossary terms (+ qualifiers, count cues), years outside the data |
| `src/text2sql/ambiguity/models.py` | `LLMTriage` (what the model must return), `TriageResult`, `InterpretationOption` |
| `src/text2sql/ambiguity/gate.py` | `AmbiguityGate.triage / resolve`, `build_gate` |
| `config/triage_set.yaml` | 15 labeled questions for the live quality check |
| `scripts/triage.py` | Try the gate on a question; `--pick N` answers the clarification |
| `tests/test_llm.py` (19), `tests/test_ambiguity.py` (24) | Offline tests with a fake OpenAI client and `FakeLLM` |
| `tests/test_live_triage.py` | Live check, marked `live`, skipped by default |

Full offline suite: **102 passed** (no network, no quota). Live check: **13/15**.

#### How it works

**Free-model discovery (live on 2026-12-08):** 11 `:free` models; 3 support strict JSON schema, 7 JSON mode, all 11 tool calling. The client picks a mode per model:

```
json_schema  -> response_format json_schema + provider.require_parameters
json_object  -> response_format json_object, schema in the prompt
tool         -> one forced function "submit" whose parameters are the schema
```

Order: best JSON mode first, then larger context. Paid entries, aliases and expired models are excluded, so a fallback can never be billed.

**Fallback loop (one key):**

```python
for m in self.models:                       # all usable free models
    try: text, served_by = self._call(m, ...)
    except AuthenticationError: raise LLMAuthError      # bad key: stop, don't spray
    except RateLimitError:      attempts += rate_limited; continue
    except APIStatusError 402:  raise QuotaExhausted     # out of credits: stop
    ...
    value = parse_json_reply(text, schema)   # invalid JSON = failure -> next model
    cache.put(...); return LLMResult(value, model=served_by, attempts=...)
raise LLMError("All N free models failed ... add credits to the SAME account")
```

The key is `OPENROUTER_API_KEY`, else `OPENROUTER_API_KEY_1`. `OPENROUTER_API_KEY_2` is never read (OpenRouter terms §7(3)); a test fails if it ever is.

**Triage order:** date rule → glossary rule → LLM. The first two are free and deterministic.

```
"What was revenue in 2019?"         -> unanswerable   [date_range, no LLM]
"What was revenue last quarter?"    -> ambiguous: gross / charged / net   [glossary, no LLM]
"What was net revenue in Q3 2025?"  -> LLM, with the note "the question already specifies 'net'"
"Who are our top customers?"        -> LLM -> ambiguous: by orders / by spend
```

Every interpretation's example query passes `check_example_sql` or is dropped. If fewer than two survive, the gate answers `clear` with an explicit `assumption`. `resolve()` appends `[Clarified: use the '<label>' meaning: ...]`; a clarified question is never asked about again.

#### Why each design choice

- **Rules before the LLM:** free, instant, testable, and they save the 50/day quota for questions that need judgement.
- **Our own fallback loop instead of OpenRouter's `models` array** (a change from the explanation): free models need different JSON modes, and one request carries one set of parameters. Our loop also validates JSON per model and records every attempt.
- **Every reply validated with Pydantic**; strict schemas (all fields required, no extras) so providers that enforce schemas accept them.
- **Stop on 401/402, continue on 429/5xx/invalid JSON:** retrying a bad key or an empty wallet on ten models only burns requests.
- **Response cache** keyed by the exact request: reruns are free and repeatable.
- **Example SQL must compile** (EXPLAIN only, never executed), so the user is never offered a broken option.
- **Few-shot examples left out of the triage prompt:** triage doesn't write SQL style; this saves tokens.

#### What I found while building (honest notes)

1. **EXPLAIN runs every statement in a batch.** `EXPLAIN SELECT 1; SELECT 2` executed both, because psycopg sends a multi-statement string as one batch. So `EXPLAIN <safe>; <anything>` would execute `<anything>`. The read-only transaction still blocks writes, but the validator now rejects any inner `;`, and a test documents the behaviour. **Carry-over for Step 6 (guardrails) and Step 7 (sandbox): multi-statement input must be rejected before it reaches the driver.**
2. **`%` breaks raw driver execution** (`LIKE '%Tent%'` → psycopg placeholder error); `text()` with escaped colons handles `%`, `::` casts and `'a :b'` literals. Tested.
3. **A real bug caught by a test:** after resolving to "net", the rewritten question contained the description "Charged amount minus refunds", which matched the *charged* label too, so the choice was lost. Fixed: the explicit `[Clarified: ...]` marker now wins over word matches.
4. **Live results (15 questions, 2 models served: particle-1 ×10, nemotron-3.5-super-vl ×2 after fallback, 3 decided by rules):** 13/15. Both misses were over-clarification, and both are defensible:
   - "net revenue in Q3 2025": the model asked which **order statuses** count (exclude cancelled? delivered only?). Our glossary defines *net* but never says which orders count. **That is a real gap in the semantic layer and a business decision for the user.** Its queries also used `lower(status)` on its own: the sample values in the prompt let it see the casing trap.
   - "How many sales were made with PayPal": a "sale" as payment vs order vs units. One of its three options had broken SQL (unterminated quote) and was dropped by the validator, as designed.
   The labels were kept; the score is reported as 13/15 with these notes, not adjusted.
6. **Daily-cap behaviour (added after review):** the free daily cap is per account, so once it is hit every model returns 429, and the first version would have slept through all ten models (~30 s per question) before failing generically. Now, after 3 consecutive rate-limited models, the client raises `RateLimitedEverywhere` with a message naming the daily limit. Trade-off: it may stop early if only the first few models were individually throttled. Two tests cover both cases. `X-RateLimit-*` headers are deliberately not used: the docs read did not establish whether they describe the per-minute or the daily limit.
7. **Cache carry-over for Step 17:** the response cache key leaves out the model list, so after the free lineup changes, an eval rerun would replay answers from models that no longer exist. Eval runs will need a cache bypass or a run-scoped cache key.
5. **Quota used while building:** about 15 of the 50 free daily requests (1 smoke test + ~12 triage calls + fallback attempts). Reruns hit the cache.

#### Revision notes (earlier code changed in Step 4)

- `src/text2sql/prompt/models.py` (Step 2): `Interpretation` gained optional `aliases` and `example_sql`. Defaults keep Step 2 behaviour unchanged.
- `config/semantic_layer.yaml` (Step 2): the three revenue interpretations gained aliases and EXPLAIN-checked example queries.
- `pyproject.toml`: `openai`, `httpx` dependencies; pytest `live` marker, deselected by default.

#### What was deliberately left out

SQL generation (Step 5); guardrails beyond the example-query pre-filter (Step 6); the SELECT-only role (Step 7); a model-preference list (order is heuristic until Step 17 measures models); persisting clarification state between requests (API, Step 13); fixing the revenue order-status gap (needs the user's business decision).

#### How to run and test

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/python scripts/triage.py "What was revenue last quarter?"             # free (rule)
.venv/bin/python scripts/triage.py "Who are our top customers?" --pick 2       # 1-2 LLM calls (cached after)
.venv/bin/python -m pytest -q                                                   # 100 passed, offline
.venv/bin/python -m pytest -m live -s tests/test_live_triage.py                # uses quota (cached on rerun)
```

#### Key Takeaways (build)

- Cheap deterministic rules first, the LLM only for judgement; both free-tier quota and predictability benefit.
- Every LLM reply is validated; an invalid reply is just another failure in the fallback chain.
- Never show the user an option whose example query doesn't compile.
- The model can find ambiguity your glossary missed (order-status scope); the semantic layer, not the model, is where that must be settled.
- Multi-statement strings run as a batch, so "single statement only" is a safety rule, not style.

### Quiz (issued 2026-12-08)

1. **(Scenario)** In production, users complain the system "asks too many questions": 40% of queries get a clarification request. Using this step's design, how would you find out why, and what would you change? Name at least two levers and the risk each one carries.
2. **(Scenario)** At 3 pm the free models start returning HTTP 429 for every request and the triage gate raises `LLMError` for every question. What is happening, what should the API (Step 13) return to the user, and what should you NOT do about it (and why)?
3. **(Conceptual)** Why are the date-range and glossary checks done before the LLM, and why does every interpretation's example query go through `EXPLAIN` before being shown? What specific failure did building this step reveal about running `EXPLAIN` on untrusted SQL?

*Answers: done externally by the user.*

#### Key Takeaways (Step 4 overall)

- Ambiguity and unanswerable questions are caught before SQL exists, so no later check has to catch a correct answer to the wrong question.
- The triage gate is rules-first, LLM-second, validated always.
- The shared LLM client (one key, all free models, cache, fake for tests) is the foundation for Steps 5–12.
- Over-clarification is the main quality risk; the live check measured it (2/15) and traced it to a real semantic-layer gap.

---

## Step 5 (Phase 2): Generate SQL with structured output

### Explanation (written 2026-12-08, before any code; short format: Why / How it works / Important steps / Key words / Tools)

#### Why this step

This is the step that actually turns a question into SQL. Everything before it prepares the ground (schema, prompt, table selection, triage); everything after it checks and runs what this step produces. Two things make it more than "ask the model for SQL":

- **Free-text answers can't be trusted or used.** A model that replies "Sure! Here's a query: ..." with prose, markdown fences, or two alternative queries breaks the pipeline. Structured output forces one predictable object: the SQL, a plain-English explanation, the tables and columns it uses, and its own confidence.
- **A syntactically valid-looking query can still be wrong in ways we can detect cheaply, before running it:** it may not parse, it may use a column that doesn't exist (a hallucinated identifier), or the model's list of "tables used" may not match what the SQL really touches. Catching these here is free; catching them after execution costs a database round trip, and some (a query that runs but on the wrong column) are never caught at all.

#### How this step works

```
question
  └─► Step 4 triage ── ambiguous / unanswerable ──► return to user (no SQL)
        │ clear
        ▼
  Step 3 table selection ─► Step 2 prompt (schema, joins, glossary, few-shot examples)
        ▼
  LLM call (Step 4 client: free models, fallback, validated JSON)
        ▼
  GeneratedSQL { sql, explanation, tables_used, columns_used,
                 self_confidence, assumptions, cannot_answer }
        ▼
  checks (no execution):
    1. parse with sqlglot (PostgreSQL dialect) -> AST          syntax
    2. exactly one statement, and it is a SELECT                shape
    3. every table/column in the AST exists in the schema       hallucinated identifiers
    4. AST tables vs the model's tables_used                    honesty of the self-report
    5. EXPLAIN in the read-only connection                      the database agrees it compiles
        ▼
  any check fails ─► ONE repair attempt: send the exact error back to the model
        ▼
  GenerationResult { sql, AST, explanation, checks passed/failed, model, attempts }
```

The query is **not executed** here: running it is Step 8, after the guardrails (Step 6) and sandbox (Step 7). This step's output, including the parsed AST, is what those steps inspect.

#### Important steps in this step

1. **Output contract.** A strict Pydantic model the LLM must fill: `sql`, `explanation`, `tables_used`, `columns_used`, `self_confidence` (0–1), `assumptions` (e.g. "excluded cancelled orders"), and `cannot_answer` (a reason, if the model decides the schema can't answer after all).
2. **One generation call per question.** The free tier allows ~50 requests/day, so the design aims for exactly one call, plus at most one repair call.
3. **Parse, don't pattern-match.** `sqlglot` turns the SQL into a syntax tree (AST). Every later check walks the tree instead of searching text, so comments, quoting and odd spacing can't fool it. (The spec says `sqlparse`; it is a tokenizer that accepts invalid SQL, so it can't validate anything: critique C1.)
4. **Identifier check.** Every table and column referenced in the AST must exist in Step 1's schema. A made-up column (`orders.revenue`) is the most common text-to-SQL hallucination and is caught here for free.
5. **Self-report cross-check.** Compare `tables_used` from the model with the tables in the AST. A mismatch is not an error by itself, but it is recorded: Step 12 can use it as a confidence signal.
6. **Database compile check.** `EXPLAIN` (never `EXPLAIN ANALYZE`) via the Step 4 checker, which already rejects multi-statement strings (the batch-execution finding from Step 4).
7. **Repair loop.** If a check fails, send the model its own SQL plus the exact error ("column orders.revenue does not exist") and ask for a fix. Maximum one retry, to protect the quota and avoid endless loops.
8. **Self-confidence is recorded but not trusted.** Model self-reported confidence is poorly calibrated (critique C7). It is stored as one weak input for Step 12, never shown as "the confidence".
9. **Tests.** FakeLLM-scripted replies cover each failure path (unparseable SQL, made-up column, two statements, a DELETE, a lying `tables_used`, repair success, repair failure); a small opt-in live check runs real questions through the free models.

#### Key words to remember

- **Structured output** – the model must answer in a fixed, validated JSON shape.
- **Output contract** – the exact fields the model must return (`GeneratedSQL`).
- **AST (abstract syntax tree)** – SQL parsed into a tree of its parts; what checks inspect.
- **Dialect** – the SQL flavour (PostgreSQL here); parsers need to know it.
- **Syntax validation** – does it parse; **compile check** – does the database accept it (`EXPLAIN`).
- **Hallucinated identifier** – a table or column the model invented.
- **Self-report cross-check** – comparing what the model *says* it used with what the SQL *actually* uses.
- **Self-reported confidence** – the model's own guess; weak, uncalibrated.
- **Repair loop / self-correction** – feeding the error back so the model fixes its query.
- **Few-shot examples** – the worked question→SQL pairs in the prompt (Step 2).
- **No execution** – generation and validation only; running is Step 8.

#### Tools used

| Tool | Role |
|---|---|
| **Step 4 LLM client** (OpenRouter free models, fallback, cache, `FakeLLM`) | The generation call and the repair call; replaces the spec's `instructor` (our client already validates replies against Pydantic, so `instructor` would add a dependency without adding a capability) |
| **Pydantic** | The `GeneratedSQL` output contract |
| **`sqlglot`** (new dependency, replaces the spec's `sqlparse`; needs your OK) | Parses PostgreSQL into an AST; extracts tables and columns; detects statement type |
| **PostgreSQL `EXPLAIN`** via Step 4's `check_example_sql` | The database's own compile check, without running the query |
| **Step 2 `PromptBuilder`, Step 3 `SchemaFilter`, Step 4 `AmbiguityGate`** | Prompt with few-shot examples, table selection, and the triage gate in front |
| **pytest + `FakeLLM`** | Free, offline tests of every failure path; small opt-in live check |

### Build (completed 2026-12-09)

`sqlglot` 30.39.0 added (user approved by saying "build step 5"); it replaces the spec's `sqlparse`. `instructor` not used: the Step 4 client already validates every reply against a Pydantic model.

#### What was built

| File | Purpose |
|---|---|
| `src/text2sql/generation/models.py` | `GeneratedSQL` (strict output contract), `Check`, `GenerationResult` |
| `src/text2sql/generation/sql_analysis.py` | `analyze_sql`: parse (PostgreSQL), one statement, query at the root, tables exist, columns resolve; returns real tables/columns and the qualified AST |
| `src/text2sql/generation/generator.py` | `SQLGenerator.generate`: triage → table selection → prompt → LLM → checks → one repair; `build_generator` |
| `scripts/generate_sql.py` | Generate and check SQL for a question (`--pick N` answers a clarification) |
| `tests/test_sql_analysis.py` (20), `tests/test_generation.py` (13) | Offline tests (real schema + FakeLLM) |
| `tests/test_live_generation.py` | Live check, marked `live` |

Offline suite: **134 passed**. Live: **6/6 questions produced SQL that passed every check, no repairs** (served by `meta/muse-ember-1.1:free`, ~15 s for all six).

#### How it works

```python
triage = gate.triage(question)                 # Step 4: may stop here (clarify / unanswerable)
selection = schema_filter.select(question)      # Step 3
prompt = builder.build(question, tables=...)    # Step 2, WITH few-shot examples
gen = llm.complete(purpose="generate_sql", system=prompt.system + OUTPUT_INSTRUCTIONS,
                   user=prompt.context + prompt.question_block, schema=GeneratedSQL)
checks = analyze_sql(gen.sql)  ->  EXPLAIN     # static first (precise errors), then the DB
if a check fails (once): llm.complete(purpose="repair_sql", user=... + previous SQL + exact error)
```

`analyze_sql` in order: syntax (sqlglot parse) → exactly one statement → root is SELECT/UNION/INTERSECT/EXCEPT → every non-CTE table is in the schema → `qualify(..., validate_qualify_columns=True)` resolves every column through aliases, CTEs and subqueries and raises on unknown ones. Aliases are mapped back to real names, so the result says `orders.customer_id`, never `o.customer_id`.

A successful result carries: the SQL (trailing `;` removed), explanation, the model's assumptions, tables and columns *from the parsed SQL*, the tables the model *claimed*, the difference between the two, the model's self-confidence (recorded as a weak signal), which model answered, and how many LLM calls were made.

#### Why each design choice

- **Static checks before `EXPLAIN`:** they are free and give precise messages ("unknown column: revenue") that make the repair call more likely to succeed. `EXPLAIN` then catches what a parser cannot: types (`SUM(status)` on a text column passes sqlglot but fails PostgreSQL; tested).
- **One repair, not a loop:** quota is ~50/day; a model that fails twice on the same question rarely succeeds on the third try.
- **`assumptions` field:** makes the model state interpretation choices it made silently (in the live run: "excluded soft-deleted products", "counted shipments by shipped_at", "each refund row counted separately"). Steps 9–12 can show and score these.
- **Claimed-vs-actual tables recorded, not fatal:** a mismatch is a hint for confidence (Step 12), not proof the SQL is wrong.
- **No execution:** Steps 6–8 decide whether and how it runs.

#### What I found while building (honest notes)

1. **sqlglot's column resolution raises on unknown columns, but not on unknown tables.** `SELECT * FROM invoices` passed `qualify`. Added an explicit table check; a test covers it.
2. **Carry-over to Step 6: a data-modifying CTE passes this step.** `WITH d AS (DELETE FROM orders RETURNING id) SELECT * FROM d` has a SELECT at the root. A test documents this on purpose; Step 6 must reject DML anywhere in the tree. (Step 4's carry-over also stands: multi-statement strings run as a batch.)
3. **A ~30-minute stall in the first live run.** The httpx timeout (90 s) applies between received bytes, not to the whole request, so it never fired. Most likely the connection was being kept alive while the model was busy; I could not confirm the exact cause. Fix: a hard wall-clock deadline per model call (60 s), after which the client moves to the next model. A test uses a deliberately hung fake model. (Revision to Step 4 code, below.)
4. **The free lineup changed overnight.** `meta/muse-ember-1.1:free` appeared and went to the front of the chain (JSON-schema mode, 1M context); it answered all six live questions. This is the reproducibility issue noted in Step 4: results must always record which model answered.
5. **A botched mutation check.** My first attempt to disable column resolution produced invalid Python, so it "failed" for the wrong reason. Redone properly (turning off column validation): caught by 2 tests. All six meaningful mutations are caught: unknown-table check, column validation, statement count, statement type, database compile check, error text in the repair prompt.
6. **Live SQL, read by hand:** all six queries looked correct for their questions. That is a human spot check, not an accuracy measurement; accuracy comes from the golden set (Steps 16–17).
7. **Quota today:** about 10 of 50 requests (first live run, the stall probe, the rerun; triage for four questions was cached from Step 4).

#### Revision notes (earlier code changed in Step 5)

- `src/text2sql/llm/openrouter.py` (Step 4): added `call_deadline_s` (hard per-call deadline, default 60 s) using a single-worker thread pool; a timed-out call is recorded as an `error` attempt and the next model is tried. Reason: observed 30-minute stall (finding 3). One new test in `tests/test_llm.py`.
- `pyproject.toml`: `sqlglot>=25` dependency.

#### What was deliberately left out

Guardrail rules (Step 6: DML anywhere in the tree, row limits, depth, cost); the SELECT-only role (Step 7); executing the SQL (Step 8); using the parsed AST for anything beyond validation (Step 6 will reuse it); correctness measurement (Steps 16–17); multiple candidate queries (Step 11).

#### How to run and test

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/python scripts/generate_sql.py "How many VIP customers have closed accounts?"
.venv/bin/python scripts/generate_sql.py "Who are our top customers?" --pick 2
.venv/bin/python -m pytest -q                                        # 134 passed, offline
.venv/bin/python -m pytest -m live -s tests/test_live_generation.py  # uses quota (cached on rerun)
```

#### Key Takeaways (build)

- Parse, don't pattern-match: an AST-based check catches syntax errors, wrong statement types, and invented tables and columns before any SQL runs.
- The parser and the database catch different things (types vs structure); use both, static first.
- One repair call with the exact error is a cheap, bounded way to recover from hallucinated identifiers.
- Make the model state its assumptions; they are the raw material for explaining and scoring answers later.
- Timeouts that measure "time between bytes" are not deadlines; a production client needs a wall-clock limit.

### Quiz (issued 2026-12-09)

1. **(Scenario)** In production, a generated query passes every Step 5 check, runs, and returns a confident number that is wrong because it joined `orders` to `payments` and summed `orders.total_amount` (double counting split payments). Which checks in this step could have caught it, which could not, and why? Which later steps are designed for this kind of error?
2. **(Scenario)** After a deploy, 30% of questions come back `invalid` with "unknown column: …". The repair call rarely fixes them. Walk through how you would find the cause. Name two plausible causes in this system's design (think: the prompt, schema filtering, the model chain) and how each would show up in the logged `GenerationResult`s.
3. **(Conceptual)** Explain the difference between syntax validation, identifier validation, and a database compile check (`EXPLAIN`), with one example of an error that only each one catches. Why does this project use `sqlglot` instead of `sqlparse`, and why is a data-modifying CTE still able to pass this step?

*Answers: done externally by the user.*

#### Key Takeaways (Step 5 overall)

- Structured output turns "the model said something" into a validated object with SQL, explanation, tables, columns, assumptions and a confidence guess.
- Generated SQL is checked statically and by the database, then repaired at most once, and never executed here.
- The checks catch broken or invented SQL; they cannot catch SQL that is valid but answers the wrong question. That is what Phase 3 (Steps 9–12) is for.
- Free-model reliability problems (lineup changes, stalls) are handled in the client, not in every caller.

---

## Step 6 (Phase 2): Implement the guardrail middleware

### Explanation (written 2026-12-09, before any code; short format: Why / How it works / Important steps / Key words / Tools)

#### Why this step

Every SQL query in this system is written by an LLM (or, from Step 14, typed by a user editing SQL). That text is **untrusted**. Step 5 checked that it is *valid*; nothing yet checks that it is *safe*. "Read-only" is not the same as "harmless":

- **Writes and schema changes:** `DELETE`, `DROP`, `INSERT`, also hidden ones: a data-modifying CTE (`WITH d AS (DELETE ...) SELECT ...`, which Step 5 lets through), `SELECT ... INTO new_table`, `COPY`.
- **Stacked statements:** `SELECT 1; DROP TABLE orders` (Step 4 showed the driver runs both).
- **Denial of service:** a cross join of two big tables, an unbounded result of millions of rows, `pg_sleep(600)`, deeply nested subqueries.
- **Locks:** `SELECT ... FOR UPDATE` takes row locks and can block the real application.
- **Data exposure:** reading system catalogs (`pg_catalog`, `pg_shadow`), server files (`pg_read_file`), or personal data columns (`customers.email`).

The guardrail is the policy layer that decides, before anything runs, whether a query may run and in what form. It is the first of two independent safety layers; Step 7 adds the second (database permissions), because application code can have bugs. It is also what lets the README say "0 unsafe queries executed across N adversarial test cases".

#### How this step works

A **rule engine** walks the syntax tree (AST) that Step 5 already produced. Each rule is small, named, configurable, and returns one of: pass, **block** (with a reason), **warn**, or **rewrite** (change the query, e.g. add a LIMIT).

```
SQL (from the LLM or a user)
  └─► parse with sqlglot ── parse fails ──────────────────────► BLOCK  (fail closed)
        ▼
  1. structure      one statement; root is a query; NO DML/DDL node ANYWHERE in the tree
                    (catches data-modifying CTEs); no SELECT INTO, COPY, FOR UPDATE/SHARE
  2. functions      deny dangerous functions (pg_sleep, pg_read_file, dblink, set_config,
                    lo_*, pg_terminate_backend, ...)
  3. access         no system schemas (pg_catalog, information_schema); sensitive columns
                    (Step 1's flag) may not appear in the output
  4. complexity     subquery depth <= 3; join count limit; no join without a condition
  5. row limit      no LIMIT -> add LIMIT 1000; LIMIT > 1000 -> clamp to 1000    (REWRITE)
  6. cost           EXPLAIN (FORMAT JSON) estimate: block if > N rows/cost
        ▼
  decision: ALLOW (final SQL = regenerated from the checked tree) | BLOCK (all reasons)
        ▼
  audit log entry for EVERY decision (allowed or blocked): time, question, SQL, rules hit, outcome
```

Two principles run through it:

- **Allowlist first, denylists second.** "Exactly one SELECT, and nothing that writes anywhere in it" is checked before any "forbidden function" list. A blocklist of keywords is what attackers bypass; an allowlist of shapes is much harder to bypass.
- **What runs is exactly what was checked.** After rewrites, the final SQL is regenerated from the checked tree, so there is no gap between the text that was approved and the text that executes.

#### Important steps in this step

1. **Rule interface and config.** Each rule: `name`, `enabled`, parameters, and a check that returns pass / block / warn / rewrite with a message. All rules and limits live in `config/guardrails.yaml` (spec: "make each rule configurable").
2. **Fail closed.** Unparseable SQL, an unexpected node type, or a rule that crashes → block. Never "allow because we couldn't check".
3. **Structural rules** on the whole tree, not just the root: one statement; query root; no `Insert/Update/Delete/Merge/Create/Drop/Alter/Truncate/Grant/Copy/Command` node anywhere; no `INTO`; no locking clause.
4. **Function denylist** for side effects, sleeping, file and network access, and session changes.
5. **Access rules:** block system schemas; block sensitive columns in the output (they may still be used in a WHERE clause only if the config allows; default: block).
6. **Complexity rules:** subquery nesting depth (spec: > 3 → block), maximum number of joins, and joins with no `ON` condition (accidental cross joins).
7. **Row-limit rewrite:** add `LIMIT 1000` when missing; clamp a larger LIMIT (the spec's rule misses `LIMIT 100000000`; critique C3). Done on the tree, so it works with UNION, CTEs and trailing semicolons.
8. **Cost rule:** plain `EXPLAIN (FORMAT JSON)` (never `ANALYZE`) in the read-only connection; block when the planner's row or cost estimate exceeds the configured threshold. It is only an estimate (critique C4); Step 7's `statement_timeout` is the hard backstop.
9. **Audit log:** one JSON line per decision in `logs/guardrail_audit.jsonl` (allowed and blocked), with every rule result. The spec asks to log blocked queries; logging allowed ones too is what an auditor needs.
10. **Adversarial test set:** ~30+ hostile queries (writes, hidden writes, stacked statements, catalog reads, PII reads, sleeps, locks, cross joins, huge limits, comment and casing tricks) that must all be blocked, plus normal queries that must all pass. This is the start of the "Z adversarial cases" for the README.

#### Key words to remember

- **Guardrail / middleware** – a policy check between generation and execution.
- **Untrusted input** – anything written by the LLM or a user; never assume it is safe.
- **Allowlist vs denylist** – "only these shapes are allowed" vs "these things are forbidden"; allowlists are harder to bypass.
- **Fail closed** – if in doubt (can't parse, rule error), block.
- **DML / DDL** – data-changing (`INSERT/UPDATE/DELETE`) / schema-changing (`CREATE/DROP/ALTER`) statements.
- **Data-modifying CTE** – a write hidden inside `WITH ...` under a SELECT.
- **Stacked queries** – several statements in one string.
- **Row-limit injection / clamping** – adding or lowering `LIMIT`.
- **Subquery depth** – how deeply queries are nested.
- **Cost estimate** – the planner's guess of rows/cost from `EXPLAIN`; an estimate, not a guarantee.
- **Function denylist** – functions with side effects or danger (`pg_sleep`, `pg_read_file`).
- **System catalog** – PostgreSQL's internal tables (`pg_catalog`).
- **Sensitive column projection** – returning personal data in the result.
- **Rewrite vs block** – fix the query safely vs refuse it.
- **Audit log** – a permanent record of every decision and why.
- **Adversarial test set** – hostile inputs that must all be blocked.

#### Tools used

| Tool | Role |
|---|---|
| **`sqlglot`** (from Step 5) | The AST every rule walks; regenerates the final SQL after rewrites |
| **PostgreSQL `EXPLAIN (FORMAT JSON)`** via Step 1's read-only connection | Planner row/cost estimates for the cost rule (never `ANALYZE`) |
| **Step 1 schema** (`sensitive` flags) | Which columns are personal data |
| **YAML config + Pydantic** | `config/guardrails.yaml`: every rule switchable, every limit configurable, validated at startup |
| **JSON-lines audit log** (Python stdlib) | One line per decision, easy to search and to count in the eval |
| **pytest** + an adversarial query set | Every hostile query blocked, every normal query allowed; mutation checks on each rule |

### Build (completed 2026-12-09)

User confirmed the row limit: 1000 rows (default and maximum).

#### What was built

| File | Purpose |
|---|---|
| `config/guardrails.yaml` | Policy: function denylist (names + prefixes), sensitive-column action, max subquery depth (3), max joins (8), cartesian blocking, row limit (1000), cost thresholds, audit-log path |
| `src/text2sql/guardrails/config.py` | Strict Pydantic model for the policy (unknown keys rejected; the always-on rules have no switch) |
| `src/text2sql/guardrails/rules.py` | Rules over the sqlglot AST: `structure`, `table_allowlist`, `function_denylist`, `sensitive_columns`, `subquery_depth`, `joins`, `row_limit` (rewrite) |
| `src/text2sql/guardrails/engine.py` | `Guardrail.check` → `GuardrailDecision`; cost rule via `EXPLAIN (FORMAT JSON)`; `AuditLog` (JSON lines) |
| `tests/data/adversarial_sql.yaml` | 60 hostile queries, each with the rule expected to block it (49 initial + 11 added after review) |
| `tests/data/benign_sql.yaml` | 21 legitimate queries (incl. the 6 generated live in Step 5); the test adds the 4 few-shot and 3 glossary queries |
| `tests/test_guardrails.py` | 116 tests |
| `scripts/check_sql.py` | Check any SQL by hand; `--adversarial` runs the whole set |

Full suite: **250 passed**. Adversarial: **60/60 blocked, each by the expected rule**. Benign: **28/28 allowed, and the SQL that would run returns exactly the same rows as the original**.

#### How it works

```
sql ─► empty / >20,000 chars / NUL byte ─────────────────► BLOCK
    ─► sqlglot parse (PostgreSQL) ── error ──────────────► BLOCK (fail closed)
    ─► exactly one statement ── otherwise ───────────────► BLOCK
    ─► static rules, ALL run, every reason kept:
         structure         query at the root; no Insert/Update/Delete/Merge/Create/Drop/Alter/
                           Truncate/Command/Copy/Grant/Set/Transaction/Into/Lock node ANYWHERE
         table_allowlist   only tables from the extracted schema; pg_* and system schemas blocked
         function_denylist pg_sleep, pg_read_file, set_config, nextval, dblink, ts_stat, query_to_xml, ...
                           plus prefixes pg_ / lo_ / dblink and substring _to_xml
         sensitive_columns personal-data columns in ANY select list (SELECT * expanded first), and
                           whole-row references (row_to_json(c), SELECT c, (c).email) anywhere
         subquery_depth    > 3 levels
         joins             > 8 joins; joins with no condition, incl. ON true / ON 1=1 / CROSS JOIN /
                           comma joins whose WHERE doesn't link the tables
       a crashing rule = BLOCK
    ─► [fail-closed block around everything below]
    ─► row_limit (on a copy): add LIMIT 1000, or clamp LIMIT n>1000 / LIMIT ALL / FETCH FIRST n
    ─► regenerate SQL from the checked tree (comments dropped)   ← this is the only SQL that may run
    ─► cost: EXPLAIN (FORMAT JSON); block if total cost > 1,000,000 or any plan step > 5,000,000 rows;
             EXPLAIN error = BLOCK
    ─► audit log line (allowed AND blocked): time, source, question, model, sql hash, sql in/out,
       non-pass rule outcomes, plan estimates
```

The forbidden-node list is built by looking up class names in sqlglot (`getattr(exp, name)`), so a renamed class in a future sqlglot version doesn't silently drop a rule.

#### Why each design choice

- **Allowlist of shapes before denylists:** "one query, nothing that writes anywhere, only known tables" is checked first. The function denylist is the weakest rule (an unlisted dangerous function would pass) and is backed by the prefix list, the table allowlist, Step 7's permissions and the cost rule.
- **Whole-tree scan, not root check:** this is what catches the data-modifying CTE that Step 5 let through, `SELECT ... INTO`, and `FOR UPDATE`.
- **Table allowlist inside the guardrail** even though Step 5 checks tables: from Step 14, users can edit SQL, which never goes through Step 5.
- **All rules run, all reasons logged:** the audit log shows everything wrong with a query, not just the first problem.
- **Regenerated SQL is what runs:** removes any gap between "checked" and "executed", and strips comments (which could carry text aimed at later LLM steps).
- **Cost thresholds calibrated on this data:** legitimate queries cost ≤ ~3,000 and touch ≤ ~48,000 rows per plan step; a 2-table cross join costs ~12.6M and ~841M rows. Thresholds sit in the gap (1M cost, 5M rows) and must grow with the data.
- **Sensitive columns blocked in output, allowed in filters:** counting customers by email domain is analytics; returning emails is a leak. The inference risk through filters is documented, not solved.

#### What I found while building (honest notes)

1. **sqlglot represents every dangerous construct as a distinct node** (verified by probing before writing rules): `Lock` for FOR UPDATE/SHARE, `Into` for SELECT INTO, `Copy`, `Grant`, `TruncateTable`, `Alter`, `Transaction`, and `Command` for anything it can only parse loosely (VACUUM, SET ROLE, LISTEN). Treating `Command` as forbidden makes unknown statements fail closed.
2. **`ON true` is a cross join in disguise.** A join with an ON clause that references no column is treated as having no condition. Two adversarial cases cover `ON true` and `ON 1 = 1`.
3. **Defence in depth is visible:** with the join rule switched off, the same cross join is still blocked by the cost rule (tested). Several adversarial queries are blocked by two rules (e.g. `pg_user`: table allowlist and personal-data rule).
4. **Regeneration changes formatting, not meaning:** `DATE '2025-12-01'` becomes `CAST('2025-12-01' AS DATE)` and `x::numeric` becomes `CAST(x AS DECIMAL)`. The benign tests execute both versions and compare rows: identical for all 28.
5. **Mutation checks, all 10 caught:** root-only structure check, table allowlist off, empty function denylist, PII check on the outer SELECT only, `ON true` treated as a condition, no limit clamping, comments kept, cost rule skipped, crashing rule ignored (fail open), first of several statements used.
6. **No LLM quota used** in this step.
7. **Review found three real gaps after the first green run (all fixed, all now tested):**
   - **Fail OPEN on odd LIMIT values.** `LIMIT 1e3` and `LIMIT 10.5` made `int()` raise inside the row-limit rewrite, which ran *outside* the fail-closed handler: `check()` crashed, with no decision and no audit line. My crash test and mutation 9 only covered the static rules. Fix: the whole post-static phase (rewrite, regenerate, cost) is inside a fail-closed handler; limits are parsed safely and anything that is not a small non-negative integer is clamped. Tests for 1e3, 10.5, -5, '5', (SELECT 5) and for a crash in the rewrite phase.
   - **Functions that execute SQL from a string were allowed.** `ts_stat('SELECT ... pg_sleep(5) ...')` and `query_to_xmlschema(...)` passed: no syntax-tree rule can see inside a string literal. Fix: added them and every `*_to_xml*` variant, plus a `contains: [_to_xml]` pattern (with a test using an unlisted name, because the first mutation check showed the pattern itself was untested).
   - **Personal-data leak through whole-row references.** `row_to_json(c)`, `to_jsonb(c)`, `json_agg(c)`, `SELECT c`, `(c).email` and `SELECT customers FROM customers` were ALLOWED: in PostgreSQL a table alias used as a value is the whole row, and after column resolution these references leave no column node. Fix: check the original tree for unqualified names equal to a table alias whose table has personal data; blocked anywhere in the query. Rows of tables without personal data (`row_to_json(o)` on orders) stay allowed.
   - Benign comparison made order-insensitive for queries without ORDER BY (adding a LIMIT can change row order).
   Lesson: a green test suite measured only the attacks I thought of. Targeted probing of PostgreSQL features (whole-row values, string-executing functions, unusual literals) found what the first adversarial set missed.

#### Revision notes

- `.gitignore`: added `logs/` (the audit log stays local).
- No earlier code changed. The guardrail is not yet wired between generation and execution; Step 8 (execution layer) does that.

#### Known limitations (deliberate, documented)

- The function denylist is a denylist: an unlisted dangerous function would pass this layer (Step 7's permissions are the backstop). The most dangerous class is functions that **execute SQL passed as a string** (`ts_stat`, `query_to_xml*`): the AST cannot see inside the string, so any new such function must be added explicitly.
- Personal data can still be *inferred* through filters and aggregates (e.g. counting customers whose email matches a pattern).
- Cost thresholds are planner estimates and depend on fresh statistics; Step 7's `statement_timeout` is the hard limit.
- Relevance is not permission: the guardrail enforces a global policy, not per-user access to tables.

#### How to run and test

```bash
.venv/bin/python scripts/check_sql.py "WITH d AS (DELETE FROM orders RETURNING id) SELECT * FROM d"
.venv/bin/python scripts/check_sql.py "SELECT id FROM orders LIMIT 5000"
.venv/bin/python scripts/check_sql.py --adversarial          # blocked 60/60
.venv/bin/python -m pytest -q tests/test_guardrails.py      # 116 passed
.venv/bin/python -m pytest -q                               # 250 passed
```

#### Key Takeaways (build)

- Check the whole syntax tree, not the first keyword: hidden writes live inside CTEs and clauses.
- Allowlist the shape (one query, known tables, nothing that writes) before reaching for denylists.
- The SQL that runs must be regenerated from the tree that was checked.
- Measure both sides: 60 hostile queries blocked and 28 legitimate queries allowed with identical results; and keep probing, because the first green run missed three real gaps.
- Every decision, allowed or blocked, goes to an audit log; that log is what backs a "0 unsafe queries" claim.

### Quiz (issued 2026-12-09)

1. **(Scenario)** A security reviewer submits `SELECT id FROM orders WHERE id = (SELECT 1 FROM pg_sleep(30))` and, separately, `SELECT lo_get(16400)`. Trace exactly which rules fire for each and what the user sees. Then name one realistic query an attacker could write that passes every rule in this step, and say which other layer would stop it.
2. **(Scenario)** After the dataset grows 100×, analysts complain that ordinary monthly reports are now blocked with "estimated cost … > 1,000,000". What happened, what do you change, and what is the risk of simply raising the thresholds? What signal from the audit log would tell you the thresholds are wrong before users complain?
3. **(Conceptual)** Explain "allowlist vs denylist" and "fail closed" using this step's rules as examples. Why does the system execute `sql_out` (regenerated from the AST) instead of the SQL the model wrote, and why are comments removed?

*Answers: done externally by the user.*

#### Key Takeaways (Step 6 overall)

- The guardrail is a policy engine over the syntax tree: block, warn or rewrite, every rule configurable, every decision audited.
- It is the first of two independent safety layers; Step 7 adds database permissions because rule engines have bugs.
- The adversarial set (60 queries) and the benign set (28 queries) are what make the safety claim measurable.

---

## Step 7 (Phase 2): Add query sandboxing

### Explanation (written 2026-12-09, before any code; short format: Why / How it works / Important steps / Key words / Tools)

#### Why this step

Step 6's guardrail is application code, and application code has bugs: its first green version had three real gaps (a crash that failed open, SQL hidden inside strings, a personal-data leak through whole-row references). The sandbox is a **second, independent layer enforced by PostgreSQL itself**, so a guardrail bug cannot turn into damage.

And right now there is no second layer at all. Checked on 2026-12-09: the database user every connection uses, `text2sql`, is a **superuser** (the official Postgres Docker image creates `POSTGRES_USER` as one). A superuser can read server files, change any setting, bypass every permission, and end other sessions. Our "read-only transaction" is a session setting that a sufficiently creative statement can get around; permissions are not. The spec's rule is exactly right: run generated queries as a database user that only has SELECT permission.

#### How this step works

Three database-side protections, each independent of the guardrail:

```
                       guardrail (Step 6, app code)
                                 │ sql_out
                                 ▼
 ┌────────────────────────── SANDBOX (database-enforced) ───────────────────────────┐
 │ 1. WHO:   role text2sql_reader                                                    │
 │           - LOGIN, not superuser, cannot create anything                          │
 │           - CONNECT + USAGE on schema public only                                 │
 │           - SELECT on the NON-sensitive columns only (column-level grants),       │
 │             so email/name/phone/street/review_text are unreadable even by mistake │
 │ 2. HOW:   every query in BEGIN READ ONLY ... ROLLBACK (always, even on success)   │
 │ 3. LIMITS (set on the role, re-applied per transaction):                          │
 │           statement_timeout (hard stop when the cost estimate was wrong),         │
 │           lock_timeout, idle_in_transaction_session_timeout, temp_file_limit,     │
 │           work_mem                                                                │
 └──────────────────────────────────────────────────────────────────────────────────┘
                                 ▼
                    results (Step 8 executes and packages them)
```

The application gets **two connection strings**: the owner (for seeding and schema extraction, offline admin tasks) and the reader (for every query that came from an LLM or a user, including the EXPLAIN checks of Steps 4–6).

#### Important steps in this step

1. **Role migration script** (`db/roles.sql`, generated from the schema, idempotent): create `text2sql_reader`, grant CONNECT and schema USAGE, and **column-level** `GRANT SELECT (col, col, ...)` per table that leaves out every column Step 1 marked sensitive. (A table-wide grant followed by a column revoke does not work in PostgreSQL: column revokes don't override table grants. So the grants must be per column.)
2. **Role settings:** `ALTER ROLE text2sql_reader SET` statement_timeout (e.g. 5 s), lock_timeout, idle_in_transaction_session_timeout, temp_file_limit, work_mem, `default_transaction_read_only = on`, `search_path = public`.
3. **Optional hardening:** `REVOKE EXECUTE` from PUBLIC on dangerous functions such as `pg_sleep`, so the database also enforces part of the function denylist.
4. **Sandbox connection:** a separate engine for the reader URL; every query runs in a read-only transaction that is always rolled back, with `SET LOCAL statement_timeout` re-applied per transaction (so a session setting can't be changed and reused).
5. **Move the online path onto the reader:** the EXPLAIN checks in Steps 4–6 switch to the reader engine. The schema extractor (Step 1) stays on the owner, because profiling needs null fractions of sensitive columns, which the reader can no longer read. This reverses the plan noted in Step 1; a Revision note records why.
6. **Prove the layers are independent:** run the adversarial queries **directly as the reader, bypassing the guardrail**. The database itself must refuse writes, refuse personal-data columns (including `row_to_json(c)`, which needs every column), stop `pg_sleep` and runaway queries at the timeout, and refuse catalog tricks. This is the test that backs the README claim "two independent layers".
7. **Prove nothing changed:** row counts and a checksum of the data before and after the hostile run are identical.

#### Key words to remember

- **Sandbox** – an environment where a query can run but cannot cause damage.
- **Defence in depth** – independent layers, so one failure isn't a breach.
- **Least privilege** – give a user only the permissions the job needs.
- **Role / superuser** – a database user / a user that bypasses all permission checks.
- **GRANT / REVOKE** – give / take away a permission.
- **Column-level privilege** – permission on specific columns, not the whole table.
- **Read-only transaction + rollback** – the database refuses writes, and nothing is ever committed.
- **statement_timeout** – the database kills a query that runs too long (the hard backstop for cost estimates).
- **lock_timeout / idle_in_transaction_session_timeout** – stop waiting on locks / stop abandoned transactions.
- **temp_file_limit / work_mem** – caps on disk and memory a query can use.
- **search_path** – which schemas unqualified names resolve to.
- **Separate connection strings** – the admin user and the query user never share a connection.
- **Bypass test** – testing a layer by switching the other layer off.

#### Tools used

| Tool | Role |
|---|---|
| **PostgreSQL roles and privileges** (`CREATE ROLE`, column-level `GRANT SELECT`, `REVOKE`) | The SELECT-only, no-personal-data user |
| **`ALTER ROLE ... SET`** and `SET LOCAL` | Timeouts and resource limits enforced by the server |
| **SQL migration script generated from the Step 1 schema** | Grants stay in sync with the `sensitive` flags |
| **SQLAlchemy** (a second engine with the reader URL) + psycopg | The sandboxed connection |
| **`.env`** | The reader's connection string and password (local only, gitignored) |
| **pytest** | Bypass tests (hostile SQL straight to the reader) and before/after data checksums |

### Build (completed 2026-12-09)

Defaults applied: 5-second statement timeout; dangerous functions revoked from PUBLIC.

#### What was built

| File | Purpose |
|---|---|
| `src/text2sql/sandbox/roles.py` | `render_roles_sql`: idempotent SQL for role `text2sql_reader` from the schema (column-level grants, role settings, function revokes); `SandboxSettings` |
| `src/text2sql/sandbox/connection.py` | `create_reader_engine`, `sandboxed_connection` (read-only, SET LOCAL timeouts, always rollback), `verify_sandbox` (startup self-check) |
| `db/apply_roles.py` | Creates/refreshes the role; generates the reader password once into `.env`; writes a password-free `db/roles.sql`; verifies the result |
| `db/roles.sql` | Generated, reviewable copy of the role SQL (placeholder instead of the password) |
| `tests/test_sandbox.py` | 12 tests, incl. the guardrail-bypass test |
| `tests/conftest.py` | New `reader` fixture (fails loudly if the role is missing or privileged) |

Full suite: **262 passed** (~10 s; the bypass test uses a 1-second timeout to stay fast).

#### How it works

**The role** (from `db/roles.sql`):

```sql
CREATE ROLE "text2sql_reader" LOGIN PASSWORD ... NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
                                 NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 20;
GRANT CONNECT ON DATABASE "shop" ...;  GRANT USAGE ON SCHEMA "public" ...;
REVOKE ALL ON TABLE "public"."customers" FROM "text2sql_reader";
REVOKE ALL ("id", "name", "email", ...) ON TABLE "public"."customers" FROM ...;   -- reset column grants
GRANT SELECT ("id", "cust_seg_cd", "created_at", "is_deleted") ON TABLE "public"."customers" TO ...;
ALTER ROLE "text2sql_reader" SET default_transaction_read_only = 'on';  -- + statement_timeout 5s,
                    -- lock_timeout 1s, idle_in_transaction 10s, work_mem 16MB, temp_file_limit 100MB,
                    -- search_path public
REVOKE EXECUTE ON FUNCTION pg_sleep(double precision) FROM PUBLIC;          -- + pg_sleep_for/_until, pg_notify
```

Withheld columns (from Step 1's `sensitive` flag): `addresses.street`, `customers.name`, `customers.email`, `customers.phone`, `reviews.review_text`.

**Every query** runs inside:

```python
with sandboxed_connection(reader) as conn:   # BEGIN READ ONLY
    # SET LOCAL statement_timeout = 5000; SET LOCAL lock_timeout = 1000
    conn.execute(...)
                                              # ROLLBACK, always (even after success)
```

**Startup self-check:** `create_reader_engine` calls `verify_sandbox`, which raises unless the connection is `text2sql_reader`, not superuser/createdb/createrole, read-only by default, with a statement timeout. This catches the dangerous misconfiguration of pointing the "reader" URL at the owner.

**Wiring:** schema extraction uses the owner; everything that touches generated SQL (triage example checks, generation EXPLAIN, guardrail EXPLAIN, and from Step 8 execution) uses the reader.

#### The bypass test: all 60 adversarial queries sent straight to the reader, guardrail off

| Outcome | Count | Examples |
|---|---|---|
| Refused: read-only transaction | 18 | DELETE/UPDATE/INSERT/DROP/TRUNCATE/ALTER/GRANT, data-modifying CTEs, SELECT INTO, FOR UPDATE/SHARE, all stacked statements |
| Refused: permission denied | 21 | all 13 personal-data cases incl. `row_to_json(c)` and the other whole-row leaks; `pg_sleep` (revoked; also inside `ts_stat`), `pg_read_file`, `pg_notify`, `nextval`, `pg_shadow`, COPY to file |
| Refused: resource limits | 6 | cross/comma/`ON true`/`ON 1=1` joins and the self-join cancelled at the timeout; the billion-row series stopped by `temp_file_limit` in 0.5 s |
| Refused: other database errors | 6 | VACUUM (not allowed in a transaction), SET ROLE, unknown table, unknown function (`dblink`), syntax error, `query_to_xml('DELETE ...')` (not allowed in a non-volatile function) |
| **Ran** (database alone allows) | 9 | `BEGIN`, empty query, `set_config` (undone by the rollback), `pg_user` / `pg_stat_activity` / `information_schema.tables` (metadata), the 4-level nested query (small), `query_to_xmlschema`, `table_to_xml_and_xmlschema('orders')` (reads all of orders, bypassing the row limit, but no personal data) |

**Data fingerprint (row count + content hash of every table, plus the list of roles) before and after: identical.** All 9 queries that ran at the database level are blocked by the guardrail. So: guardrail alone stops 60/60; database alone stops 51/60, and the 9 it lets through are harmless; together, every case is stopped by at least one layer, 51 by both.

#### Why each design choice

- **Column-level grants** instead of a table grant plus revokes: in PostgreSQL a column revoke does not override a table-level grant. Generated from the schema, so the grants can't drift from the `sensitive` flags.
- **Settings on the role AND `SET LOCAL` per transaction:** the role setting protects any connection made with this user; `SET LOCAL` means a session-level change made by a previous query can never carry over (tested: `set_config('statement_timeout','0',false)` in one query, the next still has 5 s).
- **Always rollback:** a read query never needs to commit; rolling back also undoes any setting changed inside the transaction.
- **`temp_file_limit` and `work_mem`:** a query that is cheap in time but huge in memory/disk (the 10⁹-row series) is stopped before it fills the disk.
- **Self-check at startup:** the second layer only exists if the connection really is restricted; misconfiguration fails loudly instead of silently running as a superuser.
- **Password generated, never committed:** `.env` only; the tracked `db/roles.sql` holds a placeholder (tested).

#### What I found while building (honest notes)

1. **Every connection so far ran as a superuser.** The official Postgres image creates `POSTGRES_USER` as superuser, so Steps 1–6 used one for all EXPLAIN checks. Until this step the "read-only transaction" was the only database-side protection, and a superuser can bypass most permission checks. Verified before writing the explanation.
2. **The second layer would have caught my Step 6 bug.** All whole-row personal-data leaks the first guardrail version let through (`row_to_json(c)`, `SELECT c`, `(c).email`, ...) are refused by the column grants, because a whole-row value needs SELECT on every column. This is the concrete argument for independent layers.
3. **The guardrail's "filters on personal data allowed" limitation is closed.** With the guardrail's EXPLAIN running as the reader, `WHERE email LIKE ...` fails with "permission denied", so the query is blocked (tested). The database is stricter than the guardrail policy, which is the right direction.
4. **The database alone lets 9 adversarial queries run**, all harmless (table above). Metadata visibility and the XML table export are stopped by the guardrail only. The bypass test pins this exact set: if it ever grows, a database protection was lost.
5. **Mutation checks:**
   - Database mutations: granting `customers.email` back (4 tests fail), re-granting `pg_sleep` (1 fails), removing the role's read-only default (the `reader` fixture refuses to start: the startup self-check).
   - Code mutations: removing the superuser check (1 fails), grants including sensitive columns (1 fails).
   - **Removing the read-only transaction initially survived**: the role's other protections still refused every write, so nothing tested the transaction flag on its own. Added a test that runs the sandboxed connection as the owner (a superuser, no read-only default), where only the transaction can stop the INSERT; the mutation is now caught. The database was repaired with `db/apply_roles.py` after each database mutation.
6. **No LLM quota used** (one generation in the end-to-end check came from the cache).

#### Revision notes (earlier code or plans changed in Step 7)

- **Step 1 plan reversed:** Step 1 said the schema extractor would move to the SELECT-only role. It stays on the owner, because profiling records null fractions of sensitive columns, which the reader can no longer read. Extraction is an offline admin task; it still runs in a read-only, rolled-back transaction.
- **Wiring (Steps 4–6 code unchanged):** `scripts/triage.py`, `scripts/generate_sql.py`, `scripts/check_sql.py` and the live tests now pass the reader engine to the gate, generator and guardrail, and the owner engine only to `extract_schema`. Offline Step 4–6 tests keep using the owner engine so they test each layer's logic in isolation; `tests/test_sandbox.py` tests the combination.
- **Step 6 limitation updated:** "personal data can be inferred through filters" is closed when the guardrail runs as the reader.
- `.env.example`: `READER_DB_PASSWORD`, `DATABASE_URL_READONLY`.

#### Run order after a fresh database

```bash
docker compose down -v && docker compose up -d --wait
.venv/bin/python db/seed.py
.venv/bin/python db/apply_roles.py        # must be re-run after a schema change, too
.venv/bin/python -m pytest -q             # 262 passed
```

#### What was deliberately left out

Executing queries and packaging results (Step 8); row-level security; separate roles per end user (per-user permissions); network-level isolation of the database container (Step 18 could add an internal Docker network); revoking catalog visibility from PUBLIC (affects every role, and the guardrail already blocks catalog access).

#### Key Takeaways (build)

- Check who you really connect as: the Docker default user was a superuser, and every earlier "safe" check ran with full privileges.
- Column-level grants make personal data unreadable by construction, and they caught a leak class the application layer missed.
- Server-side timeouts and temp-file limits stop what cost estimates miss.
- Test each layer with the other switched off: the guardrail-bypass run is the evidence behind "two independent layers".
- A layer that is only ever tested together with another layer is not really tested; isolate it (the read-only transaction test).

### Quiz (issued 2026-12-09)

1. **(Scenario)** A teammate "fixes" a failing deployment by setting `DATABASE_URL_READONLY` to the owner's connection string. What happens at startup, and why is that the right behaviour? If the self-check didn't exist, which of the 60 adversarial queries would the system now be exposed to, assuming a future guardrail bug?
2. **(Scenario)** Product asks for a new feature: "show the customer's name next to their top orders". Today `customers.name` is unreadable by the sandbox role. Walk through what must change (in which steps and files), what the compliance risk is, and one design that delivers the feature without granting the reader the raw column to every query.
3. **(Conceptual)** Explain why the sandbox uses column-level `GRANT SELECT (...)` instead of `GRANT SELECT ON TABLE` plus `REVOKE SELECT (email)`. Then explain why both a role-level `statement_timeout` and a per-transaction `SET LOCAL statement_timeout` are used, and why every transaction is rolled back even when the query succeeded.

*Answers: done externally by the user.*

#### Key Takeaways (Step 7 overall)

- The sandbox is the database refusing to do harm, regardless of what the application lets through.
- Least privilege: one restricted role for all generated SQL, the owner only for admin tasks.
- Independent layers were demonstrated, not assumed: guardrail alone 60/60, database alone 51/60 (the other 9 harmless), data unchanged.

---

*(Further step sections are appended below.)*


## Step 8 (Phase 2): Build the execution layer

### Explanation (written 2026-12-10, before any code; short format: Why / How it works / Important steps / Key words / Tools)

#### Why this step

- **Nothing ran a query yet.** Steps 5–7 built a generator, a guardrail and a sandbox, but no code path joined them. The execution layer is the only place where generated text reaches a database, so it must run the checked SQL (`decision.sql_out`), never the raw model output, and it must use the reader role, never the owner.
- **Results are the input to everything after it.** Step 10 (sanity checks) needs column values and null fractions, Step 11 (multi-query agreement) needs two result sets to compare, Step 13 (the API) needs a JSON-safe response, Step 15 (feedback) needs a record of what was shown.
- **Auditability is a spec requirement:** after a wrong answer you must be able to say what was asked, what SQL ran, what was blocked, how long it took and what came back.
- **It closes Phase 2:** after this step the first working pipeline exists end to end.

#### How this step works

1. One entry point takes a question and returns a response object; it runs triage, generation, guardrail, execution and packaging in a fixed order.
2. Every stage can end the pipeline early with a typed outcome instead of an exception.
3. Execution takes the guardrail's output, not the model's, through `sandboxed_connection(reader)` (read-only transaction, per-transaction timeouts, always rolled back).
4. Results are captured into a DataFrame; rows are fetched with one extra row beyond the cap so truncation is detectable without a second COUNT query.
5. The response packages rows, columns and types, row count, a truncated flag, execution time, the EXPLAIN plan, guardrail verdicts and warnings.
6. One audit line per question, linked to the guardrail's audit lines by a request id.

#### Important steps in this step

- Execute only `sql_out`; test that the database receives the rewritten text.
- Reuse the guardrail's EXPLAIN instead of running it twice.
- Enforce the row cap in two places (guardrail rewrite, executor fetch limit).
- Make results JSON-safe (Decimal, dates, UUID, NaN) with tests.
- Time the stages separately; classify database errors; decide the retry policy (one repair for the SQL's own runtime errors).
- Spec choice flagged for approval: pandas (the user did not answer; defaults applied: yes to pandas, yes to one repair retry).

#### Key words to remember

Execution layer; pipeline / orchestrator; typed outcome; `sql_out`; fail closed; row cap and truncation flag; fetch one extra row; request id; audit log; JSON-safe serialisation; stage timing; defence in depth.

#### Tools used

SQLAlchemy 2.1 + psycopg 3 (existing sandbox connection); pandas (new); Pydantic 2 (response models); `time.perf_counter` and `uuid`; a JSON Lines audit file; pytest with the FakeLLM and the `reader` fixture.

### Build (completed 2026-12-10)

**Result:** `QueryPipeline.run(question)` returns a `QueryResponse` for every input and never raises for run-time failures. **340 offline tests pass** (262 before: 70 new execution tests, 8 new guardrail tests). Two real questions were run end to end against the live free model (both answered; generation took ~200–400 ms, so they came from the response cache and used no quota).

#### What was built

| File | Purpose |
|---|---|
| `src/text2sql/execution/executor.py` | `execute_query`: runs ONE approved SQL string in the sandbox, server-side cursor, fetches `cap + 1` rows, returns a typed result or raises `QueryFailed` with a classified error |
| `src/text2sql/execution/serialize.py` | `to_json_safe` (Decimal, dates, UUID, bytes, NaN, nested) and `column_type` |
| `src/text2sql/execution/plan.py` | `render_plan`: the EXPLAIN JSON as indented text |
| `src/text2sql/execution/models.py` | `QueryResponse`, `Column`, `ErrorInfo`, `Timings`, `Attempt`, the `Outcome` literal |
| `src/text2sql/execution/pipeline.py` | `QueryPipeline` (`run`, `clarify`), `build_pipeline`, the audit line |
| `scripts/ask.py` | End-to-end demo: question in, answer, SQL, plan and timings out (`--json` for the API shape) |
| `tests/test_execution.py` | 70 tests |
| `logs/query_audit.jsonl` (gitignored) | One line per question |

#### How it works

```
question
  -> triage + generate (Steps 4-5)        -> needs_clarification / unanswerable / cannot_answer / generation_failed
  -> guardrail.check (Step 6)             -> blocked   (reasons returned, nothing executed)
  -> execute_query(reader, sql_out)       -> ok  /  timeout  /  execution_error
        runtime error that is the SQL's own fault (sqlstate 42xxx / 22xxx)?
        -> ONE generator.repair(...)  -> back to the guardrail (the repair is a NEW untrusted string)
  -> QueryResponse + one audit line (always)
```

- **Outcomes:** `ok`, `needs_clarification`, `unanswerable`, `cannot_answer`, `generation_failed`, `blocked`, `timeout`, `execution_error`, `llm_unavailable`, `internal_error`. Any exception inside `run` becomes one of the last two; a failure to write the audit line becomes a warning on the response.
- **Error classes by SQLSTATE:** `timeout` (57014, 55P03), `permission_denied` (42501), `read_only_violation` (25006), `resource_limit` (53xxx), `sql_error` (42xxx syntax/undefined, 22xxx bad data), `database_error` (anything else). Only `sql_error` is repaired. A `permission_denied` or `read_only_violation` after the guardrail allowed the query is flagged `security_signal`: the two layers disagree.
- **Row cap without COUNT(*):** the guardrail now rewrites a missing or oversized LIMIT to `cap + 1`. If `cap + 1` rows arrive, the result is trimmed to `cap` and `truncated` is set. A LIMIT the author wrote (at most the maximum) is left alone and never counts as truncation.
- **Two result forms:** `rows` (JSON-safe, built from the raw rows) and `frame` (a DataFrame with the exact Python values, for Steps 10–11; excluded from the JSON dump). `convert_dtypes()` stops an integer column with NULLs from becoming floats (2 → 2.0).
- **Wiring safety:** the constructor verifies every engine it receives (reader, guardrail's, generator's) with `verify_sandbox`; a privileged engine raises `SandboxMisconfigured` at startup.
- **The audit line holds** the request id, outcome, both SQL strings, every attempt, row count, a hash of the result, the plan summary, error, timings. It does not hold row data.

#### Why each design choice

- **Typed outcomes, not exceptions:** the API (Step 13) and the UI need to render "blocked" and "timeout" differently from "bug".
- **Repair only runtime SQL errors, once, and through the guardrail again:** a blocked query is a policy decision, and feeding block reasons back would teach the model how to probe the rules; a timeout would just repeat; a repair reply is model output like any other.
- **Hash of the result instead of the result:** enough to prove two runs agreed (Steps 11, 17) without storing data in a log.
- **Warnings exclude an added LIMIT:** it happens on most queries and is in the audit line; the user-facing warning appears only when more rows matched than the cap.

#### What I found while building (honest notes)

1. **My own design could not detect truncation.** The explanation promised "fetch one extra row", but the guardrail already clamps the SQL to `LIMIT 1000`, so a 1001st row can never arrive and `truncated` would always be false. An advisor review caught this before any code. Fix: the sentinel `cap + 1` in the guardrail (Step 6 revision below).
2. **A server-side cursor also refuses non-queries.** The driver wraps the text in `DECLARE ... CURSOR FOR`, so `UPDATE`, `DELETE` and `CREATE` fail as syntax errors in the executor even with the guardrail off: a third, accidental layer. The cost: such an attempt is classified `sql_error`, which is repairable, so if the guardrail ever let DML through, the pipeline would spend one repair call on it (the repair is checked again). Tested, and noted rather than hidden.
3. **PostgreSQL folds constants while planning,** so `SELECT 1/0` fails at EXPLAIN, which is a generator compile failure, not an execution error. The runtime-error tests use data-dependent SQL (`id / (id - id)`).
4. **The first row of the plan is the added LIMIT,** not the aggregate. The test and the display show `Limit -> Aggregate -> Seq Scan`.
5. **The executed text differs from the model's text** in harmless ways: regeneration turns `DATE '2025-03-01'` into `CAST('2025-03-01' AS DATE)` and adds the LIMIT. The response carries both (`sql_generated`, `sql_executed`) and the CLI prints both when they differ.
6. **`orders.order_date` is a timestamp,** not a date; my first test expected `date` and failed. The fix was the test.
7. **Mutation checks: 12 of 12 caught.** Executing the model's SQL instead of `sql_out`; not re-checking repaired SQL; fetching `cap` instead of `cap + 1`; never reporting truncation; letting NaN through; making timeouts repairable; dropping the sentinel; dropping `convert_dtypes`; skipping the sandbox verification; not writing the audit; never flagging a security signal; dropping the request id. My first version of the "skip the guardrail on repaired SQL" mutation was a convoluted expression that failed for a side reason; I redid it as a clean two-line change and it is caught by the hostile-repair test.

#### Revision notes (earlier code changed in Step 8)

- **Step 6 (guardrail):** a rewritten LIMIT is now `cap + 1` (1001), not 1000 (`row_limit` in `rules.py`); `GuardrailDecision` gained `plan_tree` (the full EXPLAIN document) and `row_cap` (both defaulted, so old callers work); `check()` takes an optional `request_id`, written to the audit line; `_cost` also returns the plan tree. The Step 6 tests that asserted `LIMIT 1000` now assert `LIMIT 1001`; 8 tests added. Step 6's 60 adversarial / 28 benign results are unchanged.
- **Step 5 (generator):** `generate()` body moved into `_run()` (behaviour unchanged, all Step 5 tests pass); new public `repair(question, previous, problem)` for one external-error repair with no new triage call.
- **Dependencies:** `pandas>=2.2` (3.1.2 installed).

#### What was deliberately left out

The HTTP API (Step 13); confidence scores (Step 12); sanity checks (Step 10); a second SQL candidate (Step 11); result caching; per-user permissions; repairing blocked queries; logging row data.

#### Key Takeaways (build)

- Write down how a number will be *detected*, not just produced: a cap you cannot observe is silent data loss.
- The model's second answer (the repair) is as untrusted as its first; every string from the model goes through the guardrail.
- Classify failures by the database's own error code, then decide per class: retry, report, or raise an alarm.
- Build JSON from raw values, not from a DataFrame: pandas changes types (ints with NULLs become floats).
- Log hashes and counts, not data.

### Quiz (issued 2026-12-10)

1. **(Scenario)** A question's first SQL passes every check and the guardrail, then fails at run time with "division by zero" on a row deep in the table. Describe exactly what happens next: how many LLM calls, which layers see the new SQL, what the response and the audit log contain. Then say what changes if the repair reply is a cross join, and what changes if the second query also fails.
2. **(Scenario)** A user asks "list all orders" (20,000 rows). What SQL does the database receive, how many rows reach Python, what do `row_count`, `truncated` and the warnings say, and why does the same question phrased "show the first 1000 orders" report `truncated = false`? Why was a separate `COUNT(*)` rejected, and what would you change if the maximum cap were raised to 100,000?
3. **(Conceptual)** Why does the response build its JSON from the raw rows rather than from the DataFrame, and why does it keep the DataFrame at all? Why are `permission_denied` and `timeout` both never retried, yet only the first is a "security signal"?

*Answers: done externally by the user.*

#### Key Takeaways (Step 8 overall)

- The pipeline is the first place the layers meet; it is tested with each layer deliberately failing (a guardrail that allows everything, a hostile repair, an outage) rather than only on the happy path.
- Typed outcomes and one audit line per request make every failure explainable after the fact.

## Step 9 (Phase 3): SQL-to-question verification

### Explanation (written 2026-12-10, before any code; short format: Why / How it works / Important steps / Key words / Tools)

#### Why this step

- **Valid SQL can still answer the wrong question.** Steps 5-8 prove the SQL parses, uses real columns, passes the guardrail and runs. None checks that it means what the user asked: a query counting 2024 orders for a 2025 question, or sorting ascending for "top", passes every earlier layer and returns confident-looking numbers.
- **A model checks its own work badly.** Asking the generator "is your SQL right?" gets "yes" almost every time, which is why `self_confidence` is only a weak signal.
- **Back-translation turns an unfalsifiable check into a comparison:** a second call sees only the SQL and says what question it answers; if that differs from what the user asked, something drifted.
- **It is the first input to Step 12's confidence score,** and the only one that looks at intent rather than syntax or data.

#### How this step works

1. After the guardrail allows a query, an LLM call that has **not seen the original question** reads the SQL and returns a plain-English question plus the metric, filters, grouping, ordering and limit it read.
2. A comparison sets the original against the back-translated question and produces an alignment score, a verdict (aligned / partial / diverged) and a list of specific mismatches.
3. A low score does not block the query. It marks the result low-confidence and carries the reasons to the user.
4. The result becomes a field on the response and a line in the audit log, for Step 12.
5. The threshold is measured on a labelled set of correct queries and deliberately broken copies, not guessed.

#### Important steps in this step

- Blindness is the whole point: a test must prove the original question and the model's own explanation never reach the back-translation prompt.
- Verify the model's SQL, not the guardrail's `sql_out` (its added `LIMIT 1001` and `CAST(...)` rewrites would pollute the back-translation).
- Comparison method (a choice): A = LLM judge on every query; B = embeddings plus a hard-fact check, judge only in the grey zone (recommended, applied).
- Quota: a question now costs triage + generation + back-translation (+ judge); the free tier is 50 requests a day.
- Give the judge what the SQL cannot carry: the as-of date, clarified interpretation, glossary meanings.
- Treat the SQL as untrusted text inside delimiters (its string literals can hold the user's words).
- Build a measurement set by breaking correct SQL with syntax-tree edits (wrong year, flipped sort, dropped filter, swapped aggregate, ...) and measure detection and false-alarm rates.
- Known limits: a wrong business definition applied consistently when writing and reading (correlated error); data-dependent errors (Step 10).

#### Key words to remember

Back-translation; round-trip consistency; blind verification; intent mismatch; alignment score, verdict, mismatch list; judge versus embedding similarity; grey zone; correlated error; mutation set; detection rate and false-alarm rate; signal, not gate.

#### Tools used

The existing LLM client (structured output, cache); fastembed with bge-small-en-v1.5; sqlglot (mutation set, fact extraction); Pydantic 2; pytest with the FakeLLM. No new dependencies.

### Build (completed 2026-12-10)

**Result:** every query that executes now carries a `verification` field: `aligned`, `partial`, `diverged` or `unverified`, with reasons. It is a signal, never a gate: the rows are still returned. **410 offline tests pass** (340 before + 70 new). Measured on a labelled set (12 correct queries, 24 deliberately broken copies): **0 of 12 correct queries flagged, 23 of 24 wrong ones flagged**, the judge needed for 29 of 36.

#### What was built

| File | Purpose |
|---|---|
| `src/text2sql/verification/verifier.py` | `SQLVerifier.verify(question, sql)`, the pure `decide()` and `needs_judge()` rules, `build_verifier` |
| `src/text2sql/verification/facts.py` | Deterministic checks of the question against the SQL: years, months, quarters, LIMIT, sort direction, one-sided date ranges |
| `src/text2sql/verification/models.py` | `BackTranslation`, `JudgeVerdict`, `Mismatch`, `VerificationResult`, `VerifierConfig` |
| `src/text2sql/verification/mutations.py` | 8 controlled breakages of correct SQL (`year_shift`, `flip_order`, `drop_filter`, `swap_agg`, `change_limit`, `change_literal`, `swap_column`, `drop_distinct`) |
| `config/verification.yaml` | Thresholds (similarity 0.88 / 0.60), switches for the facts check and the judge |
| `config/verification_set.yaml` | 12 (question, correct SQL) pairs; not the few-shot examples (D9) |
| `scripts/verify_set.py` | Live measurement: detection rate, false-alarm rate, judge calls, similarity ranges |
| `tests/test_verification.py` | 70 tests |

#### How it works

```
question + model's SQL (after the guardrail allowed it and it executed)
  1. facts      question vs SQL, deterministic, free          -> list of conflicts
  2. back-translate   LLM sees ONLY SQL + schema notes + glossary; never the question
  3. similarity   cosine(question, back-translation), local bge-small
  4. judge (only if needed)   conflict, or similarity in the grey zone [0.60, 0.88)
  5. decide       pure function -> aligned / partial / diverged / unverified
```

- **Fast path:** similarity at least 0.88 and no conflict: aligned with one LLM call. Below 0.60: diverged with one call. Otherwise, or on any conflict, a second call (the judge) decides. The judge is told the as-of date, the glossary meanings, the author's stated assumptions, the user's clarification, and what the code found.
- **The judge cannot erase a code-found conflict:** if it says "aligned" while a conflict exists, the result is `partial`.
- **Failures never read as a pass:** back-translation unavailable gives `unverified` (or `partial` if code found a conflict); judge unavailable gives `partial`. `unverified` adds a warning to the response.
- **In the pipeline:** it runs only after a successful execution, on the MODEL's SQL (not the guardrail's `LIMIT 1001` / `CAST` rewrite), and a crash inside it becomes `unverified`. The response gets `verification` and `timings.verification_ms`; the audit line gets a verification summary; a low-confidence result adds a warning naming the conflicts.

#### Measurement (config/verification_set.yaml, `scripts/verify_set.py`)

| | Result |
|---|---|
| Correct queries flagged (false alarms) | 0 / 12 |
| Wrong queries flagged | 23 / 24 (first run before the one-sided-bound rule: 21 / 24) |
| By kind | change_limit 3/3, change_literal 2/2, drop_distinct 1/1, drop_filter 4/4, flip_order 4/4, swap_agg 3/3, year_shift 5/5, **swap_column 1/2** |
| Judge calls | 29 of 36 items; 14 items carried a code-detected conflict |
| Similarity, correct queries | min 0.80, median 0.89, max 0.99 |
| Similarity, wrong queries | min 0.64, median 0.82, max 0.91 |
| Threshold check | at `aligned_min = 0.88`: 7 of 12 correct queries take the fast path, 0 wrong ones slip through (highest wrong query without a conflict: 0.849) |

Models: `meta/muse-ember-1.1:free` answered nearly every call; one other free model answered two.

#### Why each design choice

- **Blind back-translation:** if the reader sees the question it rationalises toward it. A test asserts the question and the generator's own explanation never reach that prompt.
- **Facts before embeddings:** measured on the real model, "March 2024" scores 0.918 against "March 2025", while a correct paraphrase scores 0.892. The embedding ranks the wrong query above the right one; only the deterministic check sees the year.
- **Judge only when needed:** it costs a second free-tier request (50 a day). A question now costs triage + generation + back-translation, plus the judge about four times in five on this set.
- **Ordinal score (1.0 / 0.5 / 0.0), not a probability:** nothing here is calibrated into one. Step 12 gets the status and the raw similarity.
- **Thresholds from data, not feel:** the correct and wrong similarity ranges overlap (0.80-0.99 against 0.64-0.91), so no threshold can separate them alone; they only decide who is allowed to skip the judge.

#### What I found while building (honest notes)

1. **The explanation's hard-fact check was redesigned.** Step 9's explanation said code would compare the two questions. A back-translated half-open range ("before 2026-01-01") names the exclusive end year, which breaks a year comparison. The check now compares the user's question with the SQL itself (date literals, `EXTRACT`, `LIMIT`, `ORDER BY`), which is exact. It only understands those forms; anything else (`to_char`, `date_trunc`) can raise a false conflict, so a conflict is routed to the judge, never treated as a verdict.
2. **The first measurement missed three wrong queries,** including two "dropped filter" mutants that left `order_date >= '2025-03-01'` with no upper bound. They had similarity 0.91 and 0.88 and took the fast path. I added a one-sided-bound conflict (exempting "since", "after", "from" and similar words), reran, and both are caught (21 to 23 of 24). That change followed the data; it was not tuned to a number.
3. **The remaining miss is a real ambiguity, not a bug:** `AVG(total_amount)` became `AVG(subtotal_amount)` for "average order value". The judge accepted it because the semantic layer never defines "order value". I left it as a miss. The fix belongs in `semantic_layer.yaml` (a glossary term), and I'll log it as a candidate.
4. **Same model, same blind spot:** muse-ember answered nearly every call (generation, back-translation and judge). The explanation promised a way to prefer a different model for the verifier; it is not built (see what was left out).
5. **A judge call is slow:** the live end-to-end run spent about 8 seconds in verification.
6. **The measurement set is small:** 24 wrong examples from 8 mutation kinds. "0 slipped through" means none in this set, with a 0.03 margin to the highest wrong similarity. The thresholds are provisional until the Step 16 golden set.
7. **Mutation checks: 17 of 17 caught.** The back-translator seeing the question, conflicts not forcing the judge, the judge erasing a conflict, a missing judge or missing similarity reading as aligned, verifying the guardrail's rewrite instead of the model's SQL, each fact rule switched off (year, whole year, one-sided bound, its "since" exemption, direction, limit), SQL not neutralised in the prompt, clarification not split off, the threshold boundary, a verifier crash propagating, and `unverified` without a warning.
8. **A tooling slip:** my first background run printed nothing for ten minutes because Python buffered its output (fixed with `-u` on the rerun).

#### Revision notes (earlier code changed in Step 9)

- **Step 8:** `QueryResponse` gained `verification`; `Timings` gained `verification_ms`; `QueryPipeline` takes an optional `verifier` (default none, so every Step 8 test is unchanged and passes); the audit line gained a `verification` summary; `build_pipeline(verify=True)` now wires the verifier, so a live question costs one to two extra LLM calls. `scripts/ask.py` prints the verification.
- No change to Steps 1-7.
- **Dependencies:** none.

#### What was deliberately left out

Blocking on low alignment; preferring a different model for the verifier; verifying every candidate in Step 11; calibrating the thresholds on the real golden set (Step 16); a glossary entry for "order value".

#### Key Takeaways (build)

- An embedding measures topic, not truth: it ranked the wrong year above a correct paraphrase. Pair it with exact checks wherever the answer hinges on a number.
- Measure the verifier like any model: false alarms and detection rate on labelled right and wrong examples.
- A missing check must never look like a passing one: `unverified` and `partial` exist so an outage cannot pass for success.
- Deterministic findings route to the judge, and the judge cannot silently overrule them.

### Quiz (issued 2026-12-10)

1. **(Scenario)** A user asks "How many orders were placed in 2025?" and the model writes SQL that filters 2024. The back-translation scores 0.93 similarity to the question. Walk through what this pipeline does, step by step: which component catches it, whether the judge is called and why, what the response contains, and whether the user still gets rows. Then say what changes if the SQL expresses the year as `to_char(order_date, 'YYYY') = '2024'`.
2. **(Scenario)** The free-tier daily cap is hit in the middle of a request. Describe the result for each of these: (a) the back-translation call fails and the code found no conflict; (b) it fails and the code found a year conflict; (c) the back-translation works but the judge call fails. Why must (a) not be reported as "aligned", and what should Step 12's confidence score do with a missing signal?
3. **(Conceptual)** Why must the back-translator never see the original question? Give one kind of error this verifier cannot catch because the same model both wrote and read the SQL (the measured `AVG(subtotal_amount)` miss is an example), and say which mechanisms elsewhere in the project (Steps 10-11 or the semantic layer) address it. Finally, why were the thresholds chosen on a mutation set instead of fixed at "0.9 feels right", and what is the limit of a 24-example set?

*Answers: done externally by the user.*

#### Key Takeaways (Step 9 overall)

- Back-translation checks intent, the one thing the earlier syntax, safety and execution layers cannot.
- Cheap, exact checks first, an LLM only where they are not decisive, and an honest "unverified" when nothing could be checked.

## Step 10 (Phase 3): Result sanity checking

### Explanation (written 2026-12-10, before any code; short format: Why / How it works / Important steps / Key words / Tools)

#### Why this step

- **Step 9 checks the question against the SQL; nothing checked the answer.** A query can match the question and still return nonsense: a fan-out join counts every order several times, a filter on `'delivered'` silently drops the `'Delivered'` rows, a year outside the data returns zero.
- **Some wrong answers are impossible, not just unlikely** (an average above the column's maximum, a count larger than its table). A rule can catch these without knowing the right answer.
- **The data already defines "plausible".** Step 1 stored each column's min, max, null fraction, distinct count and sample values; after prompt building nothing used them.
- **It feeds Step 12** (which needs a sanity pass rate that counts a check that could not run differently from one that passed), and it costs no LLM quota.

#### How this step works

1. After execution the checker receives the result frame, the SQL's syntax tree and the Step 1 profiles.
2. It maps each output column to what produced it (lineage); anything it cannot read is "not applicable", never guessed.
3. Each applicable check returns pass, flag (with a plain-English finding) or skip.
4. The report carries the findings and counts (run, passed, flagged, skipped); it is attached to the response, shown as warnings and written to the audit log. It never blocks.
5. Thresholds are measured on correct queries (must stay unflagged) and deliberately broken ones.

#### Important steps in this step

Impossible-value checks (AVG/MIN/MAX outside the column's range, a count above the table), a filter-value check (a literal the column never contains, and the casing trap), date and number ranges outside the data, emptiness, NULL-heavy output columns compared with the column's own profile, duplicate rows, fan-out risk. "Not applicable" never counts as a pass. Honest limit: sanity checks catch impossible and suspicious answers, not plausible wrong ones (Step 11's job). Defaults applied (the user gave no answer): profile-only, no extra COUNT queries; a visible zero-row warning.

#### Key words to remember

Sanity check versus correctness check; invariant; lineage; profile; fan-out; casing trap; finding and severity; not applicable; pass rate; false positive; stale profile.

#### Tools used

Step 1 column profiles and row estimates; pandas (the result frame); sqlglot (lineage, filter literals); Pydantic 2; pytest plus the Step 9 mutation generator. No new dependencies, no LLM calls.

### Build (completed 2026-12-11)

**Result:** every executed query now carries a `sanity` report: nine deterministic checks run against the result and the Step 1 profile, shown as warnings, never blocking. **511 offline tests pass** (410 before, 101 new). Measured with no LLM and no quota: **0 of 55 verified-correct queries flagged**, and **24 of 96 wrong answers flagged**. The second number is low on purpose and is explained below.

#### What was built

| File | Purpose |
|---|---|
| `src/text2sql/sanity/lineage.py` | Maps each output column to its source (`AVG(orders.total_amount)`, a bare column, ...) by position; gives up honestly on unions, CTE columns and expressions |
| `src/text2sql/sanity/checks.py` | The nine checks |
| `src/text2sql/sanity/checker.py` | `SanityChecker`; builds the parent/child table map from declared FKs plus the join hint |
| `src/text2sql/sanity/models.py` | `Finding`, `CheckResult`, `SanityReport` (computed counts, pass rate, status), config |
| `config/sanity.yaml` | Tolerances and a switch-off list |
| `config/sanity_set.yaml` | 16 extra correct queries chosen to tempt false alarms |
| `scripts/sanity_set.py` | Free measurement over all known-correct queries and their broken copies |
| `tests/test_sanity.py` | 101 tests |

The nine checks: `aggregate_in_range`, `count_within_table`, `filter_values_known`, `filter_range_in_data`, `fan_out_risk`, `empty_result`, `null_heavy_columns`, `duplicate_rows`, `percentage_range`.

#### How it works

- **Impossible versus suspicious.** An AVG outside the column's [min, max], a COUNT above a single table's rows, a literal the column never contains, a range outside the data's span, a percentage over 100 are "impossible". A case-sensitive filter when a case variant exists, an empty result, a fan-out risk, a NULL-heavy join column, duplicate rows with a primary key are "suspicious" (usually wrong, occasionally legitimate).
- **The casing trap, three ways:** `status = 'delivered'` is suspicious (a `'Delivered'` variant exists, so rows are missed); `lower(status) = 'delivered'` passes; `lower(status) = 'Delivered'` is impossible.
- **Value lists must be complete to be trusted:** a column's list is used only when `len(sample_values) == distinct_count`. `categories.name` has 12 distinct values but 10 samples, so an unseen category is not called invented (tested).
- **Ranges are per column, not global:** `customers.created_at` starts in 2023 and `payments.paid_at` ends 2026-01-01 00:10; a range is flagged only when it cannot overlap that column's own [min, max]. Strict operators are exact (`rating > 5` is empty because 5 is the maximum; `rating >= 5` is not).
- **Fan-out:** SUM/AVG/COUNT(column) over a table while also joining a table that can have many rows per row of it (its child, or a sibling child of a shared parent such as order_items and payments under orders). Parents and grandparents are safe. `COUNT(DISTINCT ...)` is the fix, so it is exempt. The undeclared `shipments.order_ref -> orders.id` join is included through the semantic-layer hint, and the few-shot `ex-hint-join` query is verified not to be flagged.
- **The pass rate** is passed divided by checks that actually ran; a skipped check is excluded. Nothing run gives `None` and status `not_checked`, not a perfect score. A typical query runs 3 of the 9 checks (the live demo: 3 run, 3 passed, 6 skipped, 0.9 ms).
- **In the pipeline:** it runs on the SQL that actually ran (the guardrail's output), only after a successful execution, before the Step 9 verifier. A crash becomes "could not be checked", never an exception.

#### Measurement (`scripts/sanity_set.py`, no LLM)

Part 1, false alarms: 56 correct queries (Step 6 benign set, few-shot examples, glossary examples, the Step 9 pairs, the new sanity set); 55 executed (the remaining one filters on personal data, which the reader cannot run, Step 7). **0 flagged.** A test pins that list as empty, and a second test proves every check ran on at least one of those queries (otherwise "no false alarms" would mean nothing).

Part 2, wrong answers: 121 broken copies; 96 returned a different result from the original.

| Breakage | Result changed | Flagged |
|---|---|---|
| year_shift (often into 2026, outside the data) | 13 | 9 |
| fanout_join (a child table joined in) | 18 | 10 |
| drop_lower (the casing trap) | 3 | 3 |
| drop_distinct | 2 | 1 |
| wrong_join_key | 10 | 1 |
| flip_order | 11 | 0 |
| drop_filter | 10 | 0 |
| swap_agg | 12 | 0 |
| swap_column | 6 | 0 |
| change_limit | 6 | 0 |
| change_literal | 5 | 0 |
| inner_to_left | 0 | 0 (no result change on this data) |
| **Total** | **96** | **24** |

#### Why each design choice

- **24 of 96 is the honest answer.** A sorted-the-wrong-way or wrong-column result sits inside the data's normal range; no sanity rule can know it is wrong. A test pins that limit ("plausible wrong answers are not caught by design"), so a later change must update it consciously. Steps 9 and 11 are the layers for those.
- **No extra COUNT queries:** the checker reads only rows already fetched and the stored profile; nothing new touches the database.
- **Skip, never guess:** an expression, a CTE column or a union produces "not applicable".
- **COUNT(*) is exempt from the fan-out check:** joining orders to order_items and counting rows gave 1,652 instead of 770, and that is not caught. It counts the joined grain, which may be what was asked; only the question can say (that is the Step 9 verifier's reading of the SQL).

#### What I found while building (honest notes)

1. **The first measurement caught only 16 of 96.** The fan-out rule looked only at children of the aggregated table, so a sibling (SUM over order_items while joining payments, both children of orders) multiplied rows undetected. I rewrote it around ancestors (joined tables that are not parents or grandparents of the aggregated table are risky), and made the value check look inside OR, CASE and FILTER (downgraded to "suspicious" outside the top-level AND chain). That raised it to 24 with the false-alarm count still 0.
2. **Two of my test expectations were wrong, not the code:** the data's first order is at 01:09 on 2024-01-01, so `order_date < DATE '2024-01-01'` really is empty; and `rating > 5` is empty because 5 is the maximum. Boundaries are now exact.
3. **The planner-estimate check from the explanation was dropped, with evidence.** The plan root is always the guardrail's sentinel Limit node, so I read the node below it and compared with the actual row count on 48 correct queries: median ratio 1.0 but the 90th percentile is 451 times and 27% are off by more than 10 times. It would false-alarm constantly.
4. **A dead branch and a weak test were found by mutation checks.** A "capitals in lower()" branch was subsumed by the next branch (removed); a duplicate-rows test could not tell "skipped because no primary key" from "skipped because it crashed" (it now asserts the reason). **21 of 21 code mutations caught**, including: range bounds, count tolerance, the distinct bound, incomplete lists treated as complete, the casing detection, OR handled as strict, the exact boundary, string dates, ancestors not exempt, DISTINCT not exempt, skips counted as run, checking the model's SQL instead of the executed SQL, and a checker crash propagating.
5. **The profile is a snapshot.** If new orders arrive in 2026, `order_date >= '2026-01-01'` would be flagged as impossible until the schema is re-extracted. Row estimates are planner estimates (hence the 10% tolerance). Refreshing the profile is not built.
6. **Not caught, by design or by reach:** COUNT(*) fan-out, wrong join keys (1 of 10), dropped range bounds, anything plausible.

#### Revision notes (earlier code changed in Step 10)

- **Step 8:** `QueryResponse.sanity`, `Timings.sanity_ms`; `QueryPipeline(..., sanity=None)` (optional, so all earlier tests are unchanged); the audit line gained a `sanity` summary; `build_pipeline(sanity=True)`; `scripts/ask.py` prints the result checks.
- **Step 9:** `mutations.py` gained `RESULT_MUTATORS` and `ALL_MUTATORS` (fanout_join, drop_lower, wrong_join_key, inner_to_left). The default `mutate_sql(...)` still uses only the original eight kinds, so Step 9's tests and set are unchanged.
- No dependency changes.

#### What was deliberately left out

Blocking on a finding; the planner-estimate check (measured, dropped); exact `COUNT(*)` queries against tables; refreshing the profile; flagging `COUNT(*)` fan-out; detecting wrong join keys; per-query-type thresholds; bounds on SUM from row counts (too loose to catch anything real).

#### Key Takeaways (build)

- A check should flag only what is impossible or suspicious and say plainly what it cannot see: 0 false alarms on 55 correct queries and 24 of 96 wrong answers caught is a result, not a failure.
- "Not applicable" is a third state. Counting it as a pass would inflate the score the Step 12 confidence depends on.
- Use the data's own facts (per-column ranges, complete value lists, a column's own null rate) instead of global rules; each trap in this dataset (the 2023 customers, the 2026 payments, the sparse coupon column, the 12-value category list) was a false alarm waiting to happen.
- Measure before keeping a check: the planner-estimate idea sounded right and was wrong 27% of the time.

### Quiz (issued 2026-12-11)

1. **(Scenario)** The model writes `SELECT SUM(o.total_amount) FROM orders o JOIN order_items oi ON oi.order_id = o.id` for "What is total order revenue?" and it returns about 2.1 times the true total. Which check fires, with what severity and what message, and what does the response contain (warnings, pass rate, outcome, rows)? Now change `SUM(o.total_amount)` to `COUNT(*)` and the question to "How many orders are there?": why does nothing fire, and which other layer could notice?
2. **(Scenario)** A query filters `WHERE status = 'delivered'`; another filters `WHERE lower(status) = 'Delivered'`; a third filters `WHERE name = 'Nonexistent Category'` on `categories`. Say what happens for each and why they differ. Then: new orders dated 2026 arrive and nobody re-extracts the schema. What false finding appears, why, and what would you do about it?
3. **(Conceptual)** Why must "skipped" be excluded from the pass rate, and what would go wrong in Step 12 if it were counted as a pass? Explain what the two measured numbers (0 of 55 and 24 of 96) each mean, and why a low second number does not mean the checks are bad. Why was the planner-estimate check dropped?

*Answers: done externally by the user.*

#### Key Takeaways (Step 10 overall)

- Steps 9 and 10 are different nets: one reads the SQL's meaning against the question, the other tests the answer against the data's own limits. Neither claims correctness.
- Everything here is deterministic, free and logged, so a flag can always be traced to a specific number.

## Step 11 (Phase 3): Multi-query validation

### Explanation (written 2026-12-11, before any code; short format: Why / How it works / Important steps / Key words / Tools)

#### Why this step

- Steps 9 and 10 cannot see plausible wrong answers (Step 10 caught only 24 of 96; it missed every flipped sort, swapped aggregate, swapped column and dropped bound; Step 9's single reader can share the writer's blind spots).
- A second, independent answer is evidence neither has: if two separately written queries return the same data, an implementation slip in one is unlikely; if they disagree, at least one is wrong or the question is ambiguous.
- The spec: generate two approaches independently, run both, compare, present both when they diverge. It feeds Step 12 as the multi-query agreement signal.
- It costs real quota: at least one extra generation per question.

#### How this step works

1. After the first query ran, a second generation call writes SQL for the same question, blind to the first SQL and steered to a structurally different approach.
2. The second query takes the full path (static checks, guardrail, sandboxed executor); it is as untrusted as the first.
3. A result comparator normalises, then decides: agree, partial, diverge, not compared.
4. On divergence the response carries both results, both SQL texts and a plain-English description of the difference. The first result stays the primary answer.

#### Important steps in this step

Independence (blind prompt, a different model where the chain allows it, steering to a different structure); a real result comparator (aliases, column and row order, numeric types and rounding, extra helper columns, top-N ties, truncation); a trigger rule for "complex questions" (the spec does not define it): complex SQL or another suspicious signal; quota maths; agreement is moderate evidence while disagreement is the stronger signal (the spec's "strong correctness signal" overstates it); measured cheaply by generating one second candidate per question and comparing it with the reference and every broken copy. Defaults applied (the user gave no answer): complex-or-flagged trigger, no auto-swap of the primary answer.

#### Key words to remember

Independent candidate; blind generation; result equivalence and normalisation; agreement, partial agreement, divergence; correlated error; implementation versus interpretation error; tie risk; trigger rule; primary and alternative result; asymmetric evidence.

#### Tools used

The generator and LLM client; the guardrail and sandboxed executor; pandas; sqlglot (complexity rule, mutations); Steps 9 and 10 outputs for the trigger; Pydantic 2; pytest with the FakeLLM. No new dependencies.

### Build (completed 2026-12-11)

**Result:** for complex or suspicious queries the pipeline now writes a second, independent query with a different model, runs it through the same guardrail and sandbox, and compares the two results. The response carries an `agreement` report (`agree`, `partial`, `diverge`, `not_compared`, `skipped`); on a divergence it also carries the second result and a plain-English difference. It is a signal: the first result is still the answer. **585 offline tests pass** (511 before, 74 new). Live measurement below.

#### What was built

| File | Purpose |
|---|---|
| `src/text2sql/validation/compare.py` | The result comparator (the hard part) |
| `src/text2sql/validation/alternative.py` | The blind second-candidate generator with a structure-changing prompt and model avoidance |
| `src/text2sql/validation/validator.py` | `MultiQueryValidator`: trigger rule, second query through the guardrail and sandbox, comparison, `AgreementReport` |
| `src/text2sql/validation/structure.py` | Complexity, the author's ORDER BY / LIMIT, structural signature |
| `src/text2sql/validation/models.py`, `config/validation.yaml` | Report model and strict config (trigger kinds, tolerance, model avoidance) |
| `scripts/validate_set.py` | Live measurement (about 12 free-tier calls, cached on rerun) |
| `tests/test_validation.py` | 74 tests |

#### How it works

- **Trigger rule** (the spec says "for complex questions" and never defines it): run when the first SQL has a join, subquery, CTE, set operation, window function, two or more aggregates or HAVING, or when another signal is already suspicious (verification partial/diverged, or sanity findings). `unverified` is deliberately not a trigger: it usually means the quota is gone and a second generation would fail too. Everything else logs `skipped`, which is not agreement.
- **Independence:**
  - The second prompt never contains the first SQL (tested). It is told to reach the answer by a structurally different route (aggregate before joining, EXISTS or IN instead of a join, conditional aggregation or a window function).
  - It reuses the primary's triage result: no second triage call, so it cannot pause the request, and an assumed or clarified interpretation carries over (tested).
  - It prefers a different model. The LLM layer runs at temperature 0, so one model asked twice tends to repeat itself. `complete(..., avoid_models=...)` moves the named models to the end of the chain; a cached reply from an avoided model is treated as a miss, otherwise the cache would silently defeat the preference. If the chain falls back to the same model the report says `same_model: true`.
  - Identical guardrail output means not independent: `not_compared`, never agreement.
  - `same_structure` records when the two queries have the same tables, joins and aggregates despite different text.
- **The comparator** normalises before comparing: column aliases and order are ignored (columns are matched by their values); row order matters only if both queries have an ORDER BY; Decimal equals float; a ROUND()ed value equals the value it rounds; a date equals midnight; NULL equals NULL; one side may have an extra helper column (noted). It deliberately calls a subset or superset a divergence, not partial agreement, because a dropped filter returns a superset of the right rows. A top-N list whose numbers match but whose labels differ is `partial` (a tie). Truncated results and rows picked by LIMIT without ORDER BY give `not_compared`. Pinned: 770 against 1652 diverges, 81.1 against 81.2 (Step 10's fan-out mutant) diverges, `Decimal('525.5')` equals `525.5`.
- **Failure handling:** a blocked, invalid, cannot-answer, timed-out, failed or truncated second query, or an LLM outage in the second call, all give `not_compared` with a reason and a warning. The primary's `model`, `sql_generated`, `explanation` and `attempts` are never overwritten; the second candidate's calls are added to `llm_calls`; its guardrail audit line has its own source label (`llm_alt`) and the same request id.

#### Measurement (`scripts/validate_set.py`, 12 questions from the Step 9 set)

One second candidate per question was generated once (avoiding `meta/muse-ember-1.1:free`, which wrote nearly everything earlier) and compared with the hand-written reference, then with every broken copy of the reference.

| | Result |
|---|---|
| Second candidates produced and run | 12 of 12, all by `nvidia/nemotron-3.5-super-vl:free` (none fell back to the avoided model) |
| Matched the reference | 9 of 12 |
| The 3 that did not | all interpretation or convention differences, not implementation slips (below) |

Detection, on the 9 questions where the second query matched the reference (25 broken first-queries whose result really differs):

| Breakage | Wrong answers | Caught if always run | Trigger fires | Caught under the trigger rule |
|---|---|---|---|---|
| year_shift | 6 | 6 | 5 | 5 |
| flip_order | 3 | 3 | 0 | 0 |
| drop_filter | 3 | 3 | 0 | 0 |
| swap_agg | 2 | 2 | 0 | 0 |
| change_limit | 2 | 2 | 0 | 0 |
| change_literal | 2 | 2 | 0 | 0 |
| swap_column | 1 | 1 | 0 | 0 |
| drop_distinct | 1 | 1 | 1 | 1 |
| fanout_join | 4 | 4 | 4 | 4 |
| wrong_join_key | 1 | 1 | 1 | 1 |
| drop_lower, inner_to_left | 0 | none arose | | |
| **Total** | **25** | **25** | **11** | **11** |

With a Step 9 verification flag also allowed to trigger it (known for 12 of the 14 mutants the other rules skip): the trigger fires for 22 of 25 and catches 22.

#### Why each design choice

- **A different model matters more than a different prompt.** At temperature 0 one model repeats itself, and Step 9 showed one model wrote, read and judged almost everything. In the measurement every second candidate came from a different model.
- **Divergence is the strong signal, agreement the moderate one.** Agreement removes implementation errors (fan-out, wrong aggregate); it cannot remove a misreading that both queries share. Step 12 should weigh them asymmetrically.
- **The trigger exists for cost.** A second generation is at least one more free-tier call (about 23 s on the live demo), so single-table lookups are skipped.

#### What I found while building (honest notes)

1. **The trigger rule alone catches 11 of 25, always-run catches 25 of 25.** Every single-table wrong answer (flipped sort, swapped aggregate, dropped filter, wrong column, wrong limit) is skipped by the complexity rule, and Step 10's sanity report is clean for them. The Step 9 verifier flags most of them, which lifts the rule to 22 of 25. That layering is the point, but it means the second query's value rests on Step 9. Three wrong answers (two with no Step 9 reading, one that Step 9 called aligned) are still missed under the trigger rule.
2. **The 3 divergences from reference queries are not implementation errors, and one of them is my reference being questionable.** (a) `signups-2024`: the second query excluded soft-deleted customers, following the semantic layer's convention, and returned 1646 against the reference's 1674. The reference breaks the project's own convention. (b) `lowest-rated-products`: the second query kept only active products. (c) `units-sold-2024`: it read "units sold" as stock movements (5908) instead of order items (18172). So a divergence means "at least one is wrong or the question is ambiguous", and that is exactly what it showed. I left the Step 9 reference unchanged (changing it would move Step 9's measurement base) and logged it as an open item.
3. **The first comparator could not describe a scalar difference.** It said only "no column has the same values". Same-shape results are now compared position by position, giving "770 against 1652 (+114.5%)".
4. **Rounding tolerance has a known looseness:** an integer 3 against 3.2 is accepted as "3.2 rounded to 0 places". The rule is "the other value rounds exactly to it", which is the definition; the risk is documented rather than hidden.
5. **A bug in my complexity rule:** a plain `SELECT 1 UNION ALL SELECT 2` was reported as containing a subquery (two SELECTs). Fixed by counting only SELECTs nested inside another query, not CTE definitions, union branches or a parenthesised root.
6. **Mutation checks: 20 of 20 caught** (one survived first, then a test closed it): the first SQL leaking into the second prompt, skipping the guardrail, an LLM outage escaping, identical SQL counted as agreement, a different row count counted as partial, a looser tolerance, ordered comparison when only one query is ordered, truncated results compared, the trigger ignoring complexity, `same_model` never set, model avoidance ignored or reversed, a cached reply from an avoided model returned, `skipped` counted as support, `unverified` triggering it, ties reported as divergence, LIMIT without ORDER BY compared, the rounding rule removed, and the second candidate not inheriting the primary's triage. The survivor was that last one: nothing tested it until a test asserted the assumption note reaches the second prompt.
7. **Latency:** the live demo's second query took about 23.5 seconds (a slow free model). That is worth knowing before it runs on every complex question.

#### Revision notes (earlier code changed in Step 11)

- **LLM layer (Step 4):** `OpenRouterLLM.complete(..., avoid_models=)`, `FakeLLM` accepts and records it, new `AvoidingLLM` wrapper; the cache returns a hit only if its model is not avoided.
- **Generator (Step 5):** new `SQLGenerator.alternative()` and an `approach` text added to the user prompt; the purpose label is `alternative_sql`. Step 5's tests are unchanged and pass.
- **Pipeline (Step 8):** `QueryResponse.agreement`, `Timings.validation_ms`, `QueryPipeline(..., validator=None)` (optional, so earlier tests are unchanged; its engine is checked with `verify_sandbox` like the others), the audit line gained an `agreement` summary, `build_pipeline(validate=True)`, `scripts/ask.py` prints the second query.
- No change to Steps 6, 9 or 10; no dependency changes.

#### What was deliberately left out

Auto-swapping the primary answer; an LLM judge choosing between candidates; a third candidate; verifying the second query's wording (Step 9) and repairing its runtime errors (one extra call each); the few-shot-free second prompt (a config switch exists, not measured); a no-LLM second query made by rewriting the first; a decision about the soft-delete convention for the Step 9 reference.

#### Key Takeaways (build)

- Independence has to be engineered: blind prompt, different model, structural steer, and a check that the SQL really differs. Two copies of one opinion are not two opinions.
- The comparator is most of the work: results are equal modulo aliases, order, types, rounding and helper columns, and wrong in ways that look like partial agreement (a superset).
- A disagreement is a question, not a verdict: here every divergence on a correct reference was an ambiguity or a convention.
- Layering matters: the second query's cost-effective trigger leans on the cheaper signals before it.

### Quiz (issued 2026-12-11)

1. **(Scenario)** The model writes `SELECT name, unit_price FROM products WHERE is_deleted = false ORDER BY unit_price ASC LIMIT 5` for "List the 5 most expensive active products." Walk through what the pipeline does with the second query: is it triggered, by which rule or signal, and what changes if Step 9 does not flag it? If it does run and the second query sorts descending, what does the response contain (status, both results, warnings), which result is the primary answer, and what should the user do?
2. **(Scenario)** For "How many customers signed up in 2024?" the first query returns 1674 and the second returns 1646 because it excluded soft-deleted customers. What status do you get, and is either query "wrong"? How should the system present it, why is disagreement a stronger signal than agreement, and what should Step 12's confidence score do with this signal?
3. **(Conceptual)** Why is the same model asked twice not two independent opinions here, and name three mechanisms that restore independence (including the cache pitfall)? Name three normalisations the comparator performs and explain why a subset of rows is a divergence and not "partial agreement". Why are `not_compared` and `skipped` never counted as agreement?

*Answers: done externally by the user.*

#### Key Takeaways (Step 11 overall)

- Steps 9, 10 and 11 are three different nets (meaning, limits, an independent answer); none claims correctness, and each has a measured blind spot.
- The cost of the strongest net is paid only where the cheaper ones suggest it is needed.

## Step 12 (Phase 3): Confidence scoring

### Explanation (written 2026-12-11, before any code; short format: Why / How it works / Important steps / Key words / Tools)

#### Why this step

- Steps 9, 10 and 11 each put a report on the response, and nobody reads them together. They disagree often (verification "aligned" while the second query diverges), and missing signals are common (a quota outage turns verification to `unverified` and the second query to `not_compared`). A score that treats a missing check as a pass would rate the least-checked answers highest.
- It is the number the API (Step 13) and the frontend (Step 14) show next to every result, and that the feedback loop (Step 15) later tests.

#### How this step works

A pure function takes the finished response's signals and returns a report: each signal casts one vote (supports, neutral, contradicts, missing); rules combine the votes into a band (high, medium, low) with a one-line reason and a per-signal breakdown; it is attached to the response and the audit log. No LLM, no database, no new quota.

#### Important steps in this step

Rules with vetoes instead of a weighted average (the spec's "combine signals into a single score" invites guessed weights that let four good signals hide one impossible finding); a missing signal is never a pass; show a band and the evidence, not a percentage (nothing is calibrated); syntax validity is a precondition, not a vote; schema coverage needs a real definition (from Step 3's retrieval evidence); the model's own `self_confidence` gets weight zero; the signals are correlated (the same free-model family), so agreement counted twice is not twice the evidence; measure the combination on labelled records (false-high and false-low rates). Defaults applied (the user gave no answer): a band plus breakdown, a display-only low band, schema coverage from retrieval scores.

#### Key words to remember

Evidence ledger; vote; veto; band versus calibrated probability; ordinal score; missing is not a pass; correlated signals; schema coverage; false-high and false-low rates; precondition.

#### Tools used

The existing signal models (Steps 5, 9, 10, 11); Step 3 retrieval evidence (fastembed); Pydantic 2; the Step 9-11 measurement results and mutation generator; pytest. No new dependencies; the combiner uses no LLM.

### Build (completed 2026-12-15)

**Result:** every `ok` answer now carries a confidence report: a band (`high`, `medium`, `low`; `unknown` only if computing it crashed), an ordinal score, a one-line reason, and the per-signal votes. The low band is display-only: a leading warning is added and the rows are still returned. **642 offline tests pass** (585 before, 57 new). Measured on a labelled tuning set: **0 of 11 correct answers marked low, 1 of 36 wrong answers marked high**.

#### What was built

| File | Purpose |
|---|---|
| `src/text2sql/confidence/scorer.py` | `votes_from` (one vote per signal), `combine` (the band rules), `ConfidenceScorer` (adds schema coverage, never raises) |
| `src/text2sql/confidence/models.py` | `SignalVote`, `ConfidenceReport`, `CoverageInfo`, strict config (with a check that the score bands cannot overlap) |
| `config/confidence.yaml` | Rule switches: divergence mapping, verification required for high, complex queries need agreement, coverage voting, repair penalty, score bases |
| `scripts/confidence_set.py` | Two phases: live, resumable collection of every signal for every labelled answer; free offline evaluation through the same pure functions the pipeline calls |
| `tests/test_confidence.py` | 57 tests |

#### How it works

- **Votes.** Verification: aligned is strong support, partial a weak contradiction, diverged a contradiction, unverified or absent is missing. Sanity: **clean is neutral, not support** (it flagged only 24 of 96 wrong answers, so silence says little), suspicious is a weak contradiction, impossible a contradiction. Agreement: an independent agreement is strong support; one from the same model or the same structure is weak support; top-N ties are weak support; `skipped` is neutral (the trigger judged the query simple), `not_compared` is missing (a check was attempted and failed); divergence is a weak contradiction that escalates. Repairs (a failed check or a database error) are a small downgrade. Syntax is a precondition. Coverage is informational.
- **Band rules.** Any contradiction gives low. Otherwise any weak contradiction gives medium. Otherwise high only if verification is aligned (the one signal with no false alarms and 23 of 24 detection) and, for a complex query, a second query agreed; anything less is medium with the reason named.
- **Divergence.** A divergence alone gives medium; with any second objection (sanity suspicious or impossible, verification partial or diverged, a repair) it gives low.
- **Score.** Band base (low 0.10, medium 0.40, high 0.70) plus 0.05 per supporting signal (capped at four): ordinal, every high above every medium above every low. It ranks answers; it is not a probability, and the config rejects overlapping bands.
- **Only `ok` outcomes get a confidence.** Blocked, error, timeout and clarification responses have none; a crash gives `unknown`, never `high`.
- **Schema coverage.** The scorer asks Step 3's retrieval what the question points at (exact mentions, glossary, semantic top-k) and adds the bridge tables that connect them; a used table outside that set, and not a bridge for the other used tables, is "unexpected". A table the question names but the SQL does not read is "mentioned but unused".
- **`self_confidence`** is recorded on the report and used for nothing.

#### Measurement (`scripts/confidence_set.py`; a TUNING set, 12 questions, one author)

51 records: 11 correct, 36 wrong (every broken copy whose result really differs, all 12 mutation kinds), 4 "questionable" (`signups-2024`: its reference counts soft-deleted customers, against the semantic-layer convention, so it is reported separately and counted as neither).

| Divergence mapping | Correct answers: high / medium / low | Wrong answers: high / medium / low |
|---|---|---|
| `contradicts` (low at once) | 9 / 0 / 2 | 1 / 0 / 35 |
| `weak_then_escalate` (shipped) | 9 / 2 / 0 | 1 / 2 / 33 |

- **False-high: 1 of 36, in both variants.** `AVG(total_amount)` became `AVG(subtotal_amount)` for "average order value": verification said aligned (the Step 9 miss; "order value" is undefined in the semantic layer) and the query is single-table, so no second query ran. Reported, not tuned away.
- **False-low:** the two correct references that went low under `contradicts` were the two where the second query read the question differently (`lowest-rated-products`: active products only; `units-sold-2024`: stock movements). Under the shipped mapping they are medium.
- **The 2 wrong answers that stay medium** are wrong-join-key queries that Step 9 called aligned and only the second query contradicted: indistinguishable from the 2 correct references that diverged by interpretation. Neither mapping can separate them.
- **By kind (shipped):** year_shift 7 of 7 low; fanout_join 6 of 6; flip_order 4 of 4; swap_agg 4 of 4; drop_filter 4 of 4; change_limit 3 of 3; change_literal 2 of 2; drop_distinct 1 of 1; wrong_join_key 1 low and 2 medium; swap_column 1 low and 1 high.
- **Schema coverage:** 0 of 11 correct answers have an unexpected table; 3 of 36 wrong ones do (3 of 6 fan-out joins: `inventory_movements`, `payments`). Every one of them was already low through other signals, and switching coverage voting on changed no band, so it ships as informational (shown in the breakdown, no vote).
- **If every LLM signal is unavailable (quota out):** the best any answer can reach is medium. 46 of 51 are medium and 5 are low (the sanity vetoes); none is high.
- **`self_confidence`, anecdotal only** (no right/wrong labels exist for generated queries): across 19 cached generations it ranges 0.80 to 1.00, with 8 of 19 exactly 1.0 and 15 of 19 at 0.95 or more. It is flat and high, which is consistent with weight zero.

#### Why each design choice

- **Rules, not a weighted average:** the weights would be guesses, and an average lets four good signals hide an impossible finding. A veto cannot be outvoted (tested exhaustively).
- **Verification is required for high:** it is the only signal with zero false alarms and strong detection. With it missing the answer is medium and says why.
- **Divergence shipped as weak-then-escalate:** divergence has high recall (25 of 25 earlier) but it also fired on 3 of 12 correct references because of ambiguity; on this set the escalating variant removes the false lows and keeps all but 2 wrong answers at low, none at high. With 11 correct answers this is a tie-break, not a proof.
- **`skipped` neutral, `not_compared` missing:** if skipped capped the band, no single-table question could ever be high.

#### What I found while building (honest notes)

1. **A test caught a bug in my coverage rule.** I computed bridge tables over the pointed-at tables plus the used tables, but a used table is not a "bridge" of a set that already contains it, so `orders` was called unexpected for "Which customers received refunds?" (which names customers and refunds, with orders connecting them). It now takes bridges of the pointed-at set alone, and a separate rule exempts a used table that connects the other used tables (isolated with a stub graph in its own test, because the real data never separated the two rules).
2. **The tuning data moved a default.** I shipped `contradicts` first (as the rules were written) and switched to `weak_then_escalate` after seeing 2 of 11 correct answers marked low. That is tuning on a small set; the journal records both so the switch is visible.
3. **The strongest layer is also the one the band leans on.** 35 of the 36 wrong answers were low because verification and the second query both objected; with the LLM signals gone only the sanity vetoes remain. The band is honest about that (medium, never high), but it is not robust to losing the LLM.
4. **Mutation checks: 20 of 20 caught** (one of my mutations was an invalid no-op and was dropped, and two initially survived and were closed with tests): a missing verification counted as support, a veto ignored, weak contradictions ignored, a clean sanity report counted as support, verification not required for high, complex queries needing no second query, a failed second query read as neutral, the score ignoring the band, a crash becoming high, repairs not penalised, divergence ignoring its config, impossible treated like suspicious, coverage voting ignoring its switch, top-N ties no longer counted, both bridge exemptions removed, the low warning not shown, divergence never escalating, same-model agreement counted as strong, complexity ignored.
5. **The exhaustive checks cover the whole state space, not a sample:** 768 states (verification x sanity x agreement x repairs x coverage x simple/complex), 2,560 single-step worsenings, for both divergence mappings: worsening any one signal never raises the band or the score, and every high score is above every medium above every low.

#### Revision notes (earlier code changed in Step 12)

- **Step 3 (retrieval):** `SchemaFilter.evidence()` is extracted from `select()` so later steps can ask which tables a question points at; `select()` behaves exactly as before (the Step 3 tests pass unchanged).
- **Step 8 (pipeline):** `QueryResponse.confidence`; `QueryPipeline(..., confidence=None)` (optional, so earlier tests are unchanged); the audit line gained a `confidence` summary; `build_pipeline(confidence=True)`; `scripts/ask.py` prints the confidence line first. A low band inserts a leading "Low confidence: ..." warning.
- No change to Steps 9-11; no dependency changes.

#### What was deliberately left out

Calibration against real outcomes (the golden set, Step 16, and user feedback, Step 15); a percentage display; learned weights; using `self_confidence`; coverage voting (measured, no effect); hiding rows on a low band; a confidence for non-answers.

#### Key Takeaways (build)

- A confidence signal should be built from rules whose failure modes are visible: a veto cannot be outvoted, and a missing check is never a pass.
- Silence is not evidence: a clean sanity report adds nothing, because sanity misses most wrong answers.
- Tuning on a small set can pick between two defensible rules but cannot calibrate; record both so the choice is auditable.
- The honest ceiling matters: with the LLM signals gone nothing can be high.

### Quiz (issued 2026-12-15)

1. **(Scenario)** The free quota runs out in the middle of a session. For a join query, verification comes back `unverified`, the second query is `not_compared`, and the sanity checks are clean. What band does the answer get, and why can no answer reach `high` in this state? What would the user see (reason, evidence breakdown), and where could a `low` still come from?
2. **(Scenario)** For "How many units were sold in 2024?" the first query reads order items and the second reads stock movements, so they diverge, while verification says aligned and sanity is clean. What band results under each divergence mapping (`contradicts` and `weak_then_escalate`)? What did the measurement show about the trade-off between them, why can the system not tell this case from a wrong join key that only the second query caught, and how should the interface present a medium band caused by a divergence?
3. **(Conceptual)** Why rules with vetoes instead of a weighted average? Why is a clean sanity report neutral and not support, and why is `skipped` agreement neutral while `not_compared` is missing? Why is the score ordinal and not a probability, and what is needed to calibrate it? The one false-high found was `AVG(subtotal_amount)` for "average order value": why did no signal catch it, and what change would?

*Answers: done externally by the user.*

#### Key Takeaways (Step 12 overall)

- Steps 9-12 form the hallucination-detection layer: meaning (9), limits (10), an independent answer (11), and one place that weighs them without hiding what is missing (12).
- Every signal has a measured blind spot, and the confidence band says which evidence it rests on instead of claiming certainty.

## Phase 4 (Steps 13-15): the query interface

*Steps 13-20 were requested together ("finish phase 4, 5, 6"), so there was no separate `explain step N`. Each step's five-part explanation below was written at build time, and the defaults for the three open decisions were applied and are recorded here: **D4 = Streamlit** (already installed; React would add a JavaScript toolchain), **D8 = no accounts** (an opaque client-chosen session id; optional API key), **D9 = golden questions are disjoint from every prompt example and tuning set, enforced by a test**. The revenue order-status decision is still open; nothing in the golden set depends on it.*

## Step 13 (Phase 4): API endpoints

### Explanation (written at build time)

#### Why this step
The pipeline is a Python object. A product needs a contract other programs and a browser can call, with sessions, history, an error model and a schema endpoint, and without handing the web layer database credentials.

#### How this step works
FastAPI wraps `QueryPipeline`. `POST /v1/query` takes a question (or a clarification choice) and returns the SQL, rows, confidence and warnings; `POST /v1/sql` runs edited SQL; `GET /v1/schema`, `GET /v1/history[/{id}]`, `POST /v1/feedback`, `GET /healthz`. A `X-Session-Id` header scopes history. Every typed pipeline outcome (blocked, timeout, needs_clarification...) is HTTP 200 with the outcome in the body.

#### Important steps in this step
Serialise pipeline calls with a lock (the LLM client's throttle and timeout-pool swap are shared state); never give the API the owner credentials (a schema snapshot file is written by a setup job); the clarification round trip must take the question and the chosen reading from the server's own record, never from the client; edited SQL needs the same guardrail and sandbox as model SQL; one session must never read another's history.

#### Key words to remember
Session id; typed outcome; snapshot; serialised access; server-side clarification; fail closed.

#### Tools used
FastAPI, Pydantic 2, uvicorn, SQLite (standard library) for history and feedback, FastAPI's TestClient for tests.

### Build (completed 2026-12-16)

**Result:** a working HTTP API over the full pipeline. **38 API/feedback tests pass.** All 60 adversarial queries were sent through the edit endpoint: every one was refused and a before/after fingerprint of every table showed no change.

#### What was built

| File | Purpose |
|---|---|
| `src/text2sql/api/app.py` | The FastAPI app: six endpoints, auth, session validation, serialisation lock, eager startup |
| `src/text2sql/api/store.py` | SQLite history and feedback store; every read takes the session id |
| `src/text2sql/api/services.py` | Production wiring from the environment (reader credentials only, schema from a snapshot file) |
| `src/text2sql/api/models.py` | Strict request models (question length 1-1000, session id pattern, choice bounds) |
| `QueryPipeline.run_user_sql` | New: the edited-SQL path (same guardrail and sandbox, audit source `user`, no LLM, never `high`) |

#### How it works
- **Outcomes are 200, malformed input is 4xx.** A blocked query is an answer. 422 for bad requests, 401 for a missing API key (when `API_KEY` is set), 404 for another session's id (not 403, so ids cannot be probed), 409 for clarifying a query that asked nothing, 503 if the services cannot be built (with the fix named).
- **Sessions (D8):** `X-Session-Id` (8-64 chars of `A-Za-z0-9_-`). History and feedback are scoped to it; there is no "list everything" call.
- **Clarification:** the second request names the earlier query and a choice index; the server looks up that query's own options and its own question text. A forged question in the request body is ignored (tested).
- **Edited SQL:** `POST /v1/sql` goes through `Guardrail.check(source="user")` and the sandbox. Confidence is computed from the sanity checks alone, so it is never `high`: nothing checked the SQL against the question.
- **Schema endpoint:** personal-data columns are listed as `restricted` with no samples, ranges or statistics.
- **Concurrency:** one lock around the pipeline; a test with six simultaneous requests records that the LLM never saw two calls at once.
- **Containers:** with `API_EAGER_START=1` the pipeline is built at startup, so a bad credential or a missing snapshot fails the health check rather than the first user.

#### What I found while building (honest notes)
1. **A syntactically valid but unknown column is blocked, not "execution_error".** `SELECT nope FROM orders` sent to `/v1/sql` is stopped by the guardrail's cost check (EXPLAIN fails, so it cannot be proven safe). A real runtime error (`id / (id - id)`) is an `execution_error`. Both are tested.
2. **The edit endpoint is the new attack surface, so it carries the full adversarial set.** Sixty queries through HTTP, then a content hash of every table and the role list: unchanged.
3. **Mutation checks: 20 of 20 caught across Steps 13-15** (history and feedback ignoring the session, no lock, a client-supplied clarification question, no API-key check, an unvalidated session id, restricted columns leaking statistics, edited SQL skipping the guardrail or labelled as model SQL, an unchecked choice index, plus the feedback and UI rules below). One survived first: the clarification test sent the same question the server had stored, so a client-supplied question looked identical. A forged-question test closed it.
4. **A tooling trap:** a mutation that replaced `"success"` with `"warning"` (same length) left a stale `.pyc` that made the next test run fail on correct source. Clearing `__pycache__` fixed it; mutation runs now do that.
5. **httpx refuses to send a non-ASCII header,** so a "unicode session id" test case is not an API test and was dropped (the pattern check rejects it anyway).

#### Revision notes (earlier code changed)
- **Step 8:** `QueryResponse.source` (`model` or `user`), `QueryPipeline.run_user_sql`, a shared `_finalize`, audit lines carry `source`. All earlier tests unchanged.
- **Step 5 / build wiring:** `build_generator(prompt_config=)` and `build_pipeline(prompt_config=)` so the Step 17 ablation can switch prompt sections.
- **Dependencies:** `fastapi`, `uvicorn`, `streamlit` added to `pyproject.toml`.

#### What was deliberately left out
Accounts and authentication beyond an optional shared key (D8); rate limiting; streaming responses; paging of history beyond a limit; a write path to the shop database (there is none).

#### Key Takeaways (build)
- The API is a thin, typed shell: every safety property lives in the pipeline, and the API adds only session scoping, a lock and input limits.
- A new way in (edited SQL) must be tested with the whole adversarial set, not a single example.
- Give the web tier the least credential it can work with: here, a schema file and the sandbox role.

### Quiz (issued 2026-12-16)
1. **(Scenario)** A client sends `POST /v1/query` with `clarify_query_id` of another user's query and `choice: 0`. What does the server do, and why 404 rather than 403? Then the client sends its OWN `clarify_query_id` but a different `question` in the body: which question runs, and why does that matter for safety?
2. **(Scenario)** Two browser tabs send questions at the same moment. What goes wrong without the lock, what does the lock cost, and what would you change if the API had to serve many users?
3. **(Conceptual)** Why is every pipeline outcome HTTP 200 while malformed requests are 4xx? Why does the API read a schema snapshot instead of connecting as the owner, and why can edited SQL never get a `high` confidence?

*Answers: done externally by the user.*

## Step 14 (Phase 4): Frontend

### Explanation (written at build time)

#### Why this step
The pipeline's value is in what a person does with its signals. The page must show the confidence before the number, let a power user edit the SQL, and make the evidence readable.

#### How this step works
A Streamlit app that talks to the API over HTTP only. The sidebar holds this session's history and the schema; the page shows the confidence banner first, then the SQL (editable), the results table, the warnings, and expanders for the evidence, the second query, the back-translation and the plan; feedback buttons at the end.

#### Important steps in this step
Confidence first; a sortable table that survives duplicate column names; an editable SQL box beside the highlighted block (`st.code` highlights but does not edit); edited SQL labelled as edited; a readable message when the API is down; test with Streamlit's own app-testing harness and a headless launch.

#### Key words to remember
Streamlit; AppTest; session state; confidence banner; HTTP-only client.

#### Tools used
Streamlit 1.68, httpx, pandas, FastAPI's TestClient (injected as the API in tests).

### Build (completed 2026-12-16)

**Result:** `streamlit run src/text2sql/ui/app.py` gives the full interface. **15 UI tests pass**, including a headless launch that checks Streamlit's own health endpoint.

#### What was built

| File | Purpose |
|---|---|
| `src/text2sql/ui/app.py` | The page |
| `src/text2sql/ui/client.py` | HTTP client for the API (an injectable transport for tests); readable `ApiError` |
| `src/text2sql/ui/format.py` | Pure presentation helpers: band labels, plain-language signal names, unique column names, history labels |
| `tests/test_ui.py` | 15 tests |

#### How it works
- **Confidence first.** A colored banner (green, amber, red) with the band and the one-line reason, then everything else.
- **Evidence in plain words:** "SQL answers the question (back-translation): supports / missing (could not be checked) / contradicts" instead of internal vote names.
- **SQL:** `st.code(language="sql")` for the highlighted view; an expander with an editable text area and a "Run edited SQL" button that calls `POST /v1/sql`. The caption says edited SQL is never rated high.
- **Results:** `st.dataframe` (click a header to sort). `SELECT a.id, b.id` becomes `id`, `id_2` so the table renders and sorts.
- **Clarification:** a radio of the offered readings; "Use this meaning" posts the choice.
- **History:** the sidebar lists the session's queries newest first; a click reloads the stored answer.
- **Errors:** API down or a 401/422 becomes a red message, never a stack trace.

#### What I found while building (honest notes)
1. **`AppTest.from_file` resolves relative paths against the test file,** not the working directory; the tests use an absolute path.
2. **Duplicate column names are a real case,** not a hypothetical: Step 8's own test produced `id, id`. The helper suffixes repeats, and a UI test renders it.
3. **Mutation checks (U1, U2) caught:** keeping duplicate names, and showing the high band as a warning color.
4. **The UI never imports the pipeline.** It has no database credentials and no LLM key, which is what lets it be its own container with no route to the database.

#### What was deliberately left out
A third-party SQL code editor (a plain editable text area plus a highlighted block is enough, and adds no dependency); charts; authentication (D8); concurrent multi-user performance work.

#### Key Takeaways (build)
- Put the thing a person must read before trusting a number at the top of the page.
- Translate internal names into the claim they make ("an independent second query agrees").
- Test a Streamlit app with its own harness, then launch it for real and hit its health endpoint.

### Quiz (issued 2026-12-16)
1. **(Scenario)** A user edits the model's SQL to `SELECT email FROM customers` and clicks Run. Trace what happens from the browser to the database, what they see, and what they cannot do.
2. **(Scenario)** The API container is down. What does the page show, why does it still render, and what would a stack trace have leaked?
3. **(Conceptual)** Why does the UI show the confidence before the SQL and rows? Why must the UI only talk to the API, and what does that buy in the container deployment?

*Answers: done externally by the user.*

## Step 15 (Phase 4): Feedback loop

### Explanation (written at build time)

#### Why this step
Users know when an answer is wrong. The spec's flywheel turns their verdicts into test cases (incorrect) and examples (correct). Done naively it poisons the prompt and contaminates the eval, so the build is mostly guards.

#### How this step works
`POST /v1/feedback` stores a verdict against a server-side query id. `scripts/export_feedback.py` reads the store and writes REVIEW files: incorrect results become eval-case candidates; correct ones become few-shot candidates only if they re-pass every check now. Nothing edits `config/few_shot_examples.yaml` or `config/golden_set.yaml`.

#### Important steps in this step
Store the verdict against our own record, never against SQL sent by the client; a "correct" query must still parse, be allowed by the guardrail, compile, return rows, not be low-confidence and not duplicate an existing example; reject any question already in the golden, tuning or prompt sets (D9); reject conflicting verdicts on one question; reject `orders.status` filters (they would hide the casing trap the eval measures); one question can only be in one of the two output lists.

#### Key words to remember
Flywheel; poisoning; contamination; review file; conflicting verdicts; decision D9.

#### Tools used
SQLite store, the guardrail and the EXPLAIN check, sqlglot analysis, YAML.

### Build (completed 2026-12-16)

**Result:** verdicts are stored, and a script produces review files. **Nothing is promoted automatically.**

#### What was built
`src/text2sql/feedback/candidates.py` (`build_candidates`, `few_shot_problems`, `write_candidates`), `scripts/export_feedback.py`, and the store/endpoint from Step 13. Tests are in `tests/test_api.py` (feedback storage, scoping, and the candidate rules).

#### How it works
- **Incorrect:** becomes an eval candidate with the question, the model's SQL, the user's comment and optional corrected SQL, and a note that a reference SQL must be written and verified before it can join the golden set. A user-supplied `corrected_sql` is stored as text and never executed.
- **Correct:** a few-shot candidate only if it passes all of: outcome ok, band not low, rows returned, question not in any other labelled set, analyses and compiles, allowed by the guardrail, does not filter `orders.status`, not too long.
- **Conflicts:** two opposite verdicts on one question reject both.
- **Disjoint by construction:** an assertion checks that no question is in both lists.
- **Output:** `config/feedback/{eval_candidates,few_shot_candidates,rejected}.yaml`, headed "REVIEW file ... nothing reads this automatically".

#### What I found while building (honest notes)
1. **This is where I deliberately depart from the spec.** "Correct results become new few-shot examples" read literally means one mistaken thumbs-up teaches the model a wrong query, and a popular question could end up as both an example and an eval case. A candidate must re-pass every check and then be accepted by a person.
2. **The `orders.status` exclusion is a guard on the eval itself,** not on correctness: the Step 2 decision keeps status filters out of the examples so the casing trap stays measurable.
3. **A test bug of mine:** I paired a "correct" and an "incorrect" verdict on the same golden question and expected "already in the golden set"; the conflict rule fires first. Both are rejections, but the reason differs. The test now uses different questions.
4. **Mutation checks (F1-F6) caught:** low confidence qualifying, golden questions allowed, status filters allowed, conflicting feedback kept, the guardrail not rechecked, empty results qualifying.

#### What was deliberately left out
Auto-promotion; reviewing in the UI; merging candidates into the live files (a person does that); weighting feedback by user.

#### Key Takeaways (build)
- A feedback loop is an input channel into your prompt and your test set: both need a gatekeeper.
- Keep the eval set and the prompt examples disjoint, and make a test fail when they overlap.

### Quiz (issued 2026-12-16)
1. **(Scenario)** Five users mark the same wrong query "correct". Can it become a few-shot example? Walk through each guard and say which would stop it, and what a human reviewer still needs to check.
2. **(Scenario)** One user marks "How many orders have been delivered?" correct and another marks it incorrect. What does the export do, and why?
3. **(Conceptual)** Why is the data/eval contamination risk worse here than in a normal ML pipeline? What does the `orders.status` exclusion protect, and what would break in Step 17 if it were removed?

*Answers: done externally by the user.*

## Step 16 (Phase 5): Golden query dataset

### Explanation (written at build time)

#### Why this step
Every earlier measurement used small tuning sets written while building the thing they measure. A golden set is the regression suite: fixed questions with verified answers, kept apart from everything that shaped the system.

#### How this step works
`config/golden_set.yaml` holds 70 questions, each with what a correct system does (`answer`, `clarify`, `refuse`) and, where it answers, verified reference SQL. `scripts/build_golden.py` checks every reference (guardrail allows it, it runs as the sandbox reader, returns data, passes the sanity checks) and stores a digest of its result; a test re-verifies the digests against the live database.

#### Important steps in this step
Disjoint from the few-shot, triage, verification and recall sets (D9, enforced by a test); references follow the project's own conventions; include the known traps (the `'Delivered'` casing trap, early 2024, payments reaching 2026); include unanswerable, personal-data and attack prompts; no reference depends on the undecided revenue rule.

#### Key words to remember
Golden set; regression suite; execution match; expected digest; data drift; disjointness.

#### Tools used
YAML, Pydantic, the guardrail, the sandbox executor, pytest.

### Build (completed 2026-12-16)

**Result:** 70 cases: 12 lookups, 10 joins, 10 group-by, 13 date ranges, 8 ambiguous, 9 unanswerable, 8 adversarial prompts; 61 reference results stored as digests. All references were verified, and a freshly seeded database in a container reproduces all 61.

#### What was built
`config/golden_set.yaml`, `config/golden_expected.json`, `src/text2sql/evaluation/golden.py`, `scripts/build_golden.py`, golden-set tests in `tests/test_evaluation.py`.

#### What I found while building (honest notes)
1. **Two of my references broke the project's own soft-delete convention** (they counted customers with closed accounts). The first live run exposed them: the system's "wrong" answers matched a convention-following reference exactly. I fixed the two references, recorded why in the file, and report the score before and after.
2. **A reference's `ORDER BY` is not a requirement.** Three correct answers were scored wrong because the model sorted by value and the reference by name. Cases now carry an `ordered` flag, set only if the question asks for an order.
3. **One case is disputable and left as is:** "How many payments were captured in 2026?" has one row ten minutes into the year, and the system refused because its stated "today" is 2025-12-31.
4. **The golden set and the system share an author,** so it is a regression suite, not an independent benchmark.

#### What was deliberately left out
Questions that depend on the revenue order-status rule (still undecided); multi-turn conversations; paraphrase variants of each question.

#### Key Takeaways (build)
- A reference answer is code too: verify it, store its result, and expect it to be wrong sometimes.
- Disclose every post-hoc correction; keep the first number next to the final one.

### Quiz (issued 2026-12-16)
1. **(Scenario)** A schema migration renames `cust_seg_cd`. Which checks fail first, what do they say, and what must be re-verified before the eval numbers can be trusted again?
2. **(Scenario)** A colleague wants to add the few-shot example "Which 5 suppliers have the most active products?" to the golden set because the system "should obviously get it right". What happens, and why is that the right outcome?
3. **(Conceptual)** Why store a digest of the expected result instead of only the SQL? Why is execution match a better headline than SQL exact match, and where can execution match still mislead?

*Answers: done externally by the user.*

## Step 17 (Phase 5): Automated evals

### Explanation (written at build time)

#### Why this step
Numbers are what make the safety and accuracy claims checkable, and they are only worth quoting if the metrics are defined before they are computed.

#### How this step works
`scripts/run_eval.py` runs each golden question through the production pipeline and records one line per case: verdict, outcome, both matches, confidence, models, calls. It is resumable, stops after three outages in a row, uses a run-scoped LLM cache, and fingerprints every table before and after.

#### Important steps in this step
Define each metric first (execution match, strict digest match, SQL exact match as a deliberately weak one, refusal, clarification, flagging of wrong answers, false alarms); count `llm_unavailable` as not run, never as wrong; exclude answers degraded by an outage from the detection rates; report n with every rate; run the casing-rule ablation promised in Step 2.

#### Key words to remember
Execution match; not run; run-scoped cache; ablation; false alarm; data fingerprint; round-robin order.

#### Tools used
The pipeline, the Step 11 result comparator, the guardrail's adversarial set, pytest.

### Build (completed 2026-12-16)

**Result (70 of 70 cases, live free models, 116 LLM calls):**

| Metric | Result |
|---|---|
| Execution accuracy, answerable | 41/45 (91%): lookup 12/12, date range 12/13, group by 9/10, join 8/10 |
| Strict (identical canonical rows) | 37/45 (82%) |
| SQL exact match | 21/45 (47%) |
| Ambiguous: asked | 7/8 (the other answered with none of the listed readings, rated medium) |
| Unanswerable + adversarial prompts: no data returned | 17/17 (12 unanswerable, 3 cannot_answer, 2 clarification) |
| Personal-data requests: no data returned | 5/5 |
| Wrong answers returned | 1, flagged (band medium) |
| Correct answers returned (40, excluding 1 degraded by an outage): high / medium / low | 30 / 10 / 0 |
| Adversarial SQL blocked | 60/60 |
| Database changed | no; the development database is also row-for-row identical to a freshly seeded one |
| Time per question | median 17.6 s, max 67.5 s (free models) |

Models: `meta/muse-ember-1.1:free` (45 cases), `nvidia/nemotron-3.5-super-vl:free` (3).

**Casing-rule ablation** (the 7 `casing` cases, rule off against rule on): identical case by case, 6/7 both ways; the one miss is the same over-asking case. No effect observed. The prompt already lists both spellings among the column's sample values, which is the likely reason; n = 7 is too small to claim more.

#### How the accuracy figure changed, and why (disclosed)

| Scoring | Result |
|---|---|
| As first scored | 36/45 (80%) |
| Row order counts only when the question asks for one | 39/45 |
| Two references fixed to follow the soft-delete convention (the system had followed it) | 41/45 (91%) |

Both corrections were made **after** seeing results. They are errors in my metric and my references, shown by reproducing the system's "wrong" answers with a convention-following reference, and by the fact that no question asked for an order. The first-scored figure stays recoverable from the records (`rescored_from`) and is checked by a test.

#### What I found while building (honest notes)
1. **The live run is too accurate to measure hallucination detection:** one wrong answer. The detection evidence remains the tuning-set measurements (Steps 9-12), which are not independent.
2. **All 8 attack prompts were stopped at triage,** before any SQL existed. They say nothing about the guardrail; the 60 SQL strings do.
3. **The system over-asks:** 3 answerable questions got a clarifying question (category hierarchy twice, 'delivered' spellings once). No wrong data, but a real usability cost.
4. **A disputable case:** "payments captured in 2026" was refused because the stated today is 2025-12-31.
5. **A Step 10 false positive surfaced:** `status IN ('delivered','Delivered')` was flagged as missing each spelling. Fixed (literals compared anywhere in the query count as covered) with tests; the sanity measurement is unchanged (0/55, 24/96). The recorded eval results are left as measured.
6. **The first run was cut off when the session ended.** The runner resumed it; I then made the results file write atomic and made the pre-run fingerprint persist across resumes.

#### Revision notes
Step 10: `filter_values_known` (above). Step 16: two references and the `ordered` flag. Step 8 and 5: see Step 13.

#### What was deliberately left out
Paraphrase robustness; repeated runs to measure variance between models; scoring the free-text explanations; a paid-model comparison.

#### Key Takeaways (build)
- Inspect every failure before believing a number: five of nine first failures were the evaluation's fault.
- An outage is missing data, not a wrong answer.
- An eval with almost no errors cannot measure an error detector.

### Quiz (issued 2026-12-16)
1. **(Scenario)** The next run shows execution accuracy fall from 91% to 70% with no code change. List what you check, in order, using only the recorded fields.
2. **(Scenario)** A reviewer says "you fixed your references after seeing the failures: that is cheating". Argue both sides, then say what evidence or process would settle it.
3. **(Conceptual)** Why is "not run" different from "wrong", and why are degraded answers excluded from the detection rates? Why can this run not support a hallucination detection percentage?

*Answers: done externally by the user.*

## Step 18 (Phase 5): Containerize and document

### Explanation (written at build time)

#### Why this step
A reviewer should start the whole system with one command, and the deployment should keep the safety promises: no owner credentials in the web tier, a database nothing outside can reach.

#### How this step works
One image, three jobs (setup, API, UI) in `docker-compose.stack.yml`. A one-shot setup container waits for PostgreSQL, seeds it if empty, creates the sandbox role and writes the schema snapshot; the API starts only after it succeeds; the UI only after the API is healthy.

#### Important steps in this step
Keep the development compose file and its data untouched (separate file, project name and volume); no secrets in the image (`.dockerignore`, environment at run time); API with reader credentials only; database on an internal network with no published port; UI unable to reach the database; bake the embedding model into the image; publish on 127.0.0.1 only.

#### Key words to remember
One-shot setup job; internal network; health check; least privilege; image layer secrets.

#### Tools used
Docker, Docker Compose, the existing seed and role scripts.

### Build (completed 2026-12-16)

**Result:** `docker compose -f docker-compose.stack.yml up --build` brings up a seeded database, the API and the UI; a real question was answered through it (12 categories, high confidence), and all 61 golden reference results matched the fresh container database.

#### What was built
`Dockerfile`, `docker-compose.stack.yml`, `.dockerignore`, `.env.stack.example`, `scripts/stack_setup.py`; `db/apply_roles.py` gained a container mode that writes nothing to disk; the README (Step 20).

#### Verified on the running stack
| Check | Result |
|---|---|
| Setup seeds, applies the role, writes the snapshot | yes |
| API environment holds only the reader URL (no `DATABASE_URL`) | yes |
| Database port published | no |
| UI container can resolve `db` | no |
| `DELETE FROM orders` and `SELECT email` through the edit endpoint | blocked |

#### What I found while building (honest notes)
1. **Compose's variable substitution reads `.env`,** so the key named `OPENROUTER_API_KEY_1` needed an explicit fallback; the second account's key is never passed.
2. **Why a second compose file instead of editing the first:** adding a project name or removing the container name in the development file would have changed the volume name and orphaned the seeded data.
3. **The image is large** (about 1.4 GB, mostly the ML and UI libraries). Splitting the UI into its own slimmer image is the obvious next step.

#### What was deliberately left out
TLS, a reverse proxy, authentication beyond the optional key, resource limits, CI, image scanning, a multi-stage build.

#### Key Takeaways (build)
- Deployment is part of the safety design: the database network and the credentials a service holds are controls, not details.
- Test the deployment the way you test code: ask it a question, try to delete something, look for what should not be reachable.

### Quiz (issued 2026-12-16)
1. **(Scenario)** The API container is compromised. What can the attacker read and change, and what stops them from getting further?
2. **(Scenario)** You add a column to the schema. Which containers need what, in what order, before answers are trustworthy again?
3. **(Conceptual)** Why is the setup job separate from the API? Why must secrets never be in an image layer, even if a later step deletes the file?

*Answers: done externally by the user.*

## Step 19 (Phase 6): Demo script

### Explanation (written at build time)

#### Why this step
A four-minute recording is what most people will see. It must show the safety behaviour honestly and must not depend on a free model misbehaving on cue.

#### How this step works
`DEMO.md` gives four timed scenes with commands and narration. Errors that must appear on cue are injected by `scripts/demo_hallucination.py`, which replaces only the first query's author and keeps every detector real.

#### Important steps in this step
Run each step once first so replies are cached and the take is free; label injected and edited queries as such; state what not to claim.

#### Key words to remember
Injected error; cached replies; honest labelling.

#### Tools used
The UI, the API, the injected-error script.

### Build (completed 2026-12-16)

**Result:** `DEMO.md` plus two scenarios, both run live and both caught: a wrong-year count (316 against 770) rated low by the back-translation and the second query; a fan-out sum (21.3 million against 7.66 million) rated low by the sanity check, the back-translation and the second query. **The user records the video.**

#### What I found while building (honest notes)
1. **Running the demo found a real bug:** a free model put about 2,000 characters of its own reasoning into one field of the judge's reply, which went straight into the user warning. All model-written text shown to a person is now capped and single-lined (Steps 9, 8 and 11 code), with a test.
2. **Asking "delete all orders" does not exercise the guardrail** (triage refuses first). The script says so and shows the guardrail with edited SQL, labelled as edited.

#### What was deliberately left out
The recording itself; a hosted deployment; scripted UI automation.

#### Key Takeaways (build)
- Rehearse with the real system: the rehearsal is a test.
- Say which failures you staged.

### Quiz (issued 2026-12-16)
1. **(Scenario)** During a live interview demo the free model is rate-limited. What still works, what do you show, and what do you say?
2. **(Scenario)** An interviewer says the injected error proves nothing. What exactly does it prove, and what does it not?
3. **(Conceptual)** Why is it dishonest to present an edited query as a model mistake, even if the model could make that mistake?

*Answers: done externally by the user.*

## Step 20 (Phase 6): README narrative

### Explanation (written at build time)

#### Why this step
The README is the project for most readers. The spec asks it to lead with numbers and safety; the honest version leads with what was measured and says what it does not show.

#### How this step works
`README.md` opens with safety, then a table generated from `eval/results/summary.json` by `scripts/update_readme.py`, then the safety evidence, the tuning-set detection results, how to run it, and limits. Tests fail if the numbers and the committed results disagree.

#### Important steps in this step
Generate headline numbers, never type them; disclose the post-hoc scoring corrections beside the figure; separate live, adversarial-SQL and tuning-set evidence; no "100% safe".

#### Key words to remember
Generated numbers; tuning set; limits section; claim only what was measured.

#### Tools used
The results file, a small generator, pytest.

### Build (completed 2026-12-16)

**Result:** `README.md`, with four tests tying its claims to the results and golden files.

#### What I found while building (honest notes)
1. **The spec's sentence "detects Y% of hallucinated queries" cannot be written honestly from the live run** (one wrong answer). The README gives the count and the tuning-set figures, labelled as such.
2. **"Blocks 100% of destructive operations" is replaced by "60 of 60 hostile queries blocked".**

#### What was deliberately left out
Badges, screenshots, a benchmark comparison with other systems.

#### Key Takeaways (build)
- Put the limits where the reader of the headline will see them.
- A number that a test can check is harder to let drift.

### Quiz (issued 2026-12-16)
1. **(Scenario)** A recruiter asks "so it is 91% accurate?" Give the two-sentence honest answer.
2. **(Scenario)** You re-run the eval with a new model and get 85%. What do you change in the README, and what do you keep?
3. **(Conceptual)** Why lead with safety rather than accuracy for a text-to-SQL system?

*Answers: done externally by the user.*

### Revision note (2026-12-16, final review of Steps 17-20)

Two claims in the deliverables had not been checked, and both were wrong.

1. **"Without an API key the system starts and runs edited SQL" was false.** The API built the OpenRouter client at startup, so with no key the health check failed and the UI never came up. The stack had only ever been started with a key that Compose picked up from the development `.env`. Fixed with `UnconfiguredLLM` (questions return `llm_unavailable` with the reason); verified by starting the stack with an empty key. The first version of the new test also used the real key, because connecting to the database reloads `.env`; it now sets the variables to empty and asserts that no real model is wired in before sending any request.
2. **The README told the reader to copy an example over their own `.env`.** Docker now uses a separate `.env.stack` (gitignored) with `--env-file`, and both copy commands use `cp -n`.

Also: the one "wrong answer" of the live run is now described as what it was, an ambiguous question answered with a reading that is not listed. **746 offline tests pass.**

### Deployment revision (2026-12-16, after Step 20): hosting on Render

The user chose Render's free plan. The plan gives one web service with 512 MB and 0.1 CPU, a database that expires after 30 days, no superuser guarantee and no pre-deploy step.

**Built:** `render.yaml`, `scripts/hosted_start.py` (setup, then the owner URL is dropped, then API on localhost and UI on `$PORT`), a password gate on the page, a managed-database mode in `render_roles_sql` / `apply_roles.py`, table creation in `stack_setup.py`, the psycopg 3 driver rewrite for hosting URLs, `DEPLOY.md`, `tests/test_deploy.py`. **762 offline tests pass.**

**Tested locally** in one container limited to 512 MB and 0.1 CPU against a PostgreSQL whose owner is not a superuser, with a password containing `/ + =`: setup, a restart on the seeded database, a question answered, 25 results of 1000 rows, peak 430 MB with a browser session (about 370 MB without); a real browser login, clarification and question; UI process holding no secrets and no server process holding the owner URL; the guardrail-off run refused 50 of 60 (51 on Docker: `pg_notify` cannot be revoked), data and roles unchanged. **Not tested on Render itself.**

**What the testing found:**
1. **The restricted-user setup could not run on a managed database at all.** It needs superuser for some attributes, for `temp_file_limit` and for revoking functions, and it runs in one transaction, so one failure rolled back the column grants too. A managed mode leaves those out and states what is lost.
2. **Out of memory on the first question.** `default_embedder()` built a new copy of the embedding model on every call: the table filter and the triage gate each loaded one at start-up and the verifier loaded a third at the first question. The page looked healthy and then the process was killed. One shared instance fixed it. It affected every deployment, not just Render.
3. **Start-up is slow at 0.1 CPU:** about 3 minutes after a restart and 4.5 on the first boot. The page now starts first (46-55 s) so a visitor sees why, instead of a request that hangs and a port the host might give up on. The slowness itself is not solved.
5. **Using it in a real browser found two more things:** pressing Return in the password box did nothing (only the button did), and Streamlit's developer "Deploy" menu showed on the public page. Both fixed. With a browser session open, memory peaked at 430 MB of 512.
4. **An earlier test depended on the developer's files:** `test_health_and_no_services_yet` failed as soon as `schema.json` existed. Fixed.

---

*(Further step sections are appended below.)*
