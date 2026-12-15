"""Datamodule build runner: build into tmp, atomic-swap live, TTL freshness.

A build writes a brand-new immutable ``versions/<uuid>.duckdb`` file, then a
single SQLite transaction marks the version ready and flips
``datamodule.live_version_id``. Servers resolve the live version at request
start and open it read-only, so a rebuild never disturbs in-flight readers
(they finish on their own inode).

Single-flight is a cross-process lease on the datamodule row
(``build_token`` / ``build_lease_until``): whoever builds holds it, a daemon
thread renews it every HEARTBEAT_SECONDS, and an expired lease means the
builder died. A version row is 'building' only while its builder holds the
lease, so taking over an expired lease fails the dead builder's rows.
"""

import logging
import os
import re
import shutil
import threading
import time
import uuid as uuid_lib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import apsw
import duckdb
from flask import current_app
from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename

from strata.db import get_db, get_db_path, transaction
from strata.models.connection import Connection
from strata.models.datamodule import Datamodule
from strata.models.datamodule_connection import DatamoduleConnection
from strata.models.datamodule_version import DatamoduleVersion
from strata.models.dependency import Dependency
from strata.models.source_file import SourceFile
from strata.services import access, connection_service, duck, script_template

log = logging.getLogger(__name__)

# source('name') references in build scripts -> the on-disk path of an uploaded
# file. Best-effort raw-text match.
_SOURCE_RE = re.compile(r"source\(\s*(['\"])(.*?)\1\s*\)")

# ---------------------------------------------------------------------------
# Build lease (cross-process single-flight)
# ---------------------------------------------------------------------------

LEASE_SECONDS = 60
HEARTBEAT_SECONDS = 15
LEASE_POLL_SECONDS = 1.0
DEAD_BUILD_ERROR = "build stopped: the process running it died or was killed"
DELETED_ERROR = "the datamodule was deleted"


class DatamoduleGone(RuntimeError):
    """The datamodule was deleted while a build waited for it or ran."""


NOTHING_TO_BUILD = "Nothing to build: the build script is empty or only comments."


class NothingToBuild(RuntimeError):
    """The build script is empty or only comments (user, 2026-11-27): no build is
    queued or run, nothing fails and nothing alerts."""


def nothing_to_build(dm: Datamodule) -> bool:
    return script_template.is_empty_script(dm.build_script)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


class BuildLease:
    """A held build lease on one datamodule, renewed from a daemon thread.

    The heartbeat uses its own SQLite connection (APSW connections are not
    shared across threads here). DuckDB releases the GIL while it executes, so
    the heartbeat keeps running during a long build.
    """

    def __init__(self, dm_id: int, token: str) -> None:
        self.dm_id = dm_id
        self.token = token
        self._db_path = get_db_path()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, name=f"lease-{dm_id}", daemon=True)
        self._thread.start()

    @staticmethod
    def try_acquire(dm_id: int) -> BuildLease | None:
        now = datetime.now(UTC)
        token = uuid_lib.uuid4().hex
        with transaction() as cur:
            cur.execute(
                "UPDATE datamodule SET build_token = ?, build_lease_until = ? WHERE id = ? "
                "AND (build_token IS NULL OR build_lease_until IS NULL OR build_lease_until < ?)",
                (token, _iso(now + timedelta(seconds=LEASE_SECONDS)), dm_id, _iso(now)),
            )
            if int(cur.execute("SELECT changes()").fetchone()[0]) == 0:  # type: ignore[index]
                if cur.execute("SELECT 1 FROM datamodule WHERE id = ?", (dm_id,)).fetchone():
                    return None
                # Deleted: waiting for its lease would never end.
                raise DatamoduleGone(DELETED_ERROR)
            # Any row still 'building' belonged to a builder whose lease expired.
            cur.execute(
                "UPDATE datamodule_version SET status = 'failed', build_ended_at = ?, "
                "error_message = ? WHERE datamodule_id = ? AND status = 'building'",
                (_iso(now), DEAD_BUILD_ERROR, dm_id),
            )
        return BuildLease(dm_id, token)

    @staticmethod
    def acquire_waiting(dm_id: int) -> BuildLease:
        """Take the lease, waiting while another builder holds it.

        Always ends: a live holder finishes, a dead one's lease expires within
        LEASE_SECONDS.
        """
        while True:
            lease = BuildLease.try_acquire(dm_id)
            if lease is not None:
                return lease
            time.sleep(LEASE_POLL_SECONDS)

    def _beat(self) -> None:
        conn = apsw.Connection(self._db_path)
        conn.execute("PRAGMA busy_timeout = 5000;")
        try:
            while not self._stop.wait(HEARTBEAT_SECONDS):
                until = _iso(datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS))
                try:
                    conn.execute(
                        "UPDATE datamodule SET build_lease_until = ? "
                        "WHERE id = ? AND build_token = ?",
                        (until, self.dm_id, self.token),
                    )
                except apsw.Error as exc:
                    log.warning("lease heartbeat failed (dm=%s): %s", self.dm_id, exc)
        finally:
            conn.close()

    def release(self) -> None:
        self._stop.set()
        self._thread.join(timeout=10)
        with transaction() as cur:
            cur.execute(
                "UPDATE datamodule SET build_token = NULL, build_lease_until = NULL "
                "WHERE id = ? AND build_token = ?",
                (self.dm_id, self.token),
            )


def reap_dead_builds(dry_run: bool = False) -> list[str]:
    """Fail 'building' rows (and statuses) whose datamodule has no valid lease.

    Returns "<path>: <version uuid prefix>" per dead build. Used by reconcile
    and the worker's periodic sweep; a takeover in BuildLease.try_acquire does
    the same for one datamodule.
    """
    now = _iso(datetime.now(UTC))
    no_lease = "(d.build_token IS NULL OR d.build_lease_until IS NULL OR d.build_lease_until < ?)"
    rows = (
        get_db()
        .execute(
            "SELECT d.path, v.id, v.uuid FROM datamodule_version v "
            "JOIN datamodule d ON d.id = v.datamodule_id "
            f"WHERE v.status = 'building' AND {no_lease} ORDER BY d.path, v.id",
            (now,),
        )
        .fetchall()
    )
    if not dry_run:
        with transaction() as cur:
            for _, version_id, _ in rows:
                cur.execute(
                    "UPDATE datamodule_version SET status = 'failed', build_ended_at = ?, "
                    "error_message = ? WHERE id = ? AND status = 'building'",
                    (now, DEAD_BUILD_ERROR, version_id),
                )
            cur.execute(
                "UPDATE datamodule SET build_status = 'failed', last_build_error = ? "
                "WHERE build_status = 'building' AND id IN (SELECT d.id FROM datamodule d "
                f"WHERE {no_lease})",
                (DEAD_BUILD_ERROR, now),
            )
    return [f"{path}: {str(vuuid)[:8]}" for path, _, vuuid in rows]


# ---------------------------------------------------------------------------
# Storage layout (flat, keyed by datamodule uuid with 2-char fan-out)
# ---------------------------------------------------------------------------


def data_root() -> Path:
    return Path(current_app.config["DATA_ROOT"])


def dm_dir(dm_uuid: str) -> Path:
    return data_root() / dm_uuid[:2] / dm_uuid


def _ensure_dirs(dm_uuid: str) -> Path:
    base = dm_dir(dm_uuid)
    for sub in ("versions", "sources", "tmp"):
        (base / sub).mkdir(parents=True, exist_ok=True)
    return base


@dataclass
class Folder:
    name: str  # versions, sources, runs, tmp
    files: int
    bytes: int


def folder_of(dm_uuid: str) -> str:
    """Its folder relative to the data folder (as the datamodule page shows it)."""
    return f"{dm_uuid[:2]}/{dm_uuid}/"


def folder_contents(dm_uuid: str) -> list[Folder]:
    """What its folder holds, per subfolder (a missing one counts as empty)."""
    base = dm_dir(dm_uuid)
    found = []
    for name in ("versions", "sources", "runs", "tmp"):
        files = (
            [f for f in (base / name).glob("*") if f.is_file()] if (base / name).is_dir() else []
        )
        if files or name != "tmp":
            found.append(Folder(name, len(files), sum(f.stat().st_size for f in files)))
    return found


def version_path(dm_uuid: str, version_uuid: str) -> Path:
    return dm_dir(dm_uuid) / "versions" / f"{version_uuid}.duckdb"


def freeze_lists(modified_by: str = "strata") -> int:
    """Name the owners, viewers and alert list of datamodules made before every list
    had to name someone: a list that followed the access.default_* setting (NULL) gets
    the setting's value now; an empty owners list (the admins only) the admin group;
    an empty viewers list (the owners only) the owners; an alert list that meant the
    Strata admins (NULL) the admin group. What each list lets happen is unchanged.
    Idempotent (``strata-admin init-db`` runs it at every start). Returns how many
    datamodules changed."""
    from strata.services import access

    changed = 0
    for dm in Datamodule.get_all():
        owners, viewers = access.form_owners(dm), access.form_viewers(dm)
        touched = False
        if dm.owners != owners or dm.viewers != viewers:
            dm.set_access(owners, viewers, modified_by=modified_by)
            touched = True
        if not dm.alert_recipients:
            dm.set_alerts([f"@{access.admin_group()}"], dm.stale_alert_seconds)
            touched = True
        changed += touched
    return changed


def live_version(dm: Datamodule) -> DatamoduleVersion | None:
    """The current ready version pointed at by live_version_id, if any."""
    if dm.live_version_id is None:
        return None
    version = DatamoduleVersion.get_by_id(dm.live_version_id)
    if version is None or version.status != "ready":
        return None
    return version


def live_version_path(dm: Datamodule) -> Path | None:
    version = live_version(dm)
    return version_path(dm.uuid, version.uuid) if version else None


def _storage_version(conn: duckdb.DuckDBPyConnection) -> str:
    """The effective storage_compatibility_version this snapshot was written with.

    Read from the build connection (a build script may SET its own pin); DuckDB's
    default is a broadly-compatible floor (v0.10.2 on 1.4.x). The file itself only
    records the minimum-reader family, so the setting value is recorded here.
    """
    row = conn.execute("SELECT current_setting('storage_compatibility_version')").fetchone()
    return str(row[0]) if row else "unknown"


# ---------------------------------------------------------------------------
# Source files (uploaded build inputs)
# ---------------------------------------------------------------------------


def sources_dir(dm_uuid: str) -> Path:
    d = dm_dir(dm_uuid) / "sources"
    d.mkdir(parents=True, exist_ok=True)
    return d


def source_disk_path(dm_uuid: str, stored_name: str) -> Path:
    return sources_dir(dm_uuid) / stored_name


def save_source(
    dm: Datamodule, file_storage: FileStorage, filename: str, uploaded_by: str
) -> SourceFile:
    """Store an uploaded file under sources/ and record it (replacing same-name)."""
    safe = secure_filename(filename) or "file"
    stored_name = f"{uuid_lib.uuid4().hex}_{safe}"
    dest = source_disk_path(dm.uuid, stored_name)
    file_storage.save(str(dest))
    byte_size = dest.stat().st_size

    existing = SourceFile.get_by_filename(dm.id, filename)
    if existing is not None:
        delete_source(dm, existing)
    return SourceFile.create(
        datamodule_id=dm.id,
        filename=filename,
        stored_name=stored_name,
        byte_size=byte_size,
        content_type=file_storage.mimetype or None,
        uploaded_by=uploaded_by,
    )


def delete_source(dm: Datamodule, source_file: SourceFile) -> None:
    source_disk_path(dm.uuid, source_file.stored_name).unlink(missing_ok=True)
    source_file.delete()


def _render_sources(build_script: str, source_map: dict[str, str]) -> str:
    """Expand source('name') references to the on-disk path as a SQL string literal."""

    def repl(match: re.Match[str]) -> str:
        name = match.group(2)
        if name not in source_map:
            raise RuntimeError(
                f"build script references source('{name}') which is not an uploaded source file"
            )
        return "'" + source_map[name].replace("'", "''") + "'"

    return _SOURCE_RE.sub(repl, build_script)


# ---------------------------------------------------------------------------
# Failure backoff
# ---------------------------------------------------------------------------

BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 3600


class GateError(RuntimeError):
    """A gate check found rows, or could not run: the build fails before the swap."""


def _run_gate_checks(
    conn: duckdb.DuckDBPyConnection, dm: Datamodule, deadline: duck.Deadline
) -> None:
    """Evaluate the datamodule's gate checks on the build connection (the new
    data). Any rows, or a check that cannot run, fail the build: the previous
    version stays live, through the normal failure path and its back-off."""
    from strata.models.report import Report
    from strata.models.report_check import ReportCheck
    from strata.services import report_service

    for report_id, check in sorted(ReportCheck.for_datamodule(dm.id).items()):
        if not check.gate:
            continue
        report = Report.get_by_id(report_id)
        if report is None:
            continue
        try:
            count, sample = report_service.gate_rows(conn, report)
        except (report_service.ArgError, duck.SqlShapeError, duckdb.Error) as exc:
            if deadline.expired:
                raise  # the build's own time limit, reported as such
            raise GateError(f"check '{report.name}' could not run: {exc}") from exc
        if count:
            shown = "; ".join(", ".join(str(v) for v in row) for row in sample)
            more = " …" if count > len(sample) else ""
            raise GateError(f"check '{report.name}' found {count} row(s): {shown}{more}")


class BackoffError(RuntimeError):
    """An automatic rebuild was not attempted: the datamodule's last build failed recently."""


@dataclass
class BuildRun:
    """How one requested build treats the datamodules it touches.

    ``auto``: an automatic trigger (a stale read). Stale datamodules whose last
    build failed are then not retried before their ``retry_after``; manual and
    scheduled builds retry regardless.

    ``cascade``: "build with all dependencies". Every dependency is
    force-rebuilt, whatever its TTL, each datamodule once per run (``built``
    memoises them, so a dependency shared along two paths builds once).
    """

    auto: bool = False
    cascade: bool = False
    built: dict[int, DatamoduleVersion] = field(default_factory=dict)


def backoff_seconds(failures: int) -> int:
    return min(BACKOFF_BASE_SECONDS * 2 ** max(failures - 1, 0), BACKOFF_MAX_SECONDS)


def in_backoff(dm: Datamodule) -> bool:
    if not dm.retry_after:
        return False
    try:
        until = datetime.fromisoformat(dm.retry_after)
    except ValueError:
        return False
    return datetime.now(UTC) < until


def _backoff_error(dm: Datamodule) -> BackoffError:
    return BackoffError(
        f"'{dm.path}' is stale and its last build failed; no automatic retry before "
        f"{dm.retry_after} (last error: {dm.last_build_error})"
    )


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


def _resolve_dependencies(
    dm: Datamodule, chain: frozenset[int], run: BuildRun
) -> list[tuple[str, str]]:
    """Refresh each dependency that is stale (TTL pull); return (local_name, path)."""
    attachments: list[tuple[str, str]] = []
    for dep in Dependency.get_for_datamodule(dm.id):
        dep_dm = Datamodule.get_by_id(dep.depends_on_id)
        if dep_dm is None:
            raise RuntimeError(f"dependency '{dep.local_name}': datamodule was deleted")
        if dep_dm.id in chain:
            raise RuntimeError(f"dependency cycle detected via '{dep_dm.path}'")
        try:
            if run.cascade:
                dep_version = run.built.get(dep_dm.id) or build_datamodule(
                    dep_dm, f"dependency:{dm.path} (all)", _stack=chain, run=run
                )
            else:
                dep_version = ensure_fresh(
                    dep_dm, f"dependency:{dm.path}", dep_dm.ttl_seconds, _stack=chain, run=run
                )
        except NothingToBuild:
            # Its script builds nothing: the data it has is the data it will have.
            kept = live_version(dep_dm)
            if kept is None:
                raise RuntimeError(
                    f"dependency '{dep.local_name}': '{dep_dm.path}' has nothing to build "
                    "(its build script is empty or only comments), so it has no data"
                ) from None
            dep_version = kept
        # Read after any rebuild above: that build may have locked (or unlocked) it.
        current = Datamodule.get_by_id(dep_dm.id)
        if current is not None and current.access_lock:
            raise RuntimeError(
                f"dependency '{dep.local_name}': '{dep_dm.path}' is locked (its owners are "
                "fixing who may read it), so it cannot be read"
            )
        attachments.append((dep.local_name, str(version_path(dep_dm.uuid, dep_version.uuid))))
    return attachments


def _resolve_connections(dm: Datamodule) -> list[tuple[str, Connection]]:
    attachments: list[tuple[str, Connection]] = []
    for dmc in DatamoduleConnection.get_for_datamodule(dm.id):
        crow = Connection.get_by_id(dmc.connection_id)
        if crow is None:
            raise RuntimeError(f"connection binding '{dmc.local_name}': connection was deleted")
        attachments.append((dmc.local_name, crow))
    return attachments


NOTHING_BUILT = (
    "The build script created no tables or views, so the new version would be empty "
    "(the previous version stays live). A SELECT on its own runs and its rows are thrown "
    "away: keep them with CREATE TABLE <name> AS SELECT …"
)


def _require_something_built(conn: duckdb.DuckDBPyConnection) -> None:
    """A version with no table or view of its own has nothing for a report to read:
    fail the build rather than swap in an empty version. Only the version's own
    database counts: attached dependencies and connections are other databases, and
    temp objects (not kept) live in DuckDB's `temp` database."""
    row = conn.execute(
        "SELECT (SELECT count(*) FROM duckdb_tables() "
        "        WHERE NOT internal AND database_name = current_database())"
        " + (SELECT count(*) FROM duckdb_views() "
        "    WHERE NOT internal AND database_name = current_database())"
    ).fetchone()
    if not row or not row[0]:
        raise RuntimeError(NOTHING_BUILT)


# DuckDB's words when a script's odbc()/odbc_query() has no usable connection
# handle, or no ODBC connection is bound at all (the macro is then undefined and
# odbc_query's extension unloaded).
_ODBC_NULL_HANDLE = "ODBC connection must be not NULL"
_ODBC_NOT_DEFINED = (
    'name "odbc_query" is not in the catalog',
    "Table Function with name odbc does not exist",
)
# odbc_query() called directly on a SQL Server decimal column (FreeTDS).
_ODBC_DECIMAL = "'SQLSetDescField' for SQL_DESC_TYPE failed"
# A query of several T-SQL statements: FreeTDS describes it as having no columns.
_ODBC_BATCH = "Resulting columns from 'SQLPrepare' and 'SQLExecute' do not match"
# One connection read twice in one DuckDB statement (e.g. a UNION ALL of two odbc()).
_ODBC_REUSED = "ODBC connection not found on global init"

ODBC_OPTIONS_REFUSED = (
    "A build script may not set odbc_query's decimal_columns_* options: read SQL Server "
    "with odbc('<local name>', '...'), which sets them (one combination of them returns "
    "wrong numbers without an error)."
)
# Strata opens each bound ODBC connection before the script and closes it after
# (connection_service.close_odbc). A script that opened its own would leak it for
# the life of the process; one that closed Strata's could let another build's new
# connection reuse its handle (the scanner's handle is the connection's address),
# which Strata's own close would then shut.
ODBC_LIFECYCLE_WORDS = ("odbc_connect", "odbc_close", "close_connection")
ODBC_LIFECYCLE_REFUSED = (
    "A build script may not open or close ODBC connections (odbc_connect, odbc_close, "
    "close_connection): Strata opens each bound connection before the script and closes "
    "it after. Read one with odbc('<local name>', '...')."
)
ODBC_DECIMAL_HINT = (
    "odbc_query() cannot read a SQL Server decimal column through FreeTDS. Read the "
    "connection with odbc('<local name>', '...') instead: it reads decimals exactly."
)
ODBC_BATCH_HINT = (
    "Through ODBC a query must be one SELECT (a WITH ... SELECT is fine): several "
    "statements (DECLARE, SET, a temp table, EXEC) cannot be read. Rewrite it as one "
    "SELECT: a CTE instead of a temp table, an expression instead of a variable, a "
    "Jinja {% if %} or loop instead of dynamic SQL (see Build scripts)."
)


NO_ODBC_BOUND = (
    "This datamodule has no ODBC connection bound, so its build script cannot use "
    "odbc() or odbc_query(). Bind a connection under Connections on the datamodule's "
    "page (Strata then loads ODBC for its builds); the script reads it as "
    "odbc('<local name>', '...')."
)

ODBC_REUSED_HINT = (
    "A connection can be read only once in one statement. Read each company in a "
    "statement of its own (CREATE TABLE t AS SELECT * FROM odbc(...); then "
    "INSERT INTO t BY NAME SELECT * FROM odbc(...);), or put the UNION ALL inside the "
    "SQL Server query (see Build scripts)."
)


def _explain_build_error(error: str, attachments: list[tuple[str, Connection]]) -> str | None:
    """A clearer text for a build error DuckDB words poorly, or None to keep its own:
    a decimal column or a multi-statement query read through FreeTDS; one connection
    read twice in one statement; an odbc() whose
    name is no bound ODBC connection; or odbc() in a datamodule with no ODBC
    connection bound at all (DuckDB then says to INSTALL and LOAD its extension,
    which a build may not do: that advice is replaced, not added to)."""
    if _ODBC_DECIMAL in error:
        return f"{error}\n{ODBC_DECIMAL_HINT}"
    if _ODBC_BATCH in error:
        return f"{error}\n{ODBC_BATCH_HINT}"
    if _ODBC_REUSED in error:
        return f"{error}\n{ODBC_REUSED_HINT}"
    names = [name for name, crow in attachments if crow.driver == "odbc"]
    if any(s in error for s in _ODBC_NOT_DEFINED) and not names:
        return NO_ODBC_BOUND
    if _ODBC_NULL_HANDLE not in error:
        return None
    bound = ", ".join(f"odbc('{name}', '...')" for name in names) or "none"
    return (
        f"{error}\nNo ODBC connection is bound under that name. This datamodule's ODBC "
        f"connections: {bound}. A connection is read by the local name it is bound under."
    )


def build_datamodule(
    dm: Datamodule,
    triggered_by: str,
    _stack: frozenset[int] = frozenset(),
    run: BuildRun | None = None,
) -> DatamoduleVersion:
    """Build unconditionally under the datamodule's lease (waiting for it if held).

    A forced build: if someone else is building, wait for them, then build the
    current script anyway. Stale dependencies are refreshed first.
    """
    run = run or BuildRun()
    lease = BuildLease.acquire_waiting(dm.id)
    try:
        fresh = Datamodule.get_by_id(dm.id)
        if fresh is None:
            raise DatamoduleGone(DELETED_ERROR)
        version = _build_leased(fresh, triggered_by, _stack, run)
        run.built[dm.id] = version
        return version
    finally:
        lease.release()


def _build_leased(
    dm: Datamodule, triggered_by: str, _stack: frozenset[int], run: BuildRun
) -> DatamoduleVersion:
    """Build the datamodule into a new version and swap it live (lease held).

    Before running the build script, dependencies are ensure_fresh-ed (TTL pull)
    and ATTACHed read-only by local_name, bound connections are attached via
    connection_service, and ``source('name')`` references expand to uploaded
    files. Returns the ready version; on failure records the failed version +
    datamodule.build_status and re-raises. ``_stack`` carries the datamodule ids
    already building in this chain, for cycle detection.
    """
    if nothing_to_build(dm):
        raise NothingToBuild(NOTHING_TO_BUILD)  # before anything is recorded
    chain = _stack | {dm.id}
    base = _ensure_dirs(dm.uuid)
    with transaction() as cur:
        cur.execute(
            "UPDATE datamodule SET build_status = 'building', last_build_error = NULL WHERE id = ?",
            (dm.id,),
        )
    version = DatamoduleVersion.create_building(dm.id, triggered_by, dm.build_script)
    tmp_file = base / "tmp" / f"{version.uuid}.duckdb"
    final_file = version_path(dm.uuid, version.uuid)
    start = time.monotonic()

    try:
        # Its owners must be allowed every input, before any is read or rebuilt.
        access.check_build(dm)
        # Resolve build inputs (may rebuild dependencies) before opening the file.
        dep_attachments = _resolve_dependencies(dm, chain, run)
        conn_attachments = _resolve_connections(dm)
        source_map = {
            sf.filename: str(source_disk_path(dm.uuid, sf.stored_name))
            for sf in SourceFile.get_for_datamodule(dm.id)
        }
        # A Jinja build script renders now, against the dependency versions this
        # build attaches; the version keeps the rendered text (what really ran).
        script = script_template.render(
            dm.build_script, {name: Path(path) for name, path in dep_attachments}
        )
        if script != dm.build_script:
            version.set_script_snapshot(script)
        rendered = _render_sources(script, source_map)
        if "decimal_columns_" in rendered:
            raise RuntimeError(ODBC_OPTIONS_REFUSED)
        if any(word in rendered for word in ODBC_LIFECYCLE_WORDS):
            raise RuntimeError(ODBC_LIFECYCLE_REFUSED)

        tmp_file.unlink(missing_ok=True)
        conn = duckdb.connect(str(tmp_file))
        deadline = duck.Deadline(conn, duck.build_timeout_seconds())
        odbc_handles: list[int] = []  # closed after conn, whatever happens
        try:
            duck.apply_build_limits(conn)
            for local_name, dep_path in dep_attachments:
                conn.execute(f"ATTACH '{dep_path}' AS {local_name} (READ_ONLY)")
            for local_name, crow in conn_attachments:
                handle = connection_service.attach_into(conn, local_name, crow.driver, crow.params)
                if handle is not None:
                    odbc_handles.append(handle)
            # Trusted setup is done: from here the author's script can only
            # read this datamodule's sources/ and write its tmp/ (services/duck).
            duck.lock_down_build(conn, base)
            if rendered.strip():
                conn.execute(rendered)
            _require_something_built(conn)
            _run_gate_checks(conn, dm, deadline)
            conn.execute("CHECKPOINT")
            storage_version = _storage_version(conn)
        except duckdb.Error as exc:
            if deadline.expired:
                raise RuntimeError(
                    f"build exceeded its time limit of {deadline.seconds}s "
                    "(the build.timeout_seconds setting)"
                ) from exc
            explained = _explain_build_error(str(exc), conn_attachments)
            if explained:
                raise RuntimeError(explained) from exc
            raise
        finally:
            deadline.cancel()
            conn.close()
            connection_service.close_odbc(odbc_handles)
        os.rename(tmp_file, final_file)
    except Exception as exc:
        duration_ms = int((time.monotonic() - start) * 1000)
        version.mark_failed(str(exc), duration_ms)
        # Its own owners lost an input: lock it (a parent's AccessError only fails it).
        lock = str(exc) if isinstance(exc, access.AccessError) and exc.dm_id == dm.id else None
        newly_locked = False
        with transaction() as cur:
            if lock is not None:
                row = cur.execute(
                    "SELECT access_lock FROM datamodule WHERE id = ?", (dm.id,)
                ).fetchone()
                newly_locked = row is not None and row[0] is None
                cur.execute("UPDATE datamodule SET access_lock = ? WHERE id = ?", (lock, dm.id))
            cur.execute(
                "UPDATE datamodule SET build_status = 'failed', last_build_error = ?, "
                "consecutive_failures = consecutive_failures + 1 WHERE id = ?",
                (str(exc), dm.id),
            )
            row = cur.execute(
                "SELECT consecutive_failures FROM datamodule WHERE id = ?", (dm.id,)
            ).fetchone()
            failures = int(row[0]) if row else 1
            retry_at = datetime.now(UTC) + timedelta(seconds=backoff_seconds(failures))
            cur.execute(
                "UPDATE datamodule SET retry_after = ? WHERE id = ?",
                (retry_at.isoformat(), dm.id),
            )
        tmp_file.unlink(missing_ok=True)
        log.warning("datamodule build failed (uuid=%s): %s", dm.uuid, exc)
        from strata.services import alert_service

        if newly_locked:
            alert_service.access_locked(dm.id, triggered_by, str(exc))
        alert_service.build_failed(dm.id, triggered_by, str(exc))
        raise

    duration_ms = int((time.monotonic() - start) * 1000)
    byte_size = final_file.stat().st_size
    ended_at = datetime.now(UTC).isoformat()

    # Atomic success flip: this version ready + live pointer + supersede older.
    with transaction() as cur:
        cur.execute(
            "UPDATE datamodule_version SET status = 'ready', build_ended_at = ?, duration_ms = ?, "
            "byte_size = ?, storage_version = ? WHERE id = ?",
            (ended_at, duration_ms, byte_size, storage_version, version.id),
        )
        # The version row goes with its datamodule: none = deleted during the build.
        flipped = int(cur.execute("SELECT changes()").fetchone()[0]) > 0  # type: ignore[index]
        if flipped:
            cur.execute(
                "UPDATE datamodule_version SET status = 'superseded' "
                "WHERE datamodule_id = ? AND id <> ? AND status = 'ready'",
                (dm.id, version.id),
            )
            cur.execute(
                "UPDATE datamodule SET live_version_id = ?, build_status = 'ready', "
                "storage_version = ?, last_build_error = NULL, consecutive_failures = 0, "
                "retry_after = NULL, access_lock = NULL, valid_until = NULL, modified_at = ? "
                "WHERE id = ?",
                (version.id, storage_version, ended_at, dm.id),
            )
    if not flipped:
        final_file.unlink(missing_ok=True)
        log.warning(
            "datamodule deleted during its build; version discarded (uuid=%s version=%s)",
            dm.uuid,
            version.uuid,
        )
        raise DatamoduleGone(DELETED_ERROR)

    from strata.services import alert_service

    # "Recovered" after a "build failing" mail; re-arms the stale alert.
    alert_service.build_succeeded(dm.id, dm.consecutive_failures)

    # A build can break a report that ran (a table or column it reads is gone):
    # describe each against the new data, best-effort, after the flip.
    try:
        from strata.services import report_service

        newly_broken = report_service.check_reports(dm, version)
        if newly_broken:
            alert_service.reports_broken(dm.id, triggered_by, newly_broken)
    except Exception as exc:
        log.warning("post-build report check failed (uuid=%s): %s", dm.uuid, exc)

    # Retention runs best-effort after every successful flip; never fails a build.
    try:
        pruned = prune_versions(dm)
        if pruned.rows_deleted:
            log.info(
                "pruned %d version(s), freed %d bytes (uuid=%s)",
                pruned.rows_deleted,
                pruned.bytes_freed,
                dm.uuid,
            )
    except Exception as exc:
        log.warning("post-build prune failed (uuid=%s): %s", dm.uuid, exc)

    result = DatamoduleVersion.get_by_id(version.id)
    if result is None:
        raise DatamoduleGone(DELETED_ERROR)
    log.info("datamodule built (uuid=%s version=%s bytes=%d)", dm.uuid, version.uuid, byte_size)
    return result


# ---------------------------------------------------------------------------
# Freshness (TTL pull)
# ---------------------------------------------------------------------------


def _is_stale(dm: Datamodule, version: DatamoduleVersion, effective_ttl: int | None) -> bool:
    now = datetime.now(UTC)
    if dm.valid_until:
        try:
            deadline = datetime.fromisoformat(dm.valid_until)
        except ValueError:
            deadline = None
        if deadline is not None:
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=UTC)  # stored values are UTC
            if now > deadline:
                return True
    if effective_ttl is None:
        return False  # never auto-expire
    if effective_ttl <= 0:
        return True  # ephemeral: always rebuild
    built = version.build_ended_at or version.created_at
    try:
        built_at = datetime.fromisoformat(built)
    except ValueError:
        return True
    if built_at.tzinfo is None:
        built_at = built_at.replace(tzinfo=UTC)
    return (now - built_at).total_seconds() > effective_ttl


def is_stale(dm: Datamodule, version: DatamoduleVersion, effective_ttl: int | None) -> bool:
    return _is_stale(dm, version, effective_ttl)


def ensure_fresh(
    dm: Datamodule,
    triggered_by: str,
    effective_ttl: int | None,
    _stack: frozenset[int] = frozenset(),
    run: BuildRun | None = None,
) -> DatamoduleVersion:
    """Return a ready live version, rebuilding under single-flight if stale.

    ``effective_ttl``: None = never auto-expire, <=0 = always rebuild.
    ``_stack`` carries the current build chain for dependency cycle detection.
    For an automatic ``run``, a stale datamodule in failure backoff raises
    BackoffError instead of being rebuilt.
    """
    run = run or BuildRun()
    version = live_version(dm)
    if version is not None and not _is_stale(dm, version, effective_ttl):
        return version
    if run.auto and in_backoff(dm):
        raise _backoff_error(dm)

    lease = BuildLease.acquire_waiting(dm.id)
    try:
        # Re-read under the lease: the builder we waited for may have rebuilt it.
        fresh = Datamodule.get_by_id(dm.id)
        if fresh is None:
            raise DatamoduleGone(DELETED_ERROR)
        version = live_version(fresh)
        if version is not None and not _is_stale(fresh, version, effective_ttl):
            return version
        if run.auto and in_backoff(fresh):
            raise _backoff_error(fresh)
        return _build_leased(fresh, triggered_by, _stack, run)
    finally:
        lease.release()


# ---------------------------------------------------------------------------
# Retention (prune old versions: rows AND files)
# ---------------------------------------------------------------------------


@dataclass
class PruneResult:
    rows_deleted: int = 0
    files_deleted: int = 0
    bytes_freed: int = 0
    victims: list[str] = field(default_factory=list)  # "ab12cd34 (superseded)"


def prune_candidates(dm: Datamodule) -> list[DatamoduleVersion]:
    """Version rows the retention policy would delete.

    Never the live version, never in-flight ``building`` rows. Re-reads the
    datamodule row: right after a build the caller's dataclass still carries
    the pre-flip live_version_id and policy.
    """
    fresh = Datamodule.get_by_id(dm.id)
    if fresh is None:
        return []
    versions = DatamoduleVersion.list_for(fresh.id)
    eligible = [v for v in versions if v.status != "building" and v.id != fresh.live_version_id]
    if fresh.retention_kind == "age":
        if fresh.retention_age_seconds is None:
            return []  # blank age = keep everything
        cutoff = (datetime.now(UTC) - timedelta(seconds=fresh.retention_age_seconds)).isoformat()
        return [v for v in eligible if (v.build_ended_at or v.created_at) < cutoff]
    # count: keep the newest N non-building rows (failures consume slots);
    # the live version is additionally always kept.
    keep = max(1, fresh.retention_count)
    ranked = sorted(
        (v for v in versions if v.status != "building"),
        key=lambda v: ((v.build_ended_at or v.created_at), v.id),
        reverse=True,
    )
    window = {v.id for v in ranked[:keep]}
    return [v for v in eligible if v.id not in window]


def prune_versions(dm: Datamodule) -> PruneResult:
    """Enforce the retention policy: unlink each victim's file, then delete its row.

    The DELETE re-checks live/building in SQL, so a stale candidate list can
    never null the live pointer (live_version_id is FK ON DELETE SET NULL).
    An in-flight reader of an unlinked file finishes on its own inode.
    """
    result = PruneResult()
    for v in prune_candidates(dm):
        path = version_path(dm.uuid, v.uuid)
        try:
            size = path.stat().st_size
            path.unlink()
            result.files_deleted += 1
            result.bytes_freed += size
        except FileNotFoundError:
            pass  # failed builds never produced a file
        except OSError as exc:
            log.warning("prune: could not remove %s: %s", path, exc)
            continue  # keep the row so the file stays discoverable
        with transaction() as cur:
            cur.execute(
                "DELETE FROM datamodule_version WHERE id = ? AND status != 'building' "
                "AND id != COALESCE((SELECT live_version_id FROM datamodule WHERE id = ?), -1)",
                (v.id, dm.id),
            )
            changed = cur.execute("SELECT changes()").fetchone()
        if changed and changed[0] > 0:
            result.rows_deleted += 1
            result.victims.append(f"{v.uuid[:8]} ({v.status})")
    return result


# ---------------------------------------------------------------------------
# Reconcile (retention sweep + filesystem/DB consistency)
# ---------------------------------------------------------------------------

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_FAN_RE = re.compile(r"^[0-9a-f]{2}$")
_TMP_MAX_AGE_SECONDS = 24 * 3600


@dataclass
class ReconcileReport:
    dry_run: bool
    prune_lines: list[str] = field(default_factory=list)  # "<path>: ab12cd34 (superseded)"
    rows_deleted: int = 0
    files_deleted: int = 0
    bytes_freed: int = 0
    orphan_dirs: list[str] = field(default_factory=list)
    stale_tmp: list[str] = field(default_factory=list)
    orphan_files: list[str] = field(default_factory=list)
    stuck_builds: list[str] = field(default_factory=list)  # "<path>: ab12cd34"
    stale_scratch: list[str] = field(default_factory=list)  # DATA_ROOT/_exports + _tmp
    expired_runs: list[str] = field(default_factory=list)  # older than runs.retention_days
    orphan_snapshots: list[str] = field(default_factory=list)  # runs/ files with no run row
    expired_reads: int = 0  # read-audit rows older than audit.retention_days
    warnings: list[str] = field(default_factory=list)


def reconcile(dry_run: bool = False) -> ReconcileReport:
    """Enforce retention everywhere and sweep the data root back into consistency.

    Removes: versions beyond each datamodule's retention policy, tmp files older
    than a day (crashed builds), version files with no DB row, and whole
    datamodule directories whose datamodule row was deleted. A live version with
    a missing file is only ever WARNED about. Prune runs first so its unlinked
    files never double-count as orphans.
    """
    from strata.services import read_audit, run_service

    report = ReconcileReport(dry_run=dry_run)
    dms = Datamodule.get_all()
    known = {dm.uuid for dm in dms}

    report.stuck_builds = reap_dead_builds(dry_run=dry_run)
    report.expired_runs = run_service.prune_runs(dry_run=dry_run)
    report.expired_reads = read_audit.prune(dry_run=dry_run)
    for dm in dms:
        if dry_run:
            for v in prune_candidates(dm):
                report.prune_lines.append(f"{dm.path}: {v.uuid[:8]} ({v.status})")
                report.rows_deleted += 1
                try:
                    size = version_path(dm.uuid, v.uuid).stat().st_size
                    report.files_deleted += 1
                    report.bytes_freed += size
                except OSError:
                    pass
        else:
            pruned = prune_versions(dm)
            report.prune_lines.extend(f"{dm.path}: {victim}" for victim in pruned.victims)
            report.rows_deleted += pruned.rows_deleted
            report.files_deleted += pruned.files_deleted
            report.bytes_freed += pruned.bytes_freed

        base = dm_dir(dm.uuid)
        if not base.exists():
            continue

        # Crashed builds leave <uuid>.duckdb plus its .wal and .tmp/ spill dir.
        report.stale_tmp.extend(_sweep_old(base / "tmp", dry_run))
        report.orphan_snapshots.extend(run_service.orphan_snapshot_files(dm, dry_run))

        version_uuids = {v.uuid for v in DatamoduleVersion.list_for(dm.id)}
        for f in sorted((base / "versions").glob("*.duckdb")):
            if f.stem in version_uuids:
                continue
            report.orphan_files.append(str(f))
            if not dry_run:
                try:
                    f.unlink()
                except OSError:
                    continue

        live = live_version(dm)
        if live is not None and not version_path(dm.uuid, live.uuid).exists():
            report.warnings.append(f"{dm.path}: live version {live.uuid[:8]} has no file on disk")

    root = data_root()
    for scratch in ("_exports", "_tmp"):  # serve-path exports and spill dirs
        report.stale_scratch.extend(_sweep_old(root / scratch, dry_run))
    if root.exists():
        for fan in sorted(root.iterdir()):
            if not fan.is_dir() or not _FAN_RE.fullmatch(fan.name):
                continue
            for d in sorted(fan.iterdir()):
                if not d.is_dir() or not _UUID_RE.fullmatch(d.name):
                    continue
                if d.name[:2] != fan.name or d.name in known:
                    continue
                report.orphan_dirs.append(str(d))
                if not dry_run:
                    shutil.rmtree(d, ignore_errors=True)
                    try:
                        fan.rmdir()  # removes the fan-out dir only when empty
                    except OSError:
                        pass
    return report


def _sweep_old(directory: Path, dry_run: bool) -> list[str]:
    """Remove (or list) entries of ``directory`` untouched for over a day."""
    swept: list[str] = []
    if not directory.is_dir():
        return swept
    now = time.time()
    for entry in sorted(directory.iterdir()):
        try:
            if now - entry.stat().st_mtime <= _TMP_MAX_AGE_SECONDS:
                continue
            swept.append(str(entry))
            if not dry_run:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink()
        except OSError:
            continue  # racing an in-flight build or export
    return swept
