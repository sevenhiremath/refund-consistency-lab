# HISAAB (Refund Consistency)

[![Checks](https://github.com/sevenhiremath/refund-consistency-lab/actions/workflows/checks.yml/badge.svg?branch=main)](https://github.com/sevenhiremath/refund-consistency-lab/actions/workflows/checks.yml)

A refund service that pays a customer once, even when messages repeat, arrive in the wrong
order, or the app dies halfway through a payment. When it cannot be sure, it asks a person.

**[Live demo](https://refund-consistency-lab.onrender.com/story)**. The free server sleeps, so
the first load can be slow. The payment provider is pretend, and no real money moves.

![After a crash, this app has paid ₹1000 for a ₹1000 refund. A simple app has paid ₹2000.](docs/screenshots/story-crash.png)

*Both apps were killed right after paying, then started again.*

## What goes wrong, and what it does

| Problem | A simple app | This app |
|---|---|---|
| The same notice arrives three times | counts ₹900 for a ₹300 refund | counts ₹300 |
| The app dies right after paying | pays again | asks the provider first, pays once |
| Someone clicks retry twice | pays twice | allows one retry |
| The provider says "failed", then "worked" | believes the last message | stops counting it and asks a person |
| New evidence arrives after a person decided | not handled | reopens the case |

It cannot stop every double payment. If the provider wrongly says a refund failed and it is
retried, both can be paid. Then the app notices and says how much to get back.

## Results

**Crashes.** Real processes, killed at each step and started again:

| Killed | This app paid | A simple sender paid |
|---|---|---|
| before anything | once | once |
| after saving the note, before paying | once | has no note |
| after paying, before saving that | once | **twice** |
| after saving | once | once |

In Docker with PostgreSQL, 20 refunds were queued and the app container was killed after 5 had
been paid. After a restart, each of the 20 had been paid exactly once.

**Speed.** One laptop with nothing heavy running, no HTTP, `python tools/bench.py`. Each cell
shows two rounds:

| | Before the rewrite, SQLite | Now, SQLite | Now, PostgreSQL |
|---|---|---|---|
| Recording one notice, first 250 | 13.9 and 13.1 ms | 17.3 and 9.0 ms | 16.2 and 16.7 ms |
| Recording one notice, after 1,750 others | 55.4 and 30.4 ms | 12.4 and 12.5 ms | 13.7 and 16.4 ms |
| Refund requests per second, 16 at a time on 200 payments | 199 and 225 | 205 and 200 | 583 and 443 |

Before, each notice took longer as the history grew. Now it does not. On PostgreSQL different
payments do not wait for each other, so it handled at least twice as many refund requests per
second as SQLite. In each column, none of the 3,600 requests was wrongly accepted or refused.

**Tests.** 423 tests, run on both SQLite and PostgreSQL (2 are skipped on SQLite and 1 on
PostgreSQL, because they are about the other one). In 46 checks one rule was broken on purpose
to see if a test fails. Three slipped through at first and showed missing tests. All 46 are
caught now.

## How it works

```
your backend --> API --> refund rules --> database (PostgreSQL or SQLite)
                              ^              |
 provider's notices, answers -+     sender <-+
                                      |
                                      v
                              payment provider (pretend)

 unclear refund --> review page --> a named person decides, and says why
```

Three ideas do most of the work:

1. **Look at the evidence, not the order.** The rules read the set of things the provider
   said. Repeats add nothing, and the last message does not win.
2. **Write a note, then pay.** The note is saved before the provider is asked. After a crash
   the note means "the money may be gone", so the app asks before it pays.
3. **A decision covers what the person saw.** Later evidence that disagrees brings the
   refund back.

All refund rules are in one file, [app/domain/rules.py](app/domain/rules.py), with no database
or network code in it. [GLOSSARY.md](GLOSSARY.md) defines the words.

![The review page shows why a refund needs a person, what the provider said, and a form for the decision](docs/screenshots/review.png)

## Run it

With Docker you get the service, PostgreSQL and the pretend provider:

```
docker compose up --build
```

Open http://127.0.0.1:7860/story. To use the review page, set `REVIEWERS` first, for example
`asha:a-long-password`, then open `/reviews`.

Without Docker it uses one SQLite file:

```
python -m venv .venv
.venv\Scripts\activate          # PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
uvicorn app.main:app --port 8000
python -m pytest
```

See the crash test for yourself. It kills real processes:

```
python tools/crash_drill.py
```

| Setting | What it turns on |
|---|---|
| `DATABASE_URL` | PostgreSQL instead of SQLite |
| `INTEGRATION_API_KEY` | the `/v1` API |
| `PROVIDER_URL` | sending refunds |
| `REVIEWERS` | the review page |

## Limits

- No real payment provider is connected for sending. The Hyperswitch webhook adapter was
  tested with a signed sample from their documentation, not a live account.
- Paying once needs a provider that remembers our reference or answers lookups that are up to
  date.
- If the provider answers "pending", the app waits for a notice. It does not keep asking by
  itself. Your backend can call the `ask` route, or a reviewer can press "Ask the provider now".
- One payment and at most 50 refunds per workspace. Indian rupees only.
- A retry must be for the same amount. A failed refund that is never retried keeps its money
  reserved.
- One API key for the whole server. No limit on password guesses for the review page.
- All faults are ones we caused on purpose. It has never handled real customers.

## More

- [docs/reference.md](docs/reference.md): every rule, table and route
- [docs/decisions.md](docs/decisions.md): why it is built this way, and what each choice cost
- `app/domain/` rules, `app/store.py` storage, `app/sender.py` sending, `app/reviews.py` review
  page, `app/story.py` the demo story, `app/sim/` the scenarios and the simple version
