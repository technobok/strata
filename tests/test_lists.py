"""The list pages, Reports (home), Datamodules and Checks (user 2026-12-07): one
table each, searched (reports: name, description, SQL, datamodule, tags), filtered by
tag and folder, sorted by any heading over HTMX (▲/▼ and aria-sort on the sorted
one), and exported as xlsx exactly as shown (services/list_table, _lists.html)."""

import io
import re
from typing import Any

import pytest
from openpyxl import load_workbook

from strata.services import list_table
from tests.conftest import Strata, as_user

HX = {"HX-Request": "true"}
OUTSIDER = as_user("olly")


def _tag(strata: Strata, dm_uuid: str, *names: str) -> None:
    with strata.app.app_context():
        from strata.models.datamodule import Datamodule
        from strata.models.tag import Tag

        dm = Datamodule.get_by_uuid(dm_uuid)
        assert dm is not None
        Tag.set_for_datamodule(dm.id, [Tag.get_or_create(n).id for n in names])


@pytest.fixture
def three(strata: Strata) -> Strata:
    """sales/daily (tag "sales"): Daily sales, Negative (a check: error, SQL with
    revenue < 0); ops/stock (tag "ops"): Stock levels (a check: warning)."""
    daily = strata.new_datamodule(path="sales/daily")
    strata.build(daily)
    strata.new_report(daily, name="Daily sales", body="SELECT * FROM sales")
    strata.new_report(
        daily, name="Negative", body="SELECT * FROM sales WHERE revenue < 0", check="error"
    )
    stock = strata.new_datamodule(path="ops/stock")
    strata.build(stock)
    strata.new_report(stock, name="Stock levels", body="SELECT region FROM sales", check="warning")
    _tag(strata, daily, "sales")
    _tag(strata, stock, "ops")
    return strata


def _names(page: str, path: str) -> list[str]:
    if path == "/":
        return re.findall(r'<td>\s*<a href="/r/[0-9a-f-]{36}\.html">([^<]+)</a>', page)
    if path == "/checks":
        return re.findall(r'<td><a href="/r/[0-9a-f-]{36}\.html">([^<]+)</a>', page)
    return re.findall(r'name="uuid" value="[^"]+" aria-label="Select ([^"]+)"', page)


def _get(strata: Strata, url: str, headers: dict | None = None) -> str:
    resp = strata.client.get(url, headers=headers or {})
    assert resp.status_code == 200, resp.get_data(as_text=True)[:400]
    return resp.get_data(as_text=True)


def _xlsx(strata: Strata, url: str, headers: dict | None = None) -> list[list[Any]]:
    resp = strata.client.get(url, headers=headers or {})
    assert resp.status_code == 200
    assert resp.headers["Content-Disposition"].endswith('.xlsx"')
    sheet = load_workbook(io.BytesIO(resp.data)).active
    assert sheet is not None
    return [[c.value for c in row] for row in sheet.iter_rows()]


def test_the_reports_page_is_one_table_searched_by_sql_tag_and_folder(three: Strata) -> None:
    page = _get(three, "/")
    assert _names(page, "/") == ["Stock levels", "Daily sales", "Negative"]  # by path
    assert re.findall(r'<th class="sortable"[^>]*><a [^>]*>(\w+)</a></th>', page) == [
        "Name",
        "Datamodule",
        "Tags",
    ]
    found = _get(three, "/?q=revenue")
    assert _names(found, "/") == ["Negative"]
    assert '<small class="search-hit">SQL: ' in found and "<mark>revenue</mark>" in found
    assert _names(_get(three, "/?q=ops"), "/") == ["Stock levels"]  # a tag, a path
    assert _names(_get(three, "/?tag=sales"), "/") == ["Daily sales", "Negative"]
    assert _names(_get(three, "/?prefix=ops/"), "/") == ["Stock levels"]
    assert "In the folder <strong>ops/</strong>" in _get(three, "/?prefix=ops/")
    short = _get(three, "/?q=ab")
    assert "Type at least 3 characters to search." in short and len(_names(short, "/")) == 3
    assert "None match." in _get(three, "/?q=nothing-like-this")


@pytest.mark.parametrize("path", ["/", "/datamodules/", "/checks"])
def test_a_heading_sorts_and_says_how(three: Strata, path: str) -> None:
    key = {"/": "name", "/datamodules/": "path", "/checks": "check"}[path]
    sep = "&" if "?" in path else "?"
    up = _get(three, f"{path}{sep}sort={key}")
    down = _get(three, f"{path}{sep}sort=-{key}")
    assert _names(down, path) == list(reversed(_names(up, path)))
    assert len(_names(up, path)) >= 2 and _names(up, path) == sorted(
        _names(up, path), key=str.casefold
    )
    # The sorted heading carries its state and links to the other direction.
    assert f'class="sortable sort-asc" aria-sort="ascending"><a href="{path}?sort=-{key}"' in up
    assert f'class="sortable sort-desc" aria-sort="descending"><a href="{path}?sort={key}"' in down
    # An HTMX swap is the list only, and puts the sort into the filter form's state.
    fragment = _get(three, f"{path}{sep}sort=-{key}&q=sales", HX)
    assert "<html" not in fragment
    # The address bar gets the list's own address (the form also sends empty fields).
    swapped = three.client.get(f"{path}{sep}q=sales&tag=&prefix=&sort=-{key}", headers=HX)
    assert swapped.headers["HX-Push-Url"] == f"{path}?q=sales&sort=-{key}"
    assert '<div id="list-state" hx-swap-oob="true">' in fragment
    assert f'<input type="hidden" name="sort" value="-{key}">' in fragment
    # Every heading link keeps the rest of the list's state (here the search).
    links = re.findall(r'<th class="sortable[^"]*"[^>]*><a href="([^"]+)"', fragment)
    assert links and all(link.startswith(f"{path}?q=sales&amp;sort=") for link in links)


def test_the_checks_page_sorts_severity_by_rank_and_filters(three: Strata) -> None:
    assert _names(_get(three, "/checks?sort=severity"), "/checks") == ["Negative", "Stock levels"]
    assert _names(_get(three, "/checks?sort=-severity"), "/checks") == [
        "Stock levels",
        "Negative",
    ]
    assert _names(_get(three, "/checks?severity=warning"), "/checks") == ["Stock levels"]
    assert _names(_get(three, "/checks?q=revenue"), "/checks") == ["Negative"]
    assert _names(_get(three, "/checks?tag=ops"), "/checks") == ["Stock levels"]
    page = _get(three, "/checks?q=nothing-like-this")
    assert "No check matches." in page


def test_each_page_exports_what_it_shows(three: Strata) -> None:
    rows = _xlsx(three, "/?sort=-name&format=xlsx")
    assert rows[0] == ["Name", "Datamodule", "Tags", "Description", "Check", "Address"]
    assert [r[0] for r in rows[1:]] == ["Stock levels", "Negative", "Daily sales"]
    assert rows[2][1:3] == ["sales/daily", "sales"] and rows[2][4] == "error"
    assert rows[1][5].startswith("http://localhost/r/") and rows[1][5].endswith(".html")
    assert [r[0] for r in _xlsx(three, "/?q=revenue&format=xlsx")[1:]] == ["Negative"]

    dms = _xlsx(three, "/datamodules/?sort=path&format=xlsx")
    assert dms[0] == [
        "Path",
        "Tags",
        "Description",
        "Status",
        "TTL (seconds)",
        "Modified",
        "Address",
    ]
    assert [r[0] for r in dms[1:]] == ["ops/stock", "sales/daily"]
    assert dms[1][3] == "ready" and dms[1][5] is not None  # a date and time

    checks = _xlsx(three, "/checks?format=xlsx")
    assert checks[0][:4] == ["Severity", "Gate", "Check", "Datamodule"]
    assert [r[2] for r in checks[1:]] == ["Negative", "Stock levels"]


def test_an_export_holds_only_what_the_reader_may_open(three: Strata) -> None:
    secret = three.new_datamodule(path="finance/payroll")
    three.new_report(secret, name="Salaries")
    three.set_access(secret, owners="alice", viewers="alice")
    names = [r[0] for r in _xlsx(three, "/?format=xlsx", OUTSIDER)[1:]]
    assert "Salaries" not in names and "Daily sales" in names
    assert "Salaries" in [r[0] for r in _xlsx(three, "/?format=xlsx")[1:]]  # an admin


def test_the_three_pages_share_the_filter_form_and_bar(three: Strata) -> None:
    for path in ("/", "/datamodules/", "/checks"):
        page = _get(three, path)
        assert '<form id="list-filters" class="inline-form list-filters"' in page
        assert '<option value="">Any tag</option>' in page
        assert "Export xlsx</a>" in page and "shown</small>" in page
        assert '<a class="folder"' in page and 'class="tag-badge"' in page


def test_sorting_keeps_rows_without_a_value_last() -> None:
    cols = [list_table.Column("v", "V", lambda r: r)]
    rows = ["b", None, "A", "", "c"]
    up = list_table.sort_rows(rows, cols, list_table.Sort("v", desc=False))
    down = list_table.sort_rows(rows, cols, list_table.Sort("v", desc=True))
    assert up[:3] == ["A", "b", "c"] and down[:3] == ["c", "b", "A"]
    assert set(up[3:]) == set(down[3:]) == {None, ""}
    assert list_table.parse_sort("nope", cols) is None
    assert list_table.parse_sort("-v", cols) == list_table.Sort("v", desc=True)
