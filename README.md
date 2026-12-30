# HISAAB

[![Checks](https://github.com/sevenhiremath/refund-consistency-lab/actions/workflows/checks.yml/badge.svg?branch=main)](https://github.com/sevenhiremath/refund-consistency-lab/actions/workflows/checks.yml)

A refund desk for small online stores. It sends each refund once, even if you click twice or
the server dies halfway through a payment. When something looks wrong, it stops and asks you.

**[Open the live demo](https://refund-consistency-lab.onrender.com)**. You get a private store
with sample orders. The free server sleeps, so the first load can take a minute. The demo's
payment provider is pretend, and no real money moves.

![The desk: two refunds need an answer, and a list shows which are paid, on the way or did not go through](docs/screenshots/desk.png)

## What you can do

- **Send a refund** for all or part of an order. It can never go above what the customer paid.
- **Answer only the unclear ones.** If the provider says "failed" and then "worked", the desk
  asks whether the money arrived, and keeps your answer with your name on it.
- **Send a failed refund again.** The app checks with the provider first, so the customer is
  not paid twice.
- **Give the customer a link** that shows where their refund is.

![A refund that needs an answer: did Meera get the ₹1,499?](docs/screenshots/question.png)

## What goes wrong, and what it does

| Problem | What HISAAB does |
|---|---|
| Someone clicks Send twice | sends one refund |
| The server dies right after paying | asks the provider what happened before it sends anything |
| The provider sends the same notice three times | counts it once |
| The provider says "failed", then "worked" | stops and asks a person |
| New information arrives after a person answered | opens the question again |

It cannot stop every double payment. If the provider wrongly says a refund failed and it is
sent again, both can be paid. Then the app notices and says how much to ask back.

## Results

**Crashes.** Real processes, killed at each step of a payment and started again
(`python tools/crash_drill.py`):

| Killed | HISAAB paid | A simple sender paid |
|---|---|---|
| before anything | once | once |
| after saving a note, before paying | once | has no note |
| after paying, before saving that | once | **twice** |
| after saving | once | once |

In Docker with PostgreSQL, 10 refunds were sent from the desk and the app was killed when 5 had
been paid. After a restart, each of the 10 had been paid exactly once.

**Speed.** One laptop. Opening a refund downloads about 2.5 KB and is ready in about 27 ms.
A page nobody is touching uses 0.3% of one processor core or less. In a container held to the
free server's limits (512 MB, a tenth of a processor) the app used 57 MB and the desk loaded in
8 to 48 ms after a first load of 230 ms.

Recording a notice on SQLite took 17 ms after 1,000 others, and 12 to 17 ms at the start, so it
does not slow down as history grows (two runs). With 16 refund requests at a time on 200 payments,
PostgreSQL handled 551 a second and SQLite 156, in one run on a laptop that was also doing other
work. None of the 3,600 requests was wrongly accepted or refused (`python tools/bench.py`).

**Tests.** 424 tests, run on both SQLite and PostgreSQL (3 are skipped on SQLite and 1 on
PostgreSQL, because they are about the other one). In 65 checks one rule was broken on purpose,
and a test failed each time. A browser check walks through the demo on a computer and a phone
size.

## How it works

```
desk or your website --> refund rules --> database (PostgreSQL or SQLite)
                              ^              |
      provider's answers -----+     sender <-+
                                      |
                                      v
                               payment provider

      unclear refund --> the desk asks a person, who says how they checked
```

1. **One form, one refund.** The refund's ID is made when the form opens. A second click carries
   the same ID, so it finds the first refund.
2. **Write a note, then pay.** The note is saved before the provider is asked. After a crash the
   note means "the money may be gone", so the app asks before it pays.
3. **Look at the evidence, not the order.** The rules read the set of things the provider said.
   Repeats add nothing, and the last message does not win.
4. **An answer covers what the person saw.** Later information that disagrees opens the
   question again.

All refund rules are in one file, [app/domain/rules.py](app/domain/rules.py), with no database
or network code in it. [GLOSSARY.md](GLOSSARY.md) defines the words.

## Run it

The demo, with one SQLite file:

```
python -m venv .venv
.venv\Scripts\activate          # PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
uvicorn app.main:app --port 8000
```

Open http://127.0.0.1:8000. `python -m pytest` runs the tests.

A store of your own, with PostgreSQL and a stand-in payment provider, in Docker:

```
set REVIEWERS=asha:a-long-password
docker compose up --build
```

Open http://127.0.0.1:7860/desk and sign in as `asha`. In PowerShell the first line is
`$env:REVIEWERS = "asha:a-long-password"`.

| Setting | What it does |
|---|---|
| `PROVIDER_URL` | where refunds are sent. With it the server runs one real store. Without it, demo stores |
| `REVIEWERS` | the people who can sign in to the desk |
| `STORE_NAME`, `STORE_EMAIL` | what customers see on their refund page |
| `DATABASE_URL` | PostgreSQL instead of one SQLite file |
| `INTEGRATION_API_KEY` | the `/v1` API, where your website can add orders |

## Limits

- No real payment provider is connected yet. `PROVIDER_URL` needs a service that speaks the
  small format in [app/provider.py](app/provider.py).
- Paying once needs a provider that remembers our reference or answers lookups that are up to
  date.
- If the provider answers "pending", the app waits for news. It does not keep asking by itself.
  A person can press "Ask the provider now".
- One store per server, Indian rupees only, at most 50 refunds per order.
- A refund that is sent again must be for the same amount. A failed refund that is never sent
  again keeps its money reserved on the order.
- No limit on password guesses, so use long passwords, and serve the desk over HTTPS only.
- It has never handled real customers.

## More

Fonts: Gabarito and Figtree, both under the SIL Open Font License.

- [docs/reference.md](docs/reference.md): every rule, table and route
- [docs/decisions.md](docs/decisions.md): why it is built this way, and what each choice cost
- `app/desk.py` what the desk does, `app/desk_pages.py` its pages, `app/demo.py` demo stores,
  `app/store.py` storage, `app/sender.py` sending
