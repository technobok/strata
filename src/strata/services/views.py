"""Saved views (user decisions 3-6, 2026-11-27): each signed-in person's own view of
a report, kept on the server (``report_view``), one per person per report.

A view has two parts:

- **query**: the live report page's arguments, filters, search, sort and ``show``
  (never ``page``, ``version``, ``format`` or ``key``). A bare page address takes the
  person to their saved query, so the address and the chips show it; every change
  they make on the live page saves it again, even back to "no filters". Run pages
  never read or save it.
- **columns**: the person's column layout (order, Optional columns shown, Always
  ones hidden), stored only where it differs from the report's. It applies on the
  live page and on the report's run pages. A column the report gains later takes
  its report position (after its nearest preceding column); an Optional one stays
  off. A column the report loses is dropped.

Keyed requests (Excel) and mail never read a view; downloads and Excel links always
keep every column in the report's order.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from strata.models.report_view import ReportView
from strata.services.presentation import Presentation

# Never part of a saved query: the page resets, and the others are not a view.
NOT_SAVED = frozenset({"page", "version", "format", "key"})
KEEP_ONE = "Keep at least one column shown."


def view_pairs(pairs: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """The part of a query string a view saves."""
    return [(k, v) for k, v in pairs if k not in NOT_SAVED]


@dataclass
class MenuLine:
    name: str
    key: int  # the column's position in the report: a stable id for the menu's buttons
    optional: bool
    shown: bool
    last: bool = False  # the only column shown: it cannot be hidden


@dataclass
class Columns:
    """A person's column layout: only where it differs from the report's."""

    order: list[str] = field(default_factory=list)  # [] = the report's order
    show: list[str] = field(default_factory=list)  # Optional columns shown
    hide: list[str] = field(default_factory=list)  # Always columns hidden

    def to_dict(self) -> dict[str, list[str]]:
        return {"order": self.order, "show": self.show, "hide": self.hide}

    @staticmethod
    def from_dict(data: Any) -> Columns:
        if not isinstance(data, dict):
            return Columns()

        def names(key: str) -> list[str]:
            value = data.get(key)
            return [str(n) for n in value] if isinstance(value, list) else []

        return Columns(names("order"), names("show"), names("hide"))

    def arranged(self, names: Sequence[str], look: Presentation) -> list[str]:
        """Every column a viewer can show, in this person's order: a column the report
        gained since takes its report position (after its nearest preceding column)."""
        showable = look.showable(names)
        kept = [n for n in dict.fromkeys(self.order) if n in set(showable)]
        for i, name in enumerate(showable):
            if name in kept:
                continue
            before = next((showable[j] for j in range(i - 1, -1, -1) if showable[j] in kept), None)
            kept.insert(kept.index(before) + 1 if before is not None else 0, name)
        return kept

    def is_shown(self, name: str, look: Presentation) -> bool:
        if look.setting(name).optional:
            return name in self.show
        return name not in self.hide

    def shown(self, names: Sequence[str], look: Presentation) -> list[str]:
        """The columns to show, in order; never none (all hidden: the report's own)."""
        out = [n for n in self.arranged(names, look) if self.is_shown(n, look)]
        return out or look.shown_by_default(names)

    def menu(self, names: Sequence[str], look: Presentation) -> list[MenuLine]:
        shown = set(self.shown(names, look))
        position = {n: i for i, n in enumerate(names)}
        lines = [
            MenuLine(n, position[n], look.setting(n).optional, n in shown)
            for n in self.arranged(names, look)
        ]
        if len(shown) == 1:
            for line in lines:
                line.last = line.shown
        return lines


def from_form(
    look: Presentation,
    order: Sequence[str],
    ticked: set[str],
    report_order: Sequence[str],
    move: str = "",
) -> Columns:
    """The layout the Columns menu posts: ``order`` = its lines top to bottom (after a
    drag), ``ticked`` = the shown ones, ``move`` = "<name>:up" or ":down" (the ↑/↓
    buttons), ``report_order`` = the report's own order of those lines. Raises
    ValueError(KEEP_ONE) when no column would be shown."""
    lines = list(dict.fromkeys(order))
    name, _, way = move.rpartition(":")
    if name in lines and way in ("up", "down"):
        i = lines.index(name)
        j = i - 1 if way == "up" else i + 1
        if 0 <= j < len(lines):
            lines[i], lines[j] = lines[j], lines[i]
    if not any(n in ticked for n in lines):
        raise ValueError(KEEP_ONE)
    return Columns(
        order=[] if lines == list(dict.fromkeys(report_order)) else lines,
        show=[n for n in lines if n in ticked and look.setting(n).optional],
        hide=[n for n in lines if n not in ticked and not look.setting(n).optional],
    )


@dataclass
class ViewState:
    query: list[tuple[str, str]] = field(default_factory=list)
    columns: Columns = field(default_factory=Columns)

    def to_dict(self) -> dict[str, Any]:
        return {"query": [list(p) for p in self.query], "columns": self.columns.to_dict()}


def load(report_id: int, username: str) -> ViewState | None:
    row = ReportView.get(report_id, username)
    if row is None:
        return None
    query = row.state.get("query")
    pairs = [
        (str(p[0]), str(p[1]))
        for p in (query if isinstance(query, list) else [])
        if isinstance(p, list) and len(p) == 2
    ]
    return ViewState(view_pairs(pairs), Columns.from_dict(row.state.get("columns")))


def save_query(report_id: int, username: str, pairs: Sequence[tuple[str, str]]) -> None:
    state = load(report_id, username) or ViewState()
    state.query = view_pairs(pairs)
    ReportView.put(report_id, username, state.to_dict())


def save_columns(report_id: int, username: str, columns: Columns) -> None:
    state = load(report_id, username) or ViewState()
    state.columns = columns
    ReportView.put(report_id, username, state.to_dict())


def reset(report_id: int, username: str) -> None:
    ReportView.delete(report_id, username)
