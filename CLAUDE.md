# BehaviorDiff

A change-aware differential testing engine. Runs two versions of an application under identical conditions, executes behavioral workflows against both, and compares a configured observation surface — HTTP responses, database state (Postgres or MySQL), outbound HTTP calls, logs, and latency.

## Architecture

The engine is framework-agnostic. Any app that runs in Docker, speaks HTTP, and uses Postgres or MySQL works. The manifest defines everything the engine needs to know about the app.

```
CLI / Web API
    ↓
Manifest parser (manifest.py)
    ↓
Orchestrator (orchestrator.py)
  - Builds Docker images for both versions
  - Starts one database container per version (Postgres or MySQL, per database.type) with identical seeds
  - Waits for health checks
  - reset(): drops, recreates and re-seeds each database, restarts the apps, clears proxy recordings
  - Tears down after comparison
    ↓
Calibration (calibration.py, driven by pipeline.py)
  - Runs the workflows N times per version (normalize.calibration_runs, default 3;
    the comparison run counts as the Nth), resetting both versions before each run
  - normalizer.detect_instability per HTTP step and per dataset; base ∪ target
  - N=1 = no calibration (rules only); skipped when attached via --base-url/--target-url
    ↓
Runner (runner.py)
  - Executes workflow steps against both versions in lockstep
  - Each step is an HTTP request with optional assertions
    ↓
Observers (observers/)
  - http.py: captures request/response pairs
  - datastore.py: shared Snapshot/DBDiff models plus diff/compare_deltas (pure, engine-agnostic)
  - postgres.py / mysql.py: snapshot selected datasets before/after each workflow (see CONTRIBUTING.md to add another)
  - proxy.py: intercepts and records outbound HTTP calls
    ↓
Normalizer (normalizer.py)
  - Suppresses nondeterministic noise (UUIDs, timestamps, record order)
  - detect_instability: finds fields that vary across repeated runs of one version
  - Applies field-level ignore rules from the manifest
    ↓
Comparator (comparator.py)
  - Diffs normalized observations between base and target
  - Sets aside fields calibration measured as nondeterministic (per step / per dataset)
  - Produces structured findings with raw evidence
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
for Postgres and MySQL), via the label map in web/frontend/src/lib/surfaces.js.

## Key design decisions

- **Manifest-driven**: the engine knows nothing about any specific app. Everything comes from the manifest — start command, health check, database seed, datasets to observe, outbound services, workflows.
- **Noise suppression by measurement**: the pipeline runs the workflows N times against each version (`normalize.calibration_runs`, default 3) from an identical reset state. Any field that varies across those runs is nondeterministic and is suppressed together with the manifest's ignore rules. A field measured as nondeterministic never produces a finding. N=1 turns this off.
- **Evidence over assertion**: every finding includes the raw data (HTTP response, DB records, outbound call). Never report a difference without showing the proof.
- **Observations are a configured surface**: we observe HTTP responses, selected database datasets, outbound HTTP calls, logs, and latency. We do NOT claim to observe "everything."

## Code rules

- Python 3.12+, type hints on all function signatures
- Use pydantic for data models (manifest, findings, observations)
- Use docker SDK for Python (not subprocess calls to docker CLI)
- Use httpx for HTTP requests (async where appropriate)
- Use psycopg for Postgres and PyMySQL for MySQL (not SQLAlchemy — we want raw queries for snapshot diffing)
- Tests go in tests/ mirroring the source structure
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
  type: postgres  # or mysql
  seed: seed.sql
  observe_datasets:  # optional; omit to observe every keyed user dataset
    - orders
    - payments
    - carts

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
  uuid_fields:
    - "*.cart_id"
    - "*.order_id"
  numeric_tolerance: 0.001
  ignore_record_order:
    - carts
    - orders
  calibration_runs: 3  # runs per version to measure nondeterminism; 1 = rules only
```

## What NOT to do

- Don't hardcode anything specific to the demo app in the engine
- Don't use LLM calls in the comparison/observation path — AI is classification only
- Don't build a general-purpose test framework — this compares behavior between two versions, period
- Don't add features not in the current phase without discussing first
- Don't use subprocess for Docker operations — use the Docker SDK
- Don't swallow exceptions — surface them with context
