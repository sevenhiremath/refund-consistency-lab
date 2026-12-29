# Reference

The details behind the [README](../README.md): every rule, table, route and limit.

## Domain rules

`app/domain/` is pure: no database, no HTTP, no clock. Money is integer paise and
INR only; booleans, floats and non-positive amounts are rejected rather than coerced.

Three identities are kept apart because confusing any two produces a different bug:

| Identity | Example | Meaning |
|---|---|---|
| Refund ID | `R1` | The business operation. Its amount is immutable. |
| Event ID | `E8` | One provider claim. Retries reuse it. |
| Attempt ID | `a2` | One HTTP delivery of one event. |

Classification comes from the evidence set and ignores arrival order. For one refund:

| Evidence | Result |
|---|---|
| nothing, or pending only | `pending` |
| succeeded, with or without pending | `succeeded`, confirmed = intent amount |
| failed, with or without pending | `failed`, confirmed = 0 |
| succeeded and failed | `review` (`terminal_conflict`), confirmed = 0 |
| any claim whose amount or currency differs from the intent | `review` (`amount_mismatch`, `currency_mismatch`), confirmed = 0 |
| one event ID carrying conflicting claims, including across two refunds | `review` (`event_identity_conflict`) |

`review` keeps the amount visible as `review_paise` and contributes nothing to
`confirmed`. The app never picks a winner by itself. A person decides, see
[Reviews](#reviews).

Evidence for a refund that was never admitted is returned separately in
`report.unmatched`. It changes no total and is not dropped. When such a delivery arrives,
ingest records it with the outcome `unknown_refund`, adds a finding and creates no refund.

Over-refunds are prevented at admission, before the provider is asked. The
sum of all admitted intents plus the new one must not exceed the captured amount, so
a check at credit time can only report an over-refund, because the money has already
moved. A failed refund keeps its money reserved, and only a retry can use it.

### Retrying a failed refund

A retry is a new refund with its own ID that names the refund it replaces in `retry_of`.
It reuses the money the original set aside. It is accepted only when all of these hold:

| Check | Refused with |
|---|---|
| the original exists on this payment | `unknown_original` |
| the amount is the same | `retry_amount_mismatch` |
| nothing has replaced the original yet | `already_retried` |
| the original reads as `failed` | `original_not_failed` |
| our latest lookup of the original also says `failed`, or a person decided it was not paid | `failure_not_confirmed` |

If the original turns out to have worked after all, every later retry goes to `review`
with the reason `original_unsettled` and nothing is counted as confirmed. The money may
have been sent twice, so a person has to look. This service detects that case. It cannot
undo it.

The words used here are defined in [GLOSSARY.md](../GLOSSARY.md).

The naive baseline (`app/sim/naive.py`) makes two ordinary mistakes: it adds
the amount on every success notification, and it lets the most recent arrival decide
the status. It is what a simple first version would do, and it isn't tuned to fail any scenario.

## Persistence

`DATABASE_URL` selects PostgreSQL. Without it the app keeps one SQLite file at
`LAB_DB_PATH`. `app/db.py` holds the differences and `app/store.py` holds the SQL, which is
the same for both.

| Table | Holds |
|---|---|
| `runs`, `payments`, `refund_intents` | workspaces, their payment and its refunds |
| `deliveries` | every delivery that arrived, repeats included |
| `evidence` | each different claim once, which is all the rules read |
| `refund_states` | the current result for each refund |
| `sends` | refunds this app sends itself, and how many times it has tried |
| `decisions` | what people decided, never edited |
| `findings` | things that look wrong |
| `run_state`, `run_actions` | demo scheduling only |

An older SQLite file is upgraded when the app starts. Nothing is removed from it.

The database enforces two guarantees.

- `PRIMARY KEY (run_id, provider, attempt_id)` makes a transport retry a no-op. The
  same attempt id returns the recorded outcome and adds no delivery, so the naive
  side does not count it twice.
- A partial unique index on `(run_id, provider, event_id)` where `accepted = 1` allows
  at most one accepted claim per event. A provider retry with a new attempt id is
  still recorded and still counted by the naive side, which is the bug being shown.

Every write is one transaction that takes a lock before its first read. PostgreSQL locks
the workspace row, so other payments carry on. SQLite locks the whole file. For ingest the
transaction covers the delivery row, its evidence, its findings and the results, so a
failure leaves nothing partial and the same request can be retried. A caller that waits
longer than five seconds for a lock gets a 503 and can safely send the request again.

Every delivery attempt stays as a row, including duplicates and conflicting payloads.
A delivery for a refund that was never admitted creates a finding and no refund.
Foreign key enforcement is per connection in SQLite, so every connection goes through
`app/db.py`, which turns it on. PostgreSQL always enforces it.

An admitted refund gets a state row immediately, so a refund with no notifications
reads as pending rather than missing.

## Simulator

A fixture declares a payment, its refunds, what the provider knows, and which
notifications were actually delivered. Twelve fixtures live in `fixtures/`.

- `events` is provider truth. `deliveries` is what was sent. Only deliveries become
  work for the processors, so a dropped event has no path into them. A fixture that
  says an event was delivered but schedules no delivery, or the reverse, is rejected.
- A delivery claim must match its referenced event. A deliberate contradiction, such
  as one event id claiming two refunds, needs `intentional_conflict: true` and an
  optional `payload`, so a typo cannot silently become a conflict scenario.
- Ticks are logical. `run_to_end` applies the whole schedule without waiting.
- `step(run_id, expected_cursor)` applies one delivery. Repeating the same expected
  cursor returns the recorded result and changes nothing. A cursor ahead of the run is
  refused.
- The cursor advances in the same transaction as the delivery it consumed, so a failed
  step leaves the schedule where it was.
- `replay(run_id)` starts a new run and replays the stored fixture and the whole
  action log in order. The run id changes, the digest does not.

The report carries the fixture hash, the input payment and refunds, the dropped
provider events, every action with its tick and outcome, the final comparison and the
evidence. The engine block names the version and the resolved source commit, so a
digest is only comparable within one build. When the commit cannot be resolved it is
marked `unknown` and `commit_known` is false, and a comparison across builds is not
established.

The digest covers logical timing and action order. It excludes the run id and
wall-clock timestamps only.

Every bundled fixture has exactly one payment. The rules and the store can hold more
than one payment in a run, but a report is built per payment while evidence for the
other payments is still passed in, so a second payment would appear partly as
unmatched evidence. That is a known limit and isn't supported. The API only creates
single-payment runs.

```
python -m app.sim fixtures/duplicate_success.json
```

## Reconciliation (demo only)

This section describes the simulator. The integration API has its own lookup
route, where your backend records the answer. See [Integration API](#integration-api).

`runner.reconcile(run_id, refund_id, at_tick)` asks the simulated provider about one
refund at a logical tick. The tick defaults to the run clock and cannot move backwards.

A lookup also cannot move the clock past a scheduled delivery that has not been applied
yet. Example: a fixture has deliveries at tick 2 and tick 3, and the run is at tick 0
with neither applied. Only ticks up to the **next** delivery count, so a lookup at tick
2 is allowed and a lookup at tick 3 is refused, even though tick 3 is a delivery tick
later in the schedule. Allowing tick 3 would leave the run unable to apply the delivery
at tick 2, because that would move the clock backwards. After the delivery at tick 2 is
applied, the next unapplied delivery is tick 3, so a lookup at tick 3 becomes valid.
Once nothing is left to deliver any later tick works. A refused lookup writes nothing:
no observation, action, finding or
clock change. The page and the API both answer with a 400 that names the next delivery
tick.

The answer goes through the same ingest path as a webhook and is tagged `lookup`, so
the rules decide what it means.

- A success the provider never sent is recovered, and only then does the refund become
  succeeded.
- `unavailable` and `not_found` add a finding and no observation. The refund keeps its
  last known state. Neither one means failed.
- A lookup whose amount differs from the intent is quarantined as `amount_mismatch`.
- A lookup that contradicts an existing terminal observation produces
  `terminal_conflict`, and both observations remain visible.

A lookup never creates a refund and never changes provider truth. Repeating the same
refund and tick returns the recorded outcome and adds no evidence. The naive baseline
is webhook-only, so lookups do not reach it.

## Integration API

A trusted backend can register its own payment and refunds and submit already
normalized refund observations, then read the protected status. This is **not** a
payment provider webhook endpoint and it does not verify provider signatures. It sends a
refund only when you ask for that, see [Sending](#sending).

Every route needs the configured key in an `Authorization: Bearer` header. The key
comes from `INTEGRATION_API_KEY`. It is never accepted in a URL, never echoed in a
response, and never written to a tracked file. With no key configured the whole
surface answers 404, and the public demonstration keeps working without one.

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/workspaces` | create a workspace and its payment |
| POST | `/v1/workspaces/{id}/refunds` | register a refund. `retry_of` makes it a retry, `send` makes this app pay it |
| POST | `/v1/workspaces/{id}/refunds/{refund_id}/lookups` | record what the provider said when you asked |
| POST | `/v1/workspaces/{id}/refunds/{refund_id}/ask` | make this app ask its provider now |
| POST | `/v1/workspaces/{id}/deliveries` | submit one normalized delivery |
| GET | `/v1/workspaces/{id}` | protected status with evidence |

```bash
curl -X POST https://<host>/v1/workspaces \
  -H "Authorization: Bearer $INTEGRATION_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"provider":"psp_x","payment_id":"pay_1","captured_paise":100000}'
```

A delivery returns the recorded ingestion outcome and the refund's resulting status
separately, because a recorded delivery does not mean the refund succeeded:

```json
{"outcome":"accepted","recorded":true,
 "refund":{"refund_id":"R1","status":"succeeded","confirmed_paise":30000,
           "review_paise":0,"reasons":[]}}
```

Amounts are integer paise and must be sent as a JSON number. Strings, floats and
booleans are rejected. Identifiers are bounded to 64 characters and unknown fields
are refused. The route decides the origin: `/deliveries` always records a webhook and
`/lookups` always records a lookup, so a webhook cannot pass as a lookup.

Registering the same refund twice is a safe retry and answers 200 with
`already_admitted`. Changing the amount for an existing refund id is a 409 with
`refund_id_conflict`.

If your backend sends its own refunds, it also asks the provider itself and records the
answer through `/lookups`, and the service trusts it. Use a new `lookup_id` each time you ask.
Repeating one is a safe retry and records nothing.

### Sending

Start the server with `PROVIDER_URL` and register a refund with `"send": true`. The refund
is queued in the same transaction that admits it, and a background thread pays it.

1. Save a note that says we are about to ask, and commit it.
2. Ask the provider to pay, using our own reference for the refund.
3. Save the answer.

If the app dies between 1 and 3, the next run sees the note. It looks the refund up first,
and pays only if the provider has never seen the reference.

| `send` value | Meaning |
|---|---|
| `null` | your backend sends this refund itself |
| `open` | queued, being sent, or held because the evidence is in doubt |
| `done` | the provider answered and the answer is saved |
| `stuck` | eight tries and no usable answer, so a person has to look |
| `cancelled` | it was settled before it was ever sent, or a person decided it |

- Repeating an old request with `send` never starts a payment.
- The evidence is checked again just before paying. A retry whose original turns out to have
  worked waits for a person.
- Several servers can run at once. Each refund is held by one sender for 30 seconds.
- The provider must either remember references or answer lookups that are up to date. With
  neither, this design cannot promise one payment.
- Only the pretend provider in `app/sim/fake_provider.py` is connected. A real one needs a
  class with the same two methods as `HttpProvider` in `app/provider.py`.

`python tools/crash_drill.py` kills real sender processes at each step and counts payouts.

### Reviews

Set `REVIEWERS=asha:a-long-password,ravi:another-password` and open `/reviews`. Without it
the page answers 404. Passwords need at least 12 characters. A bad entry closes the page for
everyone until it is fixed.

The page lists refunds in `review` and refunds that are `stuck`. The person says whether the
customer was paid and how they know. `decided_by` in the API names them.

- A decision covers the evidence on the page. If something new arrives before it is saved,
  nothing is saved and the person is asked to look again.
- New evidence that disagrees with a saved decision sends the refund back to `review` with
  the reason `decision_outdated`. Repeats of old evidence do not.
- `paid_twice_paise` says how much went out twice when a refund and its retry were both paid.
- Passwords are sent with every request, so serve this page over HTTPS only. There is no
  limit on password guesses.

### Example client

`examples/integration_client.py` is a second application using the service. It imports
only `httpx`, `os` and `sys`, never the lab itself. Its notifications are synthetic,
but they travel through the real `/v1` API, so the rules, the cap, duplicate handling
and stored evidence are the ones the service actually applies.

```
python -m pip install httpx
set LAB_BASE_URL=http://127.0.0.1:8031
set INTEGRATION_API_KEY=your-key
python examples/integration_client.py
```

The key is read from the environment and sent only in the `Authorization` header. It
is never printed, never placed in a URL, and never echoed from an error. The client
walks one workspace through a captured payment of 100000 paise, a 30000 paise refund,
the same success event delivered three times under three attempt ids, an identical
retry, and a later pending event, printing the confirmed amount after each step.

`examples/safe_retry.py` uses the same settings. It retries a failed refund, then shows
what happens when the original turns out to have worked.

`tests/test_integration_client.py` drives this exact flow through the real `/v1` routes
in process, so the client logic is covered by the test suite. A run against a live
server additionally needs that server started with `INTEGRATION_API_KEY` set; without
it every `/v1` path answers 404 and the example exits with a clear message rather than
fabricating a result.

### Hyperswitch adapter

`POST /webhooks/hyperswitch` accepts a Hyperswitch refund webhook, verifies it and
hands it to the same processing service every other delivery uses. No refund rules are
duplicated in the adapter.

- The signature is HMAC-SHA512 over the exact raw request body with
  `HYPERSWITCH_WEBHOOK_SECRET`, hex encoded in `X-Webhook-Signature-512`, compared in
  constant time before the body is parsed. A tampered body and a wrong digest are both
  401 with nothing written.
- The route answers 404 unless the secret, workspace, merchant and
  payment are all configured. `/v1` bearer auth is unchanged and separate.
- `HYPERSWITCH_WORKSPACE_ID`, `HYPERSWITCH_MERCHANT_ID` and
  `HYPERSWITCH_PAYMENT_ID` are set in configuration. A body naming another
  merchant or payment is 403, and a `workspace_id` field in the body is ignored.
- `event_id`, `refund_id`, amount and currency come from the payload
  unchanged. One attempt id is generated per received delivery, `hs:<event_id>:<n>`,
  so three deliveries of one event are recorded as three attempts and one event.
- The payment and refund intent must already exist. A notification
  never registers either and never rewrites an intended amount.
- Only `refund_succeeded` and `refund_failed` are accepted,
  and `event_type` must agree with `content.object.status`. `refund_review`, any other
  status, and any currency other than INR are refused with 422 rather than coerced.
  An INR amount that differs from the intent is passed through, so the existing
  processor records it as review evidence.

`docs/samples/hyperswitch-refund-succeeded.json` is a **documented sample**, built from
the official outgoing webhook envelope and refund object schema. It was not captured
from a live Hyperswitch instance.

### Measured over HTTP

The adapter has been run against a local server over HTTP, using that sample signed
with a disposable secret. It was **not** sent by a live Hyperswitch instance.

| Check | Result |
|---|---|
| First delivery of the event | `accepted`, `hs:evt_hs_demo_refund_1:1`, confirmed 30000 |
| Second and third delivery | `duplicate_event`, attempts `:2` and `:3`, confirmed still 30000 |
| Bad signature | 401, no write |
| Tampered body with the original signature | 401, no write |
| Two further delivery rounds | all `duplicate_event`, attempts `:4` to `:6` |
| Server records after six deliveries | one accepted observation, six attempts, one intent, no findings |
| Final status | `succeeded`, confirmed 30000, review 0 |

A second round of deliveries only produced duplicates, which is correct for an event
that had already been applied.

### Running the adapter demo

`tools/hyperswitch_demo.py` has three modes and each states what it expects:

```
set LAB_BASE_URL=http://127.0.0.1:8031
set INTEGRATION_API_KEY=<server value>
python tools/hyperswitch_demo.py prepare

:: after restarting the server with HYPERSWITCH_* set
set HYPERSWITCH_WORKSPACE_ID=<id from prepare>
set HYPERSWITCH_WEBHOOK_SECRET=<server value>
python tools/hyperswitch_demo.py deliver    :: accepted, duplicate_event, duplicate_event
python tools/hyperswitch_demo.py repeat     :: duplicate_event three times, total unchanged
```

The client terminal needs `LAB_BASE_URL`, `INTEGRATION_API_KEY`, and for the delivery
modes also `HYPERSWITCH_WORKSPACE_ID` and `HYPERSWITCH_WEBHOOK_SECRET`. The tool stops
before sending anything if the workspace id is missing, because without it there is no
final status readback. A repeat also fails if the workspace has not been delivered to
yet, or if the confirmed total moves.

A genuine sandbox delivery still needs an account, an INR capable connector and a
public HTTPS endpoint. This adapter is verified against a documented payload over HTTP,
not against Hyperswitch itself.

### Measured against a live server

Run over HTTP against a local server started with a disposable test key, one
workspace, no fixtures. The server's own records, read back through `GET
/v1/workspaces/{id}` and from its database, showed:

| Claim | Evidence |
|---|---|
| Registration succeeds | one intent `R1` of 30000, `admitted_paise` 30000, `accepted` |
| Three deliveries confirm once | `a1` accepted, `a2` and `a3` `duplicate_event`; confirmed 30000, not 90000 |
| Identical retry not recorded | four delivery rows total, `a1` present once; the retry returned `recorded: false` |
| Later pending does not undo success | `a4` with event `E9` accepted as `pending`; refund still `succeeded`, confirmed 30000 |
| No fixture involved | `fixture_text` empty, zero demo action rows, run kind `integration` |
| Surfaces stay separate | `/runs/{id}` and `/api/runs/{id}` both 404 for this workspace |
| Key enforced | no key 401, wrong key 401 |

Final status: one refund, 30000 confirmed, 0 under review, no findings and no
unmatched deliveries.

The demo pages and the demonstration API cannot reach integration data. A demo route
pointed at an integration workspace answers 404, so there is no path to user data
without the key, and no path to a simulated lookup over it.

Identity is scoped to one workspace and one provider. The same provider event id in
two workspaces is two independent observations. Deduplication is not promised across
workspaces.

## Pages

Four destinations: **Overview** (`/`), **Story** (`/story`), **Demo** (`/walkthrough`) and
**Integrate** (`/integrate`). `/reviews` is not linked, because it needs a sign in. The visual system is a dark charcoal canvas with a navigation rail on
desktop that becomes a top bar on narrow screens, one accent green for confirmed
amounts and amber for amounts under review.

The demo console leads with one refund summary: status, confirmed amount and amount
under review. Processing controls and the notification history follow, so both fit on
the first screen at a normal desktop size. The naive comparison is a collapsed panel
whose summary line already shows both totals, so the difference is easy to
open during a demo and the timeline stays in view. Longer explanations, evidence,
identifiers and the full comparison sit behind disclosures.

Every figure is rendered from the same report the JSON API returns. Nothing is
precomputed for the walkthrough, and a scenario's explanation never asserts a current
total before the deliveries run.

A run page offers Step, Run to end, Reconcile, Replay and Download evidence.

Every number on the page comes from a `RunReport` built in `app/lab_service.py`.
Templates format values, they never calculate them, so the page and the evidence
download cannot disagree.

The JSON API mirrors the page:

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/scenarios` | fixture list |
| POST | `/api/runs` | start a run |
| GET | `/api/runs/{id}` | full report |
| POST | `/api/runs/{id}/step` | apply one delivery, needs `expected_cursor` |
| POST | `/api/runs/{id}/run` | apply the rest |
| POST | `/api/runs/{id}/reconcile` | ask the provider about a refund |
| POST | `/api/runs/{id}/replay` | replay into a new run |
| GET | `/api/runs/{id}/evidence` | report download |

Errors return an HTML page for routes and JSON for `/api`, with the same status code.
Unknown runs and scenarios are 404, a stale cursor is 409, an invalid lookup including
one past the next delivery is 400, and a lookup that goes stale while the provider is
being asked is 409.

A step response carries an `outcome`. Repeating a delivery attempt with identical
content returns the recorded outcome with `applied: false`. Reusing an attempt id with
different content returns `attempt_conflict`: the original row is untouched, neither
projection moves, and the attempted payload is kept as finding evidence. That is a 200
rather than a 409, matching how a reused event id with a different payload is already
handled. A 409 is reserved for a conflict with the run's current state, where retrying
against fresh state is the right advice.

Each distinct conflicting claim gets its own finding, keyed by the attempt id and a
digest of the claim, so a second and third conflict do not overwrite the first.
Repeating an identical conflicting claim is idempotent.

A lookup result is used only if the run has not moved past it. The check runs twice:
before asking the provider, and again inside the write transaction that records the
result. The provider call happens outside the database lock, so a delivery can be
applied in between; when that happens the result is stale, nothing is written, and the
caller gets a 409.

The frontend is server-rendered HTML with a small amount of JavaScript that disables
a submitted button and shows a busy note. A separate frontend framework would give
partial updates and richer local state, at the cost of a second toolchain, a build
step, and a second place where a refund number could be computed. This page is a
table and a few buttons, so the reload is cheap and keeping every number in the
backend is worth more.

## Browser check

Development only, not part of the test suite:

```
python -m uvicorn app.main:app --port 8010
python tools/browser_check.py
```

It drives a local browser through the picker, a stepped run, duplicates, a lookup
recovery, an unresolved conflict, the loading state, the evidence download and both
error pages. Set `LAB_BROWSER_CHANNEL` to `chrome` or leave it empty for bundled
Chromium.

## Hosting the public demo

The live demo is one free Render web service with SQLite inside the container. Pushing to
`main` redeploys it, because `render.yaml` sets `autoDeploy`. It has no API key, provider or
reviewers configured, so only the demo pages work there.

### What storage does and does not survive

Runtime files live in the container's writable layer, and what happens to that layer
depends on how the container is handled.

- `docker restart` on the same container keeps the layer, so a local restart keeps
  the database.
- Replacing the container does not. A redeploy, a new image, or a platform restart
  that recreates the container starts from the image, so stored runs are gone.
- The free instance sleeps after a period of inactivity and starts again on the next
  request. Do not rely on stored runs surviving that.

Every run is short lived and starts from a bundled fixture, so the demo
still works after stored runs are lost. A restart during a demo means the link needs one request
to wake, and any run created before it must be started again.

### Other notes

- There is one instance and one SQLite file. No external database.
- WAL on a mounted network volume is unverified. SQLite needs shared memory for
  WAL, and network-backed volumes can fall back to a rollback journal. That is why
  `/health` distinguishes `degraded` from `error` instead of failing the whole site
  when `journal_mode` is not `wal`.
- The image has no browser tooling. Playwright is a dev extra and `tools/` is not
  copied, so the runtime has no test dependency.

The shape of public input is bounded: a scenario name that must exist in the
bundled list, a run id, an integer cursor and an integer tick, with no free text and no
upload. The number of runs is not bounded. Any visitor can create runs indefinitely,
at roughly 2 KB of database each, and there is no rate limit or eviction. A single
public instance would need one before it faced real traffic; it has none today.

## Tests

```
python -m pytest
```

This uses SQLite. To run the same tests on PostgreSQL, point them at a server. Each test
gets its own empty schema and removes it afterwards.

```
docker run --rm -d -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 postgres:16-alpine
set TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres
python -m pytest
```
