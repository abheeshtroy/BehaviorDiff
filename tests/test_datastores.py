"""The adapter registry, and what each built-in adapter promises callers."""

from __future__ import annotations

import pytest

from engine.datastores.base import DatastoreDsnError
from engine.datastores.mongodb import MongoAdapter
from engine.datastores.mysql import MySQLAdapter
from engine.datastores.postgres import PostgresAdapter
from engine.datastores.registry import adapter_names, get_adapter
from engine.datastores.sqlite import SqliteAdapter
from engine.manifest import ManifestError, parse_manifest
from engine.observers.mongodb import MongoObserver
from engine.observers.mysql import MySQLObserver
from engine.observers.postgres import PostgresObserver
from engine.observers.sqlite import SqliteObserver
from engine.report import _database_label


def test_the_registry_lists_the_built_in_adapters() -> None:
    assert adapter_names() == ["postgres", "mysql", "mongodb", "sqlite"]
    assert isinstance(get_adapter("postgres"), PostgresAdapter)
    assert isinstance(get_adapter("mysql"), MySQLAdapter)
    assert isinstance(get_adapter("mongodb"), MongoAdapter)
    assert isinstance(get_adapter("sqlite"), SqliteAdapter)


def test_an_unknown_name_is_refused_naming_the_supported_types() -> None:
    with pytest.raises(KeyError, match="postgres, mysql, mongodb, sqlite"):
        get_adapter("cassandra")


def test_each_adapter_is_named_for_its_database_type() -> None:
    for name in adapter_names():
        assert get_adapter(name).name == name


@pytest.mark.parametrize(
    ("name", "label", "image", "observer"),
    [
        ("postgres", "Postgres", "postgres:16-alpine", PostgresObserver),
        ("mysql", "MySQL", "mysql:8.4", MySQLObserver),
        ("mongodb", "MongoDB", "mongo:8.0", MongoObserver),
        ("sqlite", "SQLite", "python:3.12-alpine", SqliteObserver),
    ],
)
def test_built_in_adapters_keep_their_labels_images_and_observers(
    name: str, label: str, image: str, observer: type
) -> None:
    adapter = get_adapter(name)
    assert adapter.label == label
    assert adapter.default_image == image
    dsn = {
        "postgres": "postgresql://u:p@h:1/db",
        "mysql": "mysql://u:p@h:1/db",
        "mongodb": "mongodb://u:p@h:1/db",
        "sqlite": "sqlite+docker://reader/data/app.db",
    }[name]
    assert isinstance(adapter.observer(dsn), observer)


def test_manifest_refuses_an_unknown_database_type_naming_the_supported_ones() -> None:
    data = {
        "app": {"name": "a", "start": "s", "port": 1, "healthcheck": "/h"},
        "database": {"type": "cassandra", "seed": "seed.cql"},
        "compare": {"base_ref": "a", "target_ref": "b"},
        "workflows": [{"name": "w", "steps": [{"method": "GET", "path": "/"}]}],
    }
    with pytest.raises(ManifestError, match=r"unsupported database type 'cassandra'; supported types: postgres, mysql, mongodb, sqlite"):
        parse_manifest(data)


def test_report_labels_a_finding_by_its_adapter() -> None:
    assert _database_label("postgres") == "Postgres"
    assert _database_label("mysql") == "MySQL"
    assert _database_label("mongodb") == "MongoDB"
    assert _database_label("sqlite") == "SQLite"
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

    @pytest.mark.parametrize(
        "dsn",
        [
            "mongodb://127.0.0.1:27017/shop?directConnection=true",
            "mongodb://u:p@h1:1,h2:2/shop?replicaSet=rs0",
            "mongodb+srv://u:p@cluster.example.net/shop",
        ],
    )
    def test_mongodb_accepts_a_mongodb_uri_naming_its_database(self, dsn: str) -> None:
        get_adapter("mongodb").validate_dsn(dsn)

    def test_mongodb_refuses_another_databases_scheme(self) -> None:
        with pytest.raises(DatastoreDsnError, match="mongodb://.*'postgresql'"):
            get_adapter("mongodb").validate_dsn("postgresql://u:p@localhost:5432/db")

    @pytest.mark.parametrize("dsn", ["mongodb://127.0.0.1:27017", "mongodb://127.0.0.1:27017/?directConnection=true"])
    def test_mongodb_refuses_a_uri_without_a_database(self, dsn: str) -> None:
        with pytest.raises(DatastoreDsnError, match="must name the database"):
            get_adapter("mongodb").validate_dsn(dsn)


def _manifest_with_database(database: dict) -> dict:
    return {
        "app": {"name": "a", "start": "s", "port": 1, "healthcheck": "/h"},
        "database": database,
        "compare": {"base_ref": "a", "target_ref": "b"},
        "workflows": [{"name": "w", "steps": [{"method": "GET", "path": "/"}]}],
    }


class TestDatabaseName:
    def test_it_defaults_to_behaviordiff_for_every_adapter(self) -> None:
        for name in adapter_names():
            manifest = parse_manifest(_manifest_with_database({"type": name, "seed": "seed"}))
            assert manifest.database.name == "behaviordiff"

    @pytest.mark.parametrize("database_type", ["postgres", "mysql"])
    def test_sql_adapters_refuse_another_name(self, database_type: str) -> None:
        data = _manifest_with_database({"type": database_type, "seed": "seed.sql", "name": "shop"})
        with pytest.raises(ManifestError, match=f"database.type '{database_type}' does not support database.name"):
            parse_manifest(data)

    @pytest.mark.parametrize("database_type", ["postgres", "mysql"])
    def test_sql_adapters_accept_the_default_name_spelled_out(self, database_type: str) -> None:
        parse_manifest(_manifest_with_database({"type": database_type, "seed": "s", "name": "behaviordiff"}))

    def test_mongodb_accepts_another_name(self) -> None:
        manifest = parse_manifest(_manifest_with_database({"type": "mongodb", "seed": "seed.json", "name": "shop"}))
        assert manifest.database.name == "shop"

    @pytest.mark.parametrize(
        ("name", "message"),
        [("admin", "one of MongoDB's own"), ("a.b", "forbids"), ("a b", "forbids"), ("x" * 64, "longer than")],
    )
    def test_mongodb_refuses_a_name_it_cannot_use(self, name: str, message: str) -> None:
        with pytest.raises(ManifestError, match=message):
            parse_manifest(_manifest_with_database({"type": "mongodb", "seed": "seed.json", "name": name}))


class TestIdentifierShape:
    def test_only_a_mongodb_run_reads_24_hex_strings_as_identifiers(self) -> None:
        from engine.identity import Identity

        hex_id = "64b000000000000000000001"
        for database_type, expected in (("postgres", False), ("mysql", False), ("mongodb", True)):
            manifest = parse_manifest(_manifest_with_database({"type": database_type, "seed": "s"}))
            assert Identity(manifest.normalize).is_identifier("product_id", hex_id) is expected, database_type

    def test_a_manifest_without_a_database_has_no_extra_shape(self) -> None:
        data = _manifest_with_database({"type": "postgres", "seed": "s"})
        del data["database"]
        assert parse_manifest(data).normalize.identifier_pattern is None

    def test_the_shape_is_exactly_24_lowercase_hex(self) -> None:
        pattern = get_adapter("mongodb").identifier_pattern()
        assert pattern.match("64b000000000000000000001")
        assert not pattern.match("64B000000000000000000001")
        assert not pattern.match("64b00000000000000000001")
        assert not pattern.match("64b0000000000000000000011")

    def test_the_shape_survives_a_copy_of_the_normalize_config(self) -> None:
        # bench/eval.py overrides calibration_runs this way.
        manifest = parse_manifest(_manifest_with_database({"type": "mongodb", "seed": "s"}))
        copied = manifest.normalize.model_copy(update={"calibration_runs": 1})
        assert copied.identifier_pattern is get_adapter("mongodb").identifier_pattern()
