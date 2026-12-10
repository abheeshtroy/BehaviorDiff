# Contributing

## Adding a datastore

Every database the engine runs is one **adapter**: a module in
`engine/datastores/` implementing `DatastoreAdapter` (`engine/datastores/base.py`),
plus the **observer** it returns, in `engine/observers/`. Postgres, MySQL,
MongoDB and SQLite are all built this way, so use them as the reference
(`engine/datastores/postgres.py` + `engine/observers/postgres.py`,
`engine/datastores/mysql.py` + `engine/observers/mysql.py`,
`engine/datastores/mongodb.py` + `engine/observers/mongodb.py` for a document
store, `engine/datastores/sqlite.py` + `engine/observers/sqlite.py` for an
embedded database with no server: a Docker volume per version, shared by the
app and a reader container the engine reads it through). Nothing else in
the engine names a database: the orchestrator, the pipeline, the manifest, the
report, the CLI and the benchmark look the adapter up by `database.type` in
`engine/datastores/registry.py`, and `tests/test_datastore_boundary.py` fails if
a module outside `engine/datastores/` and `engine/observers/` names one. You
never change the diffing either: `engine/observers/datastore.py` owns `diff`
and `compare_deltas`, and they work on snapshots without knowing which engine
produced them.

### The contract

An adapter is stateless; one instance serves every run. What one version's
database needs to be found again lives in the `Instance` that `provision()`
returns, which the orchestrator hands back to every other call.

| Member | What it does |
|---|---|
| `name` | The manifest's `database.type`, e.g. `"postgres"`. Also what `Finding.database_type` records. |
| `label` | How reports name it, e.g. `"Postgres"`. |
| `default_image` | The image run when the manifest sets no `database.image`. |
| `provision(ctx, version_label)` | Start what one version needs, without waiting. `ctx` carries the docker client, network name, run id, labels and the resolved image; pass everything you create to `ctx.register_container` / `ctx.register_volume` as soon as it exists, so the orchestrator removes it even if provisioning fails halfway. |
| `wait_ready(instance)` | Block until it accepts connections; raise `OrchestratorError` (from `engine.errors`) with the container's logs if it never does. Refuse a server version the adapter can't work with here, before any workflow runs. |
| `seed(instance, seed_path)` | Load the seed file, in whatever format this database takes. Fail loudly on an error anywhere in it, not just the first statement. |
| `reset(instance)` | Drop the database and recreate it empty; the orchestrator seeds it again. Calibration calls this before every run. |
| `app_environment(instance)` | The env vars the app reads to reach it: `DATABASE_URL` plus the database's conventional variables. |
| `app_mounts(instance)` | Volume mounts for the app container, in the Docker SDK's `volumes` form. Optional; defaults to none. |
| `host_dsn(instance)` | The connection string the engine, on the host, observes it through. |
| `observer(dsn)` | The `DatastoreObserver` for a dsn, used for orchestrated and attached (`--base-db-dsn`) runs alike. |
| `validate_dsn(dsn)` | Raise `DatastoreDsnError` for a dsn that can't be this database, so attach mode fails with a clear message before the run. |

Optional hooks, each with a default an adapter that has no use for it leaves alone:

| Hook | Default | What it is for |
|---|---|---|
| `app_mounts(instance)` | none | (above) |
| `validate_database_name(name)` | accepts only `"behaviordiff"` | Whether the adapter can run a database of another name (the manifest's `database.name`, passed to `provision` as `ctx.database_name`). Raise `ValueError` with the reason; the manifest reports it. MongoDB accepts any valid name; Postgres and MySQL refuse any other. |
| `identifier_pattern()` | `None` | A shape of plain string that is an identifier in a run on this database (MongoDB: 24 lowercase hex digits, an ObjectId as a response or an outbound body carries it). Add one only for your own generated ids: with `calibration_runs` 1, every value of the shape that isn't in the seed is treated as a generated id, so a real change in such a value could be bound away. |
| `run_notices(dsn)` | `{}` | What the database holds that the run did not observe, as notice code -> names, called for each version after the comparison run's workflows. Each code needs words in `NOTICE_MESSAGES` (`engine/comparator.py`) and `NOTICE_TEXT` (`web/frontend/src/lib/notices.js`). MongoDB reports views and time-series collections (`unobserved_collection`) and other databases holding data (`unobserved_database_written`); SQLite reports views (`unobserved_view`) and JSON-column values that don't parse (`json_unparsed`). |
| `onboarding()` | no signals | How `behaviordiff --init` recognizes an app that uses this database (see "Onboarding" below). Without it the adapter is never detected, though a hand-written manifest can still name it. |
| `location_hints(sources)` | `[]` | Code that picks its own database location instead of reading the engine's env vars, as `LocationHint(file, line, message, database_name)`; `--init` writes each as a TODO. |
| `connection_hint()` | generic advice | One line naming how the app must reach the database the engine provisions (the env vars `app_environment` sets), shown in the `database_untouched` notice when no workflow changed the observed database in either version. SQLite says to open `SQLITE_PATH`, not a path in the app's own code. |
| `database_version(dsn)` | `None` | The version of the database software that read the dsn, recorded as the run's `database_version` and shown in the report after the image. For a database the image name doesn't settle: SQLite is a library, so its version is the reader's. |

#### Onboarding

`--init` (`ai/manifest_gen.py`) decides `database.type` in code, from the
evidence each registered adapter's `onboarding()` recognizes; the model never
chooses it. Return an `OnboardingSignals` (`engine/datastores/base.py`):

| Field | Matched against | Example (MongoDB) |
|---|---|---|
| `dependency_patterns` | each dependency name in `requirements*.txt`, `pyproject.toml`, `Pipfile`, `package.json`, `go.mod`, `Gemfile`, full match, lowercased, `_` read as `-`, extras dropped; dev and test groups are not read | `pymongo`, `motor`, `mongoose`, `go\.mongodb\.org/mongo-driver(/v\d+)?` |
| `image_patterns` | each docker-compose service `image`, without its tag, full match | `(.*/)?(mongo\|mongodb)` |
| `url_patterns` | source, `.env*` and config files (searched) | `\bmongodb(?:\+srv)?://` |
| `weak_patterns` | source (searched): imports or calls that suggest the database but are common elsewhere | `import pymongo` |
| `dataset_patterns` | source and seed files; each has a `dataset` group | `db["x"]`, `.get_collection("x")`, `.collection("x")` |
| `env_names` | the env vars `app_environment` sets; an app that reads none gets a warning | `MONGODB_URI`, `MONGODB_DB`, ... |
| `seed_suffixes`, `default_seed` | the seed formats `seed()` accepts, and the name used when the repo has none | `(".json",)`, `seed.json` |

A dependency, a compose image or a connection URL is strong evidence; a weak
pattern alone is weak. Test code (`tests/`, `test/`, `spec/`, `test_*.py`,
`*_test.py`, `*_test.go`, `conftest.py`, `*.test.*`, `*.spec.*`) and
in-memory URLs (`:memory:`) are never evidence. Exactly one database with
strong evidence is chosen; with none, exactly one with weak evidence is chosen
with a TODO to confirm it; anything else gets no database section and a TODO
naming every candidate. So keep patterns specific to your database: a pattern
another database's apps also match turns their onboarding into a tie. The SQL
adapters share `SQL_DATASET_PATTERNS` from `engine/datastores/_onboarding.py`,
which also has `literal_hits()` for `location_hints`: matches on lines that
read no env var (where a literal is only a default).

New members are only ever added as optional hooks with a default, so an
existing adapter never breaks. A database that runs as one server container
per version can reuse `engine/datastores/_server.py` (`start_server_container`,
`wait_until_ready`), which binds the published port to 127.0.0.1 only.

### Steps

1. **Observer.** Create `engine/observers/<name>.py` with a class that
   subclasses `DatastoreObserver` and implements `snapshot(datasets) -> Snapshot`,
   `list_datasets() -> list[str]` and `key_fields(datasets) -> dict[str, list[str]]`.
   The seam speaks neutral terms: a *dataset* is what your engine groups
   records in (a SQL table), a *record* is one item (a row), and its *key
   fields* identify it (the primary key columns). Inside the observer, the
   query language still speaks its own words.
   - Connect from the DSN the adapter's `host_dsn` gives (or the user passes).
   - Discover each dataset's key fields, **scoped to the connected
     database/schema** (Postgres uses `current_schema()`, MySQL uses
     `DATABASE()`). Unscoped `information_schema` queries pick up same-named
     tables elsewhere on the server.
   - Fetch every record as a dict, with dataset names quoted by the engine's
     own identifier rules. Never splice a raw name into a query.
   - Raise a subclass of `DatastoreObserverError` with context on any driver
     error. When a dataset the manifest names can't be observed as it is (no
     key, a view, missing), raise `UnobservableDatasetError` naming it and
     what to change: the run then ends with the CLI's `Error: ...` line and
     exit code 2, not a traceback.
   - `list_datasets()` returns every user dataset (no views) in the same scope
     `snapshot()` resolves names in, sorted, keeping the engine's system
     catalogs out. This is what a manifest that omits `observe_datasets`
     observes.
   - `key_fields(datasets)` returns each dataset's key fields in key order,
     and `[]` for one without; `discover_datasets()` on the base class skips a
     discovered keyless dataset with a warning, the run names it in an
     `unkeyed_dataset` notice, and a dataset the manifest names explicitly
     still fails in `snapshot()`. Never fall back to an implicit row id
     (SQLite's `rowid`, which `VACUUM` renumbers) as a key.

   `compare_deltas` pairs records through the identity-aware matcher
   (`engine/matching.py`; see `docs/design/identity-matching.md`), never by
   position. Your key fields matter to it: a key whose values are fixed
   identifiers (an integer primary key, a seeded UUID) anchors a record pair
   directly, and a key each version generates for itself is matched by
   content and by what references it. Return values with their native Python
   types (an `int` column as `int`, a `bool` as `bool`): comparison is
   type-strict, so a driver that hands back `1` for one version and `True`
   for the other reports a difference.

   A database with value types of its own (an ObjectId, a 64-bit integer)
   converts each at read time to a Python type that keeps it apart, and
   registers it with `engine.identity.register_value_kind`: its kind name
   (what `kind_of` returns, checked before the builtin kinds it may extend),
   its tagged form in a saved run (`{"$oid": ...}`, so evidence shows the
   kind), and whether every value of it is an identifier. See
   `engine/observers/mongodb.py`. A key value may be anything hashable or a
   nested document or list: `_key_tuple` in `engine/observers/datastore.py`
   tags each with its kind, so `true` and `1` are different keys.

   When the manifest names no datasets, the pipeline lists them again after
   the workflows, so a dataset the app creates on its first write is observed
   against an empty before. A named dataset neither version ever had raises
   the `dataset_never_seen` notice, so an engine that reads a missing dataset
   as empty never observes nothing in silence.

2. **Adapter.** Create `engine/datastores/<name>.py` implementing the
   contract above, and add one line for it to `_BUILTIN` in
   `engine/datastores/registry.py`. That is the only list of datastores:
   `database.type: <name>` becomes valid in a manifest, the benchmark's
   `database_type` accepts it, and reports label it.

3. **Dashboard words.** Add the engine to `DATABASE_LABELS` and its native
   words for a dataset and a record to `DATASTORE_VOCABULARY` in
   `web/frontend/src/lib/surfaces.js` (a SQL engine:
   `{ dataset: "table", record: "row" }`). Without them the dashboard still
   renders, under the raw `database_type` and the neutral words.

4. **Driver.** Add the Python driver to `dependencies` in `pyproject.toml`
   (SQLite needs none: the standard library's `sqlite3`, run in the reader
   container).

5. **Tests.**
   - `tests/test_observers_<name>.py`: mock the driver's `connect` and assert
     the key and dataset-listing queries are scoped, identifiers are quoted,
     the snapshot shape is right, and errors are wrapped.
   - Adapter tests with a mocked docker client: image, env, loopback port,
     DSN, seeding, reset and `validate_dsn` (see `TestDatabaseTypeDispatch`
     in `tests/test_orchestrator.py` and `tests/test_datastores.py`).
   - An opt-in end-to-end test like `tests/test_integration_mysql.py`, run with
     `BEHAVIORDIFF_INTEGRATION=1`.
   - Onboarding: add your demo app to
     `test_each_demo_app_is_detected_as_its_own_database` in
     `tests/test_manifest_gen.py`, and a synthetic repo for each signal and
     location hint.

6. **Benchmark.** A new adapter ships with at least one benchmark
   regression and one control in `bench/spec.yaml`, on a demo app under
   `demo/` that uses it: a seeded bug only its observer can see, and a change
   that must produce no finding. Append them; case numbers are positions in
   the file.

### Tested images

| Adapter | Images the benchmark runs |
|---|---|
| `postgres` | `postgres:16-alpine` (default), `postgres:13-alpine` (case 34; 13 is the oldest accepted) |
| `mysql` | `mysql:8.4` (default), `mariadb:11.4` (case 33) |
| `mongodb` | `mongo:8.0` (default), `mongo:7.0` (case 48) |
| `sqlite` | `python:3.12-alpine` (default; the reader container, which must provide `python3` with `sqlite3`; cases 54-60) |

Set another with `database.image`. Other images of the same database may
work, but are untested.

The category stays `database` and the pipeline stages stay
`observing_database` / `database_observation_skipped`. The concrete engine is
recorded only in `database_type`, so nothing downstream needs a new name.
