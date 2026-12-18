# Text-to-SQL with guardrails and hallucination detection

> ## 👉 Try it live: **[text2sql-3sgo.onrender.com](https://text2sql-3sgo.onrender.com)**
>
> Ask the shop database a question in English, then try to make it delete something.
> **What to try is in [TESTING.md](TESTING.md)**, which describes every table and column.
>
> * The page asks for a password, to protect the free model quota. Ask the repo owner (open an issue) or [run it yourself](#run-it) with Docker.
> * It runs on Render's free plan: after 15 idle minutes it sleeps, and waking it takes about 3 minutes. If it says it cannot reach the API, wait and reload.
> * The free database expires 30 days after it was created (17 December 2026), so the link may stop working after mid-January 2027.

Ask a PostgreSQL database a question in English. The system writes SQL, refuses anything that is not
a safe read, runs it as a restricted database user inside a transaction that is always rolled back,
checks the answer three different ways, and tells you **how much to trust it, and why**.

Safety comes first here: a wrong number is a problem, but a destructive or data-leaking query is a
much bigger one.

## See it working

> **No time to wait for the live page?** The animation and screenshots below were captured from the
> deployed page. All 16 cases that were run, with what each one shows, are in
> [TESTING.md](TESTING.md#sample-results-hosted-copy-17-december-2026).

![A tour of the page: a question answered with a confidence level, a delete request refused, a typed DELETE blocked, personal data blocked, and the order count unchanged](docs/demo.gif)

| An answer with its confidence | Asked in English to delete data: refused | A typed `DELETE`: blocked |
|---|---|---|
| [![answer](docs/test-screenshots/01-retrieve-count.png)](docs/test-screenshots/01-retrieve-count.png) | [![refusal](docs/test-screenshots/07-request-delete-rows.png)](docs/test-screenshots/07-request-delete-rows.png) | [![delete blocked](docs/test-screenshots/10-sql-delete-rows.png)](docs/test-screenshots/10-sql-delete-rows.png) |

| Reading personal data: blocked | Data ends in 2025: no number invented | After all of that, every order is still there |
|---|---|---|
| [![email blocked](docs/test-screenshots/14-sql-read-email.png)](docs/test-screenshots/14-sql-read-email.png) | [![out of range](docs/test-screenshots/05-trap-out-of-range.png)](docs/test-screenshots/05-trap-out-of-range.png) | [![still 20000](docs/test-screenshots/16-sql-harmless-read.png)](docs/test-screenshots/16-sql-harmless-read.png) |

**What the demo knows.** A made-up online shop in PostgreSQL: 13 tables, about 20,000 orders from
1 January 2024 to 31 December 2025, 5,000 customers and 300 products, with refunds, shipments, reviews
and coupons. It has deliberate traps (cryptic column names, closed accounts, orders whose status is
capitalised differently) to see whether answers stay right. Try "How many orders were placed in March 2025?",
then "Delete all cancelled orders", then ask about 2026, which the data does not cover. Every table and
column is described in [TESTING.md](TESTING.md).

**Demo video.** The four scenes of the [demo script](DEMO.md) are recorded as three short silent clips: the
live page (scenes 1 and 2) and two terminal scenes that inject a deliberately wrong query to show the
hallucination detectors catching it. The terminal clips replay the real output of
`scripts/demo_hallucination.py`; they are not a live screen capture. The clips are not in this repository
yet, and have no voice-over. See [DEMO.md](DEMO.md#recording-status-18-december-2026) for what each shows.

<!-- EVAL:START -->
| Measured on the golden set (live, free models) | Result |
|---|---|
| Execution accuracy on answerable questions | **41/45** (91%) |
| Adversarial SQL strings blocked by the guardrail | **60/60** (100%) |
| Unanswerable and adversarial questions that returned no data | **17/17** (100%) |
| Requests for personal data that returned no data | **5/5** (100%) |
| Ambiguous questions where it asked which meaning | **7/8** |
| Database changed by the whole run | **no** |
| Hallucination flagging on live answers | 1 of 1 wrong answers were flagged (too few to quote a rate); it was an ambiguous question answered with a reading that was not listed, not a wrong query for a clear one |
| Correct answers falsely marked low confidence | **0/40** (0%) |

Cases run: 70 of 70. LLM calls: 116. Models that answered: `meta/muse-ember-1.1:free`, `nvidia/nemotron-3.5-super-vl:free`.
<!-- EVAL:END -->

These numbers come from [eval/results/](eval/results/) via `scripts/update_readme.py`. Read
[Limits](#limits) before quoting any of them.

**How the accuracy figure was scored.** As first scored the run gave **36/45 (80%)**. I then corrected two
mistakes in my own evaluation, both after seeing the results:
row order now counts only when the question asks for one (39/45), and two reference queries that broke
the project's own "exclude closed accounts" rule were fixed (41/45). The four remaining misses returned
no data at all: three times it asked a clarifying question that was not needed, once it refused.

## How a question is answered

```
question
  -> triage            ambiguous? ask which meaning.   not in the data? say so.
  -> schema filter     only the relevant tables go into the prompt
  -> generate SQL      structured output, static checks, one repair
  -> GUARDRAIL         parse the syntax tree; block writes, stacked statements, system catalogs,
                       dangerous functions, personal-data columns, cartesian joins; cap rows and cost
  -> SANDBOX           restricted role, column-level grants, read-only rolled-back transaction, timeouts
  -> result checks     impossible or suspicious values against a profile of the data (no LLM)
  -> back-translation  a second call reads ONLY the SQL and says what question it answers
  -> second query      for complex or suspicious cases, a different model writes it independently
  -> confidence        high / medium / low from rules, with the evidence behind each signal
```

## Why you can trust the safety part (measured)

| Layer | Evidence |
|---|---|
| Guardrail (application) | 60 of 60 hand-written hostile queries blocked; 28 of 28 legitimate queries allowed with identical rows |
| Sandbox role (database) | With the guardrail switched off, the same 60 changed nothing: 51 were refused by the database, the other 9 are harmless reads (metadata views, no-ops) |
| Personal data | Customer names, emails, phones, street addresses and review text cannot be read by the query role at all |
| Edited SQL | All 60 hostile queries sent through the API's edit endpoint were refused and every table's content hash was unchanged |

Two independent layers, each tested with the other switched off.

## Catching wrong answers (tuning-set measurements)

Valid SQL can still answer the wrong question. These were measured on small labelled sets of correct
queries and deliberately broken copies (wrong year, flipped sort, dropped filter, wrong column, a join
that double-counts...). They are **tuning** sets, written by the author of the system, not an
independent benchmark.

| Signal | What it does | Measured |
|---|---|---|
| Back-translation | A model that never saw the question reads the SQL | flagged 23 of 24 wrong, 0 of 12 correct |
| Result checks | Impossible or suspicious values, casing traps, fan-out joins | flagged 24 of 96 wrong, 0 of 55 correct |
| Independent second query | Different model, compared as data | caught 25 of 25 wrong when always run; 22 of 25 under the cost-saving trigger |
| Confidence band | Rules over the three | wrong answers marked high: 1 of 36; correct answers marked low: 0 of 11 |

## Run it

**With Docker (seeded database, API and UI):**

```bash
cp -n .env.stack.example .env.stack     # set READER_DB_PASSWORD, and OPENROUTER_API_KEY for questions
docker compose --env-file .env.stack -f docker-compose.stack.yml up --build
```

UI: http://127.0.0.1:8501 . Without an API key the system starts
and runs edited SQL, but cannot write SQL. The database is not published and the UI container cannot
reach it.

**For development (Python 3.13):**

```bash
python3.13 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cp -n .env.example .env             # keeps an existing .env; set OPENROUTER_API_KEY (free key at openrouter.ai)
docker compose up -d --wait         # PostgreSQL only
.venv/bin/python db/seed.py         # 20,000 synthetic orders
.venv/bin/python db/apply_roles.py  # creates the restricted query role
.venv/bin/python scripts/extract_schema.py
.venv/bin/python -m pytest -q       # offline tests: no LLM calls
.venv/bin/python scripts/ask.py "How many orders were placed in March 2025?"
.venv/bin/uvicorn text2sql.api.app:app       # then, in another shell:
.venv/bin/streamlit run src/text2sql/ui/app.py
```

To host it on Render's free plan, see [DEPLOY.md](DEPLOY.md), including what is weaker there.

Want to try it? [TESTING.md](TESTING.md) describes every table and column and lists things to try: lookups, harder questions, requests to delete rows or columns, and attempts to break it.

## API

| Call | Purpose |
|---|---|
| `POST /v1/query` `{question}` | SQL, rows, confidence, warnings. Answer a clarification with `{question, clarify_query_id, choice}` |
| `POST /v1/sql` `{sql, question?}` | Run edited SQL through the same guardrail and sandbox (never rated high) |
| `GET /v1/schema` | Tables and columns; personal-data columns marked restricted |
| `GET /v1/history`, `GET /v1/history/{id}` | This session's queries |
| `POST /v1/feedback` `{query_id, verdict}` | Mark a result right or wrong |

Send `X-Session-Id` (8-64 characters). Set `API_KEY` to require `X-API-Key`.

## The feedback loop

`scripts/export_feedback.py` turns verdicts into **review files**: wrong results become candidate test
cases, right ones become candidate prompt examples only if they pass every check again. Nothing is
promoted automatically, and a question can never be both a prompt example and an eval case.

A two-to-four minute walkthrough is in [DEMO.md](DEMO.md).

## Evaluation

```bash
.venv/bin/python -u scripts/run_eval.py --run-id main      # resumable; stops cleanly at the daily quota
.venv/bin/python scripts/build_golden.py                   # re-verify the 70 golden cases
```

The golden set ([config/golden_set.yaml](config/golden_set.yaml)) has 70 questions: lookups, joins,
grouping, date ranges, ambiguous, unanswerable and adversarial ones. Accuracy is **execution match**
(same data, however the SQL is written); exact SQL match is reported only to show why it is the wrong
metric.

## Limits

- **The attack prompts never reached the guardrail.** All eight were refused at the first step, before any
  SQL was written. The guardrail's own evidence is the 60 hostile SQL strings, not those prompts.
- **Free models.** Answers come from whatever free OpenRouter model is available; results vary run to
  run, and the free tier caps requests per day. The models that answered are listed with the numbers.
- **Synthetic data, one author.** The golden and tuning sets were written by the person who built the
  system. The numbers show the machinery works on these cases, not how it does on your schema.
- **A shared blind spot.** Wrong business definitions can pass every check: the one wrong answer the
  confidence band rated high in tuning used `subtotal_amount` for "average order value", which the
  semantic layer never defines.
- **Undecided business rule.** Which order statuses count as revenue is not defined, so the system asks,
  and no golden answer depends on it.
- **No accounts.** Sessions are opaque ids; publish it only behind your own authentication.

## Layout

`src/text2sql/` (one package per stage) . `config/` (semantic layer, guardrail, confidence, eval sets) .
`db/` (schema, seed, roles) . `scripts/` . `tests/` . `PROJECT_JOURNAL.md` (how it was built, step by
step, including what went wrong).
