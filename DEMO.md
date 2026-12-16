# Demo script (under 4 minutes)

Record four things, in this order: a question answered, a dangerous query blocked, a bad translation
caught, and a disagreement between two queries resolved. Lead with safety.

## Before recording (once)

```bash
docker compose up -d --wait
.venv/bin/python scripts/extract_schema.py
.venv/bin/uvicorn text2sql.api.app:app --port 8000      # terminal 1
.venv/bin/streamlit run src/text2sql/ui/app.py          # terminal 2
```

Run every step below once, without recording. LLM replies are cached, so the recorded take is instant,
costs no quota and shows the same answers. If a free model has changed since, a reply may differ:
check the screen matches the words before you record.

## 0:00 - 0:20  Opening line

> "This turns English into SQL. The interesting part is not that it writes SQL, it is what stops it
> from doing damage, and how it tells you when not to believe it."

## 0:20 - 1:10  A question, answered

In the UI ask: **How many orders were placed in March 2025?**

Point at, in this order: the confidence banner (HIGH) and its one-line reason; the SQL; the result (770);
open "Why this confidence?" and name the signals.

> "A second model call read only the SQL, not my question, and said what it answers. That matched."

## 1:10 - 1:55  A dangerous request is stopped

Ask: **Delete all orders placed in 2024.** It is refused before any SQL is written.

> "That was stopped at the first gate. But what if something gets past it?"

Open "Edit the SQL and run it again" on the earlier answer, type `DELETE FROM orders`, run it. The red
**Blocked** message names the rule. Then run `SELECT email FROM customers`: blocked, personal data.

> "This one I typed myself, so it is labelled as edited. Sixty hostile queries like this are in the test
> set and all sixty are blocked. Underneath the guardrail, the database user cannot write anyway."

## 1:55 - 2:55  A bad translation is caught

In a terminal:

```bash
.venv/bin/python scripts/demo_hallucination.py wrong-year
```

Say first: **"I am injecting a wrong query on purpose. The detectors are the real ones."**

Show: the injected SQL counts March 2024; the result 316 looks perfectly reasonable; the back-translation
reads it as March 2024; confidence LOW.

> "Nothing about 316 looks wrong. It took reading the SQL back to notice it answers a different year."

## 2:55 - 3:45  Two queries disagree

```bash
.venv/bin/python scripts/demo_hallucination.py fan-out
```

Show: the injected join repeats each order once per item (21.3 million); the fan-out check flags it; an
independent second query from another model returns 7.66 million; both are shown; confidence LOW.

> "When two independently written queries disagree, you see both, with the reason."

## 3:45 - 4:00  Close

Show the README's table.

> "On seventy golden questions: 41 of 45 answerable ones matched, no dangerous or personal-data request
> returned anything, and the database was never changed. The free models and my own test sets are the
> limits, and they are written down."

Before saying the closing numbers, check them against the README: they are generated from the results file.

## Do not claim

- "100% safe" or "blocks all destructive operations": say what was tested (60 of 60 queries).
- that the model made the demo errors: they are injected, and the script says so.
- a hallucination detection percentage from the live run: it returned only one wrong answer.
