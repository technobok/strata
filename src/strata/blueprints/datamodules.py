"""Datamodules blueprint — author datamodules, build them, define query reports.

Each datamodule's owners (and the admins) edit it: every route here that names a
datamodule, report, schedule or key is ``owner_required``. Writers create
datamodules. The serve path for running a report lives in blueprints/reports.py.
"""

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import apsw
from flask import (
    Blueprint,
    flash,
    g,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from werkzeug.exceptions import NotFound
from werkzeug.wrappers import Response

from strata.blueprints import reads as reads_page
from strata.blueprints.auth import forbid, login_required, owner_required, writer_required
from strata.models.api_key import ApiKey
from strata.models.build_job import BuildJob
from strata.models.connection import Connection
from strata.models.datamodule import Datamodule
from strata.models.datamodule_connection import DatamoduleConnection
from strata.models.datamodule_version import DatamoduleVersion
from strata.models.dependency import Dependency
from strata.models.report import Report
from strata.models.report_arg import DATA_TYPES, WIDGETS, ReportArg
from strata.models.report_check import SEVERITIES, ReportCheck
from strata.models.report_run import ReportRun
from strata.models.source_file import SourceFile
from strata.models.tag import Tag
from strata.models.worker_process import WorkerProcess
from strata.services import (
    access,
    authoring,
    build_queue,
    connection_service,
    datamodule_service,
    delete_service,
    list_table,
    read_audit,
    report_service,
    script_template,
    search_index,
)
from strata.services.template_service import ALIAS_RE

bp = Blueprint("datamodules", __name__, url_prefix="/datamodules")

_QUEUE_RE = re.compile(r"[a-z0-9_-]{1,32}")


def _parse_ttl(raw: str) -> tuple[int | None, str | None]:
    """TTL form field -> (seconds, error). Blank = never expire; 0 = always rebuild."""
    raw = raw.strip()
    if raw == "":
        return None, None
    try:
        seconds = int(raw)
    except ValueError:
        return None, f"TTL must be a whole number of seconds, not '{raw}'."
    if seconds < 0:
        return None, "TTL cannot be negative (blank = never expire, 0 = always rebuild)."
    return seconds, None


def _parse_retention() -> tuple[str | None, int | None, object, str | None]:
    """Retention fields from the edit form -> (kind, count, age, error).

    kind None = fields absent (the create form has none) -> leave unchanged.
    age uses the Datamodule._UNSET sentinel for "unchanged" because None is a
    real value (keep everything).
    """
    kind = request.form.get("retention_kind", "").strip()
    if not kind:
        return None, None, Datamodule._UNSET, None
    if kind not in ("count", "age"):
        return None, None, Datamodule._UNSET, "Retention policy must be 'count' or 'age'."
    count: int | None = None
    count_raw = request.form.get("retention_count", "").strip()
    if count_raw:
        try:
            count = int(count_raw)
        except ValueError:
            return None, None, Datamodule._UNSET, "Retention count must be an integer."
        if count < 1:
            return None, None, Datamodule._UNSET, "Retention count must be at least 1."
    age_raw = request.form.get("retention_age_seconds", "").strip()
    age: object
    try:
        age = int(age_raw) if age_raw else None  # blank = keep everything
    except ValueError:
        return None, None, Datamodule._UNSET, "Retention age must be a whole number of seconds."
    if isinstance(age, int) and age < 0:
        return None, None, Datamodule._UNSET, "Retention age cannot be negative."
    return kind, count, age, None


def _parse_fixed_args(text: str) -> tuple[dict[str, str | list[str]], str | None]:
    """API-key fixed args: one ``name=value`` per line -> dict.

    A repeated name accumulates a JSON list (how a multiselect arg is fixed).
    """
    fixed: dict[str, str | list[str]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "=" not in line:
            return {}, f"Fixed args: '{line}' is not name=value."
        name, value = line.split("=", 1)
        name = name.strip()
        if not ALIAS_RE.match(name):
            return {}, f"Fixed args: '{name}' is not a valid argument name."
        value = value.strip()
        existing = fixed.get(name)
        if existing is None:
            fixed[name] = value
        elif isinstance(existing, list):
            existing.append(value)
        else:
            fixed[name] = [existing, value]
    return fixed, None


def _parse_whitelist(raw: str) -> tuple[list[str] | None, str | None]:
    """Comma-separated caller-suppliable arg names; blank = no restriction."""
    raw = raw.strip()
    if not raw:
        return None, None
    names = [n.strip() for n in raw.split(",") if n.strip()]
    for name in names:
        if not ALIAS_RE.match(name):
            return None, f"Caller-suppliable args: '{name}' is not a valid argument name."
    return names, None


def _parse_expires(raw: str) -> tuple[str | None, str | None]:
    """Optional date -> valid through the end of that day UTC."""
    raw = raw.strip()
    if not raw:
        return None, None
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return None, "Expiry must be a date (YYYY-MM-DD)."
    return f"{day.isoformat()}T23:59:59+00:00", None


def _apikey_datamodule(key: ApiKey) -> Datamodule | None:
    """Owning datamodule (direct for dm scope, via the report otherwise)."""
    if key.datamodule_id is not None:
        return Datamodule.get_by_id(key.datamodule_id)
    if key.report_id is not None:
        rpt = Report.get_by_id(key.report_id)
        if rpt is not None:
            return Datamodule.get_by_id(rpt.datamodule_id)
    return None


def _parse_args_form() -> tuple[list[dict], str | None]:
    """Read the repeated arg rows from the report form.

    Returns (args, error). Rows are aligned parallel lists; blank-name rows are
    dropped. Every arg name must be a SQL-safe identifier (it becomes a macro
    parameter).
    """
    names = request.form.getlist("arg_name")
    types = request.form.getlist("arg_type")
    widgets = request.form.getlist("arg_widget")
    defaults = request.form.getlist("arg_default")
    requireds = request.form.getlist("arg_required")
    constraints = request.form.getlist("arg_constraint")
    descriptions = request.form.getlist("arg_description")

    def _at(items: list[str], i: int, default: str = "") -> str:
        return items[i] if i < len(items) else default

    args: list[dict] = []
    for i, name in enumerate(names):
        name = name.strip()
        if not name:
            continue
        data_type = _at(types, i, "text")
        widget = _at(widgets, i, "input")
        problem = authoring.arg_problem(name, data_type, widget)
        if problem:
            return [], problem
        args.append(
            {
                "name": name,
                "data_type": data_type,
                "widget": widget,
                "default_value": _at(defaults, i).strip(),
                "required": _at(requireds, i, "yes") == "yes",
                "constraint_query": _at(constraints, i).strip() or None,
                "description": _at(descriptions, i).strip(),
            }
        )
    return args, None


# ---------------------------------------------------------------------------
# Datamodule CRUD + build
# ---------------------------------------------------------------------------


@bp.route("/")
@login_required
def index() -> str | Response:
    """The datamodules the user may edit (an admin: all of them), filtered by
    ``q`` (full-text search), ``tag`` and ``prefix`` (a folder: a path's first parts,
    from its clickable segments), sorted by ``sort`` (services/list_table);
    ``format=xlsx`` exports them. An HTMX request gets the list only."""
    listing = list_table.list_state("datamodules.index", ("q", "tag", "prefix", "sort"))
    tags = Tag.by_datamodule()
    tag, prefix, q = (listing.args.get(k, "") for k in ("tag", "prefix", "q"))
    rows = [_DatamoduleRow(dm, tags.get(dm.id, [])) for dm in Datamodule.get_all()]
    rows = [r for r in rows if access.can_own(r.dm)]
    if tag:
        rows = [r for r in rows if any(t.name.lower() == tag.lower() for t in r.tags)]
    if prefix:
        rows = [r for r in rows if r.dm.path.casefold().startswith(prefix.casefold())]
    search_note = None
    if q:
        found = search_index.search(q)
        if found is None:
            search_note = search_index.TOO_SHORT  # and the list stays as it is
        else:
            rows = [_DatamoduleRow(r.dm, r.tags, found[r.dm.id]) for r in rows if r.dm.id in found]
    sort = list_table.parse_sort(listing.args.get("sort"), _DATAMODULE_COLUMNS)
    rows = list_table.sort_rows(rows, _DATAMODULE_COLUMNS, sort)
    if list_table.wants_xlsx():
        return list_table.export(_DATAMODULE_COLUMNS, rows, "datamodules.xlsx")
    context = {
        "rows": rows,
        "headings": list_table.headings(
            _DATAMODULE_COLUMNS, sort, lambda value: listing.url(sort=value)
        ),
        "search_note": search_note,
        "all_tags": sorted({t.name for ts in tags.values() for t in ts}, key=str.lower),
    }
    if list_table.is_fragment():
        return list_table.fragment("datamodules/_list.html", listing, **context)
    return render_template("datamodules/index.html", listing=listing, **context)


@dataclass(frozen=True)
class _DatamoduleRow:
    dm: Datamodule
    tags: list[Tag]
    hit: search_index.Hit | None = None


_DATAMODULE_COLUMNS = [
    list_table.Column("path", "Path", lambda r: r.dm.path),
    list_table.Column("tags", "Tags", lambda r: ", ".join(t.name for t in r.tags)),
    list_table.Column("description", "Description", lambda r: r.dm.description),
    list_table.Column("status", "Status", lambda r: r.dm.build_status),
    list_table.Column("ttl", "TTL (seconds)", lambda r: r.dm.ttl_seconds),
    list_table.Column("modified", "Modified", lambda r: list_table.local_time(r.dm.modified_at)),
    list_table.Column(
        "address",
        "Address",
        lambda r: url_for("datamodules.edit", uuid=r.dm.uuid, _external=True),
        shown=False,
        sortable=False,
    ),
]


@bp.route("/delete", methods=["POST"])
@login_required
def delete_many() -> str | Response:
    """Delete the datamodules ticked on the Datamodules page: the first post shows
    what goes (and what stops it); the second (``confirm=1``) deletes. Every one
    must be the user's to own (this route names no datamodule in its URL, so it
    checks each itself)."""
    dms = [dm for u in request.form.getlist("uuid") if (dm := Datamodule.get_by_uuid(u))]
    if not dms:
        flash("Tick the datamodules to delete first.", "error")
        return redirect(url_for("datamodules.index"))
    not_owned = [dm.path for dm in dms if not access.can_own(dm)]
    if not_owned:
        forbid(f"Only their owners and the Strata admins can delete {', '.join(not_owned)}.")
    if request.form.get("confirm") != "1":
        plan = delete_service.delete_plan(dms)
        return render_template("datamodules/delete.html", datamodule=None, plan=plan)
    result = delete_service.delete_datamodules(dms, g.user.username)
    if result.refused:
        return make_response(
            render_template("datamodules/delete.html", datamodule=None, plan=result.plan), 409
        )
    flash(f"Deleted {len(result.deleted)} datamodule(s): {', '.join(result.deleted)}.", "success")
    return redirect(url_for("datamodules.index"))


def _parse_tags() -> tuple[list[int] | None, str | None]:
    """(tag ids, error) from the Tags field; (None, None) when the form has no Tags
    field, so a partial post leaves the tags alone."""
    if request.form.get("tags_present") != "1":
        return None, None
    try:
        return authoring.tag_ids(authoring.tag_names(request.form.get("tags", ""))), None
    except authoring.AuthoringError as exc:
        return None, str(exc)


def _path_race_error(exc: apsw.ConstraintError, path: str) -> str:
    """Another save took ``path`` after it was checked: the database's UNIQUE refused
    this one, and the form says the path is taken. Any other constraint is a bug."""
    if "datamodule.path" not in str(exc):
        raise exc
    return authoring.path_taken(path, path)


def _posted_sql(name: str) -> str:
    """A posted script or report body with LF line ends: a browser sends a textarea's
    lines with CRLF, so the script saved by import (LF) would seem changed (and its
    data stale) the first time the page was saved."""
    return request.form.get(name, "").replace("\r\n", "\n")


@bp.route("/new", methods=["GET", "POST"])
@writer_required
def new() -> str | Response:
    error: str | None = None
    if request.method == "POST":
        path = request.form.get("path", "").strip()
        description = request.form.get("description", "").strip()
        build_script = _posted_sql("build_script")
        ttl, ttl_error = _parse_ttl(request.form.get("ttl_seconds", ""))
        tag_ids, tags_error = _parse_tags()
        lists, access_error = _parse_access()
        # A post without the Access fieldset (a script, a test) gets the default lists.
        owners, viewers = (
            lists if lists is not None else (access.form_owners(None), access.form_viewers(None))
        )

        if path_error := authoring.path_problem(path):
            error = path_error
        elif ttl_error:
            error = ttl_error
        elif tags_error:
            error = tags_error
        elif access_error or (access_error := _stays_owner(owners)):
            error = access_error
        else:
            try:
                dm = Datamodule.create(
                    path=path,
                    created_by=g.user.username,
                    description=description,
                    build_script=build_script,
                    ttl_seconds=ttl,
                    owners=owners,
                    viewers=viewers,
                )
            except apsw.ConstraintError as exc:
                error = _path_race_error(exc, path)
        if error is None:
            # Its Excel link exists from the start (the Reports table and every
            # report's Use in Excel box show it), and its alert list names the admins.
            ApiKey.ensure_excel_link(dm.id, g.user.username)
            dm.set_alerts([f"@{access.admin_group()}"], None)
            if tag_ids:
                Tag.set_for_datamodule(dm.id, tag_ids)
            flash("Datamodule created. Build it to produce a live version.", "success")
            return redirect(url_for("datamodules.edit", uuid=dm.uuid))

    return render_template(
        "datamodules/edit.html",
        datamodule=None,
        reports=[],
        versions=[],
        draft=_form_draft(None, typed=error is not None),
        error=error,
    )


@bp.route("/<uuid>/edit", methods=["GET", "POST"])
@owner_required
def edit(uuid: str) -> str | Response:
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()

    error: str | None = None
    if request.method == "POST":
        path = request.form.get("path", "").strip()
        description = request.form.get("description", "").strip()
        build_script = _posted_sql("build_script")
        ttl, ttl_error = _parse_ttl(request.form.get("ttl_seconds", ""))
        retention_kind, retention_count, retention_age, retention_error = _parse_retention()
        build_queue_name = request.form.get("build_queue", "").strip() or None
        alerts, alerts_error = _parse_alerts()
        tag_ids, tags_error = _parse_tags()
        lists, access_error = _parse_access()
        if lists is not None and access_error is None:
            access_error = _stays_owner(lists[0]) or _inputs_allow(dm, lists[0])

        if path_error := authoring.path_problem(path, dm):
            error = path_error
        elif retention_error:
            error = retention_error
        elif ttl_error:
            error = ttl_error
        elif build_queue_name is not None and not _QUEUE_RE.fullmatch(build_queue_name):
            error = "Worker queue: lowercase letters, digits, '-' and '_' only."
        elif alerts_error:
            error = alerts_error
        elif tags_error:
            error = tags_error
        elif access_error:
            error = access_error
        else:
            script_changed = build_script != dm.build_script
            try:
                dm.update(
                    modified_by=g.user.username,
                    path=path,
                    description=description,
                    build_script=build_script,
                    ttl_seconds=ttl,
                    retention_kind=retention_kind,
                    retention_count=retention_count,
                    retention_age_seconds=retention_age,
                    build_queue=build_queue_name,
                )
            except apsw.ConstraintError as exc:
                error = _path_race_error(exc, path)
        if error is None:
            if alerts is not None and alerts != (dm.alert_recipients, dm.stale_alert_seconds):
                dm.set_alerts(*alerts)
            if lists is not None and lists != (dm.owners, dm.viewers):
                dm.set_access(*lists, modified_by=g.user.username)
            if tag_ids is not None:
                Tag.set_for_datamodule(dm.id, tag_ids)
            if script_changed and dm.live_version_id is not None:
                # The live data comes from the old script: stale from now, so the
                # next read or scheduled run rebuilds it (or the Build button).
                dm.mark_stale()
                flash(
                    "Datamodule saved. Its build script changed, so its data is stale: the "
                    "next read or scheduled run rebuilds it with the new script (or press "
                    "Build now).",
                    "success",
                )
            else:
                flash("Datamodule saved.", "success")
            if lists is not None:
                _warn_dependants(dm)
            if _is_htmx():
                saved = page_sections(dm, ("title", "status", "problems", "form-error", "actions"))
                return form_saved(saved, f"{path} — Strata")
            return redirect(url_for("datamodules.edit", uuid=dm.uuid))
        if _is_htmx():
            return page_sections(dm, ("form-error",), error=error)  # what was typed stays

    return render_template("datamodules/edit.html", **_page_context(dm, error=error))


# The datamodule page's sections (S10, 2026-12-07): each a partial with its own id,
# rendered from _page_context. A converted form posts over HTMX with hx-swap="none"
# and its route answers with page_sections(): the sections it changed, out of band, and
# the flash messages.
SECTIONS = {
    "title": "datamodules/_dm_title.html",
    "status": "datamodules/_status.html",
    "problems": "datamodules/_dm_problems.html",
    "form-error": "datamodules/_dm_form_error.html",
    "actions": "datamodules/_dm_actions.html",
    "sources": "datamodules/_dm_sources.html",
    "dependencies": "datamodules/_dm_dependencies.html",
    "connections": "datamodules/_dm_connections.html",
    "reports": "datamodules/_dm_reports.html",
    "named-keys": "datamodules/_dm_named_keys.html",
    "schedules": "datamodules/_dm_schedules.html",
    "jobs": "datamodules/_dm_jobs.html",
    "versions": "datamodules/_dm_versions.html",
    "files": "datamodules/_dm_files.html",
}
# What a build can change on the page.
BUILD_SECTIONS = ("status", "problems", "actions", "jobs", "versions", "reports", "files")


def page_sections(
    dm: Datamodule, names: Sequence[str], with_flash: bool = True, **extra: Any
) -> str:
    """``names``' sections of ``dm``'s page, out of band, then the flash messages
    (not for the status poll: an empty one would clear a message within 2 s).
    ``extra`` overrides the page context (a refused input's typed values and error)."""
    dm = Datamodule.get_by_id(dm.id) or dm  # as the route left it (a build, a save)
    context = {**_page_context(dm), **extra}
    parts = [render_template(SECTIONS[name], oob=True, **context) for name in names]
    if with_flash:
        parts.append(render_template("_flash_oob.html"))
    return "".join(parts)


def _is_htmx() -> bool:
    return bool(request.headers.get("HX-Request"))


def form_saved(html: str, title: str) -> Response:
    """An in-place save's answer: ``html`` (its sections) and the ``form-saved`` event,
    on which app.js takes the form's new unsaved-changes snapshot and sets the
    browser tab's ``title`` (a renamed datamodule or report)."""
    resp = make_response(html)
    resp.headers["HX-Trigger"] = json.dumps({"form-saved": {"title": title}})
    return resp


def _answer(
    dm: Datamodule,
    names: Sequence[str],
    error: str | None = None,
    error_key: str = "",
    typed: dict[str, str] | None = None,
    done: str | None = None,
    anchor: str = "",
    context: dict[str, Any] | None = None,
) -> str | Response:
    """How a section's form is answered. Over HTMX: ``names``' sections out of band
    (a refusal: its section with ``error`` under ``error_key`` and what was ``typed``
    under ``<error_key>_typed``, so nothing typed is lost) and the flash. A plain
    post: the flash and back to the page (``anchor``), as before S10."""
    if _is_htmx():
        extra = dict(context or {})
        if error is not None:
            extra |= {error_key: error, f"{error_key}_typed": typed or {}}
            return page_sections(dm, names, **extra)
        if done:
            flash(done, "success")
        return page_sections(dm, names, **extra)
    if error is not None:
        flash(error, "error")
    elif done:
        flash(done, "success")
    return redirect(url_for("datamodules.edit", uuid=dm.uuid) + anchor)


def _page_context(dm: Datamodule, error: str | None = None) -> dict[str, Any]:
    """Everything the datamodule page and its sections show."""
    deps = Dependency.get_for_datamodule(dm.id)
    dep_names = {d.depends_on_id: Datamodule.get_by_id(d.depends_on_id) for d in deps}
    conns = DatamoduleConnection.get_for_datamodule(dm.id)
    conn_names = {c.connection_id: Connection.get_by_id(c.connection_id) for c in conns}
    # How the build script reads each binding: by its local name, per driver.
    conn_usage = {
        c.id: connection_service.usage(crow.driver, c.local_name)
        for c in conns
        if (crow := conn_names[c.connection_id]) is not None
    }
    reports = Report.get_for_datamodule(dm.id)

    # Excel: each report's link carries the datamodule's Excel key (made with the
    # datamodule; made now for one older than that, so it is listed with the keys
    # below); every key's links stay shown.
    excel_key = ApiKey.ensure_excel_link(dm.id, g.user.username)
    excel_links = (
        {r.id: _excel_url(r, excel_key.link_token()) for r in reports} if excel_key else {}
    )
    api_keys = ApiKey.get_for_datamodule(dm.id)
    key_links = {
        k.id: [
            (r.name, _excel_url(r, k.link_token(), k))
            for r in reports
            if k.scope_type == "datamodule" or r.id == k.report_id
        ]
        for k in api_keys
        if k.token_encrypted is not None
    }

    jobs = BuildJob.recent_for_datamodule(dm.id)
    return dict(
        datamodule=dm,
        path_problem=authoring.existing_path_problem(dm),
        folder=datamodule_service.folder_of(dm.uuid),
        folder_contents=datamodule_service.folder_contents(dm.uuid),
        data_root=datamodule_service.data_root() if access.is_admin() else None,
        reports=reports,
        checks=ReportCheck.for_datamodule(dm.id),
        report_by_id={r.id: r for r in reports},
        excel_key=excel_key,
        named_keys=[k for k in api_keys if not k.excel_link],
        excel_links=excel_links,
        key_links=key_links,
        versions=DatamoduleVersion.list_for(dm.id),
        sources=SourceFile.get_for_datamodule(dm.id),
        dependencies=deps,
        dep_names=dep_names,
        connections=conns,
        conn_names=conn_names,
        conn_usage=conn_usage,
        # Only what the user may read: a picker must not show (say) payroll's path.
        all_datamodules=[d for d in Datamodule.get_all() if d.id != dm.id and access.can_view(d)],
        all_connections=[c for c in Connection.get_all() if access.may_use(c)],
        jobs=jobs,
        run_uuids=ReportRun.uuids_for([j.run_id for j in jobs if j.run_id is not None]),
        schedules=_schedule_rows(dm),
        **_status_context(dm),
        draft=_form_draft(dm, typed=error is not None),
        error=error,
    )


def _excel_url(report: Report, token: str, key: ApiKey | None = None) -> str:
    """A report's data link for Excel's From Web: xlsx (it cannot open Parquet),
    naming every argument with its default (report_service.link_args) so it can be
    changed in the link, the key last. A named key's link leaves out the arguments it
    fixes or does not let a caller set (they would be ignored)."""
    args: list[ReportArg] = ReportArg.get_for_report(report.id)
    if key is not None:
        fixed = set(key.fixed_args())
        allowed = key.parameterised_args()
        args = [a for a in args if a.name not in fixed and (allowed is None or a.name in allowed)]
    base = url_for("reports.serve", report_uuid=report.uuid, ext="xlsx", _external=True)
    pairs = [*report_service.link_args(args, []), ("key", token)]
    return f"{base}?{urlencode(pairs)}"


def _schedule_rows(dm: Datamodule) -> list[dict[str, object]]:
    """The datamodule's rebuild schedules, described and in their own timezone."""
    from strata.blueprints.schedules import schedule_rows
    from strata.models.schedule import Schedule

    return schedule_rows(Schedule.for_datamodule(dm.id))


def report_schedule_rows(report: Report, dm: Datamodule) -> list[dict[str, object]]:
    from strata.blueprints.schedules import schedule_rows
    from strata.models.schedule import Schedule

    return schedule_rows(Schedule.for_report(report.id), dm)


def _parse_alerts() -> tuple[tuple[list[str] | None, int | None] | None, str | None]:
    """((alert list, stale seconds or None), error); (None, None) when the form has no
    Alerts section, so a partial post leaves them alone. The list names someone: it is
    never blank (the form starts from the Strata admins' group)."""
    from strata.services import notify_service

    if request.form.get("alerts_present") != "1":
        return None, None
    recipients = notify_service.recipient_lines(request.form.get("alert_recipients", ""))
    problem = authoring.alert_list_problem(recipients)
    if problem:
        return None, problem
    raw = request.form.get("stale_alert_hours", "").strip()
    try:
        hours = float(raw) if raw else None
    except ValueError:
        return None, "Stale alert: a number of hours, or blank for none."
    if hours is not None and hours <= 0:
        return None, "Stale alert: a number of hours above zero, or blank for none."
    return (recipients, round(hours * 3600) if hours else None), None


def _parse_access() -> tuple[tuple[list[str] | None, list[str] | None] | None, str | None]:
    """((owners, viewers), error) from the Access fieldset; (None, None) when the form
    has no Access fieldset, so a partial post (e.g. strata.set_script) leaves access
    alone. Both lists name someone: neither is ever blank."""
    if request.form.get("access_present") != "1":
        return None, None
    owners = access.principal_lines(request.form.get("owners", ""))
    viewers = access.principal_lines(request.form.get("viewers", ""))
    problem = authoring.access_problem(owners, viewers)
    if problem:
        return None, problem
    return (owners, viewers), None


def _stays_owner(owners: list[str] | None) -> str | None:
    """Why the signed-in user may not save these owners: they would lock themselves
    out. Admins may (they own everything anyway)."""
    if access.is_admin() or access.matches(
        g.user, owners if owners is not None else access.default_owners()
    ):
        return None
    return (
        "Access: you would no longer be an owner. Keep yourself, or a group you are in, in Owners."
    )


def _inputs_allow(dm: Datamodule, owners: list[str] | None) -> str | None:
    """Why these owners may not own ``dm``: one of them may not use a bound connection."""
    return authoring.inputs_problem(dm, owners if owners is not None else access.default_owners())


def _warn_dependants(dm: Datamodule) -> None:
    """Say which datamodules that depend on ``dm`` have owners who may no longer read
    it: their next build fails and locks them. A warning, not a refusal: narrowing who
    reads this datamodule is its owners' call."""
    affected: list[str] = []
    for dep in Dependency.dependants_of(dm.id):
        child = Datamodule.get_by_id(dep.datamodule_id)
        if child is None:
            continue
        try:
            problem = access.parent_problem(
                access.owners_of(child), dm, dep.local_name, access.Directory()
            )
        except access.DirectoryUnavailable:
            problem = "(could not be checked)"
        if problem:
            affected.append(f"{child.path}: {problem}")
    if affected:
        flash(
            "These datamodules depend on this one and their next build fails and locks "
            f"them: {'; '.join(affected)}.",
            "error",
        )


_FORM_FIELDS = (
    "path",
    "description",
    "tags",
    "ttl_seconds",
    "retention_kind",
    "retention_count",
    "retention_age_seconds",
    "build_queue",
    "build_script",
    "alert_recipients",
    "stale_alert_hours",
    "owners",
    "viewers",
)


def _form_draft(dm: Datamodule | None, typed: bool) -> dict[str, str]:
    """What the datamodule form shows: the saved datamodule (a new one: the default
    lists), or with ``typed`` what was typed into a refused form, so a refused save
    loses nothing (a build script included)."""
    from strata.services import alert_service

    if typed:
        return {name: request.form.get(name, "") for name in _FORM_FIELDS}

    def text(value: object) -> str:
        return "" if value is None else str(value)

    stale = dm.stale_alert_seconds if dm is not None else None
    return {
        "path": dm.path if dm else "",
        "description": dm.description if dm else "",
        "tags": ", ".join(t.name for t in Tag.for_datamodule(dm.id)) if dm else "",
        "ttl_seconds": text(dm.ttl_seconds) if dm else "",
        "retention_kind": dm.retention_kind if dm else "count",
        "retention_count": text(dm.retention_count) if dm else "",
        "retention_age_seconds": text(dm.retention_age_seconds) if dm else "",
        "build_queue": dm.build_queue if dm else "",
        "build_script": dm.build_script if dm else "",
        "alert_recipients": "\n".join(
            alert_service.alert_list(dm) if dm else [f"@{access.admin_group()}"]
        ),
        "stale_alert_hours": f"{stale / 3600:g}" if stale else "",
        "owners": "\n".join(access.form_owners(dm)),
        "viewers": "\n".join(access.form_viewers(dm)),
    }


def _status_context(dm: Datamodule) -> dict[str, object]:
    """The build-status line: active jobs, whether any worker is alive to run them, and
    a key of everything the line shows (the poll sends it back: same key, no swap)."""
    jobs = BuildJob.active_for_datamodule(dm.id)
    missing = not build_queue.inline_mode() and not WorkerProcess.alive()
    shown = (
        dm.build_status,
        dm.live_version_id,
        dm.valid_until,
        missing,
        [(j.id, j.kind, j.status, j.reason) for j in jobs],
    )
    key = hashlib.sha256(repr(shown).encode()).hexdigest()[:16]
    return {"active_jobs": jobs, "worker_missing": missing, "status_key": key}


@bp.route("/<uuid>/preview-script", methods=["POST"])
@owner_required
def preview_script(uuid: str) -> str:
    """HTMX: the posted build script rendered as a template, against the live
    versions of the datamodule's dependencies (nothing is built)."""
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    read_audit.note("preview", dm)  # rows() reads the dependencies' data
    script = request.form.get("build_script", "")
    rendered, error = None, None
    if not script_template.is_template(script):
        error = "This script has no {{ … }} or {% … %}: it runs as written."
    elif (refused := _preview_refusal(dm)) is not None:
        error = refused  # the preview reads the parents' rows: the build's rule applies
    else:
        dependencies: dict[str, Path | None] = {}
        for dep in Dependency.get_for_datamodule(dm.id):
            dep_dm = Datamodule.get_by_id(dep.depends_on_id)
            live = datamodule_service.live_version(dep_dm) if dep_dm else None
            dependencies[dep.local_name] = (
                datamodule_service.version_path(dep_dm.uuid, live.uuid)
                if dep_dm is not None and live is not None
                else None
            )
        try:
            rendered = script_template.render(script, dependencies)
        except script_template.ScriptTemplateError as exc:
            error = str(exc)
    return render_template("datamodules/_script_preview.html", rendered=rendered, error=error)


def _preview_refusal(dm: Datamodule) -> str | None:
    """Why the preview may not read ``dm``'s parents: the build would refuse too."""
    try:
        access.check_build(dm)
    except access.AccessError as exc:
        return f"Not previewed: {exc}"
    for dep in Dependency.get_for_datamodule(dm.id):
        parent = Datamodule.get_by_id(dep.depends_on_id)
        if parent is not None and parent.access_lock:
            return f"Not previewed: dependency '{dep.local_name}' ({parent.path}) is locked."
    return None


@bp.route("/<uuid>/status")
@owner_required
def status(uuid: str) -> str | Response:
    """The HTMX-polled status line. Unchanged: 204. Changed while a build is queued or
    running: the line and the jobs table. Done: the line and every section a build
    changes, out of band (S10d: no reload, so what the main form holds survives)."""
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    context = _status_context(dm)
    if context["active_jobs"] and request.args.get("seen") == context["status_key"]:
        return Response(status=204)  # unchanged: htmx swaps nothing (a selection stays)
    html = render_template("datamodules/_status.html", datamodule=dm, **context)
    others = [name for name in BUILD_SECTIONS if name != "status"]
    return html + page_sections(
        dm, ["jobs"] if context["active_jobs"] else others, with_flash=False
    )


@bp.route("/<uuid>/versions/<version_uuid>/script")
@owner_required
def version_script(uuid: str, version_uuid: str) -> str:
    """The build script a version was built from (its snapshot, as it ran)."""
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    version = DatamoduleVersion.get_for_datamodule(dm.id, version_uuid)
    if version is None:
        raise NotFound()
    read_audit.note("script", dm, version=version)  # a rendered script can hold rows
    # A Jinja version's snapshot is its rendered text, so it cannot be compared
    # with the current template: say nothing rather than "changed".
    same_as_current = (
        None
        if script_template.is_template(dm.build_script) or version.build_script_snapshot is None
        else version.build_script_snapshot == dm.build_script
    )
    return render_template(
        "datamodules/version_script.html",
        datamodule=dm,
        version=version,
        same_as_current=same_as_current,
    )


@bp.route("/<uuid>/build", methods=["POST"])
@owner_required
def build(uuid: str) -> str | Response:
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    # "Build with all dependencies" also force-rebuilds every dependency;
    # a plain build refreshes only the stale ones.
    cascade = request.form.get("cascade") == "1"
    try:
        job = build_queue.request_build(
            dm, f"manual:{g.user.username}", force=True, cascade=cascade
        )
    except datamodule_service.NothingToBuild as exc:
        return _answer(dm, ("actions",), str(exc), "build_error")
    if job.status == "done":
        flash("Build finished.", "success")
    elif job.status == "failed":
        flash(f"Build failed: {job.error}", "error")
    else:
        flash("Build queued; the worker will run it.", "success")
    if _is_htmx():
        # Queued: the status line (now polling) and the jobs; done inline (no worker,
        # or a test): everything a build changes.
        queued = job.status not in ("done", "failed")
        return page_sections(dm, ("status", "jobs") if queued else BUILD_SECTIONS)
    return redirect(url_for("datamodules.edit", uuid=dm.uuid))


@bp.route("/<uuid>/delete", methods=["GET", "POST"])
@owner_required
def delete(uuid: str) -> str | Response:
    """GET: what deleting it removes, and what stops it; POST: delete it."""
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    if request.method == "GET":
        plan = delete_service.delete_plan([dm])
        return render_template("datamodules/delete.html", datamodule=dm, plan=plan)
    result = delete_service.delete_datamodules([dm], g.user.username)
    if result.refused:
        return make_response(
            render_template("datamodules/delete.html", datamodule=dm, plan=result.plan), 409
        )
    flash(f"Datamodule '{dm.path}' deleted.", "success")
    return redirect(url_for("datamodules.index"))


# ---------------------------------------------------------------------------
# Query-report authoring (nested under a datamodule)
# ---------------------------------------------------------------------------


@bp.route("/<uuid>/reports/new", methods=["GET", "POST"])
@owner_required
def report_new(uuid: str) -> str | Response:
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()

    if request.method == "POST":
        error = _save_report(dm, report=None)
        if error is None:
            flash("Report created.", "success")
            return redirect(url_for("datamodules.edit", uuid=dm.uuid))
        return _report_form(dm, None, error)
    return _report_form(dm, None)


@bp.route("/reports/<report_uuid>/edit", methods=["GET", "POST"])
@owner_required
def report_edit(report_uuid: str) -> str | Response:
    report = Report.get_by_uuid(report_uuid)
    if report is None:
        raise NotFound()
    dm = Datamodule.get_by_id(report.datamodule_id)
    if dm is None:
        raise NotFound()

    if request.method == "POST":
        error = _save_report(dm, report=report)
        if error is None:
            flash("Report saved.", "success")
            saved = Report.get_by_uuid(report_uuid)
            if request.form.get("then") == "run" and saved is not None:
                from strata.blueprints.runs import start_run

                # Save and run: the defaults, as Run now; over HTMX the run (or the
                # report page asking for a value) opens with HX-Redirect.
                return htmx_redirect(start_run(saved, dm, {}))
            if _is_htmx() and saved is not None:
                parts = [
                    render_template(t, oob=True, report=saved, datamodule=dm, error=None)
                    for t in _REPORT_SAVED
                ]
                html = "".join(parts) + render_template("_flash_oob.html")
                return form_saved(html, f"{saved.name} — Strata")
            return redirect(url_for("datamodules.report_edit", report_uuid=report.uuid))
        if _is_htmx():
            return render_template("datamodules/_report_error.html", oob=True, error=error)
        return _report_form(dm, Report.get_by_uuid(report_uuid), error)
    return _report_form(dm, report)


# What an in-place save of the report form brings back (S10g).
_REPORT_SAVED = (
    "datamodules/_report_title.html",
    "datamodules/_report_problem.html",
    "datamodules/_report_error.html",
)


def htmx_redirect(resp: Response) -> Response:
    """A redirect answered to HTMX becomes ``HX-Redirect`` (htmx would otherwise fetch
    the next page and try to swap it into this one); anything else is unchanged."""
    if _is_htmx() and resp.status_code in (301, 302, 303):
        out = make_response("", 200)
        out.headers["HX-Redirect"] = resp.headers["Location"]
        return out
    return resp


@dataclass(frozen=True)
class _ReportDraft:
    """What the report form shows: the saved report, or what was typed into a
    refused form (so a refused save loses nothing)."""

    name: str
    description: str
    body_sql: str


@dataclass(frozen=True)
class _TypedArg:
    name: str
    data_type: str
    widget: str
    required: bool
    default_value: str
    constraint_query: str
    description: str


@dataclass(frozen=True)
class _TypedCheck:
    severity: str
    gate: bool


def _typed_args() -> list[_TypedArg]:
    """The form's argument rows as typed (blank names dropped), invalid ones too."""
    form = request.form
    columns = [
        form.getlist(k)
        for k in (
            "arg_name",
            "arg_type",
            "arg_widget",
            "arg_required",
            "arg_default",
            "arg_constraint",
            "arg_description",
        )
    ]

    def at(i: int, j: int, default: str = "") -> str:
        return columns[j][i] if i < len(columns[j]) else default

    return [
        _TypedArg(
            name=name.strip(),
            data_type=at(i, 1, "text"),
            widget=at(i, 2, "input"),
            required=at(i, 3, "yes") == "yes",
            default_value=at(i, 4),
            constraint_query=at(i, 5),
            description=at(i, 6),
        )
        for i, name in enumerate(columns[0])
        if name.strip()
    ]


def _report_form(dm: Datamodule, report: Report | None, error: str | None = None) -> str:
    """The report form: the saved report, or (with ``error``) what was typed, the
    error in a box that stays."""
    draft: _ReportDraft
    args: list[Any]
    check: Any
    if error is None:
        draft = _ReportDraft(
            name=report.name if report else "",
            description=report.description if report else "",
            body_sql=report.body_sql if report else "",
        )
        args = ReportArg.get_for_report(report.id) if report else []
        check = ReportCheck.get(report.id) if report else None
    else:
        form = request.form
        draft = _ReportDraft(
            name=form.get("name", ""),
            description=form.get("description", ""),
            body_sql=form.get("body_sql", ""),
        )
        args = _typed_args()
        check = (
            _TypedCheck(form.get("severity", "warning"), form.get("gate") == "on")
            if form.get("is_check") == "on"
            else None
        )
    return render_template(
        "datamodules/report_edit.html",
        datamodule=dm,
        report=report,
        draft=draft,
        error=error,
        args=args,
        data_types=DATA_TYPES,
        widgets=WIDGETS,
        check=check,
        severities=SEVERITIES,
        runs=ReportRun.recent_for_report(report.id) if report else [],
        schedules=report_schedule_rows(report, dm) if report else [],
    )


@bp.route("/reports/<report_uuid>/delete", methods=["POST"])
@owner_required
def report_delete(report_uuid: str) -> Response:
    report = Report.get_by_uuid(report_uuid)
    if report is None:
        raise NotFound()
    dm = Datamodule.get_by_id(report.datamodule_id)
    delete_service.delete_report(report)
    flash(f"Report '{report.name}' deleted.", "success")
    if dm is None:
        return redirect(url_for("datamodules.index"))
    return redirect(url_for("datamodules.edit", uuid=dm.uuid))


def _save_report(dm: Datamodule, report: Report | None) -> str | None:
    """Create or update a query report from the form. Returns an error or None
    (the rules: authoring.save_report)."""
    args, arg_error = _parse_args_form()
    if arg_error:
        return arg_error
    is_check = request.form.get("is_check") == "on"
    fields = authoring.ReportFields(
        name=request.form.get("name", ""),
        description=request.form.get("description", ""),
        body_sql=_posted_sql("body_sql"),
        args=args,
        severity=request.form.get("severity", "warning") if is_check else None,
        gate=is_check and request.form.get("gate") == "on",
    )
    try:
        authoring.save_report(dm, report, fields, g.user.username)
    except authoring.AuthoringError as exc:
        return str(exc)
    return None


# ---------------------------------------------------------------------------
# Build inputs: source files, dependencies, connections
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# API keys (unauthenticated data access for Excel/PowerQuery)
# ---------------------------------------------------------------------------


def _datamodule_key(key_uuid: str) -> ApiKey:
    key = ApiKey.get_by_uuid(key_uuid)
    if key is None:
        raise NotFound()
    return key


def _apikey_redirect(dm: Datamodule | None, key: ApiKey | None = None) -> Response:
    """Back to the key's section: the Excel link's line, or the (opened) Named keys."""
    if dm is None:
        return redirect(url_for("datamodules.index"))
    anchor = "#excel-link" if key is not None and key.excel_link else "#named-keys"
    return redirect(url_for("datamodules.edit", uuid=dm.uuid) + anchor)


_OPEN_KEYS = {"keys_open": True}  # a named key's action shows its section open


def _key_answer(dm: Datamodule | None, key: ApiKey, done: str) -> str | Response:
    """A key action's answer: the Excel key's in the Reports section (its links are
    there), a named key's in the Named keys section, open."""
    if dm is None:
        flash(done, "success")
        return _apikey_redirect(dm, key)
    if key.excel_link:
        return _answer(dm, ("reports",), done=done, anchor="#excel-link")
    return _answer(dm, ("named-keys",), done=done, anchor="#named-keys", context=_OPEN_KEYS)


@bp.route("/<uuid>/apikeys", methods=["POST"])
@owner_required
def apikey_create(uuid: str) -> str | Response:
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()

    # A key reads every report of the datamodule (user decision 2026-11-23: no scope).
    name = request.form.get("name", "").strip()
    fixed, fixed_error = _parse_fixed_args(request.form.get("fixed_args", ""))
    whitelist, wl_error = _parse_whitelist(request.form.get("whitelist", ""))
    expires_at, exp_error = _parse_expires(request.form.get("expires", ""))

    error = fixed_error or wl_error or exp_error
    if not name:
        error = "API key name is required."
    if error is not None:
        typed = {k: request.form.get(k, "") for k in ("name", "expires", "fixed_args", "whitelist")}
        return _answer(
            dm, ("named-keys",), error, "key_error", typed, anchor="#named-keys", context=_OPEN_KEYS
        )

    key, _token = ApiKey.create(
        name=name,
        datamodule_id=dm.id,
        fixed_args_json=json.dumps(fixed) if fixed else None,
        parameterised_args_json=json.dumps(whitelist) if whitelist is not None else None,
        expires_at=expires_at,
        created_by=g.user.username,
    )
    done = f"Key '{key.name}' created: its links are in the Named keys table."
    return _answer(dm, ("named-keys",), done=done, anchor="#named-keys", context=_OPEN_KEYS)


@bp.route("/apikeys/<key_uuid>/rotate", methods=["POST"])
@owner_required
def apikey_rotate(key_uuid: str) -> str | Response:
    key = _datamodule_key(key_uuid)
    dm = _apikey_datamodule(key)
    key.rotate()
    if key.excel_link:
        done = (
            "The Excel key was replaced: workbooks with the old one stop refreshing; the "
            "Reports table and every Use in Excel box have the new links."
        )
    else:
        done = (
            f"Key '{key.name}' rotated: the old token no longer works; its new links are in "
            "the Named keys table."
        )
    return _key_answer(dm, key, done)


@bp.route("/apikeys/<key_uuid>/toggle", methods=["POST"])
@owner_required
def apikey_toggle(key_uuid: str) -> str | Response:
    key = _datamodule_key(key_uuid)
    dm = _apikey_datamodule(key)
    key.set_enabled(not key.enabled)
    label = "The Excel key" if key.excel_link else f"Key '{key.name}'"
    return _key_answer(dm, key, f"{label} {'enabled' if key.enabled else 'disabled'}.")


@bp.route("/apikeys/<key_uuid>/delete", methods=["POST"])
@owner_required
def apikey_delete(key_uuid: str) -> str | Response:
    key = _datamodule_key(key_uuid)
    dm = _apikey_datamodule(key)  # resolve before delete (needs the report row)
    if key.excel_link:
        # Deleting it would only make a new one at once (every datamodule has one).
        flash("The Excel key cannot be deleted: replace it or disable it.", "error")
        return _apikey_redirect(dm, key)
    key.delete()
    return _key_answer(dm, key, f"Key '{key.name}' deleted.")


@bp.route("/<uuid>/sources", methods=["POST"])
@owner_required
def source_upload(uuid: str) -> str | Response:
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    file = request.files.get("file")
    filename = file.filename if file else None
    if file is None or not filename:
        return _answer(dm, ("sources",), "Choose a file to upload.", error_key="sources_error")
    datamodule_service.save_source(dm, file, filename, uploaded_by=g.user.username)
    return _answer(dm, ("sources", "files"), done=f"Uploaded '{filename}'.")


@bp.route("/<uuid>/sources/<int:source_id>/download")
@owner_required
def source_download(uuid: str, source_id: int) -> Response:
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    sf = SourceFile.get_by_id(source_id)
    if sf is None or sf.datamodule_id != dm.id:
        raise NotFound()
    path = datamodule_service.source_disk_path(dm.uuid, sf.stored_name)
    if not path.exists():
        raise NotFound()
    read_audit.note("source", dm, query=f"file={sf.filename}"[:200])
    return send_file(str(path), as_attachment=True, download_name=sf.filename)


@bp.route("/<uuid>/reads")
@owner_required
def reads(uuid: str) -> str | Response:
    """The read audit of this datamodule: who read its reports, runs, keys and files."""
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()

    def url(csv: bool = False, **query: Any) -> str:
        endpoint = "datamodules.reads_csv" if csv else "datamodules.reads"
        return url_for(endpoint, uuid=dm.uuid, **query)

    return reads_page.render(dm, url)


@bp.route("/<uuid>/reads.csv")
@owner_required
def reads_csv(uuid: str) -> Response:
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    return reads_page.csv_response(dm, f"reads-{dm.path.replace('/', '-')}.csv")


@bp.route("/<uuid>/sources/<int:source_id>/delete", methods=["POST"])
@owner_required
def source_delete(uuid: str, source_id: int) -> str | Response:
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    sf = SourceFile.get_by_id(source_id)
    if sf is None or sf.datamodule_id != dm.id:
        raise NotFound()
    datamodule_service.delete_source(dm, sf)
    return _answer(dm, ("sources", "files"), done=f"Deleted source '{sf.filename}'.")


@bp.route("/<uuid>/dependencies", methods=["POST"])
@owner_required
def dependency_add(uuid: str) -> str | Response:
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    depends_on_uuid = request.form.get("depends_on_uuid", "").strip()
    local_name = request.form.get("local_name", "").strip()
    dep_dm = Datamodule.get_by_uuid(depends_on_uuid)

    error: str | None = None
    if not local_name or not ALIAS_RE.match(local_name):
        error = "Local name must be a letter/underscore identifier."
    elif dep_dm is None or not access.can_view(dep_dm):
        # One message either way: a refusal must not confirm what it is.
        error = "Choose a datamodule to depend on."
    elif (problem := authoring.dependency_problem(dm, dep_dm, local_name)) is not None:
        error = problem
    else:
        try:
            Dependency.create(dm.id, dep_dm.id, local_name)
        except Exception as exc:  # UNIQUE(datamodule_id, local_name)
            error = f"Could not add dependency: {exc}"
    if error is not None:
        typed = {"depends_on_uuid": depends_on_uuid, "local_name": local_name}
        return _answer(dm, ("dependencies",), error, "dependency_error", typed)
    assert dep_dm is not None
    done = f"Added dependency '{local_name}' → {dep_dm.path}."
    return _answer(dm, ("dependencies", "actions"), done=done)


@bp.route("/<uuid>/dependencies/<int:dep_id>/delete", methods=["POST"])
@owner_required
def dependency_delete(uuid: str, dep_id: int) -> str | Response:
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    dep = Dependency.get_by_id(dep_id)
    if dep is None or dep.datamodule_id != dm.id:
        raise NotFound()
    dep.delete()
    return _answer(dm, ("dependencies", "actions"), done="Dependency removed.")


@bp.route("/<uuid>/connections", methods=["POST"])
@owner_required
def connection_add(uuid: str) -> str | Response:
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    connection_id = request.form.get("connection_id", type=int)
    local_name = request.form.get("local_name", "").strip()
    crow = Connection.get_by_id(connection_id) if connection_id else None

    error: str | None = None
    if not local_name or not ALIAS_RE.match(local_name):
        error = "Local name must be a letter/underscore identifier."
    elif crow is None or not access.may_use(crow):
        error = "Choose a connection."  # the same words: nothing is confirmed
    elif (problem := authoring.connection_problem(dm, crow, local_name)) is not None:
        error = problem
    else:
        try:
            DatamoduleConnection.create(dm.id, crow.id, local_name)
        except Exception as exc:  # UNIQUE(datamodule_id, local_name)
            error = f"Could not bind connection: {exc}"
    if error is not None:
        typed = {"connection_id": str(connection_id or ""), "local_name": local_name}
        return _answer(dm, ("connections",), error, "connection_error", typed)
    assert crow is not None
    done = f"Bound connection '{crow.name}' as '{local_name}'."
    return _answer(dm, ("connections",), done=done)


@bp.route("/<uuid>/connections/<int:link_id>/delete", methods=["POST"])
@owner_required
def connection_delete(uuid: str, link_id: int) -> str | Response:
    dm = Datamodule.get_by_uuid(uuid)
    if dm is None:
        raise NotFound()
    link = DatamoduleConnection.get_by_id(link_id)
    if link is None or link.datamodule_id != dm.id:
        raise NotFound()
    link.delete()
    return _answer(dm, ("connections",), done="Connection binding removed.")
