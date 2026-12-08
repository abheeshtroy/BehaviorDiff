"""The adapter registry, and what each built-in adapter promises callers."""

from __future__ import annotations

import pytest

from engine.datastores.base import DatastoreDsnError
from engine.datastores.mysql import MySQLAdapter
from engine.datastores.postgres import PostgresAdapter
from engine.datastores.registry import adapter_names, get_adapter
from engine.manifest import ManifestError, parse_manifest
from engine.observers.mysql import MySQLObserver
from engine.observers.postgres import PostgresObserver
from engine.report import _database_label


def test_the_registry_lists_the_built_in_adapters() -> None:
    assert adapter_names() == ["postgres", "mysql"]
    assert isinstance(get_adapter("postgres"), PostgresAdapter)
    assert isinstance(get_adapter("mysql"), MySQLAdapter)


def test_an_unknown_name_is_refused_naming_the_supported_types() -> None:
    with pytest.raises(KeyError, match="postgres, mysql"):
        get_adapter("sqlite")


def test_each_adapter_is_named_for_its_database_type() -> None:
    for name in adapter_names():
        assert get_adapter(name).name == name


@pytest.mark.parametrize(
    ("name", "label", "image", "observer"),
    [
        ("postgres", "Postgres", "postgres:16-alpine", PostgresObserver),
        ("mysql", "MySQL", "mysql:8.4", MySQLObserver),
    ],
)
def test_built_in_adapters_keep_their_labels_images_and_observers(
    name: str, label: str, image: str, observer: type
) -> None:
    adapter = get_adapter(name)
    assert adapter.label == label
    assert adapter.default_image == image
    assert isinstance(adapter.observer(f"{'postgresql' if name == 'postgres' else 'mysql'}://u:p@h:1/db"), observer)


def test_manifest_refuses_an_unknown_database_type_naming_the_supported_ones() -> None:
    data = {
        "app": {"name": "a", "start": "s", "port": 1, "healthcheck": "/h"},
        "database": {"type": "sqlite", "seed": "seed.sql"},
        "compare": {"base_ref": "a", "target_ref": "b"},
        "workflows": [{"name": "w", "steps": [{"method": "GET", "path": "/"}]}],
    }
    with pytest.raises(ManifestError, match=r"unsupported database type 'sqlite'; supported types: postgres, mysql"):
        parse_manifest(data)


def test_report_labels_a_finding_by_its_adapter() -> None:
    assert _database_label("postgres") == "Postgres"
    assert _database_label("mysql") == "MySQL"
    # A stored run naming a type no adapter serves is shown as stored.
    assert _database_label("cassandra") == "cassandra"


class TestValidateDsn:
    @pytest.mark.parametrize(
        "dsn",
        [
            "postgresql://u:p@localhost:5432/db",
            "postgres://u:p@localhost/db",
            "host=localhost port=5432 dbname=db",
        ],
    )
    def test_postgres_accepts_what_psycopg_accepts(self, dsn: str) -> None:
        get_adapter("postgres").validate_dsn(dsn)

    def test_postgres_refuses_another_databases_scheme(self) -> None:
        with pytest.raises(DatastoreDsnError, match="postgresql://.*'mysql'"):
            get_adapter("postgres").validate_dsn("mysql://u:p@localhost:3306/db")

    @pytest.mark.parametrize("dsn", ["mysql://u:p@localhost:3306/db", "mysql+pymysql://u:p@localhost/db"])
    def test_mysql_accepts_mysql_dsns(self, dsn: str) -> None:
        get_adapter("mysql").validate_dsn(dsn)

    def test_mysql_refuses_another_databases_scheme(self) -> None:
        with pytest.raises(DatastoreDsnError, match="mysql://.*'postgresql'"):
            get_adapter("mysql").validate_dsn("postgresql://u:p@localhost:5432/db")
