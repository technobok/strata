"""The Reports page (home, ``/``; user 2026-12-07): every report the signed-in user
can open, as one table like the Datamodules page: search (name, description, SQL,
datamodule, tags), tag and folder filters, sort by any heading, xlsx export."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from flask import g, render_template, url_for
from werkzeug.wrappers import Response

from strata.models.datamodule import Datamodule
from strata.models.report import Report
from strata.models.tag import Tag
from strata.services import access, list_table

TARGET = "report-list"


@dataclass(frozen=True)
class ReportRow:
    report: Report
    dm: Datamodule
    check: Any  # its ReportCheck, or None
    tags: list[Tag]
    found: list_table.Found | None = None


def search_fields(report: Report, dm: Datamodule, tags: list[Tag]) -> list[tuple[str, str, bool]]:
    """What a search of a report looks in (the Reports and Checks pages)."""
    return [
        ("name", report.name, False),
        ("datamodule", dm.path, False),
        ("tags", " ".join(t.name for t in tags), False),
        ("description", report.description or "", True),
        ("SQL", report.body_sql or "", True),
    ]


def filter_rows(rows: list[Any], listing: list_table.ListState) -> tuple[list[Any], str | None]:
    """``rows`` (each with .report, .dm, .tags) kept by the tag, folder and search of
    ``listing``, each with what the search found; and the search's note."""
    tag, prefix, q = (listing.args.get(k, "") for k in ("tag", "prefix", "q"))
    if tag:
        rows = [r for r in rows if any(t.name.lower() == tag.lower() for t in r.tags)]
    if prefix:
        rows = [r for r in rows if r.dm.path.casefold().startswith(prefix.casefold())]
    words, note = list_table.search_words(q)
    if words:
        kept = []
        for r in rows:
            found = list_table.find(words, search_fields(r.report, r.dm, r.tags))
            if found is not None:
                kept.append(_with_found(r, found))
        rows = kept
    return rows, note


def _with_found(row: Any, found: list_table.Found) -> Any:
    from dataclasses import replace

    return replace(row, found=found)


COLUMNS = [
    list_table.Column("name", "Name", lambda r: r.report.name),
    list_table.Column("datamodule", "Datamodule", lambda r: r.dm.path),
    list_table.Column("tags", "Tags", lambda r: ", ".join(t.name for t in r.tags)),
    list_table.Column("description", "Description", lambda r: r.report.description, shown=False),
    list_table.Column(
        "check", "Check", lambda r: r.check.severity if r.check else None, shown=False
    ),
    list_table.Column(
        "address",
        "Address",
        lambda r: url_for("reports.serve", report_uuid=r.report.uuid, ext="html", _external=True),
        shown=False,
        sortable=False,
    ),
]


def page() -> str | Response:
    listing = list_table.list_state("index", ("q", "tag", "prefix", "sort"))
    if g.get("user") is None:
        return render_template("index.html", listing=listing)
    tags = Tag.by_datamodule()
    rows = [
        ReportRow(report, dm, checks.get(report.id), tags.get(dm.id, []))
        for dm, reports, checks in access.readable_reports()
        for report in reports
    ]
    rows.sort(key=lambda r: (r.dm.path.casefold(), r.report.name.casefold()))
    every = len(rows)
    all_tags = sorted({t.name for r in rows for t in r.tags}, key=str.lower)
    rows, note = filter_rows(rows, listing)
    sort = list_table.parse_sort(listing.args.get("sort"), COLUMNS)
    rows = list_table.sort_rows(rows, COLUMNS, sort)
    if list_table.wants_xlsx():
        return list_table.export(COLUMNS, rows, "reports.xlsx")
    context = {
        "rows": rows,
        "every": every,
        "headings": list_table.headings(COLUMNS, sort, lambda value: listing.url(sort=value)),
        "search_note": note,
        "all_tags": all_tags,
        "target": TARGET,
    }
    if list_table.is_fragment():
        return list_table.fragment("reports/_list.html", listing, **context)
    return render_template("index.html", listing=listing, **context)
