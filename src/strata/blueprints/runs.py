"""Saved runs of reports and checks: "Run now", the run page and its downloads.

A run's rows are a Parquet snapshot (services/run_service), so the run page
shows exactly what that run found, with the same sort/search/filter/pager and
export links as a live report.
"""

from urllib.parse import urlencode
from uuid import UUID

from flask import Blueprint, Response, flash, g, redirect, render_template, request, url_for
from werkzeug.exceptions import NotFound
from werkzeug.wrappers import Response as WerkzeugResponse

from strata.blueprints.auth import forbid, login_required, owner_required
from strata.blueprints.reports import build_ui, columns_menu, save_columns
from strata.db import get_db
from strata.models.datamodule import Datamodule
from strata.models.report import Report
from strata.models.report_arg import ReportArg
from strata.models.report_check import ReportCheck
from strata.models.report_run import ReportRun
from strata.services import (
    access,
    datamodule_service,
    query_filter,
    read_audit,
    report_service,
    run_service,
    stream_service,
    views,
)
from strata.services.query_filter import FilterError

bp = Blueprint("runs", __name__)


def _load(run_uuid: UUID, kind: str, fmt: str = "html") -> tuple[ReportRun, Report, Datamodule]:
    run = ReportRun.get_by_uuid(str(run_uuid))
    report = Report.get_by_id(run.report_id) if run else None
    dm = Datamodule.get_by_id(report.datamodule_id) if report else None
    if run is None or report is None or dm is None:
        raise NotFound()
    # The read audit records this request from here on, refusals included.
    read_audit.note(kind, dm, report, run=run, format=fmt[:16])
    if not access.can_view(dm):
        forbid("You are not one of this report's viewers; its owners can add you.")
    if dm.access_lock:
        forbid(access.LOCKED)
    return run, report, dm


def _run_url(run: ReportRun, ext: str, pairs: list[tuple[str, str]]) -> str:
    if ext == "html":
        base = url_for("runs.view", run_uuid=run.uuid)
    else:
        base = url_for("runs.download", run_uuid=run.uuid, ext=ext)
    return f"{base}?{urlencode(pairs)}" if pairs else base


def _arg_pairs(args: dict[str, list[str]]) -> list[tuple[str, str]]:
    return [(name, v) for name, values in args.items() for v in values]


@bp.route("/reports/<report_uuid>/run", methods=["POST"])
@owner_required
def run_now(report_uuid: str) -> WerkzeugResponse:
    """Run the report now with the posted argument values (else the defaults) and
    open the saved run. Follows the serve path: it never builds in the web app."""
    resolved = report_service.resolve(report_uuid)
    if resolved is None:
        raise NotFound()
    report, dm = resolved
    names = {a.name for a in ReportArg.get_for_report(report.id)}
    arg_values: dict[str, list[str]] = {}
    for key, value in request.form.items(multi=True):
        if key in names and value != "":
            arg_values.setdefault(key, []).append(value)
    return start_run(report, dm, arg_values)


def start_run(report: Report, dm: Datamodule, arg_values: dict[str, list[str]]) -> WerkzeugResponse:
    """Run ``report`` now and open the saved run: Run now, and the report form's
    Save and run (after its save). Owners only: both routes are owner_required."""
    if dm.access_lock:
        forbid(access.LOCKED)
    if datamodule_service.nothing_to_build(dm):
        flash(datamodule_service.NOTHING_TO_BUILD, "error")
        return redirect(url_for("reports.serve", report_uuid=report.uuid, ext="html"))
    # A required argument with neither a value nor a default: the report page asks
    # for it (marked "needed"), rather than a run that fails (user, 2026-12-07).
    missing = [
        a.name
        for a in ReportArg.get_for_report(report.id)
        if a.required and not arg_values.get(a.name) and not (a.default_value or "").strip()
    ]
    if missing:
        flash(
            f"Enter a value for {', '.join(missing)}, then press Run. Save a run keeps the result.",
            "info",
        )
        page = url_for("reports.serve", report_uuid=report.uuid, ext="html")
        return redirect(page + (f"?{urlencode(_arg_pairs(arg_values))}" if arg_values else ""))
    version, note = run_service.version_for_web(report, dm)
    run = run_service.run(
        report, dm, arg_values, version=version, data_note=note, triggered_by=g.user.username
    )
    return redirect(url_for("runs.view", run_uuid=run.uuid))


@bp.route("/runs/<uuid:run_uuid>", methods=["GET", "POST"])
@login_required
def view(run_uuid: UUID) -> str | Response | WerkzeugResponse:
    """A saved run's rows, in the person's column layout of its report (a run page
    keeps no other part of a view). POST = the Columns menu, as on the report page."""
    run, report, dm = _load(run_uuid, "run")
    pairs = list(request.args.items(multi=True))
    hx = bool(request.headers.get("HX-Request")) and not request.headers.get(
        "HX-History-Restore-Request"
    )
    menu_open = False
    if request.method == "POST":
        try:
            save_columns(report)
        except ValueError as exc:
            if hx:
                return Response(str(exc), status=400)
            flash(str(exc), "error")
        if not hx:
            return redirect(_run_url(run, "html", pairs), code=303)
        menu_open = request.form.get("menu_open") == "1"
    state = views.load(report.id, g.user.username)
    result = None
    arg_error = None
    spec = None
    try:
        # Every key is a filter/sort/search/page: a run's arguments are fixed.
        _args, spec = query_filter.parse_params(pairs, set())
        if run.snapshot_path:
            layout = state.columns if state else None
            result = run_service.snapshot_table(run, dm.uuid, spec, report, layout)
            read_audit.update(row_count=result.row_count)
    except FilterError as exc:
        arg_error = str(exc)
    schedule_name = None
    if run.schedule_id is not None:
        row = (
            get_db()
            .execute("SELECT name FROM schedule WHERE id = ?", (run.schedule_id,))
            .fetchone()
        )
        schedule_name = str(row[0]) if row else None
    current = url_for("reports.serve", report_uuid=report.uuid, ext="html")
    if run.args:
        current += "?" + urlencode(_arg_pairs(run.args))
    context = dict(
        run=run,
        report=report,
        datamodule=dm,
        check=ReportCheck.get(report.id),
        schedule_name=schedule_name,
        current_url=current,
        result=result,
        arg_error=arg_error,
        ui=build_ui(lambda ext, p: _run_url(run, ext, p), pairs, spec, result),
        columns_menu=columns_menu(result, report, state, _run_url(run, "html", pairs), menu_open),
    )
    if hx:
        return render_template("reports/_table.html", **context)
    return render_template("runs/view.html", **context)


@bp.route("/runs/<uuid:run_uuid>.<ext>")
@login_required
def download(run_uuid: UUID, ext: str) -> Response:
    run, report, dm = _load(run_uuid, "run-data", ext)
    if ext not in stream_service.STREAM_FORMATS:
        return Response(f"Unsupported format '{ext}'", status=400)
    try:
        _args, spec = query_filter.parse_params(list(request.args.items(multi=True)), set())
        return run_service.snapshot_download(run, dm.uuid, report, spec, ext)
    except FilterError as exc:
        return Response(str(exc), status=400)
    except FileNotFoundError:
        raise NotFound() from None
