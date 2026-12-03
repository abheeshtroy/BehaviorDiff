# Contributing

## Adding a new SQL datastore

Postgres and MySQL are both implemented this way, so use them as the reference
(`engine/observers/postgres.py`, `engine/observers/mysql.py`). A new engine
needs one type value, one observer, and one dispatch entry in each place that
starts or reads a database. You never change the diffing:
`engine/observers/datastore.py` owns `diff` and `compare_deltas`, and they work
on snapshots without knowing which engine produced them.

`compare_deltas` pairs records through the identity-aware matcher
(`engine/matching.py`; see `docs/design/identity-matching.md`), never by
position. Your observer's key fields matter to it: a key whose values are fixed
identifiers (an integer primary key, a seeded UUID) anchors a record pair
directly, and a key each version generates for itself is matched by content
and by what references it. Return values with their native Python types (an
`int` column as `int`, a `bool` as `bool`): comparison is type-strict, so a
driver that hands back `1` for one version and `True` for the other reports a
difference.

1. **Type literal.** Add the engine's name to `DatabaseType` in
   `engine/manifest.py`. That makes `database.type: <name>` valid in a manifest
   (still `extra="forbid"`). It also lets `Finding.database_type`,
   `ComparisonMetadata.database_type` and the benchmark's `database_type` field
   accept it, since all three use that literal.

2. **Observer.** Create `engine/observers/<name>.py` with a class that
   subclasses `DatastoreObserver` and implements `snapshot(datasets) -> Snapshot`,
   `list_datasets() -> list[str]` and `key_fields(datasets) -> dict[str, list[str]]`.
   The seam speaks neutral terms: a *dataset* is what your engine groups
   records in (a SQL table), a *record* is one item (a row), and its *key
   fields* identify it (the primary key columns). Inside the observer, the SQL
   still speaks SQL.
   - Connect from the DSN the orchestrator hands back.
   - Discover each table's primary key, **scoped to the connected
     database/schema** (Postgres uses `current_schema()`, MySQL uses
     `DATABASE()`). Unscoped `information_schema` queries pick up same-named
     tables elsewhere on the server.
   - Fetch every row as a dict, with table names quoted by the engine's own
     identifier rules. Never splice a raw name into the SQL.
   - Raise a subclass of `DatastoreObserverError` with context on any driver
     error, or when a table has no primary key.
   - `list_datasets()` returns every base table (no views) in the same scope
     `snapshot()` resolves unqualified names in, sorted. Scoping it that way
     also keeps the engine's system catalogs out. This is what a manifest that
     omits `observe_datasets` observes.
   - `key_fields(datasets)` returns each table's key columns in key order, and
     `[]` for a table without one. `discover_datasets()` on the base class uses
     it to skip a discovered keyless dataset with a warning; a dataset the
     manifest names explicitly still fails in `snapshot()`.

   Then add the class to `_datastore_observer()` in `engine/pipeline.py`.

3. **Orchestrator dispatch.** In `engine/orchestrator.py`, add a branch for the
   new type to each `_db_type` dispatch:
   - `_start_database`: image, container port, credentials env. Keep the
     `(_LOOPBACK,)` port binding.
   - `_probe_database` / `_wait_for_database`: a readiness check and its
     timeout. Engines that initialize on first boot need a longer one.
   - `_seed_database`: run the whole seed file, and fail loudly on an error in
     any statement, not just the first.
   - `_recreate_database`: drop and recreate the app's database from an
     administrative connection, so calibration's `reset()` can re-seed it
     between runs.
   - `_database_dsn`: the host-side DSN shape the observer parses.
   - `_database_environment`: `DATABASE_URL` plus the engine's conventional
     variables for the app.

4. **Display name and words.** Add the engine to `DATABASE_LABELS` in
   `web/frontend/src/lib/surfaces.js` and `_DATABASE_LABELS` in
   `engine/report.py`. An engine missing from either still renders, just under
   its raw `database_type` value. Add its native words for a dataset and a
   record to `DATASTORE_VOCABULARY` in the same `surfaces.js` (a SQL engine:
   `{ dataset: "table", record: "row" }`), so the dashboard shows findings in
   them; without an entry it shows the neutral words.

5. **Driver.** Add the Python driver to `dependencies` in `pyproject.toml`.

6. **Tests.**
   - `tests/test_observers_<name>.py`: mock the driver's `connect` and assert
     the PK and table-listing queries are scoped, identifiers are quoted, the
     snapshot shape is right, and errors are wrapped.
   - `tests/test_orchestrator.py`: image, env, loopback port, DSN and seed
     handling for the new type (see `TestDatabaseTypeDispatch`).
   - An opt-in end-to-end test like `tests/test_integration_mysql.py`, run with
     `BEHAVIORDIFF_INTEGRATION=1`.

The category stays `database` and the pipeline stages stay
`observing_database` / `database_observation_skipped`. The concrete engine is
recorded only in `database_type`, so nothing downstream needs a new name.
