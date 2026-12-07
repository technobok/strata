"""Admin blueprint — settings, SQL console, system info."""

import logging
import os
from typing import Any

import apsw
import apsw.ext
from flask import (
    Blueprint,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from werkzeug.wrappers import Response

from strata.blueprints import reads as reads_page
from strata.blueprints.auth import admin_required
from strata.config import (
    BOOTSTRAP_ONLY,
    ENV_OVERRIDES,
    REGISTRY,
    Applies,
    ConfigEntry,
    ConfigType,
    live_str,
    parse_value,
    resolve_effective,
    resolve_entry,
    serialize_value,
)
from strata.db import get_db, get_db_path
from strata.models.api_key import ApiKey
from strata.models.app_setting import clear_setting, set_setting
from strata.models.datamodule import Datamodule
from strata.models.report import Report
from strata.services import stream_service

log = logging.getLogger(__name__)

bp = Blueprint("admin", __name__, url_prefix="/admin")


@bp.route("/")
@admin_required
def index() -> str:
    """Admin dashboard."""
    db = get_db()

    # Gather stats
    stats: dict[str, int] = {}
    for table in ("datamodule", "datamodule_version", "report", "schedule", "tag"):
        try:
            row = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            stats[table] = int(row[0]) if row else 0
        except apsw.SQLError:
            stats[table] = 0

    # Active schedules
    try:
        row = db.execute("SELECT COUNT(*) FROM schedule WHERE enabled = 1").fetchone()
        stats["active_schedules"] = int(row[0]) if row else 0
    except apsw.SQLError:
        stats["active_schedules"] = 0

    from strata.models.build_job import BuildJob
    from strata.models.worker_process import WorkerProcess

    return render_template(
        "admin/index.html",
        stats=stats,
        registry=REGISTRY,
        workers=WorkerProcess.alive(),
        job_counts=BuildJob.counts_by_status(),
        public_url_missing=not live_str("server.public_url"),
    )


@bp.route("/keys")
@admin_required
def keys() -> str:
    """Every API key: each datamodule's Excel link and the keys made on datamodule
    pages, with what each reads, who made it and its use. Keys are managed on
    their datamodule's page; an Excel link is replaced from a report's box."""
    rows = []
    for key in ApiKey.get_all():
        report = Report.get_by_id(key.report_id) if key.report_id is not None else None
        dm_id = report.datamodule_id if report is not None else key.datamodule_id
        dm = Datamodule.get_by_id(dm_id) if dm_id is not None else None
        rows.append({"key": key, "datamodule": dm, "report": report})
    return render_template("admin/keys.html", rows=rows)


@bp.route("/reads")
@admin_required
def reads() -> str | Response:
    """The read audit: every read of every datamodule, newest first."""

    def url(csv: bool = False, **query: Any) -> str:
        return url_for("admin.reads_csv" if csv else "admin.reads", **query)

    return reads_page.render(None, url)


@bp.route("/reads.csv")
@admin_required
def reads_csv() -> Response:
    return reads_page.csv_response(None, "reads.csv")


@bp.route("/config", methods=["GET", "POST"])
@admin_required
def config() -> str | Response:
    """View and edit application configuration.

    Each row resolves to (effective, source) where source is 'env', 'db', or
    'default', and says when a change takes effect (``ConfigEntry.applies``).
    Env-overridden rows render read-only. Bootstrap-only rows (the DB /
    project-root paths needed before the DB opens) are also read-only.
    """
    if request.method == "POST":
        action = request.form.get("action", "save")
        if action == "clear":
            key = request.form.get("clear_key", "")
            entry = resolve_entry(key)
            if entry is not None and key not in BOOTSTRAP_ONLY:
                clear_setting(key)
                flash(f"Cleared '{key}' (now using the default; {entry.applies.value}).", "success")
            return redirect(url_for("admin.config"))

        # action == 'save': iterate all registry entries.
        before = _effective_stored()
        inert_overrides: list[str] = []
        errors: list[str] = []
        for entry in REGISTRY:
            if entry.key in BOOTSTRAP_ONLY:
                continue
            form_key = f"config_{entry.key}"
            present = request.form.get(f"{form_key}_present") == "1"
            if not present:
                continue

            if entry.type is ConfigType.BOOL:
                raw = "true" if request.form.get(form_key) else "false"
            elif entry.secret:
                # Empty submission keeps the existing stored secret (never overwrite
                # with blank just because the operator didn't retype it).
                raw = request.form.get(form_key, "")
                if not raw:
                    continue
            else:
                raw = request.form.get(form_key, "").strip()

            if raw == "":
                clear_setting(entry.key)
                continue

            # Validate INT now so we don't store something that fails parse at boot.
            if entry.type is ConfigType.INT:
                try:
                    parse_value(entry, raw)
                except ValueError:
                    errors.append(f"{entry.key}: '{raw}' is not a valid integer")
                    continue

            set_setting(entry.key, raw, entry.description)
            env_name = ENV_OVERRIDES.get(entry.key)
            if env_name and os.environ.get(env_name):
                inert_overrides.append(f"{entry.key} (overridden by ${env_name})")

        for err in errors:
            flash(err, "error")
        if inert_overrides:
            flash(
                "Saved, but these are currently inert because of env-var overrides "
                "(value will take effect once the env var is unset): " + ", ".join(inert_overrides),
                "info",
            )
        if not errors:
            after = _effective_stored()
            changed = [e for e in REGISTRY if before[e.key] != after[e.key]]
            flash(_saved_message(changed), "success")
        return redirect(url_for("admin.config"))

    rows = []
    for entry in REGISTRY:
        effective, source = resolve_effective(entry, os.environ.get)
        rows.append(
            {
                "entry": entry,
                "effective": effective,
                "source": source,
                "env_name": ENV_OVERRIDES.get(entry.key, ""),
                "bootstrap_only": entry.key in BOOTSTRAP_ONLY,
                "type": entry.type.value,
                "applies": entry.applies,
            }
        )

    return render_template("admin/config.html", rows=rows, live=Applies.LIVE)


def _effective_stored() -> dict[str, str]:
    """Each setting's stored value, or its default when no row is stored."""
    stored = {str(k): str(v) for k, v in get_db().execute("SELECT key, value FROM app_setting")}
    return {e.key: stored.get(e.key, serialize_value(e, e.default)) for e in REGISTRY}


def _saved_message(changed: list[ConfigEntry]) -> str:
    """'Configuration saved. Applies immediately: a. Restart the app: b.'"""
    if not changed:
        return "Configuration saved (no changes)."
    parts = []
    for applies in Applies:
        keys = [e.key for e in changed if e.applies is applies]
        if keys:
            label = applies.value[0].upper() + applies.value[1:]
            parts.append(f"{label}: {', '.join(keys)}.")
    return "Configuration saved. " + " ".join(parts)


def _get_schema() -> list[dict[str, object]]:
    """Return [{name, columns}] for every user table in the metadata DB."""
    db = get_db()
    tables: list[dict[str, object]] = []
    for (name,) in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall():
        cols = [row[1] for row in db.execute(f"PRAGMA table_info({name})").fetchall()]
        tables.append({"name": name, "columns": cols})
    return tables


def _deny_attach(operation: int, *_: object) -> int:
    if operation in (apsw.SQLITE_ATTACH, apsw.SQLITE_DETACH):
        return apsw.SQLITE_DENY
    return apsw.SQLITE_OK


def _run_readonly(query: str) -> tuple[list[str], list[tuple]]:
    """Run one statement on a read-only connection to the metadata DB.

    The connection is opened read-only and refuses ATTACH, so nothing typed in
    the console can change the metadata DB or open another database file. A
    second statement after the first is refused rather than silently run.
    """
    conn = apsw.Connection(get_db_path(), flags=apsw.SQLITE_OPEN_READONLY)
    try:
        conn.authorizer = _deny_attach
        remaining = apsw.ext.query_info(conn, query).query_remaining
        if remaining and remaining.strip():
            raise ValueError("Run one statement at a time.")
        cursor = conn.execute(query)
        # APSW raises ExecutionCompleteError if the cursor has no remaining
        # rows (empty SELECT, side-effect PRAGMA, etc.).
        try:
            columns = [desc[0] for desc in cursor.description]
        except apsw.ExecutionCompleteError:
            columns = []
        return columns, cursor.fetchall()
    finally:
        conn.close()


def _console_query(query: str) -> tuple[list[str], list[tuple], str | None]:
    """The console's query run read-only: (columns, rows, error)."""
    if not query:
        return [], [], "No query provided."
    # Only allow SELECT statements for safety
    first_word = query.split()[0].upper() if query.split() else ""
    if first_word not in ("SELECT", "PRAGMA", "EXPLAIN"):
        return [], [], "Only SELECT, PRAGMA, and EXPLAIN queries are allowed."
    try:
        columns, rows = _run_readonly(query)
    except (apsw.Error, ValueError) as e:
        return [], [], str(e)
    return columns, rows, None


SHOWN_ROWS = 1000  # the console shows this many; Export XLSX has them all


def _console_page(
    query: str, columns: list[str], rows: list[tuple], error: str | None, executed: bool
) -> str:
    """The console (or, over HTMX, its result only: Execute swaps it in place)."""
    template = "admin/_sql_results.html" if request.headers.get("HX-Request") else "admin/sql.html"
    return render_template(
        template,
        query=query,
        columns=columns,
        rows=rows[:SHOWN_ROWS],
        error=error,
        row_count=len(rows),
        executed=executed,
        schema=_get_schema(),
    )


@bp.route("/sql", methods=["GET", "POST"])
@admin_required
def sql_console() -> str:
    """SQL console for ad-hoc metadata queries."""
    if request.method != "POST":
        return _console_page("", [], [], None, executed=False)
    query = request.form.get("query", "").strip()
    columns, rows, error = _console_query(query)
    return _console_page(query, columns, rows, error, executed=error is None)


@bp.route("/sql/export", methods=["POST"])
@admin_required
def sql_export() -> str | Response:
    """The console's query as an Excel workbook (query.xlsx); an error, or a statement
    with no result set, comes back on the console page instead."""
    query = request.form.get("query", "").strip()
    columns, rows, error = _console_query(query)
    if error is None and not columns:
        error = "That statement returned no result set to export."
    if error is not None:
        return _console_page(query, [], [], error, executed=False)
    return stream_service.xlsx_attachment(columns, rows, "query.xlsx")
