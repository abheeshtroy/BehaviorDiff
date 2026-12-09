"""Postgres adapter: one postgres server container per version.

Snapshots are read by engine.observers.postgres.PostgresObserver.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

import psycopg

from engine.datastores._server import LOOPBACK, ServerInstance, start_server_container, wait_until_ready
from engine.datastores._onboarding import SQL_DATASET_PATTERNS
from engine.datastores.base import DatastoreAdapter, DatastoreDsnError, Instance, OnboardingSignals, ProvisionContext
from engine.errors import OrchestratorError
from engine.observers.datastore import DatastoreObserver
from engine.observers.postgres import PostgresObserver

_POSTGRES_IMAGE = "postgres:16-alpine"
_POSTGRES_USER = "behaviordiff"
_POSTGRES_PASSWORD = "behaviordiff"
_POSTGRES_DB = "behaviordiff"
_POSTGRES_PORT = 5432

_POSTGRES_READY_TIMEOUT_S = 30.0
_POSTGRES_READY_INTERVAL_S = 0.5

# reset() uses DROP DATABASE ... WITH (FORCE), which Postgres 13 introduced.
_MIN_SERVER_VERSION_NUM = 130000

# What psycopg accepts as a URI; a key=value conninfo string has no scheme.
_SCHEMES = ("postgresql", "postgres")

_ONBOARDING = OnboardingSignals(
    dependency_patterns=tuple(
        re.compile(p)
        for p in (
            r"psycopg2?(-binary|-pool|-c)?",
            r"asyncpg",
            r"pg8000",
            r"pg",  # node-postgres, and the Ruby gem
            r"postgres",  # postgres.js
            r"pg-promise",
            r"github\.com/lib/pq",
            r"github\.com/jackc/pgx(/v\d+)?",
            r"gorm\.io/driver/postgres",
        )
    ),
    image_patterns=(re.compile(r"(.*/)?(postgres|postgresql|postgis)"),),
    url_patterns=(re.compile(r"\bpostgres(?:ql)?(?:\+\w+)?://"),),
    weak_patterns=(re.compile(r"^\s*(?:import|from)\s+(?:psycopg2?|asyncpg)\b", re.MULTILINE),),
    dataset_patterns=SQL_DATASET_PATTERNS,
    env_names=("DATABASE_URL", "PGHOST", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE"),
    seed_suffixes=(".sql",),
    default_seed="seed.sql",
)


class PostgresAdapter(DatastoreAdapter):
    name = "postgres"
    label = "Postgres"
    default_image = _POSTGRES_IMAGE

    def provision(self, ctx: ProvisionContext, version_label: str) -> ServerInstance:
        environment = {
            "POSTGRES_USER": _POSTGRES_USER,
            "POSTGRES_PASSWORD": _POSTGRES_PASSWORD,
            "POSTGRES_DB": _POSTGRES_DB,
        }
        return start_server_container(ctx, self.name, version_label, environment, _POSTGRES_PORT)

    def wait_ready(self, instance: Instance) -> None:
        server = _server(instance)

        def probe() -> None:
            # One readiness attempt: connect as the app user and run a trivial query.
            with psycopg.connect(self.host_dsn(server), connect_timeout=2) as conn:
                conn.execute("SELECT 1")

        wait_until_ready(
            server,
            self.name,
            probe,
            (psycopg.OperationalError,),
            _POSTGRES_READY_TIMEOUT_S,
            _POSTGRES_READY_INTERVAL_S,
        )
        # The image may be any Postgres (database.image); refuse one reset()
        # cannot work on now, before a workflow runs, rather than at the first reset.
        try:
            with psycopg.connect(self.host_dsn(server), connect_timeout=2) as conn:
                # libpq's server version: server_version_num, e.g. 160004.
                version_num = conn.info.server_version
        except psycopg.Error as exc:
            raise OrchestratorError(f"failed to read the {server.label} {self.name} server version: {exc}") from exc
        check_server_version(version_num, server.label)

    def seed(self, instance: Instance, seed_path: Path) -> None:
        server = _server(instance)
        sql = seed_path.read_text()
        try:
            with psycopg.connect(self.host_dsn(server), autocommit=True) as conn:
                conn.execute(sql)
        except psycopg.Error as exc:
            raise OrchestratorError(f"failed to run seed SQL {seed_path} for {server.label}: {exc}") from exc

    def reset(self, instance: Instance) -> None:
        """Drop the database and create it empty, from an administrative connection.

        Done from outside the app's database, so the seed runs against exactly
        what a fresh container hands it — whatever schemas, sequences, or
        triggers the last run left behind go with the database.
        """
        server = _server(instance)
        admin_dsn = f"postgresql://{_POSTGRES_USER}:{_POSTGRES_PASSWORD}@{LOOPBACK}:{server.host_port}/postgres"
        try:
            with psycopg.connect(admin_dsn, autocommit=True) as conn:
                # FORCE ends any session still open on it; the apps are stopped,
                # but a pool can outlive its process by a moment.
                conn.execute(f'DROP DATABASE IF EXISTS "{_POSTGRES_DB}" WITH (FORCE)')
                conn.execute(f'CREATE DATABASE "{_POSTGRES_DB}" OWNER "{_POSTGRES_USER}"')
        except psycopg.Error as exc:
            raise OrchestratorError(f"failed to recreate {server.label} {self.name} database: {exc}") from exc

    def app_environment(self, instance: Instance) -> dict[str, str]:
        """DATABASE_URL plus libpq's PG* variables, so an app can use whichever its framework reads."""
        # Apps reach their database over the run's docker network, by container name.
        host = _server(instance).container.name
        return {
            "DATABASE_URL": _dsn(host, _POSTGRES_PORT),
            "PGHOST": host,
            "PGPORT": str(_POSTGRES_PORT),
            "PGUSER": _POSTGRES_USER,
            "PGPASSWORD": _POSTGRES_PASSWORD,
            "PGDATABASE": _POSTGRES_DB,
        }

    def host_dsn(self, instance: Instance) -> str:
        return _dsn(LOOPBACK, _server(instance).host_port)

    def connection_hint(self) -> str:
        return 'connect with DATABASE_URL or the PG* variables (PGHOST, PGDATABASE, ...) the engine sets'

    def observer(self, dsn: str) -> DatastoreObserver:
        return PostgresObserver(dsn)

    def onboarding(self) -> OnboardingSignals:
        return _ONBOARDING

    def validate_dsn(self, dsn: str) -> None:
        if "://" not in dsn:
            return  # a libpq key=value conninfo string
        scheme = urlsplit(dsn).scheme
        if scheme not in _SCHEMES:
            raise DatastoreDsnError(
                f"database.type is {self.name!r}, so the dsn must be a postgresql:// connection string; "
                f"got scheme {scheme!r}"
            )


def check_server_version(version_num: int, version_label: str) -> None:
    """Refuse a Postgres older than 13; version_num is server_version_num, e.g. 120022."""
    if version_num < _MIN_SERVER_VERSION_NUM:
        raise OrchestratorError(
            "Postgres 13 or later is required: reset uses DROP DATABASE ... WITH (FORCE); "
            f"the {version_label} database reports server_version_num {version_num}"
        )


def _dsn(host: str, port: int) -> str:
    return f"postgresql://{_POSTGRES_USER}:{_POSTGRES_PASSWORD}@{host}:{port}/{_POSTGRES_DB}"


def _server(instance: Instance) -> ServerInstance:
    if not isinstance(instance, ServerInstance):
        raise TypeError(f"expected the instance PostgresAdapter.provision returned, got {type(instance).__name__}")
    return instance
