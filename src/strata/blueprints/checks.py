"""The exceptions overview (/checks): every check and whether it is flagged, as a
list page like Reports and Datamodules (2026-12-07): search, tag, folder, severity
and flagged filters, sort by any heading, xlsx export."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from flask import Blueprint, render_template, url_for
from werkzeug.wrappers import Response

from strata.blueprints import report_list
from strata.blueprints.auth import login_required
from strata.models.datamodule import Datamodule
from strata.models.report import Report
from strata.models.report_check import SEVERITIES
from strata.models.tag import Tag
from strata.services import access, checks_service, list_table

bp = Blueprint("checks", __name__)

TARGET = "check-list"
_RANK = {s: i for i, s in enumerate(reversed(SEVERITIES))}  # error first


@dataclass(frozen=True)
class CheckListRow:
    item: checks_service.CheckRow
    report: Report
    dm: Datamodule
    tags: list[Tag]
    found: list_table.Found | None = None


def _rows_shown(row: CheckListRow) -> Any:
    run = row.item.last_run
    return None if run is None or run.status == "error" else run.row_count


COLUMNS = [
    list_table.Column(
        "severity",
        "Severity",
        lambda r: r.item.check.severity,
        sort_by=lambda r: _RANK.get(r.item.check.severity),
    ),
    list_table.Column("gate", "Gate", lambda r: "yes" if r.item.check.gate else "no", shown=False),
    list_table.Column("check", "Check", lambda r: r.report.name),
    list_table.Column("datamodule", "Datamodule", lambda r: r.dm.path),
    list_table.Column("tags", "Tags", lambda r: ", ".join(t.name for t in r.tags)),
    list_table.Column(
        "last_run",
        "Last run",
        lambda r: list_table.local_time(r.item.last_run.finished_at) if r.item.last_run else None,
    ),
    list_table.Column("rows", "Rows", _rows_shown),
    list_table.Column(
        "run_status",
        "Last run status",
        lambda r: r.item.last_run.status if r.item.last_run else None,
        shown=False,
    ),
    list_table.Column("next_run", "Next run", lambda r: list_table.local_time(r.item.next_run_at)),
    list_table.Column("data", "Data", lambda r: r.item.health),
    list_table.Column(
        "address",
        "Address",
        lambda r: url_for("reports.serve", report_uuid=r.report.uuid, ext="html", _external=True),
        shown=False,
        sortable=False,
    ),
]


@bp.route("/checks")
@login_required
def index() -> str | Response:
    listing = list_table.list_state(
        "checks.index", ("q", "tag", "prefix", "severity", "flagged", "sort")
    )
    severity = listing.args.get("severity", "")
    if severity not in SEVERITIES:
        severity = ""
    flagged = listing.args.get("flagged") == "1"
    tags = Tag.by_datamodule()
    every = [
        CheckListRow(item, item.report, item.datamodule, tags.get(item.datamodule.id, []))
        for item in checks_service.overview()
        if access.can_view(item.datamodule)
    ]
    all_tags = sorted({t.name for r in every for t in r.tags}, key=str.lower)
    rows = [
        r
        for r in every
        if (not severity or r.item.check.severity == severity) and (not flagged or r.item.flagged)
    ]
    rows, note = report_list.filter_rows(rows, listing)
    sort = list_table.parse_sort(listing.args.get("sort"), COLUMNS)
    rows = list_table.sort_rows(rows, COLUMNS, sort)
    if list_table.wants_xlsx():
        return list_table.export(COLUMNS, rows, "checks.xlsx")
    context = {
        "rows": rows,
        "every": len(every),
        "headings": list_table.headings(COLUMNS, sort, lambda value: listing.url(sort=value)),
        "search_note": note,
        "all_tags": all_tags,
        "severities": SEVERITIES,
        "severity": severity,
        "flagged": flagged,
        "target": TARGET,
    }
    if list_table.is_fragment():
        return list_table.fragment("checks/_list.html", listing, **context)
    return render_template("checks/index.html", listing=listing, **context)
