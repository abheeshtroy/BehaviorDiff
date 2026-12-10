"""MySQL adapter: one mysql server container per version.

Snapshots are read by engine.observers.mysql.MySQLObserver.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pymysql
import pymysql.constants.CLIENT

from engine.datastores._server import LOOPBACK, ServerInstance, start_server_container, wait_until_ready
from engine.datastores._onboarding import SQL_DATASET_PATTERNS
from engine.datastores.base import DatastoreAdapter, DatastoreDsnError, Instance, OnboardingSignals, ProvisionContext
from engine.errors import OrchestratorError
from engine.observers.datastore import DatastoreObserver, DatastoreObserverError
from engine.observers.mysql import MySQLObserver, parse_dsn

_MYSQL_IMAGE = "mysql:8.4"
_MYSQL_USER = "behaviordiff"
_MYSQL_PASSWORD = "behaviordiff"
_MYSQL_ROOT_PASSWORD = "behaviordiff-root"
_MYSQL_DB = "behaviordiff"
_MYSQL_PORT = 3306

# MySQL initializes its data directory on first boot (behind a temporary,
# network-less server) before it accepts TCP connections, which takes far
# longer than Postgres does.
_MYSQL_READY_TIMEOUT_S = 120.0
_MYSQL_READY_INTERVAL_S = 1.0


_ONBOARDING = OnboardingSignals(
    dependency_patterns=tuple(
        re.compile(p)
        for p in (
            r"pymysql",
            r"mysqlclient",
            r"mysql-connector(-python)?",
            r"aiomysql",
            r"asyncmy",
            r"mariadb",
            r"mysql2?",  # Node's mysql and mysql2, and the Ruby gem mysql2
            r"github\.com/go-sql-driver/mysql",
            r"gorm\.io/driver/mysql",
        )
    ),
    image_patterns=(re.compile(r"(.*/)?(mysql|mariadb|mysql-server|percona-server|percona)"),),
    url_patterns=(re.compile(r"\b(?:mysql|mariadb)(?:\+\w+)?://"),),
    weak_patterns=(re.compile(r"^\s*(?:import|from)\s+(?:pymysql|MySQLdb|mysql\.connector)\b", re.MULTILINE),),
    dataset_patterns=SQL_DATASET_PATTERNS,
    env_names=("DATABASE_URL", "MYSQL_HOST", "MYSQL_PORT", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DATABASE"),
    seed_suffixes=(".sql",),
    default_seed="seed.sql",
)


class MySQLAdapter(DatastoreAdapter):
    name = "mysql"
    label = "MySQL"
    default_image = _MYSQL_IMAGE

    def provision(self, ctx: ProvisionContext, version_label: str) -> ServerInstance:
        environment = {
            "MYSQL_ROOT_PASSWORD": _MYSQL_ROOT_PASSWORD,
            "MYSQL_USER": _MYSQL_USER,
            "MYSQL_PASSWORD": _MYSQL_PASSWORD,
            "MYSQL_DATABASE": _MYSQL_DB,
        }
        return start_server_container(ctx, self.name, version_label, environment, _MYSQL_PORT)

    def wait_ready(self, instance: Instance) -> None:
        server = _server(instance)

        def probe() -> None:
            # One readiness attempt: connect as the app user and run a trivial query.
            conn = pymysql.connect(**_connect_kwargs(server.host_port), connect_timeout=2)
            with conn, conn.cursor() as cur:
                cur.execute("SELECT 1")

        wait_until_ready(
            server,
            self.name,
            probe,
            (pymysql.err.OperationalError,),
            _MYSQL_READY_TIMEOUT_S,
            _MYSQL_READY_INTERVAL_S,
        )

    def seed(self, instance: Instance, seed_path: Path) -> None:
        """Run a whole seed file in one round trip.

        MySQL rejects more than one statement per query unless the connection
        opts in to CLIENT.MULTI_STATEMENTS. With it, the server runs the file
        statement by statement and reports each statement's result in turn;
        draining every result set is what surfaces an error in any statement
        after the first, instead of silently stopping there. Client-side
        commands such as DELIMITER are not SQL and are not supported.
        """
        server = _server(instance)
        sql = seed_path.read_text()
        try:
            conn = pymysql.connect(
                **_connect_kwargs(server.host_port),
                client_flag=pymysql.constants.CLIENT.MULTI_STATEMENTS,
                autocommit=True,
            )
            with conn, conn.cursor() as cur:
                cur.execute(sql)
                while cur.nextset():
                    pass
        except pymysql.MySQLError as exc:
            raise OrchestratorError(f"failed to run seed SQL {seed_path} for {server.label}: {exc}") from exc

    def reset(self, instance: Instance) -> None:
        """Drop the database and create it empty, as root, and grant it back to the app user."""
        server = _server(instance)
        try:
            conn = pymysql.connect(
                host=LOOPBACK,
                port=server.host_port,
                user="root",
                password=_MYSQL_ROOT_PASSWORD,
                autocommit=True,
            )
            with conn, conn.cursor() as cur:
                cur.execute(f"DROP DATABASE IF EXISTS `{_MYSQL_DB}`")
                cur.execute(f"CREATE DATABASE `{_MYSQL_DB}`")
                cur.execute(f"GRANT ALL PRIVILEGES ON `{_MYSQL_DB}`.* TO '{_MYSQL_USER}'@'%'")
        except pymysql.MySQLError as exc:
            raise OrchestratorError(f"failed to recreate {server.label} {self.name} database: {exc}") from exc

    def app_environment(self, instance: Instance) -> dict[str, str]:
        """DATABASE_URL plus the MYSQL_* variables, so an app can use whichever its framework reads."""
        # Apps reach their database over the run's docker network, by container name.
        host = _server(instance).container.name
        return {
            "DATABASE_URL": _dsn(host, _MYSQL_PORT),
            "MYSQL_HOST": host,
            "MYSQL_PORT": str(_MYSQL_PORT),
            "MYSQL_USER": _MYSQL_USER,
            "MYSQL_PASSWORD": _MYSQL_PASSWORD,
            "MYSQL_DATABASE": _MYSQL_DB,
        }

    def host_dsn(self, instance: Instance) -> str:
        return _dsn(LOOPBACK, _server(instance).host_port)

    def connection_hint(self) -> str:
        return 'connect with DATABASE_URL or the MYSQL_* variables (MYSQL_HOST, MYSQL_DATABASE, ...) the engine sets'

    def observer(self, dsn: str) -> DatastoreObserver:
        return MySQLObserver(dsn)

    def onboarding(self) -> OnboardingSignals:
        return _ONBOARDING

    def validate_dsn(self, dsn: str) -> None:
        try:
            parse_dsn(dsn)
        except DatastoreObserverError as exc:
            raise DatastoreDsnError(f"database.type is {self.name!r}: {exc}") from exc


def _connect_kwargs(host_port: int) -> dict[str, Any]:
    return {
        "host": LOOPBACK,
        "port": host_port,
        "user": _MYSQL_USER,
        "password": _MYSQL_PASSWORD,
        "database": _MYSQL_DB,
    }


def _dsn(host: str, port: int) -> str:
    return f"mysql://{_MYSQL_USER}:{_MYSQL_PASSWORD}@{host}:{port}/{_MYSQL_DB}"


def _server(instance: Instance) -> ServerInstance:
    if not isinstance(instance, ServerInstance):
        raise TypeError(f"expected the instance MySQLAdapter.provision returned, got {type(instance).__name__}")
    return instance
