"""Saved views and the Columns menu (services/views.py; user decisions 3-6,
2026-11-27): each person's own view of a report, kept on the server. The live page
saves its query on every change and a bare address reopens it; the column layout
applies on the live page and run pages; downloads, Excel links and mail ignore it."""

import re
from typing import Any

import pytest

from strata.services import views
from strata.services.presentation import ColumnSetting, Presentation
from tests.conftest import Strata, as_user
from tests.test_checks import _run_now
from tests.test_presentation import _import

HX = {"HX-Request": "true"}
NAMES = ["region", "product", "revenue", "sold_on"]


@pytest.fixture
def rpt(strata: Strata) -> str:
    dm_uuid = strata.new_datamodule()
    strata.build(dm_uuid)
    return strata.new_report(dm_uuid)


def _heads(html: str) -> list[str]:
    return re.findall(r'<th data-column="([^"]+)"', html)


def _state(strata: Strata, rpt: str, user: str = "tester") -> Any:
    with strata.app.app_context():
        from strata.models.report import Report

        report = Report.get_by_uuid(rpt)
        assert report is not None
        return views.load(report.id, user)


def _menu(strata: Strata, rpt: str, headers: dict | None = None, **form: Any) -> Any:
    """Post the Columns menu as the page's form does (HTMX unless headers say not)."""
    data: dict[str, Any] = {"report_order": NAMES, "order": NAMES, "shown": NAMES} | form
    return strata.client.post(
        f"/r/{rpt}.html", data=data, headers=HX if headers is None else headers
    )


def test_a_bare_address_reopens_the_saved_view(strata: Strata, rpt: str) -> None:
    assert strata.client.get(f"/r/{rpt}.html").status_code == 200
    assert _state(strata, rpt) is None  # nothing to save yet
    strata.client.get(f"/r/{rpt}.html?sort=-revenue&region__eq=North&page=2")
    assert _state(strata, rpt).query == [("sort", "-revenue"), ("region__eq", "North")]
    resp = strata.client.get(f"/r/{rpt}.html")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/r/{rpt}.html?sort=-revenue&region__eq=North")
    # Someone else's view is their own.
    other = strata.client.get(f"/r/{rpt}.html", headers=as_user("alice", "strata-admins"))
    assert other.status_code == 200


def test_every_htmx_change_saves_even_no_filters(strata: Strata, rpt: str) -> None:
    strata.client.get(f"/r/{rpt}.html?q=nor", headers=HX)
    assert _state(strata, rpt).query == [("q", "nor")]
    strata.client.get(f"/r/{rpt}.html", headers=HX)  # the last chip removed
    assert _state(strata, rpt).query == []
    assert strata.client.get(f"/r/{rpt}.html").status_code == 200  # no redirect


def test_page_version_format_and_key_are_not_saved(strata: Strata, rpt: str) -> None:
    strata.client.get(f"/r/{rpt}.html?sort=product&page=1&format=x&key=y", headers=HX)
    assert _state(strata, rpt).query == [("sort", "product")]
    version = strata.versions(_dm_uuid(strata))[0].uuid
    strata.client.get(f"/r/{rpt}.html?version={version}&sort=-region", headers=HX)
    assert _state(strata, rpt).query == [("sort", "product")]  # a pinned page saves nothing
    pinned = strata.client.get(f"/r/{rpt}.html?version={version}")
    assert pinned.status_code == 200  # and does not jump to the saved view


def _dm_uuid(strata: Strata) -> str:
    with strata.app.app_context():
        from strata.models.datamodule import Datamodule

        dm = Datamodule.get_by_path("test/sales")
        assert dm is not None
        return dm.uuid


def test_reset_view_forgets_it(strata: Strata, rpt: str) -> None:
    strata.client.get(f"/r/{rpt}.html?sort=-revenue")
    page = strata.client.get(f"/r/{rpt}.html?sort=-revenue").get_data(as_text=True)
    assert f'action="/r/{rpt}/view/reset"' in page
    resp = strata.client.post(f"/r/{rpt}/view/reset")
    assert resp.status_code == 302 and resp.headers["Location"].endswith(f"/r/{rpt}.html")
    assert _state(strata, rpt) is None
    fresh = strata.client.get(f"/r/{rpt}.html")
    assert fresh.status_code == 200 and "/view/reset" not in fresh.get_data(as_text=True)


def test_the_columns_menu_orders_hides_and_moves(strata: Strata, rpt: str) -> None:
    resp = _menu(strata, rpt, order=["revenue", "region", "product", "sold_on"], shown=NAMES[:3])
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200 and "<html" not in html  # the table, for the swap
    assert _heads(html) == ["revenue", "region", "product"]
    state = _state(strata, rpt)
    assert state.columns.order == ["revenue", "region", "product", "sold_on"]
    assert state.columns.hide == ["sold_on"]
    moved = _menu(strata, rpt, order=state.columns.order, shown=NAMES, move="region:up")
    assert _heads(moved.get_data(as_text=True)) == ["region", "revenue", "product", "sold_on"]
    same = _menu(strata, rpt)  # the report's own order, every column ticked
    assert _heads(same.get_data(as_text=True)) == NAMES
    assert _state(strata, rpt).columns == views.Columns()  # only differences are kept
    reset = _menu(strata, rpt, reset="1")
    assert _heads(reset.get_data(as_text=True)) == NAMES
    assert _state(strata, rpt).columns == views.Columns()  # the report's own: nothing stored


def test_without_javascript_the_menu_posts_and_comes_back(strata: Strata, rpt: str) -> None:
    resp = _menu(strata, rpt, headers={}, shown=["region"])
    assert resp.status_code == 303
    assert _heads(strata.client.get(f"/r/{rpt}.html").get_data(as_text=True)) == ["region"]


def test_the_menu_saves_on_a_tick_box_change_only(strata: Strata, rpt: str) -> None:
    # SortableJS fires a bubbling `change` each time a dragged line passes another:
    # a plain `change` trigger posted mid-drag and replaced the line being dragged.
    page = strata.client.get(f"/r/{rpt}.html").get_data(as_text=True)
    assert """hx-trigger="end, change[target.type=='checkbox'], submit\"""" in page


def test_the_last_shown_column_stays(strata: Strata, rpt: str) -> None:
    refused = _menu(strata, rpt, shown=[])
    assert refused.status_code == 400
    assert refused.get_data(as_text=True) == "Keep at least one column shown."
    plain = _menu(strata, rpt, headers={}, shown=[])
    assert plain.status_code == 303
    assert ("error", "Keep at least one column shown.") in strata.flashes()
    page = _menu(strata, rpt, shown=["product"]).get_data(as_text=True)
    assert re.search(r'value="product" checked disabled', page)  # its tick box
    assert '<input type="hidden" name="shown" value="product">' in page


def test_optional_columns_are_offered_and_never_ones_are_not(strata: Strata, rpt: str) -> None:
    _import(
        strata,
        'path = "test/sales"\n[[report]]\nname = "Sales"\nbody = "SELECT * FROM sales"\n'
        '[[report.column]]\nname = "revenue"\noptional = true\n'
        '[[report.column]]\nname = "sold_on"\nhidden = true\n',
    )
    page = strata.client.get(f"/r/{rpt}.html").get_data(as_text=True)
    assert _heads(page) == ["region", "product"]
    assert re.search(r'name="shown" value="revenue">\s*revenue <small>\(optional\)', page)
    assert 'value="sold_on"' not in page.split('class="columns-menu"')[1].split("</details>")[0]
    shown = _menu(strata, rpt, order=NAMES[:3], shown=NAMES[:3], report_order=NAMES[:3])
    assert _heads(shown.get_data(as_text=True)) == ["region", "product", "revenue"]
    assert _state(strata, rpt).columns.show == ["revenue"]


def test_columns_follow_the_reports_changes() -> None:
    look = Presentation([ColumnSetting("extra", optional=True)])
    saved = views.Columns(order=["c", "a", "gone"], hide=["b"])
    names = ["a", "b", "new", "c", "extra"]
    # A new column goes after its nearest preceding report column: b after a, new
    # after b, extra after c (first here); "gone" is dropped.
    assert saved.arranged(names, look) == ["c", "extra", "a", "b", "new"]
    assert saved.shown(names, look) == ["c", "a", "new"]  # b hidden, extra still off
    everything_hidden = views.Columns(hide=["a", "b", "new", "c"])
    assert everything_hidden.shown(names, look) == ["a", "b", "new", "c"]  # never none


def test_run_pages_use_the_columns_only(strata: Strata, rpt: str) -> None:
    run = _run_now(strata, rpt)
    _menu(strata, rpt, order=["product", "region", "revenue", "sold_on"], shown=NAMES[:3])
    strata.client.get(f"/r/{rpt}.html?sort=-revenue")
    page = strata.client.get(f"/runs/{run.uuid}").get_data(as_text=True)
    assert _heads(page) == ["product", "region", "revenue"]
    strata.client.get(f"/runs/{run.uuid}?sort=product", headers=HX)
    assert _state(strata, rpt).query == [("sort", "-revenue")]  # a run page saves no query
    resp = strata.client.post(
        f"/runs/{run.uuid}",
        data={"report_order": NAMES, "order": NAMES, "shown": ["region"]},
        headers=HX,
    )
    assert _heads(resp.get_data(as_text=True)) == ["region"]
    assert _state(strata, rpt).columns.hide == ["product", "revenue", "sold_on"]


def test_downloads_and_keys_ignore_the_view(strata: Strata, rpt: str) -> None:
    _menu(strata, rpt, order=["revenue", "region", "product", "sold_on"], shown=["revenue"])
    strata.client.get(f"/r/{rpt}.html?region__eq=North")
    csv = strata.client.get(f"/r/{rpt}.csv").get_data(as_text=True)
    assert csv.splitlines()[0] == "region,product,revenue,sold_on"
    assert len(csv.splitlines()) == 4  # every row: the saved filter is the page's only
    token = strata.new_api_key(_dm_uuid(strata), name="excel")
    keyed = strata.client.get(f"/r/{rpt}.csv?key={token}", headers={"X-Anon": "1"})
    assert keyed.get_data(as_text=True).splitlines()[0] == "region,product,revenue,sold_on"


def test_a_view_goes_with_its_report(strata: Strata, rpt: str) -> None:
    strata.client.get(f"/r/{rpt}.html?sort=-revenue")
    strata.client.post(f"/datamodules/reports/{rpt}/delete")
    with strata.app.app_context():
        from strata.db import get_db

        assert get_db().execute("SELECT COUNT(*) FROM report_view").fetchone()[0] == 0
