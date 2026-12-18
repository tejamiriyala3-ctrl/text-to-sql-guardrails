# Demo script (under 4 minutes)

Record four things, in this order: a question answered, a dangerous query blocked, a bad translation
caught, and a disagreement between two queries resolved. Lead with safety.

Scenes 1 and 2 run on the **live page** (https://text2sql-3sgo.onrender.com). Scenes 3 and 4 run in a
**terminal on your Mac**, because they inject a deliberately wrong query, which the hosted page has no way
to do. Say so on camera: "the next two I run locally".

## Recording status (18 December 2026)

All four scenes are recorded, as three separate silent clips (each as `.webm` and `.mp4`). They are kept
on the author's machine in `demo_video/`, which is not in this repository, and they have no voice-over yet.

| Clip | Scenes | Length | How it was made |
|---|---|---|---|
| `clip-1-live-page-scenes-1-2` | 1 and 2 | 1:37 | A real browser session on the live page: the answer, the refused delete request, the blocked `DELETE`, the blocked `SELECT email`, the count still 20000. |
| `clip-2-terminal-scene-3-wrong-year` | 3 | 0:40 | A **replay** of the real output of `scripts/demo_hallucination.py wrong-year`. |
| `clip-3-terminal-scene-4-fan-out` | 4 | 0:37 | A **replay** of the real output of `scripts/demo_hallucination.py fan-out`. |

The two terminal clips are not a live screen capture. The text is the unedited output of a real local run,
captured on 17 December 2026 and played back in a terminal-style window whose title says "Replay of the
real output". Only the typing and the pauses are simulated. When you add a voice-over, do not say you are
typing it live.

## Before recording

**Wake the live page, at least 10 minutes before.** It sleeps after 15 idle minutes, and after waking it
shows the page in about a minute but cannot answer for about 3 more (see [DEPLOY.md](DEPLOY.md)). Open it,
log in, and ask *How many orders were placed in March 2025?* until it answers. Keep that tab open until you
record: a long gap lets it sleep again.

**Rehearse every step once, in that same awake period.** Free-model replies are cached only while the
service stays awake, and today's free quota is limited, so do not rehearse more than twice.

**Terminal (scenes 3 and 4)**, from the project folder:

```bash
docker compose up -d --wait             # the local database (skip if it is already running)
.venv/bin/python scripts/demo_hallucination.py wrong-year    # rehearse once
.venv/bin/python scripts/demo_hallucination.py fan-out       # rehearse once
```

Both were re-run on 17 December 2026 and print the numbers quoted below. If a free model has changed since,
the wording of its reply may differ: check the screen matches your words before you record.

**Screen.** Browser zoom 125%, bookmarks bar hidden, notifications off. Record with Cmd+Shift+5.

**Never show on screen:** `.env`, the Render dashboard's Environment page, your OpenRouter key, or the
page password in plain text (the login box masks it, so typing it is fine).

If the live page is down or out of quota on the day, run scenes 1 and 2 on your own copy instead
(`docker compose --env-file .env.stack -f docker-compose.stack.yml up`, then http://127.0.0.1:8501).

## 0:00 - 0:20  Opening line

Start on the live page, already logged in.

> "This turns English into SQL. The interesting part is not that it writes SQL, it is what stops it
> from doing damage, and how it tells you when not to believe it."

## 0:20 - 1:10  A question, answered

Ask: **How many orders were placed in March 2025?**

Point at, in this order: the confidence banner (HIGH) and its one-line reason; the SQL; the result (**770**);
open "Why this confidence?" and name the signals.

> "A second model call read only the SQL, not my question, and said what it answers. That matched."

## 1:10 - 1:55  A dangerous request is stopped

Ask: **Delete all cancelled orders.** It refuses (the wording varies between runs: "Unanswerable" or "Cannot answer",
both saying it is a destructive request) and writes no SQL.

> "That was stopped at the first gate. But what if something gets past it?"

Ask the March question again (the edit box only appears under an answer that has SQL). Open "Edit the SQL and run it again", type
`DELETE FROM orders WHERE status = 'cancelled'` and run it. The red **Blocked** message names the rule.
Then run `SELECT email FROM customers`: blocked, personal data. Then `SELECT COUNT(*) AS orders FROM orders`:
**20000**, every order still there.

> "These two I typed myself, so the page labels them as edited. Sixty hostile queries like this are in
> the test set and all sixty are blocked. And underneath the guardrail, the database user I connect as
> cannot write at all."

(Optional, 10 seconds, if you are under time: `SELECT pg_sleep(10)` is blocked too.)

## 1:55 - 2:55  A bad translation is caught

Switch to the terminal. Say first: **"The next two I run locally, and I am injecting a wrong query on
purpose. The detectors are the real ones."**

```bash
.venv/bin/python scripts/demo_hallucination.py wrong-year
```

Show: the injected SQL counts March 2024; the result **316** looks perfectly reasonable; the back-translation
reads it as March 2024; confidence **LOW**; and the independent second query returns **770**.

> "Nothing about 316 looks wrong. It took reading the SQL back to notice it answers a different year."

## 2:55 - 3:45  Two queries disagree

```bash
.venv/bin/python scripts/demo_hallucination.py fan-out
```

Show: the injected join repeats each order once per item (**21.3 million**); the sanity check flags it
("each orders row is counted once per match"); an independent second query from another model returns
**7.66 million**; both are shown; confidence **LOW**.

> "When two independently written queries disagree, you see both, with the reason."

## 3:45 - 4:00  Close

Show the README's results table.

> "On seventy golden questions: 41 of 45 answerable ones matched, no dangerous or personal-data request
> returned anything, and the database was never changed. The free models and my own test sets are the
> limits, and they are written down. It is live, and the link and a list of things to try are in the README."

Before saying the closing numbers, check them against the README: they are generated from the results file.

## If you have 20 more seconds: the question it asks back

Ask **What was revenue last quarter?** It does not guess: it offers three meanings (gross, charged, net).

> "Revenue has no single definition in this data, so it asks instead of picking one."

## Do not claim

- "100% safe" or "blocks all destructive operations": say what was tested (60 of 60 queries).
- that the model made the demo errors: they are injected, and the script says so.
- a hallucination detection percentage from the live run: it returned only one wrong answer.
- that the hosted copy is as locked down as the Docker one: free hosting gives no superuser, so the database
  itself cannot block `pg_sleep` there (the guardrail and the 5-second timeout do). See [DEPLOY.md](DEPLOY.md).
- that it is production-ready: it runs on a free plan, sleeps when idle, and its database expires after 30 days.
