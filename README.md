# BehaviorDiff

A change-aware differential testing engine. Run two versions of an application under identical conditions, execute behavioral workflows against both, and compare what actually changed — HTTP responses, database state, and outbound calls.

**AI proposes, deterministic code verifies.** The engine produces correct findings without AI. AI improves coverage and classification.

## Demo

See BehaviorDiff detect unintended changes in checkout behavior, including an unexpected payment authorization and a cleared discount.

https://github.com/user-attachments/assets/daa9bcf0-c1a5-44b2-9287-6eba7ca1141c

## What it does

You point BehaviorDiff at two running versions of the same app (base and target), give it a manifest describing what to test and what to observe, and it tells you exactly what's different — with raw evidence, not assertions.

The observation surface is configured, not assumed. You choose which HTTP routes to exercise, which database datasets (tables for Postgres and MySQL, collections for MongoDB) to snapshot, and which outbound services to mock. Noise (timestamps, generated IDs, record ordering) is suppressed by measurement and by identity-aware matching, not by rules alone.

It runs from the CLI or from a web dashboard, which triggers runs, streams their progress live, and keeps every run around to look at afterwards.

## Architecture

```
CLI (cli.py)                      Web API (web/api.py)
    │                                  │
    ├── --init: scan repo →            ├── POST /api/runs/trigger
    │   AI generates starter manifest  └── WS /api/runs/{id}/stream
    │                                  │
    └──────────────────┬───────────────┘
                       │  Both drive the same pipeline (engine/pipeline.py),
                       │  a generator that yields progress events as it goes
                       ▼
Manifest parser (engine/manifest.py)
    │  Pydantic validation, extra="forbid" to catch typos
    ▼
Orchestrator (engine/orchestrator.py)
    │  Docker lifecycle: build images, start containers,
    │  separate database (Postgres, MySQL, MongoDB or SQLite) per version, wait for healthchecks;
    │  reset both versions to their seeded state between calibration runs
    ▼
Calibration (engine/calibration.py)
    │  Run the workflows N times per version (normalize.calibration_runs,
    │  default 3); fields that vary across identical runs are nondeterministic
    ▼
Runner (engine/runner.py)
    │  Execute workflows against both versions in lockstep
    │  Dual-track variable capture (each version gets its own)
    ▼
Observers (engine/observers/)
    │  http.py:     request/response comparison
    │  datastore.py: shared snapshot model, delta-of-deltas matching
    │  postgres.py / mysql.py: per-engine snapshot (key fields + records)
    │  proxy.py:    outbound call recording, mock responses, call matching
    ▼
Identity-aware matching (engine/identity.py, matching.py, bodies.py)
    │  Generated IDs map one-to-one, fixed IDs compare exactly, values
    │  compare type-strictly; records, calls and list elements pair by
    │  identity, never by position (docs/design/identity-matching.md)
    ▼
Comparator (engine/comparator.py)
    │  Unifies all observer diffs into structured findings, suppressing
    │  ignore rules and measured nondeterminism alike
    ▼
AI Layer (ai/)
    ├── intent.py:       git diff → structured intent (what the change claims to do)
    ├── classifier.py:   findings + intent → intended / suspicious / noise labels
    ├── workflow_gen.py:  diff + routes → proposed test workflows
    ├── manifest_gen.py: repo scan → starter manifest with accurate request bodies
    └── scaffold.py:     extract routes and tables from code (heuristic, not a parser)
    │
    ▼
Store (web/store.py)
    │  Every run — CLI or web-triggered — persisted to SQLite,
    │  result and event stream together
    ▼
Dashboard (web/frontend/)
       React SPA: findings, sequence diagram, blast radius, timeline
```

## Install

BehaviorDiff requires Python 3.12 or later.

```bash
python -m pip install behaviordiff
behaviordiff --help
```

## Quick start

### What a v1 comparison needs

BehaviorDiff v1 compares a Dockerized HTTP application at two Git refs. To
run a comparison, you need a manifest, two reachable Git refs for the app, and
at least one workflow made of ordered HTTP request steps. Docker must be
installed, running, and allowed to build images and start containers.

Database observation (Postgres, MySQL, MongoDB or SQLite) and outbound-service mocking are
optional manifest features. An `ANTHROPIC_API_KEY` is only needed for `--init` and other
AI-assisted features; deterministic comparisons do not require it.

### 1. Generate a manifest

Point BehaviorDiff at any repo with a Dockerfile and HTTP routes:

```bash
export ANTHROPIC_API_KEY="sk-ant-..."
behaviordiff --init ./your-app --base-ref main --target-ref your-branch
```

It scans the repo, reads the route handlers, and writes a `behaviordiff.yaml` with workflows that match the actual request schemas.

The model sees the source of every route-declaring file, each cut at 500 lines,
up to 96 KB in all. When a repo has more than that, files with a POST, PUT or
PATCH route are sent first. The scan summary says how many were sent
(`Source sent: 9 of 12 route files; left out: ...`), and the model is told to
leave every route whose source it did not see out of the workflows. If no file
fits whole, the first one in that order is cut to fit, so some source is always
sent, and the summary warns that it was partial.

**What is detected, and by what.** The database is decided by code, not by the
model. The scan looks for each supported database's driver in the dependency
files (`requirements*.txt`, `pyproject.toml`, `Pipfile`, `package.json`,
`go.mod`, `Gemfile`), its image in a docker-compose file, and its connection
URL in source, `.env*` and config files: any of these is strong evidence. An
import that is common elsewhere too (Python's built-in `sqlite3`) is weak.
Test code (`tests/`, `test/`, `spec/`, `test_*.py`, `*_test.py`, `*_test.go`,
`conftest.py`, `*.test.*`, `*.spec.*`), development dependencies and in-memory
URLs are never evidence.

| The scan finds | The manifest gets |
|---|---|
| strong evidence for exactly one database | that `database.type` |
| no strong evidence, weak evidence for exactly one | that `database.type`, with a `# TODO: confirm` naming the evidence |
| nothing, or several databases | no database section, and a `# TODO` listing each candidate with its `file:line` |

The code also sets `database.seed` (a seed file in the database's format,
`.sql` or MongoDB's `.json`, preferring one named like a seed; otherwise
`seed.sql` / `seed.json` with a TODO to create it) and, for MongoDB,
`database.name` when the code uses a literal database name (`client["shop"]`).
The model proposes the workflows, `observe_datasets` (from the tables or
collections the scan found) and `normalize`. It sees the chosen seed file's
start (its first 200 lines or 16 KB, whichever is smaller, with a note when
that cuts it short) and is told to use values that exist in it, real SKUs and
ids, instead of placeholders.

If the generated manifest does not validate (a path in JSONPath rather than
the engine's syntax, say), `--init` still writes it for you to fix, prints the
validation error, and exits 1, so a script that runs `--init` and then a
comparison stops there.

**What you must check.** Read every `# TODO:` line. Besides the ones above:

- code that chooses its own database location instead of reading the engine's
  env vars (a SQLite `connect("./app.db")`, a literal MongoDB database name) is
  listed by `file:line`: each version would share that location, or miss the
  database the engine seeded. Make it read the env var.
- an app that reads none of the env vars the engine sets for its database
  (`DATABASE_URL`, `PGHOST`..., `MYSQL_HOST`..., `MONGODB_URI`/`MONGODB_DB`,
  `SQLITE_PATH`) is warned about. A settings class that reads them implicitly
  is invisible to the scan; ignore the warning then.
- the workflows and observed datasets are proposals: run them once against
  the same ref on both sides (`--base-ref main --target-ref main`); it should
  report no findings. `normalize.calibration_runs: 1` makes that first run
  quicker, with noise suppressed by the manifest's rules alone.

You can also write a manifest yourself; see the [manifest contract](#manifest-contract).

### 2. Run a comparison

```bash
behaviordiff behaviordiff.yaml
```

BehaviorDiff builds and runs each ref under the conditions in the manifest,
then compares the configured observations.

#### Example CLI output

```
$ behaviordiff manifest.yaml \
    --base-url http://localhost:8001 \
    --target-url http://localhost:8002 \
    --base-db-dsn "postgresql://...@localhost:55432/shop" \
    --target-db-dsn "postgresql://...@localhost:55433/shop"

  4 finding(s):

  [~] http | POST /api/carts: headers changed: date
      workflow: checkout-with-discount-and-invalid-address, step 0

  [~] http | POST /api/checkout: status 500 -> 400; body changed
      workflow: checkout-with-discount-and-invalid-address, step 2

  [+] database (postgres) | record inserted into carts
  [-] database (postgres) | record deleted from carts

  Ran 1 workflow(s), 3 step(s) in 0.18s
```

### Development demo (source checkout only)

The following demo setup is for contributors working from a source checkout.
It creates the generated demo repository used by the checked-in manifests.

```bash
python demo/build_demo_repo.py
```

The engine compares two git refs, so the demo needs a repository with real
history. This generates one in `demo/.demo-repo` (gitignored): `main` is
`demo/shop-api`, and each scenario branch applies one overlay from
`demo/variants/` on top of it, so `git diff main..fix/checkout-validation` is
exactly the change a reviewer would see. Re-run it after editing either.

That's all the setup a full run needs — the engine builds an image per ref,
starts a Postgres per version, and tears it all down afterwards:

```bash
behaviordiff demo/manifests/scenario1-checkout-validation.yaml
```

Or trigger it from the dashboard at `/runs/new` and watch the events stream in.

Either way the run is saved, so anything you run from the CLI also shows up in
the dashboard — open `/runs` and click it to get all four views of the run. See
[Web dashboard](#web-dashboard) for how to start it.

### 3. Or run against already-started versions

To skip orchestration and compare two containers you started yourself:

```bash
cd demo && docker compose up -d
```

`docker-compose.yaml` runs base (port 8001), target (port 8002), separate
Postgres instances (ports 55432, 55433), and a payment mock. `base` builds from
`demo/shop-api`; `target` builds from `demo/.demo-build/fix-checkout-validation`,
which step 2 also materializes — point it at another `.demo-build/fix-*`
directory to compare a different scenario.

After editing the demo app source or `demo/shop-api/seed.sql`, restart with:

```bash
cd demo && docker compose down -v && docker compose up --build
```

`down -v` drops the Postgres volumes — the seed only runs on an empty data
directory, so without it the old database survives and your `seed.sql` edits are
ignored. `--build` rebuilds the images so source changes are picked up. Skip
either one and the containers come back up with the previous behavior, silently.

Then:

```bash
behaviordiff demo/manifests/scenario1-checkout-validation.yaml \
  --base-url http://localhost:8001 \
  --target-url http://localhost:8002 \
  --base-db-dsn "postgresql://postgres:postgres@localhost:55432/shop" \
  --target-db-dsn "postgresql://postgres:postgres@localhost:55433/shop" \
  --verbose
```

### 4. Add AI classification (optional)

```bash
git diff main..fix/checkout-validation > /tmp/change.diff

behaviordiff manifest.yaml \
  --base-url http://localhost:8001 \
  --target-url http://localhost:8002 \
  --diff /tmp/change.diff \
  --pr-description "Return 400 instead of 500 on incomplete address"
```

Each finding gets labeled `[intended]`, `[suspicious]`, or `[noise]` with reasoning.

## GitHub Action

BehaviorDiff can run in another repository's pull-request workflow. Add the
manifest and workflow below. This example uses the stable `v0.1.0` tag; for
stronger supply-chain pinning, replace it with that release's immutable commit
SHA.

```yaml
name: BehaviorDiff
on: pull_request

jobs:
  behaviordiff:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: abheeshtroy/BehaviorDiff@v0.1.0
        with:
          manifest: behaviordiff.yaml
          base-ref: ${{ github.event.pull_request.base.sha }}
          target-ref: ${{ github.event.pull_request.head.sha }}
      - if: always()
        uses: actions/upload-artifact@v4
        with:
          name: behaviordiff-results
          path: behaviordiff-results/
```

The repository also contains this consumer-ready example at
`examples/github-actions/behaviordiff.yml`.

### Manifest contract

The manifest is YAML with these required sections:

```yaml
app:
  name: shop-api
  start: uvicorn app.main:app --host 0.0.0.0 --port 8000
  port: 8000
  healthcheck: /health
compare:
  repo: .
  base_ref: main
  target_ref: feature
workflows:
  - name: health
    steps:
      - method: GET
        path: /health
```

`app` describes a Docker-built HTTP service. `compare.repo` is the app
directory relative to the manifest (default `.`); `compare.base_ref` and
`compare.target_ref` are Git refs. Each workflow has ordered HTTP steps, with
optional JSON bodies and captures. Optional `database` config observes
Postgres or MySQL tables or MongoDB collections (`database.type: postgres | mysql | mongodb`), `outbound` config mocks external HTTP services, and
`normalize` controls noise suppression. Unknown keys are rejected.
The engine describes database state in family-neutral terms, so the same
manifest and API fit SQL and document stores alike: a
**dataset** is a named group of items (a table), a **record** is one item (a
row), and its **key fields** identify it (the primary key columns). The
dashboard shows each engine's native words — table and row for Postgres and
MySQL, collection and document for MongoDB — while the manifest, the API and the CLI output use the neutral ones.
`database.observe_datasets` is optional: omit it (or leave it empty) and every
user table in the connected database/schema is observed — base tables only, no
views, nothing from the system catalogs, each version discovering its own. A
discovered table without a primary key is skipped with a warning, since records
are matched by key; a table you list explicitly without one still fails the
run, with an error naming the table and asking for a primary key (exit code 2). Observing everything reads every row of every table on each snapshot, so
on a large schema, list the tables that matter.
Before each after-snapshot the observed datasets are read until two consecutive
reads match, so writes an app makes after it has answered (a background task, a
queue consumer) are captured: `database.settle_interval` (default `0.25` s) is
the wait between reads and `database.settle_timeout` (default `5` s) caps it,
logging a warning if the datasets never went quiet; `settle_timeout: 0` takes a
single snapshot. A write delayed by longer than one interval after the previous
change is not waited for.
If, in the comparison run, every observed dataset holds the same records before
and after the workflows in both versions, the run carries a `database_untouched`
notice: no workflow changed the observed database. That is expected when the
workflows only read; if the app writes data, check that it uses the connection
the engine gives it (the notice names it: for SQLite, the file at `SQLITE_PATH`,
not a path in the app's own code). It is informational, never a finding.
Capture selectors must name a response-body field, such as `$.cart_id`; whole-response
selectors `$` and `$.` are not supported.

### Action inputs and behavior

The composite action accepts `manifest` (`behaviordiff.yaml`), required
`base-ref` and `target-ref`, `fail-on-findings` (`false`), `python-version`
(`3.12`), and `upload-artifact-name` (`behaviordiff-results`). The last input is
the artifact-name convention for the caller workflow; the action always writes
`behaviordiff-results/result.json` and `summary.md` for upload.

It installs BehaviorDiff from the action's own source directory, verifies that
Docker is available, and runs against the checked-out caller repository. Docker
must be installed, running, and permitted to build images and start containers;
the manifest's app Dockerfile and commands are executed by Docker, so review
manifests before enabling the workflow. No secrets are required by the Action.

Exit behavior is preserved: `0` means no findings, `1` means findings, and `2`
means setup or orchestration failure. The Action only fails the job for status
`1` when `fail-on-findings: true`; setup/orchestration failures always fail.
The JSON and Markdown files remain available for an `if: always()` artifact
upload even when findings are present.

### Offline BehaviorDiff Review

Pass `--report` to write an interactive, self-contained review alongside the
normal CLI output:

```bash
behaviordiff behaviordiff.yaml --report behaviordiff-results/report.html
```

`report.html` contains the real comparison evidence and opens directly from
disk without a server or network access. The GitHub Action writes the same
review and a redacted `behaviordiff-results/result.json` into the artifact
directory automatically. Both use the same redaction policy for common
secret-like field names and headers (including
authorization, cookies, passwords, tokens, API keys, and session IDs), bearer
credentials, and secret-like URL query parameters. In contrast, local CLI
`behaviordiff manifest.yaml --json` remains the canonical raw machine-readable
result and is not automatically a secret-management boundary. This is defense
in depth: normalization and ignore rules are not a complete privacy boundary,
so review artifacts should still be handled according to your project's data
policy.

The example uses the standard `pull_request` event. Fork pull requests run with
the fork's head SHA and the base SHA supplied by GitHub, but do not receive
repository secrets; this workflow does not need secrets, does not comment on
PRs, and does not use `pull_request_target`. A fork must provide a compatible
Dockerfile, manifest, and Git history for the comparison to succeed.

## Demo scenarios

The repo ships with three seeded scenarios against a FastAPI shop API, each with a planted bug. Every scenario is one branch of the generated demo repository, changing exactly one module:

| Scenario | Branch changes | Intended | Seeded bugs |
|---|---|---|---|
| checkout-validation | `app/checkout.py` | 400 instead of 500 on a bad address | Payment authorized before validation; discount cleared on rejection |
| retry-logic | `app/fulfillment.py` | Retry queueing the fulfill job | Duplicate background jobs created |
| response-cleanup | `app/orders.py` | Rename `total` → `amount`, change type | `GET /api/orders/{id}/receipt`, an untouched consumer, 500s on the renamed fields |

The app records every payment authorization in `payment_calls`, which
scenario 1 observes — that's how "it charged the customer before rejecting the
address" becomes visible to a database observer.

Outbound HTTP is observed too: for each service in a manifest's `outbound`
block, the orchestrator starts one recording proxy per version, points that
version's app at it through the service's `env_var` (default
`OUTBOUND_<SERVICE_NAME>_URL`), and serves the manifest's `mock_responses`. The
pipeline then diffs the recorded calls between base and target. The demo app
reads its provider from `PAYMENT_URL` and approves in-process when that is unset.
The outbound benchmark cases (`bench12`–`bench14`) set `env_var: PAYMENT_URL`, so
their payment calls go through the proxy and are diffed; `bench27` does the same
for the warehouse with `env_var: WAREHOUSE_URL`. The three scenario
manifests leave `PAYMENT_URL` unset, so they use the in-process stub and rely on
`payment_calls`.

### Datastores: Postgres, MySQL, MongoDB and SQLite

The database surface is engine-neutral. Findings on it have category
`database`, and each one records the engine it came from in `database_type`
(`postgres`, `mysql`, `mongodb` or `sqlite`), which is what the dashboard and report badge it with.
Set `database.type` in the manifest. Each type is one datastore adapter
(`engine/datastores/`), which starts one database per version from its default
image (`postgres:16-alpine`, `mysql:8.4` or `mongo:8.0`) or from `database.image` if the
manifest sets one, seeds it from `database.seed`, and publishes its port on
127.0.0.1 only. SQLite has no server, so it differs: see [SQLite](#sqlite) below. The image a run used is recorded in its metadata
(`database_image`) and shown in the report beside the engine's name. The app gets `DATABASE_URL` plus the
engine's usual variables (`PG*` for Postgres, `MYSQL_*` for MySQL, `MONGODB_URI`
and friends for MongoDB). A MySQL
seed file runs as one multi-statement query, so client-side commands such as
`DELIMITER` are not supported.

Images each adapter is tested with, by the benchmark:

| `database.type` | Images |
|---|---|
| `postgres` | `postgres:16-alpine` (default), `postgres:13-alpine` (case 34) |
| `mysql` | `mysql:8.4` (default), `mariadb:11.4` (case 33) |
| `mongodb` | `mongo:8.0` (default), `mongo:7.0` (case 48) |
| `sqlite` | `python:3.12-alpine` (default; the reader, not the app; cases 54-60) |

Other images of the same database may work, but are untested. Postgres older
than 13 is refused before any workflow runs, since resetting a database between
calibration runs uses `DROP DATABASE ... WITH (FORCE)`.

How far MySQL support goes, stated plainly: the engine supports it end to end
(container, seeding, primary-key discovery scoped to the connected database,
row snapshots, and the same diffing Postgres uses). It is exercised by unit
tests, an opt-in integration test (`BEHAVIORDIFF_INTEGRATION=1 pytest
tests/test_integration_mysql.py`), and one demo scenario: `demo/stock-api-mysql`
with benchmark case 18 (`bench18-mysql-skip-stock-decrement`), where an order
stops reserving its stock and only the MySQL row diff shows it, and case 33,
the same scenario on MariaDB 11.4. It has not been validated against
real-world MySQL applications, large schemas, or other MySQL or MariaDB
versions. Of the sixty benchmark cases, forty run on Postgres, one
of them (case 34) on Postgres 13, eleven on MongoDB and seven on SQLite
(below).

#### MongoDB

`database.type: mongodb` runs one `mongod` per version as a **single-node
replica set** (`mongod --replSet rs0 --bind_ip_all`), initiated once per
container with the container as its one member. A replica set because
transactions and change streams need one: a standalone server rejects a
transaction ("Transaction numbers are only allowed on a replica set member"),
so an app using `with_transaction` would fail under the engine and work in
production. Every connection string carries `directConnection=true` (the app
gets `mongodb://<container>:27017/<db>?directConnection=true`, the engine
`mongodb://127.0.0.1:<port>/<db>?directConnection=true`), so no driver tries
to discover other members. The app gets the URI as `DATABASE_URL`,
`MONGODB_URI`, `MONGODB_URL`, `MONGO_URL` and `MONGO_URI`, and the database
name as `MONGODB_DB` and `MONGO_DB`.

**No authentication.** With a replica set, authentication also requires a
keyFile shared by its members, and the credentials would be public anyway
(they would sit in the engine's source). The port is published on 127.0.0.1
only, like every adapter's.

**`database.name`** (default `behaviordiff`) names the database the app and
the engine use. Only MongoDB accepts another name; Postgres and MySQL refuse
any but the default with a clear error.

**Seed format.** `database.seed` is a JSON file in MongoDB Extended JSON
(parsed with `bson.json_util`, so `{"$oid": ...}`, `{"$date": ...}`,
`{"$numberLong": ...}` work):

```json
{"collections": {
  "products": {
    "documents": [{"_id": {"$oid": "64b000000000000000000001"}, "sku": "MUG-BLACK", "price": 1200},
                  {"sku": "HAT-RED", "price": 2000}],
    "indexes": [{"keys": [["sku", 1]], "unique": true}]
  }
}}
```

Each collection, in file order, is created (even with no documents), given
its indexes (any other key in an index entry is passed to `create_index`),
and has its documents inserted in order. A document without an `_id` gets
one from the engine, never the server: an ObjectId whose timestamp is
2020-01-01T00:00Z, whose middle five bytes are fixed, and whose counter is the
document's position in the whole file (from 0). Both versions and every
reseed get the same ids, so they are fixed ids, compared exactly; and they
increase in file order like real inserts. Errors name the collection and the
document's position.

**Reset** between calibration runs drops every database except MongoDB's own
(`admin`, `local`, `config`), not only `<db>`: an app that wrote elsewhere
must not carry that state into the next run. The replica set configuration
(in `local`) stays.

**What is observed.** Every collection is a dataset keyed by `_id`; a
collection that doesn't exist reads as empty. Omit `observe_datasets` and the
collections are listed before the workflows and again after them, so the ones
the app creates on its first write are observed too, against an empty
before. Views and time-series collections are not observed; each is named in
an `unobserved_collection` notice. A database other than `<db>` that holds
data after the workflows is named in an `unobserved_database_written` notice.
An `observe_datasets` entry neither version ever had raises
`dataset_never_seen` (a typo would otherwise observe an empty collection in
silence). Values are read type for type: an ObjectId, an Int64, a Decimal128
and a UUID each keep their own kind, so a value whose type alone changes (an
ObjectId stored as its hex string, an int32 promoted to an int64, an int
rewritten as a double) is a finding, and its saved evidence shows both kinds
(`{"$oid": ...}` beside the plain string). In a MongoDB run, a plain string of
24 lowercase hex digits (an ObjectId in a response or an outbound body) is an
identifier; see [docs/design/identity-matching.md](docs/design/identity-matching.md).

How far it goes: `demo/orders-api-mongo` and benchmark cases 38-48 (eight
regressions and three controls, case 48 on `mongo:7.0`), plus unit tests. It
has not been validated against sharded clusters, `mongodb+srv` deployments in
attach mode, or large collections (every document of every observed
collection is read on each snapshot).

#### SQLite

`database.type: sqlite` is for an app that opens a database file itself.
There is no server, so each version gets a **named Docker volume** instead of
a database container, mounted at `/data` in that version's app container. The
app is told where the file is in `SQLITE_PATH` and `DATABASE_PATH`
(`/data/app.db`) and in `DATABASE_URL` (`sqlite:////data/app.db`); it must open
the file at that path.

**The engine never reads the file from the host.** A bind mount would put
Docker Desktop's file sharing between SQLite and the file, which breaks
SQLite's locking, and a WAL-mode database keeps shared memory beside the file
that cannot cross it. So each version also gets a **reader container**, from
`database.image` (default `python:3.12-alpine`), mounting the same volume and
running `sleep infinity`. Seeding, resetting and every snapshot run inside it
through the Docker SDK (`engine/observers/sqlite_script.py`). The image must
provide `python3` with the `sqlite3` module; the run checks before any
workflow and fails with that reason if it doesn't. The SQLite library that
reads the file is the reader's, so the run records its version in metadata
(`database_version`, e.g. `3.49.2`) and the report shows it after the image.

**The reader's SQLite and the app's.** The app writes the file with its own
SQLite library (its language runtime's or its driver's), and the reader opens
it with the reader image's. SQLite's file format is backward compatible, so a
reader on a newer SQLite opens a file written by an older one: the default
reader is new enough for nearly every app. The other way round is the rare
case: an app on a newer SQLite than the reader that uses a feature the
reader's version doesn't know (a newer schema construct, say) can write a file
the reader can't open. The run then fails loudly with SQLite's own message
naming the file, rather than reading it partially. To fix it, set
`database.image` to a reader image with a newer SQLite (any image with
`python3` and its `sqlite3` module); the report's `database_version` shows the
reader's version, for comparing with the app's.

**Seed format.** `database.seed` is a SQL script, run once with `sqlite3`'s
`executescript` on a new `/data/app.db` before the app starts. An error
anywhere in it fails the run.

**Reset** between calibration runs deletes `app.db` and its `-wal`, `-shm` and
`-journal` files while the apps are stopped, and the file is seeded again.

**What is observed.** Every table is a dataset keyed by its declared primary
key. A snapshot reads a copy taken with SQLite's backup API from a read-only
connection, so it is consistent even while the app writes, and it sees what a
WAL-mode app committed but has not yet checkpointed. Values are compared by
the **storage class** SQLite holds them in, not by the column's declared type:
a column declared without a type stores `2` and `"2"` as different values, so
a version that starts writing the text `"2"` where it wrote the integer `2` is
a finding. Blobs keep their own kind and show as base64 in saved evidence.

A column whose declared type is `JSON` (any case) has its text values parsed
and compared field by field, as Postgres `JSONB` is, so a noisy field inside
the JSON (a timestamp) is set aside on its own, calibration measures it per
path, and re-serializing the same value (key order, spacing) is no change.
Text there that does not parse is compared as a whole string, and the run gets
a `json_unparsed` notice naming the table, column and key. Text in any other
column is never parsed.

What is not observed, and says so:

- **Tables without a primary key.** SQLite's `rowid` is never used as a key:
  `VACUUM` renumbers it, so it doesn't identify a row across snapshots. Omit
  `observe_datasets` and such a table is skipped, named in an
  `unkeyed_dataset` notice; name it in `observe_datasets` and the run fails,
  asking for a primary key.
- **Views**, named in an `unobserved_view` notice. A change behind a view
  shows only through the tables it reads.
- SQLite's own tables (`sqlite_*`).

`database.name` must stay the default: the file is always `/data/app.db`.

**Attach mode.** With `--base-url`/`--target-url`, pass each version's file on
this host as `--base-db-dsn sqlite:////absolute/path/base.db` (four slashes:
an absolute path). It is read in the engine's own process with the same
script. The `sqlite+docker://` form in a run's saved DSNs is for orchestrated
runs only and is refused here.

How far it goes: `demo/tasks-api-sqlite` and benchmark cases 54-60 (four
regressions: a priority stored as text, a tag renamed inside a JSON column, a
project archived as a side effect, a task inserted twice; three controls:
tags stored sorted, WAL journal mode, compact key-sorted JSON), plus unit
tests. It has not been validated against apps that keep several database
files, attach other databases (`ATTACH DATABASE`), or large tables (every row
of every observed table is read on each snapshot).

Adding a datastore is a new adapter and one registry line; see "Adding a
datastore" in [CONTRIBUTING.md](CONTRIBUTING.md).

Runs stored before the surface was renamed (category `postgres`,
`postgres_suppressed`, `observing_postgres`) are translated to the new names
when they are loaded, so the dashboard still shows them.

## Web dashboard

Build the frontend once, then serve it from the API:

```bash
cd web/frontend && npm install && npm run build
python -m uvicorn web.api:app --port 8100
```

Open http://localhost:8100. FastAPI serves the built SPA and the JSON API from
the same port, so there is nothing else to run.

For frontend work, `cd web/frontend && npm run dev` puts Vite on 5173 with
`/api` proxied to 8100 — including the WebSocket upgrade, so the live run
stream works in dev too. Keep uvicorn running alongside it.

### Deploying it without the API

The dashboard also builds as a plain static site: `web/frontend` is a complete
Vercel project (set the project's root directory to it — that is where Vercel
reads `vercel.json`, which rewrites every route to `index.html` for the SPA
router). The demo scenarios need no API — they ship inside the bundle.

Without a run server, `/runs/new` falls back to the scripted scenarios and
offers only the walkthroughs — triggering a run and browsing stored runs need a
local install, and those pages say so instead of failing. The frontend detects
this at runtime, not at build time: a static host answers `/api/*` with
`index.html` and a 200, so anything that isn't JSON counts as "no API here".

### What's in it

**Landing page with interactive demo scenarios.** Scripted walkthroughs of the
three seeded scenarios that replay a recorded run — no Docker, no database, no
API key. They're there so the tool can be understood in thirty seconds without
anyone building an image first.

**Run triggering** (`/runs/new`). Pick one of the manifests the server
discovered, start it, and watch the pipeline report itself over a WebSocket:
building images, starting containers, each workflow step, normalization,
comparison. When it finishes you land on the result. Only manifests found in
the manifest directory can be started — the requested path is matched by
resolved path against that set, so a traversal or a symlink doesn't get through.
Point it elsewhere with `BEHAVIORDIFF_MANIFEST_DIR` (default `demo/manifests`).

**Run detail** (`/runs/{id}`), four views of the same run:

| View | What it shows |
|---|---|
| Findings | Classified differences, click one to expand base/target evidence side by side |
| Sequence diagram | Vertical timeline of the run's events, with findings anchored to the step that produced them |
| Blast radius | Which workflows were affected, across which observation surfaces |
| Timeline scrubber | Horizontal DAW-style bar with a draggable cursor for scrubbing through the run |

**Run history** (`/runs`). Every persisted run with its stats — workflows,
steps, findings, suppressed differences, duration.

### How runs are persisted

Every run, whether it came from the CLI or from the dashboard, is written to
`~/.behaviordiff/runs.db` (SQLite). The result JSON, the AI intent and
classification if they were produced, and the event stream all go in together.

Persisting the events is what makes the sequence diagram and timeline work after
the fact: the live WebSocket is gone once the run ends, but the run's shape in
time was already recorded, so the visualizations replay from storage instead of
needing the socket. Runs stored before that column existed read back with no
events; the detail view falls back to the scripted scenario's stream when the
manifest is one of the demo ones, and otherwise just doesn't draw those views.

## Key design decisions

**Manifest-driven.** The engine knows nothing about any specific app. Everything comes from the manifest — start command, healthcheck, database seed, datasets to observe, outbound services, workflows. Anything in Docker that speaks HTTP and uses Postgres, MySQL, MongoDB or SQLite works.

**Separate database per version.** Each version gets its own database instance, seeded identically. The engine compares mutation deltas (what each version changed) rather than raw state, so writes from one version never pollute the other's observations.

**Dual-track variable capture.** When a workflow step captures a value (like `cart_id`), each version captures its own. The base version's cart ID is used for base's subsequent requests, the target's for target's. Identity-aware comparison (below) handles the two IDs being different.

**Identity, not position.** Most of what a run produces contains IDs each version generates for itself. An ID is *generated* (new in this run) or *fixed* (the same in both versions: in the seed, repeated in every calibration run, or held by both sides). Base's generated ID may stand for target's only if that pairing is one-to-one everywhere it is used; fixed IDs compare exactly, which is what catches a response or row that points at the wrong existing record. Database records, outbound calls and the elements of unordered response lists are paired by a graph-aware matcher, never by position, so record order, JSON key order and fresh IDs never produce a finding. Values compare type-strictly: `true` is not `1` and `2` is not `2.0`, because typed clients reject those changes. Findings name what changed: `body changed: total, items[*].price`, `record modified in orders (key={'id': 4}): product_id`, `outbound call POST /v1/authorize changed: body.amount`.

- `uuid_fields` declares identifier fields, including ones whose values don't look like UUIDs (`ord_8f3k2`). Values that look like UUIDs are identifiers wherever they sit.
- `unordered_lists` declares response lists whose order means nothing (body-relative, star form: `orders`, `data.items[*].tags`); their elements are matched as a bag. Calibration finds such lists on its own when their order varies across runs. An ordered list whose contents are the same but reordered is reported as `list order (orders)`.
- `database.unordered_lists` is the same for lists inside database records: a mapping of dataset name to record-relative, star-form paths (`cart_meta: ["meta.tags"]`), always matched as a bag. Calibration finds such record lists on its own; declare the ones it can't see vary (with `calibration_runs: 1`, say). Datasets named here must be in `observe_datasets` when that is set.
- **Path syntax.** `ignore_fields`, `uuid_fields`, `normalize.unordered_lists` and `database.unordered_lists` take the engine's own dotted star form, relative to the document (a response body, a record): key names joined by `.`, `[*]` for every element of a list, `*` for any run of characters (`*.created_at`, `items[*].sku`, `meta.tags`). JSONPath (`$.lines`), SQL JSON operators (`meta->tags`, `meta->>'tags'`) and empty segments (`meta..tags`) are refused when the manifest loads, with the corrected form (`lines`, `meta.tags`). Only a step's `capture` selectors are JSONPath.
- `ignore_record_order` is deprecated: records are always matched by identity, so it has no effect. It is still accepted, with a warning.

**Guarantees and limits.** If nothing is reported, there is a one-to-one mapping between generated IDs under which every observed item is identical. When behavior is the same, nothing is reported whenever matching completes; on huge, highly symmetric structures the bounded search can give up, and the run then carries a `matching_inconclusive` notice. With calibration off and no database observed, a reference to an existing record can't be told apart from a fresh ID, and the run carries an `identity_unclassified` notice. A list whose order happens to repeat across calibration runs is treated as ordered: declare it in `normalize.unordered_lists` or `database.unordered_lists`. Each surface is its own identity scope, and header values are compared by value. Details in [docs/design/identity-matching.md](docs/design/identity-matching.md).

**Noise suppression by measurement.** Before comparing, the engine runs the workflows N times against each version (`normalize.calibration_runs`, default 3), resetting both versions to their freshly seeded state before every run: each database is dropped, recreated, and seeded again, the apps restart, and the outbound recordings are cleared. The comparison run itself counts as the Nth. Any field that varies across those identical runs of one version — in an HTTP status, header, or body, a database record (measured per path, so one noisy field inside a JSON column marks only that field), or an outbound call — is nondeterministic and can't be evidence of a behavioral change. Calibration uses the same identity-aware matching as the comparison, so record or list order and freshly generated IDs never make a field look like noise. It is suppressed alongside the manifest's `ignore_fields`, scoped to the workflow step, table or endpoint it was measured in, and the unstable sets of base and target are unioned. Calibration only excuses differences of the kind it observed: a field seen varying as text excuses a different text, not the field turning into a number or an object, or disappearing. A finding is still reported if anything stable differs, and its evidence stays raw. `noise_summary` counts what was suppressed by rule and by measurement separately, and the run's `calibration_complete` event lists the fields measured as nondeterministic. Set `calibration_runs: 1` for a single, rules-only run per version: faster, but noise you didn't predict in a rule becomes a finding. Calibration needs the engine to own the environments, so it is skipped (with a `calibration_skipped` event) when attaching to running versions with `--base-url`/`--target-url`.

```yaml
normalize:
  ignore_fields: ["*.created_at", "headers.date"]
  uuid_fields: ["*.cart_id"]      # identifier fields, including non-UUID ids
  unordered_lists: ["orders"]     # response lists whose order means nothing
  calibration_runs: 3   # runs per version, comparison included; 1 = rules only
```

**Evidence over assertion.** Every finding includes the raw data. Never report a difference without proof.

**AI proposes, deterministic code verifies.** The engine produces correct findings without AI. AI reads the git diff to extract intent, classifies findings against that intent, proposes test workflows, and generates starter manifests. But it never makes the comparison decision.

## CLI reference

```
behaviordiff manifest.yaml           # Run comparison
behaviordiff --init ./repo           # Generate manifest from repo
behaviordiff manifest.yaml --json    # JSON output
behaviordiff manifest.yaml --verbose # Show raw evidence
behaviordiff manifest.yaml --diff change.diff  # AI classification
behaviordiff manifest.yaml --diff change.diff --generate-workflows  # AI workflow proposals
```

| Flag | Purpose |
|---|---|
| `--init [path]` | Scan a repo and generate `behaviordiff.yaml` |
| `--base-url` / `--target-url` | URLs of already-running versions (skips orchestration) |
| `--base-db-dsn` / `--target-db-dsn` | Database connection strings for each version (`postgresql://`, `mysql://`, `mongodb://`, or `sqlite:////absolute/path/app.db` for a SQLite file, per `database.type`). The old `--base-pg-dsn` / `--target-pg-dsn` spellings still work but are deprecated |
| `--diff` | Path to git diff file for AI intent extraction |
| `--pr-description` | PR description text for AI context |
| `--generate-workflows` | Propose test workflows from the diff |
| `--json` | Machine-readable JSON output |
| `--verbose` / `-v` | Show raw evidence for each finding |

## Project structure

```
engine/
  manifest.py          # YAML manifest parser with Pydantic validation
  orchestrator.py      # Docker lifecycle management
  runner.py            # Workflow execution with dual-track capture
  normalizer.py        # Field-path patterns and numeric tolerance
  identity.py          # Fixed vs generated identifiers, type-strict path diff
  matching.py          # Identity-aware matcher shared by every surface
  bodies.py            # HTTP body comparison, unordered lists
  comparator.py        # Unified diff → structured findings
  observers/
    http.py            # HTTP response observation and diffing
    datastore.py       # Shared Snapshot/DBDiff models, record-level diff, delta-of-deltas
    postgres.py        # Postgres snapshot: primary keys + rows
    mysql.py           # MySQL snapshot: primary keys + rows
    mongodb.py         # MongoDB snapshot: documents by _id, type for type
    sqlite.py          # SQLite snapshot: rows by storage class, JSON columns parsed
    sqlite_script.py   # What the SQLite reader container runs: seed, reset, read
    proxy.py           # Outbound call recording

ai/
  intent.py            # Git diff → structured change intent
  classifier.py        # Findings + intent → classification labels
  workflow_gen.py      # Diff + routes → proposed workflows
  manifest_gen.py      # Repo scan → starter manifest
  scaffold.py          # Route/table extraction helpers

web/
  api.py               # FastAPI: manifest discovery, run trigger, WS stream, run reads
  run_registry.py      # In-flight runs: pipeline on a thread, events over a queue
  store.py             # SQLite persistence for results and event streams
  frontend/
    src/pages/         # Landing, DemoRun, RunNew, RunList, RunDetail
    src/components/    # SequenceDiagram, BlastRadiusGrid, TimelineScrubber, ...
    src/lib/           # Event → view-model logic, unit-tested apart from React

demo/
  shop-api/            # FastAPI + Postgres demo app with 3 seeded bug scenarios
  stock-api-mysql/     # Minimal FastAPI + MySQL app for the MySQL benchmark case
  orders-api-mongo/    # FastAPI + MongoDB app for the MongoDB benchmark cases
  tasks-api-sqlite/    # FastAPI + SQLite app for the SQLite benchmark cases
  manifests/           # Hand-written manifests for each scenario
  docker-compose.yaml  # Two app versions + two Postgres + payment mock

tests/                 # 340+ Python tests, all passing
```

## Tech stack

- Python 3.12+, type hints everywhere
- Pydantic for all data models (`extra="forbid"` to catch typos)
- Docker SDK for Python (not subprocess)
- httpx for HTTP, psycopg for Postgres, PyMySQL for MySQL, PyMongo for MongoDB, the standard library's sqlite3 for SQLite
- structlog for structured logging
- Anthropic API (Claude Sonnet 4.6) for AI features
- FastAPI + SQLite for the web API and run storage
- React + Vite for the dashboard
- pytest for the engine (340+ tests), vitest for the frontend (130+ tests)

## Roadmap

Core engine, web dashboard, benchmark harness, public demo deployment, Python
packaging, and CI validation are complete.

Current status and planned improvements:

- [x] Pluggable datastores, one adapter each: Postgres, MySQL, MongoDB and SQLite (MySQL proven on one demo scenario, also on MariaDB; MongoDB on eleven benchmark cases, also on MongoDB 7; SQLite on seven; see [Datastores](#datastores-postgres-mysql-mongodb-and-sqlite))

- [x] Product demo video (49 seconds)
- [x] GitHub Action for automated PR comparison
- [ ] Controlled experiments, minimal reproduction, and verified test generation
- [ ] Real-world validation against external repositories and regression commits
- [ ] CLI observer for stdout/stderr/exit codes
- [ ] File-system observer for data pipelines
- [ ] MongoDB and SQLite datastore adapters
- [ ] Logs, metrics, browser UI, and concurrency observation surfaces

## License

MIT


