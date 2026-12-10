"""Unit tests for the MySQL observer.

snapshot() is tested by mocking pymysql.connect, the same way the Postgres
observer's tests mock psycopg. Diffing is shared and covered in
test_observers_postgres.py / test_observers_datastore.py; here it is only
exercised far enough to show MySQL snapshots feed it unchanged.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from engine.observers import mysql as mysql_module
from engine.observers.datastore import DatastoreObserver, DatastoreObserverError, Snapshot, UnobservableDatasetError
from engine.observers.mysql import MySQLObserver, MySQLObserverError, parse_dsn, quote_identifier

DSN = "mysql://behaviordiff:secret@localhost:33306/shop"


def _mock_cursor(fetchall_result: list) -> MagicMock:
    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = False
    cursor.fetchall.return_value = fetchall_result
    return cursor


def _mock_conn(*cursors: MagicMock) -> MagicMock:
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.cursor.side_effect = list(cursors)
    return conn


# -- primary key discovery ------------------------------------------------------


def test_primary_key_discovery_is_scoped_to_the_connected_database(monkeypatch: pytest.MonkeyPatch) -> None:
    pk_cursor = _mock_cursor([{"COLUMN_NAME": "id"}])
    rows_cursor = _mock_cursor([])
    monkeypatch.setattr(mysql_module.pymysql, "connect", MagicMock(return_value=_mock_conn(pk_cursor, rows_cursor)))

    MySQLObserver(DSN).snapshot(["orders"])

    query, params = pk_cursor.execute.call_args.args
    assert "information_schema.KEY_COLUMN_USAGE" in query
    assert "TABLE_SCHEMA = DATABASE()" in query
    assert "CONSTRAINT_NAME = 'PRIMARY'" in query
    assert "ORDER BY ORDINAL_POSITION" in query
    # The table name travels as a bound parameter, never spliced into the SQL.
    assert params == ("orders",)
    assert "orders" not in query


def test_composite_primary_key_keeps_ordinal_order(monkeypatch: pytest.MonkeyPatch) -> None:
    pk_cursor = _mock_cursor([{"COLUMN_NAME": "cart_id"}, {"COLUMN_NAME": "sku"}])
    rows_cursor = _mock_cursor([{"cart_id": 1, "sku": "SHOE-42", "qty": 2}])
    monkeypatch.setattr(mysql_module.pymysql, "connect", MagicMock(return_value=_mock_conn(pk_cursor, rows_cursor)))

    snapshot = MySQLObserver(DSN).snapshot(["cart_items"])

    assert snapshot.key_fields == {"cart_items": ["cart_id", "sku"]}


@pytest.mark.parametrize(
    ("table_type", "message"),
    [
        ({"TABLE_TYPE": "BASE TABLE"}, r"table 'orders' has no primary key.*Add a primary key to 'orders'"),
        ({"TABLE_TYPE": "VIEW"}, r"'orders' is a view, not a table.*Remove it from observe_datasets"),
        (None, r"table 'orders' does not exist in the database"),
    ],
)
def test_snapshot_refuses_a_named_table_without_a_primary_key(
    monkeypatch: pytest.MonkeyPatch, table_type: dict[str, str] | None, message: str
) -> None:
    type_cursor = _mock_cursor([])
    type_cursor.fetchone.return_value = table_type
    monkeypatch.setattr(
        mysql_module.pymysql, "connect", MagicMock(return_value=_mock_conn(_mock_cursor([]), type_cursor))
    )

    with pytest.raises(UnobservableDatasetError, match=message):
        MySQLObserver(DSN).snapshot(["orders"])


# -- snapshot shape ---------------------------------------------------------------


def test_snapshot_reads_records_and_key_fields_into_a_shared_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    orders_pk = _mock_cursor([{"COLUMN_NAME": "id"}])
    orders_rows = _mock_cursor([{"id": 1, "status": "pending"}, {"id": 2, "status": "paid"}])
    payments_pk = _mock_cursor([{"COLUMN_NAME": "id"}])
    payments_rows = _mock_cursor([])
    connect = MagicMock(return_value=_mock_conn(orders_pk, orders_rows, payments_pk, payments_rows))
    monkeypatch.setattr(mysql_module.pymysql, "connect", connect)

    snapshot = MySQLObserver(DSN).snapshot(["orders", "payments"])

    assert isinstance(snapshot, Snapshot)
    assert snapshot.datasets == {
        "orders": [{"id": 1, "status": "pending"}, {"id": 2, "status": "paid"}],
        "payments": [],
    }
    assert snapshot.key_fields == {"orders": ["id"], "payments": ["id"]}
    kwargs = connect.call_args.kwargs
    assert kwargs["host"] == "localhost"
    assert kwargs["port"] == 33306
    assert kwargs["database"] == "shop"
    assert kwargs["cursorclass"] is mysql_module.pymysql.cursors.DictCursor


def test_rows_are_fetched_with_a_backtick_quoted_table(monkeypatch: pytest.MonkeyPatch) -> None:
    pk_cursor = _mock_cursor([{"COLUMN_NAME": "id"}])
    rows_cursor = _mock_cursor([])
    monkeypatch.setattr(mysql_module.pymysql, "connect", MagicMock(return_value=_mock_conn(pk_cursor, rows_cursor)))

    MySQLObserver(DSN).snapshot(["order`s"])

    assert rows_cursor.execute.call_args.args == ("SELECT * FROM `order``s`",)


def test_snapshot_wraps_driver_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = MagicMock(side_effect=mysql_module.pymysql.err.OperationalError(2003, "connection refused"))
    monkeypatch.setattr(mysql_module.pymysql, "connect", connect)

    with pytest.raises(MySQLObserverError, match="failed to snapshot"):
        MySQLObserver(DSN).snapshot(["orders"])


def test_mysql_snapshots_feed_the_shared_diff_unchanged() -> None:
    assert issubclass(MySQLObserver, DatastoreObserver)
    assert issubclass(MySQLObserverError, DatastoreObserverError)
    before = Snapshot(datasets={"orders": [{"id": 1, "status": "pending"}]}, key_fields={"orders": ["id"]})
    after = Snapshot(datasets={"orders": [{"id": 1, "status": "paid"}]}, key_fields={"orders": ["id"]})

    [change] = MySQLObserver.diff(before, after).datasets["orders"].modified

    assert change.key == {"id": 1}


# -- helpers -----------------------------------------------------------------------


def test_quote_identifier_doubles_backticks() -> None:
    assert quote_identifier("orders") == "`orders`"
    assert quote_identifier("a`b") == "`a``b`"


@pytest.mark.parametrize("name", ["", "bad\x00name"])
def test_quote_identifier_rejects_invalid_names(name: str) -> None:
    with pytest.raises(MySQLObserverError, match="invalid MySQL identifier"):
        quote_identifier(name)


def test_parse_dsn_decodes_credentials_and_defaults_the_port() -> None:
    assert parse_dsn("mysql://u%40x:p%2Fw@db.internal/shop") == {
        "host": "db.internal",
        "port": 3306,
        "user": "u@x",
        "password": "p/w",
        "database": "shop",
    }


@pytest.mark.parametrize("dsn", ["postgresql://u:p@localhost/db", "mysql://u:p@localhost", "mysql:///db"])
def test_parse_dsn_rejects_unusable_dsns(dsn: str) -> None:
    with pytest.raises(MySQLObserverError):
        parse_dsn(dsn)



# -- list_datasets / key_fields ------------------------------------------------------


def test_list_datasets_reads_base_tables_of_the_connected_database(monkeypatch: pytest.MonkeyPatch) -> None:
    cursor = _mock_cursor([{"TABLE_NAME": "products"}, {"TABLE_NAME": "stock"}])
    monkeypatch.setattr(mysql_module.pymysql, "connect", MagicMock(return_value=_mock_conn(cursor)))

    tables = MySQLObserver(DSN).list_datasets()

    assert tables == ["products", "stock"]
    query = cursor.execute.call_args.args[0]
    assert "TABLE_SCHEMA = DATABASE()" in query
    assert "TABLE_TYPE = 'BASE TABLE'" in query


def test_mysql_key_fields_reports_an_empty_key_for_a_keyless_table(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _mock_conn(_mock_cursor([{"COLUMN_NAME": "id"}]), _mock_cursor([]))
    monkeypatch.setattr(mysql_module.pymysql, "connect", MagicMock(return_value=conn))

    assert MySQLObserver(DSN).key_fields(["stock", "log"]) == {"stock": ["id"], "log": []}
