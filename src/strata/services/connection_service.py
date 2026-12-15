"""Connection driver registry, encryption, and ATTACH helpers.

Connection params are stored in the metadata DB encrypted with the app's
secret_key (already auto-generated at init_db_at). Adding a driver means
adding a DriverSpec entry to DRIVERS.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import duckdb

from strata.crypto import decrypt_text, encrypt_text

log = logging.getLogger(__name__)


def encrypt_params(params: dict) -> str:
    """JSON-serialize and Fernet-encrypt a params dict."""
    return encrypt_text(json.dumps(params))


def decrypt_params(token: str) -> dict:
    """Fernet-decrypt and JSON-parse back into a params dict."""
    try:
        return json.loads(decrypt_text(token))
    except RuntimeError as exc:
        raise RuntimeError("connection params decryption failed (key changed?)") from exc


# ---------------------------------------------------------------------------
# Driver registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ParamField:
    name: str
    label: str
    kind: str = "text"  # 'text' | 'password' | 'number' | 'textarea'
    required: bool = True
    default: str | None = None
    secret: bool = False  # if True, blank value at edit-time keeps the existing value


@dataclass(frozen=True)
class DriverSpec:
    label: str
    param_schema: list[ParamField]
    extensions: list[str]
    # Per-driver "make this connection usable under <alias>" function: the
    # build script reads every connection by its local name. ATTACH-able drivers
    # (sqlite, postgres) attach a database named <alias> and return None (it closes
    # with the DuckDB connection); ODBC sets a session variable <alias> holding the
    # odbc_connect() handle and returns that handle, for close_odbc.
    attach: Callable[[duckdb.DuckDBPyConnection, str, dict], int | None]
    # How a build script reads it, shown beside each binding ({name} = alias).
    usage: str
    probe_sql: str = "SELECT 1"


def _sqlite_attach(conn: duckdb.DuckDBPyConnection, alias: str, params: dict) -> int | None:
    path = str(params.get("path", "")).replace("'", "''")
    conn.execute(f"ATTACH '{path}' AS {alias} (TYPE sqlite)")
    return None


def _postgres_attach(conn: duckdb.DuckDBPyConnection, alias: str, params: dict) -> int | None:
    parts = [
        f"host={params['host']}",
        f"port={params.get('port', 5432)}",
        f"dbname={params['database']}",
        f"user={params['user']}",
        f"password={params['password']}",
    ]
    conn_str = " ".join(parts).replace("'", "''")
    conn.execute(f"ATTACH '{conn_str}' AS {alias} (TYPE postgres)")
    return None


# How build scripts read an ODBC connection: odbc('<local name>', '<query>').
# Through FreeTDS, odbc_query()'s SQL Server defaults fail on EVERY decimal
# column ("'SQLSetDescField' for SQL_DESC_TYPE failed"): reading decimals as text,
# parsed back into the exact DECIMAL(p,s), works. Measured 2026-11-24 on Debian's
# tdsodbc 1.3.17 + DuckDB 1.5.6 against SQL Server 2022. Setting
# decimal_columns_precision_through_ard=FALSE with decimal_columns_as_ard_type=FALSE
# instead returns WRONG numbers without an error, so scripts may not set these
# options themselves (datamodule_service refuses them). TEMP: the macro lives in
# the build's session, never in the version file.
ODBC_MACRO = (
    "CREATE OR REPLACE TEMP MACRO odbc(name, query) AS TABLE "
    "SELECT * FROM odbc_query(getvariable(name), query, "
    "decimal_columns_precision_through_ard = FALSE, decimal_columns_as_chars = TRUE)"
)


def define_odbc_macro(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute(ODBC_MACRO)


def _odbc_attach(conn: duckdb.DuckDBPyConnection, alias: str, params: dict) -> int:
    """Create a SET VARIABLE <alias> holding the odbc_connect() handle, and the
    ``odbc(name, query)`` macro that reads it; return the handle, which the
    caller must give to ``close_odbc`` once it is done with ``conn``.

    DuckDB's core odbc_scanner extension is a query-function extension, not a
    storage extension — there's no `ATTACH ... TYPE odbc_scanner`. Instead,
    you connect once and pass the handle to odbc_query() per SELECT. We stash
    the handle in a session variable named after the local name, so build
    scripts reach it as `odbc('<alias>', '...')` (see ODBC_MACRO).
    """
    cs = str(params["connection_string"]).replace("'", "''")
    conn.execute(f"SET VARIABLE {alias} = odbc_connect('{cs}')")
    define_odbc_macro(conn)
    row = conn.execute(f"SELECT getvariable('{alias}')").fetchone()
    assert row is not None
    return int(row[0])


def close_odbc(handles: Iterable[int]) -> None:
    """Close ODBC connections opened by ``attach_into``; never raises.

    odbc_scanner keeps every odbc_connect() connection in a process-wide registry
    until odbc_close(): closing the DuckDB connection or database that opened it
    does not close it (nor does process exit). Without this a long-lived process
    (the worker, the web app's connection Test) keeps a socket per connection per
    build, until it can open no more files (measured 2026-12-15: 2 descriptors per
    connection, FreeTDS). Any DuckDB connection with the extension loaded reaches
    the registry, so a fresh one closes them: the caller's own may be in an
    aborted transaction, locked down or interrupted.
    """
    handles = list(handles)
    if not handles:
        return
    try:
        conn = duckdb.connect(":memory:")
        try:
            conn.execute("LOAD odbc_scanner")
            for handle in handles:
                conn.execute("SELECT odbc_close(?::BIGINT)", [handle])
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - must not mask the caller's outcome
        log.warning("could not close ODBC connections %s: %s", handles, exc)


DRIVERS: dict[str, DriverSpec] = {
    "sqlite": DriverSpec(
        label="SQLite (file)",
        param_schema=[
            ParamField(
                "path",
                "Database file path (absolute, inside the container — e.g. "
                "/app/instance/external.sqlite3; bind-mount the file)",
            )
        ],
        extensions=[],
        attach=_sqlite_attach,
        usage="{name}.<table>",
    ),
    "postgres": DriverSpec(
        label="PostgreSQL",
        param_schema=[
            ParamField("host", "Host"),
            ParamField("port", "Port", kind="number", required=False, default="5432"),
            ParamField("database", "Database"),
            ParamField("user", "User"),
            ParamField("password", "Password", kind="password", secret=True),
        ],
        extensions=["postgres"],
        attach=_postgres_attach,
        usage="{name}.<schema>.<table>",
    ),
    "odbc": DriverSpec(
        label="ODBC (any driver — typically FreeTDS for SQL Server)",
        param_schema=[
            # Not marked secret=True even though the string contains PWD=…:
            # the operator needs to see the existing connection-string contents
            # (host, UID, driver-specific options) to meaningfully edit them.
            # The value is still Fernet-encrypted at rest in the DB.
            ParamField(
                "connection_string",
                "ODBC connection string",
                kind="textarea",
            ),
        ],
        # odbc_scanner is published in DuckDB's CORE extensions repo (v1.5.2+),
        # not community-extensions. Earlier versions of strata pointed at
        # community/odbc_scanner which 404s.
        extensions=["odbc_scanner"],
        attach=_odbc_attach,
        usage="odbc('{name}', '<SQL Server query>')",
    ),
}


def _install_load(conn: duckdb.DuckDBPyConnection, ext: str) -> None:
    """INSTALL+LOAD a DuckDB extension.

    Accepts 'name' for core extensions or 'community/name' for the community
    repo (e.g. 'community/mssql').
    """
    if "/" in ext:
        repo, name = ext.split("/", 1)
        conn.execute(f"INSTALL {name} FROM {repo}")
    else:
        name = ext
        conn.execute(f"INSTALL {name}")
    conn.execute(f"LOAD {name}")


def usage(driver: str, name: str) -> str:
    """How a build script reads a connection bound under ``name``."""
    spec = DRIVERS.get(driver)
    return spec.usage.format(name=name) if spec else name


def attach_into(
    conn: duckdb.DuckDBPyConnection, alias: str, driver: str, params: dict
) -> int | None:
    """Load required extensions and bind the source under `alias` on conn.

    For ATTACH-able drivers (sqlite, postgres) the alias is a DuckDB database,
    which closes with ``conn``: returns None. For ODBC it is the name of a
    session variable holding the odbc_connect() handle: returns that handle,
    which the caller must pass to ``close_odbc`` after closing ``conn``.
    """
    spec = DRIVERS[driver]
    for ext in spec.extensions:
        _install_load(conn, ext)
    return spec.attach(conn, alias, params)


def test_connection(driver: str, params: dict) -> tuple[bool, str]:
    """Probe a connection by ATTACHing it and running a trivial query."""
    if driver not in DRIVERS:
        return False, f"Unknown driver: {driver}"
    spec = DRIVERS[driver]
    handles: list[int] = []
    try:
        conn = duckdb.connect(":memory:")
        try:
            handle = attach_into(conn, "probe", driver, params)
            if handle is not None:
                handles.append(handle)
            conn.execute(spec.probe_sql).fetchall()
        finally:
            conn.close()
            close_odbc(handles)
        return True, "OK"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
