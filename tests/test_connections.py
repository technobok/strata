"""Connections in builds: a build script reads each bound connection by its local
name (ODBC through the ``odbc('<local name>', '…')`` macro over the handle
``getvariable('<local name>')``), the datamodule page shows how, and a build that
reads an ODBC handle that is not there says which ones are.
"""

import dataclasses
import html
from typing import Any

import pytest

from strata.services import connection_service, datamodule_service
from tests.conftest import Strata


class _Recorder:
    """Records each statement; every query answers ``(answer,)``."""

    def __init__(self, answer: object = None) -> None:
        self.sql: list[str] = []
        self.answer = answer

    def execute(self, sql: str) -> _Recorder:
        self.sql.append(sql)
        return self

    def fetchone(self) -> tuple[object]:
        return (self.answer,)


def _new_connection(
    strata: Strata, name: str, driver: str, may_use: str = "@strata-writers", **params: str
) -> None:
    """A connection the writers may use (the owners of a datamodule on the defaults)."""
    data = {
        "name": name,
        "driver": driver,
        "may_use": may_use,
        **{f"param_{k}": v for k, v in params.items()},
    }
    resp = strata.client.post("/admin/connections/new", data=data)
    assert resp.status_code == 302, strata.flashes()


def _bind(strata: Strata, dm_uuid: str, connection: str, local_name: str) -> None:
    with strata.app.app_context():
        from strata.models.connection import Connection

        crow = Connection.get_by_name(connection)
        assert crow is not None
        conn_id = crow.id
    resp = strata.client.post(
        f"/datamodules/{dm_uuid}/connections",
        data={"connection_id": str(conn_id), "local_name": local_name},
    )
    assert resp.status_code == 302
    assert any("Bound connection" in msg for _cat, msg in strata.flashes())


@dataclasses.dataclass
class FakeOdbc:
    """Handles the fake ODBC driver gave out, and the ones closed (in order)."""

    opened: list[int] = dataclasses.field(default_factory=list)
    closed: list[int] = dataclasses.field(default_factory=list)


@pytest.fixture
def odbc_without_a_server(monkeypatch: pytest.MonkeyPatch) -> FakeOdbc:
    """The real odbc_scanner extension, but handles that need no SQL Server: each
    binding gets its own number, and ``close_odbc`` records what it is given."""
    fake = FakeOdbc()

    def attach(conn: Any, alias: str, _params: dict) -> int:
        handle = 4200 + len(fake.opened)
        conn.execute(f"SET VARIABLE {alias} = {handle}")
        connection_service.define_odbc_macro(conn)
        fake.opened.append(handle)
        return handle

    spec = connection_service.DRIVERS["odbc"]
    monkeypatch.setitem(
        connection_service.DRIVERS, "odbc", dataclasses.replace(spec, attach=attach)
    )
    monkeypatch.setattr(connection_service, "close_odbc", lambda hs: fake.closed.extend(hs))
    return fake


def test_the_odbc_handle_is_the_local_name() -> None:
    rec = _Recorder(answer=140234)
    handle = connection_service._odbc_attach(
        rec,  # type: ignore[arg-type]
        "navi_brs",
        {"connection_string": "DSN=x;PWD=it's"},
    )
    assert rec.sql == [
        "SET VARIABLE navi_brs = odbc_connect('DSN=x;PWD=it''s')",
        connection_service.ODBC_MACRO,
        "SELECT getvariable('navi_brs')",
    ]
    assert handle == 140234  # for close_odbc


# ---------------------------------------------------------------------------
# odbc_scanner keeps each odbc_connect() connection open, process-wide, until
# odbc_close(): closing DuckDB does not. The worker leaked a socket per binding per
# build until it could open no files ("Too many open files", 2026-12-15).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "gate", "status"),
    [
        ("CREATE TABLE t AS SELECT 1 AS x", False, "ready"),
        ("CREATE TABLE t AS SELECT 1 AS x; SELECT * FROM nowhere", False, "failed"),
        ("CREATE TABLE t AS SELECT 1 AS x", True, "failed"),
    ],
    ids=["built", "script-error", "gate-fails"],
)
def test_a_build_closes_every_odbc_connection_it_opened(
    strata: Strata, odbc_without_a_server: FakeOdbc, script: str, gate: bool, status: str
) -> None:
    _new_connection(strata, "coredb", "odbc", connection_string="DSN=coredb")
    _new_connection(strata, "navi", "odbc", connection_string="DSN=navi")
    dm_uuid = strata.new_datamodule(script=script)
    if gate:
        strata.new_report(dm_uuid, body="SELECT * FROM t", name="Any row", check="error", gate=True)
    _bind(strata, dm_uuid, "coredb", "a")
    _bind(strata, dm_uuid, "navi", "b")
    strata.build(dm_uuid)
    assert strata.datamodule(dm_uuid).build_status == status
    assert len(odbc_without_a_server.opened) == 2
    assert odbc_without_a_server.closed == odbc_without_a_server.opened


def test_a_failed_attach_still_closes_the_connections_opened_before_it(
    strata: Strata, odbc_without_a_server: FakeOdbc, tmp_path
) -> None:
    _new_connection(strata, "coredb", "odbc", connection_string="DSN=coredb")
    _new_connection(strata, "gone", "sqlite", path=str(tmp_path / "missing" / "x.sqlite3"))
    dm_uuid = strata.new_datamodule()
    _bind(strata, dm_uuid, "coredb", "a")
    _bind(strata, dm_uuid, "gone", "z")
    strata.build(dm_uuid)
    assert strata.datamodule(dm_uuid).build_status == "failed"
    assert odbc_without_a_server.opened and (
        odbc_without_a_server.closed == odbc_without_a_server.opened
    )


def test_a_connection_test_closes_its_odbc_connection(odbc_without_a_server: FakeOdbc) -> None:
    ok, _message = connection_service.test_connection("odbc", {"connection_string": "DSN=x"})
    assert ok
    assert odbc_without_a_server.closed == odbc_without_a_server.opened == [4200]


def test_closing_an_unknown_odbc_handle_is_harmless() -> None:
    """The scanner's odbc_close ignores a handle it does not hold; close_odbc never
    raises (it runs in the build's finally, after the build's own outcome)."""
    connection_service.close_odbc([424242])
    connection_service.close_odbc([])


@pytest.mark.parametrize("word", datamodule_service.ODBC_LIFECYCLE_WORDS)
def test_a_script_may_not_open_or_close_odbc_connections(strata: Strata, word: str) -> None:
    scripts = {
        "odbc_connect": "SET VARIABLE mine = odbc_connect('DSN=x')",
        "odbc_close": "SELECT odbc_close(getvariable('navi'))",
        "close_connection": "SELECT * FROM odbc_query(getvariable('navi'), 'SELECT 1', "
        "close_connection = TRUE)",
    }
    dm_uuid = strata.new_datamodule(script=f"CREATE TABLE t AS SELECT 1 AS x; {scripts[word]}")
    strata.build(dm_uuid)
    assert strata.datamodule(dm_uuid).last_build_error == datamodule_service.ODBC_LIFECYCLE_REFUSED


def test_the_odbc_macro_reads_decimals_as_text() -> None:
    """The two options that read FreeTDS decimals exactly (measured against SQL
    Server 2022; the scanner's SQL Server default fails on every decimal column)."""
    macro = connection_service.ODBC_MACRO
    assert macro.startswith("CREATE OR REPLACE TEMP MACRO odbc(name, query) AS TABLE ")
    assert "odbc_query(getvariable(name), query," in macro
    assert "decimal_columns_precision_through_ard = FALSE" in macro
    assert "decimal_columns_as_chars = TRUE" in macro


def test_the_page_shows_how_the_script_reads_each_binding(strata: Strata, tmp_path) -> None:
    _new_connection(strata, "coredb", "odbc", connection_string="DSN=coredb")
    _new_connection(strata, "local_db", "sqlite", path=str(tmp_path / "x.sqlite3"))
    dm_uuid = strata.new_datamodule()
    _bind(strata, dm_uuid, "coredb", "navi_brs")
    _bind(strata, dm_uuid, "local_db", "ext")
    page = html.unescape(strata.client.get(f"/datamodules/{dm_uuid}/edit").get_data(as_text=True))
    assert "<code>odbc('navi_brs', '<SQL Server query>')</code>" in page
    assert "<code>ext.<table></code>" in page


def test_a_missing_odbc_handle_names_the_bound_ones(
    strata: Strata, odbc_without_a_server: FakeOdbc
) -> None:
    _new_connection(strata, "coredb", "odbc", connection_string="DSN=coredb")
    dm_uuid = strata.new_datamodule(
        script="CREATE TABLE t AS SELECT * FROM odbc('navi', 'SELECT 1')"
    )
    _bind(strata, dm_uuid, "coredb", "navi_brs")
    strata.build(dm_uuid)
    dm = strata.datamodule(dm_uuid)
    assert dm.build_status == "failed"
    error = dm.last_build_error or ""
    assert "ODBC connection must be not NULL" in error  # DuckDB's own words stay
    assert "This datamodule's ODBC connections: odbc('navi_brs', '...')." in error


@pytest.mark.parametrize(
    "script",
    [
        "CREATE TABLE t AS SELECT * FROM odbc('navi', 'SELECT 1')",
        "CREATE TABLE t AS SELECT * FROM odbc_query(getvariable('navi'), 'SELECT 1')",
    ],
)
def test_odbc_with_no_odbc_binding_says_to_bind_one_and_not_to_install(
    strata: Strata, script: str
) -> None:
    dm_uuid = strata.new_datamodule(script=script)
    strata.build(dm_uuid)
    error = strata.datamodule(dm_uuid).last_build_error or ""
    assert error == datamodule_service.NO_ODBC_BOUND
    assert "INSTALL" not in error


def test_the_odbc_macro_stays_out_of_the_version_file(
    strata: Strata, odbc_without_a_server: FakeOdbc
) -> None:
    import duckdb

    _new_connection(strata, "coredb", "odbc", connection_string="DSN=coredb")
    dm_uuid = strata.new_datamodule(
        script="CREATE TABLE t AS SELECT count(*) AS n FROM duckdb_functions() "
        "WHERE function_name = 'odbc'"
    )
    _bind(strata, dm_uuid, "coredb", "navi_brs")
    strata.build(dm_uuid)
    dm = strata.datamodule(dm_uuid)
    assert dm.build_status == "ready", dm.last_build_error
    assert dm.live_version_id is not None
    with strata.app.app_context():
        from strata.models.datamodule_version import DatamoduleVersion

        version = DatamoduleVersion.get_by_id(dm.live_version_id)
        assert version is not None
        path = datamodule_service.version_path(dm.uuid, version.uuid)
    con = duckdb.connect(str(path), read_only=True)
    try:
        assert con.execute("SELECT n FROM t").fetchone() == (1,)  # the build had it
        assert con.execute(
            "SELECT count(*) FROM duckdb_functions() WHERE function_name = 'odbc'"
        ).fetchone() == (0,)  # the version file does not
    finally:
        con.close()


def test_a_script_may_not_set_the_decimal_options(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule(
        script="CREATE TABLE t AS SELECT * FROM odbc_query(getvariable('navi'), 'SELECT 1', "
        "decimal_columns_precision_through_ard = FALSE, decimal_columns_as_ard_type = FALSE)"
    )
    strata.build(dm_uuid)
    assert strata.datamodule(dm_uuid).last_build_error == datamodule_service.ODBC_OPTIONS_REFUSED


@pytest.mark.parametrize(
    ("duckdb_error", "hint"),
    [
        (
            "Invalid Input Error: 'SQLSetDescField' for SQL_DESC_TYPE failed, C type: 2",
            datamodule_service.ODBC_DECIMAL_HINT,
        ),
        (
            "Invalid Input Error: Resulting columns from 'SQLPrepare' and 'SQLExecute' do "
            "not match, query: 'declare @n int = 2; select @n'",
            datamodule_service.ODBC_BATCH_HINT,
        ),
        (
            "Invalid Input Error: 'odbc_query' error: ODBC connection not found on global "
            "init, id: 1",
            datamodule_service.ODBC_REUSED_HINT,
        ),
    ],
)
def test_freetds_limits_get_their_hint(duckdb_error: str, hint: str) -> None:
    """DuckDB's words for the FreeTDS / scanner limits (measured), kept, plus the way out."""
    assert datamodule_service._explain_build_error(duckdb_error, []) == f"{duckdb_error}\n{hint}"


def test_other_build_errors_get_no_connection_hint(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule(script="CREATE TABLE t AS SELECT * FROM nowhere")
    strata.build(dm_uuid)
    error = strata.datamodule(dm_uuid).last_build_error or ""
    assert "nowhere" in error and "getvariable" not in error and "ODBC" not in error
    assert datamodule_service._explain_build_error("Catalog Error: x", []) is None


# ---------------------------------------------------------------------------
# The connection form's Driver select fetches only the new driver's fields: the
# form used to re-submit itself as a GET, putting every typed field (a password
# too) into the URL.
# ---------------------------------------------------------------------------


def test_the_driver_select_sends_only_the_driver(strata: Strata) -> None:
    page = strata.client.get("/admin/connections/new").get_data(as_text=True)
    assert "method='get'" not in page and "form.submit" not in page
    assert 'hx-get="/admin/connections/params"' in page and 'hx-params="driver"' in page
    assert 'id="driver-params"' in page


def test_the_driver_fields_come_alone_and_echo_nothing_else(strata: Strata) -> None:
    resp = strata.client.get(
        "/admin/connections/params?driver=postgres&param_password=hunter2&name=leak"
    )
    assert resp.status_code == 200
    fields = resp.get_data(as_text=True)
    assert '<fieldset id="driver-params">' in fields
    assert 'name="param_host"' in fields and 'name="param_password"' in fields
    assert "hunter2" not in fields and "leak" not in fields


def test_the_driver_fields_of_a_connection_keep_its_secret_hint(strata: Strata) -> None:
    _new_connection(
        strata, "warehouse", "postgres", host="db1", database="dw", user="u", password="pw"
    )
    with strata.app.app_context():
        from strata.models.connection import Connection

        crow = Connection.get_by_name("warehouse")
        assert crow is not None
    fields = strata.client.get(
        f"/admin/connections/params?driver=postgres&connection={crow.uuid}"
    ).get_data(as_text=True)
    assert 'value="db1"' in fields and "leave blank to keep current" in fields
    assert 'value="pw"' not in fields
    assert (
        strata.client.get("/admin/connections/params?driver=x&connection=nope").status_code == 404
    )


def test_a_refused_connection_form_keeps_what_was_typed(strata: Strata) -> None:
    resp = strata.client.post(
        "/admin/connections/new",
        data={"name": "bad name", "driver": "postgres", "param_host": "db9"},
    )
    page = resp.get_data(as_text=True)
    assert resp.status_code == 200 and 'value="db9"' in page
    assert '<option value="postgres" selected>' in page


def test_the_driver_fields_are_for_admins(strata: Strata) -> None:
    resp = strata.client.get(
        "/admin/connections/params?driver=postgres", headers={"X-User": "viewer"}
    )
    assert resp.status_code == 302 and ("error", "Admin access required.") in strata.flashes()
