# Deploying to Render (free plan)

One free web service (the page is public, the API listens only inside the container) and one free
PostgreSQL database, described in [render.yaml](render.yaml).

## Read this first

| Limit | What it means for you |
|---|---|
| The free database **expires 30 days** after creation (14 more days of grace, then deleted) | The link stops working. Recreate the database, or upgrade it, before then. |
| Only one free database per Render workspace | If you already use one, this needs another workspace or a paid plan. |
| The service sleeps after 15 idle minutes | The next visitor waits for Render to wake it. Then the page appears (46 s in a local test limited to 0.1 CPU) but **cannot answer until start-up finishes, about 3 minutes** (4.5 on the very first boot, which seeds the data). Until then it says it cannot reach the API. Open the page yourself a few minutes before showing it. |
| 512 MB of memory | With a browser session open the app peaked at 430 MB in testing: it fits, with little room. Several visitors at once were not tested. |
| No persistent disk | Query history and feedback are wiped on every restart. |
| Free LLM models have a daily limit | When it is used up, questions answer `llm_unavailable`. Edited SQL still runs. |

Weaker than the Docker stack on your own machine:

* The database owner's connection string sits in Render's environment settings. The app removes it from
  its own environment before any server starts, but it is one container, not three.
* A hosted database gives no superuser, so the database itself **cannot block `pg_sleep` or `pg_notify`**
  and there is **no cap on temporary files**. The guardrail and the 5-second timeout still apply. With the
  guardrail switched off, the database alone refused 50 of the 60 hostile queries (51 on Docker), and
  none changed any data.

## Steps

1. Push this repository to GitHub, including `render.yaml`.
2. Create an account at [render.com](https://render.com) and connect your GitHub.
3. In the dashboard choose **New**, then **Blueprint**, and pick this repository.
4. Render asks for two values. Type them into the dashboard only:
   * `APP_PASSWORD`: the password for the web page. Make it long and random, for example the output of
     `openssl rand -base64 24`.
   * `OPENROUTER_API_KEY`: your own free OpenRouter key.
5. Apply. The first deploy builds the image, creates the tables, seeds them and creates the restricted
   query user. In the service's logs look for `setup complete`, then `You can now view your Streamlit app`.
6. Open the `onrender.com` address and enter the password. If it says it cannot reach the API, wait a few
   minutes and reload (you will be asked for the password again).

## Check it worked

* Ask: *How many orders were placed in March 2025?* Expect 770.
* Choose "Edit the SQL and run it again" and run `SELECT email FROM customers`. Expect **Blocked**.

## If something fails

| In the logs | Meaning |
|---|---|
| `refusing to start: set ...` | An environment variable from step 4 is missing. |
| `This database user cannot create roles` | The database owner may not create the restricted user. The app refuses to run without it. Do not remove that check; tell me and we pick another host. |
| The deploy stops without an error, or the service restarts repeatedly | Usually out of memory. |
| Questions return `llm_unavailable` | The key is wrong, or today's free limit is used up. |

## When you are done

Delete the Blueprint's service and database in the dashboard, so a public page with your key behind it
does not outlive its purpose.
