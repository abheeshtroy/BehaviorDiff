# BehaviorDiff

A change-aware differential testing engine. Runs two versions of an application under identical conditions, executes behavioral workflows against both, and compares a configured observation surface — HTTP responses, database state (Postgres, MySQL, MongoDB or SQLite), outbound HTTP calls, logs, and latency.

## Architecture

The engine is framework-agnostic. Any app that runs in Docker, speaks HTTP, and uses Postgres, MySQL, MongoDB or SQLite works. The manifest defines everything the engine needs to know about the app.

```
CLI / Web API
    ↓
Manifest parser (manifest.py)
    ↓
Orchestrator (orchestrator.py)
  - Builds Docker images for both versions
  - Starts one database per version with identical seeds, through the datastore adapter
    for database.type (engine/datastores/: one module per database, listed only in
    registry.py; see CONTRIBUTING.md "Adding a datastore")
  - Waits for health checks
  - reset(): drops, recreates and re-seeds each database, restarts the apps, clears proxy recordings
  - Tears down after comparison
    ↓
Calibration (calibration.py, driven by pipeline.py)
  - Runs the workflows N times per version (normalize.calibration_runs, default 3;
    the comparison run counts as the Nth), resetting both versions before each run
  - Measures what varies per HTTP step, per dataset and per outbound endpoint, with the
    same identity-aware matching as the comparison; base ∪ target. Database records are
    measured per path, not per column. Also finds response and record lists whose order
    varies (compared as unordered)
  - N=1 = no calibration (rules only); skipped when attached via --base-url/--target-url
    ↓
Runner (runner.py)
  - Executes workflow steps against both versions in lockstep
  - Each step is an HTTP request with optional assertions
    ↓
Observers (observers/)
  - http.py: captures request/response pairs
  - datastore.py: shared Snapshot/DBDiff models, diff, and the database adapter for the
    matcher (compare_deltas; pure, engine-agnostic)
  - postgres.py / mysql.py / mongodb.py / sqlite.py: snapshot selected datasets before/after each workflow (see CONTRIBUTING.md to add another);
    sqlite_script.py is what the SQLite reader container runs
  - proxy.py: intercepts and records outbound HTTP calls; the outbound adapter (ProxyObserver.diff)
    ↓
Identity-aware matching (identity.py, matching.py, bodies.py; docs/design/identity-matching.md)
  - An identifier is fixed (same in both versions: seeded, repeated in every run, or held by
    both sides; compared exactly) or generated (maps one-to-one, never by position)
  - One graph-aware matcher pairs database records, outbound calls and unordered list elements
  - Items pair on stable fields: per-run noise (calibration's candidates while measuring, the
    measured unstable paths while comparing) is left out of pairing, never out of what a pair reports;
    a group left with unpaired items on both sides is the items_unpaired notice
  - Values compare type-strictly; dict key order never matters
  - The pipeline collects fixed ids (matching.collect_fixed) before measuring and comparing
    ↓
Normalizer (normalizer.py)
  - Shared rule helpers: field-path patterns (ignore_fields, uuid_fields, unordered_lists)
    and numeric tolerance
    ↓
Comparator (comparator.py)
  - Turns matched observations into findings naming their changed_paths
  - Sets aside paths calibration measured as nondeterministic (per step / dataset / endpoint)
  - Produces structured findings with raw evidence, plus notices for what it couldn't establish
  - noise_summary counts suppressed-by-rule and suppressed-by-measurement separately
```

## AI layer (engine/ai/ — added in phase 2)

AI proposes and explains. Deterministic code verifies and decides. The engine must produce correct findings without AI. AI improves coverage and classification.

- intent.py: reads git diff + PR description → structured intent
- classifier.py: takes findings + intent → intended/suspicious/noise labels
- generator.py: reads change + routes + schema → suggested workflows

## Datastore vocabulary

The engine, the API and the manifest use family-neutral words for database
state, so the same abstraction fits SQL engines and future document or
key-value stores: a **dataset** is a named group of observed items (a SQL
table), a **record** is one item (a row), and its **key fields** identify it
(the primary key columns) — `Snapshot.datasets`, `DatasetDiff`,
`RecordChange.key`, `observe_datasets`. SQL text inside an observer still
speaks SQL. Users see their engine's native words in the dashboard (table/row
for Postgres and MySQL, collection/document for MongoDB), via the label map in web/frontend/src/lib/surfaces.js.

## Key design decisions

- **Manifest-driven**: the engine knows nothing about any specific app. Everything comes from the manifest — start command, health check, database seed, datasets to observe, outbound services, workflows.
- **Identity, not position**: generated ids map one-to-one, fixed ids compare exactly, records/calls/list elements pair by identity. Every matcher phase is load-bearing (tests/identity sabotage tests); don't simplify it. Guarantees and limits: docs/design/identity-matching.md. A run that can't establish something carries a notice (identity_unclassified, matching_inconclusive).
- **Noise suppression by measurement**: the pipeline runs the workflows N times against each version (`normalize.calibration_runs`, default 3) from an identical reset state. Any field that varies across those runs is nondeterministic and is suppressed together with the manifest's ignore rules. Calibration only excuses differences of the kind (absent, null, bool, int, float, string, array, object) it observed at that path, per version. A field measured as nondeterministic never produces a finding. N=1 turns this off.
- **Evidence over assertion**: every finding includes the raw data (HTTP response, DB records, outbound call). Never report a difference without showing the proof.
- **Observations are a configured surface**: we observe HTTP responses, selected database datasets, outbound HTTP calls, logs, and latency. We do NOT claim to observe "everything."

## Code rules

- Python 3.12+, type hints on all function signatures
- Use pydantic for data models (manifest, findings, observations)
- Use docker SDK for Python (not subprocess calls to docker CLI)
- Use httpx for HTTP requests (async where appropriate)
- Use psycopg for Postgres and PyMySQL for MySQL (not SQLAlchemy — we want raw queries for snapshot diffing);
  SQLite is read with the standard library's sqlite3, inside a reader container, never from the host
- Only engine/datastores/ and engine/observers/ may name a database or its driver
  (tests/test_datastore_boundary.py); everything else goes through the adapter registry
- Tests go in tests/ mirroring the source structure
- Property tests use the Hypothesis profiles in tests/conftest.py: "ci" (default, 200 examples) and "thorough" (1500), selected by HYPOTHESIS_PROFILE. Never loosen tests/identity or tests/regressions to make a change pass
- No print() for output — use structlog
- Error handling: fail loudly with clear messages, don't silently continue
- Every observer returns a typed dataclass/pydantic model, not raw dicts

## Manifest format

Relative paths in a manifest are resolved against the manifest's own location,
never the caller's cwd — a run must behave the same from any directory.
`compare.repo` is relative to the manifest file's directory; `database.seed` and
`app.dockerfile` are relative to the app directory that `compare.repo` names.
(`Manifest.base_dir` / `.app_dir` / `.seed_path` in engine/manifest.py.)

```yaml
app:
  name: my-app
  start: uvicorn app.main:app --host 0.0.0.0 --port 8000
  port: 8000
  healthcheck: /health
  dockerfile: Dockerfile  # optional, defaults to Dockerfile

database:
  type: postgres  # or mysql, mongodb, sqlite; any name in engine/datastores/registry.py
  name: behaviordiff  # optional; only adapters that accept another name (mongodb)
  image: postgres:16-alpine  # optional; defaults to the adapter's default image
                             # (sqlite: the reader's, python:3.12-alpine)
  seed: seed.sql  # SQL script; JSON (Extended JSON) for mongodb
  observe_datasets:  # optional; omit to observe every keyed user dataset
    - orders
    - payments
    - carts
  unordered_lists:  # optional; record lists always matched as bags, per dataset
    carts: ["items"]

outbound:
  services:
    - name: payment-provider
      base_url: https://api.payments.example.com
      env_var: PAYMENT_URL  # optional; the env var this app reads for the
                            # service's URL. Defaults to OUTBOUND_PAYMENT_PROVIDER_URL.
      mock_responses:
        POST /v1/authorize:
          status: 200
          body: { "auth_id": "mock_001", "status": "approved" }

compare:
  base_ref: main
  target_ref: fix/checkout-validation
  repo: .  # local repo path or git URL

workflows:
  - name: checkout-with-invalid-address
    steps:
      - method: POST
        path: /api/carts
        body: { "items": [{ "sku": "SHOE-42", "qty": 1 }] }
        capture: { "cart_id": "$.cart_id" }
      - method: POST
        path: /api/carts/{cart_id}/discount
        body: { "code": "SAVE10" }
      - method: POST
        path: /api/checkout
        body: { "cart_id": "{cart_id}", "address": { "city": "SF" } }

normalize:
  ignore_fields:
    - "*.created_at"
    - "*.updated_at"
    - "*.id"
  uuid_fields:  # identifier fields, including ids that don't look like UUIDs
    - "*.cart_id"
    - "*.order_id"
  numeric_tolerance: 0.001
  unordered_lists:  # response lists whose order means nothing (body-relative, star form)
    - "items"
  # ignore_record_order is deprecated: accepted with a warning, no effect
  calibration_runs: 3  # runs per version to measure nondeterminism; 1 = rules only
```

## What NOT to do

- Don't hardcode anything specific to the demo app in the engine
- Don't use LLM calls in the comparison/observation path — AI is classification only
- Don't build a general-purpose test framework — this compares behavior between two versions, period
- Don't add features not in the current phase without discussing first
- Don't use subprocess for Docker operations — use the Docker SDK
- Don't swallow exceptions — surface them with context
