"""The list pages (Reports, Datamodules, Checks; user 2026-12-07): one way to sort,
search and export a table of things, so the three pages work and look alike.

- **Sort**: ``sort=<column>`` ascending, ``sort=-<column>`` descending (the report
  pages' grammar), one column at a time. A heading links to its column's sort; the
  sorted one links to the other direction. Rows with no value (None or blank) go
  last either way, and ties keep the page's own order.
- **Search**: ``q``'s words of 3 characters or more (``search_index.words``, the
  Datamodules page's rule), each found somewhere in a row's text, any case.
- **Export**: the rows as shown (filtered, sorted) as an .xlsx, one column per
  ``Column`` with ``export=True``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from flask import Response, make_response, render_template, request, url_for
from markupsafe import Markup

from strata.services import search_index, stream_service

XLSX = "xlsx"  # ?format=xlsx: the export of the list as shown


@dataclass(frozen=True)
class ListState:
    """A list page's arguments (non-empty only) and addresses built from them."""

    endpoint: str
    args: dict[str, str]

    @property
    def base(self) -> str:
        return url_for(self.endpoint)

    def url(self, **changes: str | None) -> str:
        """This list's address with ``changes`` (None or "" drops an argument)."""
        merged: dict[str, str | None] = {**self.args, **changes}
        values: dict[str, Any] = {k: v for k, v in merged.items() if v}
        return url_for(self.endpoint, **values)


def list_state(endpoint: str, keys: Sequence[str]) -> ListState:
    """The request's arguments named in ``keys`` (stripped; empty ones dropped)."""
    args = {k: v for k in keys if (v := request.args.get(k, "").strip())}
    return ListState(endpoint, args)


def wants_xlsx() -> bool:
    return request.args.get("format") == XLSX


def is_fragment() -> bool:
    """An htmx swap of the list (a history restore wants the whole page)."""
    return bool(request.headers.get("HX-Request")) and not request.headers.get(
        "HX-History-Restore-Request"
    )


def fragment(template: str, listing: ListState, **context: Any) -> Response:
    """An htmx swap of the list (with the filter form's state out of band). The
    address bar gets the list's own address: the form sends its empty fields too."""
    resp = make_response(render_template(template, oob=True, listing=listing, **context))
    resp.headers["HX-Push-Url"] = listing.url()
    return resp


@dataclass(frozen=True)
class Column:
    key: str  # its sort= name
    label: str
    value: Callable[[Any], Any]  # what it sorts by and what the export holds
    shown: bool = True  # a heading on the page (else export only)
    export: bool = True
    sortable: bool = True
    sort_by: Callable[[Any], Any] | None = None  # when the order is not the value's

    def sort_value(self, row: Any) -> Any:
        return (self.sort_by or self.value)(row)


@dataclass(frozen=True)
class Sort:
    key: str
    desc: bool

    @property
    def param(self) -> str:
        return ("-" if self.desc else "") + self.key


@dataclass(frozen=True)
class Heading:
    key: str
    label: str
    url: str | None  # None: not sortable
    state: str | None  # "asc" | "desc" for the sorted column


def parse_sort(raw: str | None, columns: Sequence[Column]) -> Sort | None:
    """The ``sort`` argument, or None when it names no sortable column."""
    text = (raw or "").strip()
    key = text.removeprefix("-")
    if any(c.key == key and c.sortable for c in columns):
        return Sort(key, text.startswith("-"))
    return None


def _missing(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _key(value: Any) -> Any:
    return value.casefold() if isinstance(value, str) else value


def sort_rows(rows: Iterable[Any], columns: Sequence[Column], sort: Sort | None) -> list[Any]:
    """``rows`` in ``sort``'s order (stable: ties keep their order); no value last."""
    rows = list(rows)
    if sort is None:
        return rows
    column = next(c for c in columns if c.key == sort.key)
    present = [r for r in rows if not _missing(column.sort_value(r))]
    absent = [r for r in rows if _missing(column.sort_value(r))]
    present.sort(key=lambda r: _key(column.sort_value(r)), reverse=sort.desc)
    return present + absent


def headings(
    columns: Sequence[Column], sort: Sort | None, url: Callable[[str], str]
) -> list[Heading]:
    """The page's headings; ``url(sort_param)`` = the list's address with that sort."""
    out: list[Heading] = []
    for c in columns:
        if not c.shown:
            continue
        if not c.sortable:
            out.append(Heading(c.key, c.label, None, None))
            continue
        state = None
        if sort is not None and sort.key == c.key:
            state = "desc" if sort.desc else "asc"
        out.append(Heading(c.key, c.label, url("-" + c.key if state == "asc" else c.key), state))
    return out


def export(columns: Sequence[Column], rows: Iterable[Any], download_name: str) -> Response:
    """The rows as an .xlsx (columns with ``export``), in the order given."""
    cols = [c for c in columns if c.export]
    return stream_service.xlsx_attachment(
        [c.label for c in cols], ([c.value(r) for c in cols] for r in rows), download_name
    )


def local_time(iso: str | None) -> datetime | None:
    """A stored UTC time in the reader's timezone, without the zone (as Excel wants a
    date and time): what the page shows, as a value."""
    if not iso:
        return None
    from strata import get_user_timezone

    when = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(get_user_timezone()).replace(tzinfo=None)


@dataclass(frozen=True)
class Found:
    where: str  # the first field a word is in, e.g. "SQL"
    snippet: Markup | None  # for a long field (description, SQL); None for a name


def search_words(q: str) -> tuple[list[str], str | None]:
    """(the words to find, a note): no words of 3 or more characters gives the
    Datamodules page's note, and no words, so nothing is filtered out."""
    found = search_index.words(q)
    if q.strip() and not found:
        return [], search_index.TOO_SHORT
    return found, None


def find(words: Sequence[str], fields: Sequence[tuple[str, str, bool]]) -> Found | None:
    """Every word is in some field (any case)? ``fields`` = (name, text, snippet?):
    where the first word was found, with a snippet for a field that wants one."""
    texts = [(name, text.casefold(), text, snip) for name, text, snip in fields]
    if not all(any(w.casefold() in folded for _, folded, _, _ in texts) for w in words):
        return None
    for name, folded, text, snip in texts:
        if any(w.casefold() in folded for w in words):
            return Found(name, search_index.snippet(text, list(words)) if snip else None)
    return None
