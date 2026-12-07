"""The report page's live part (user decisions 7, 8, 10, 2026-11-27): every HTMX swap
replaces reports/_live.html (counts, notices, the Arguments form, the table), the
Arguments form keeps the view's other keys, Build now comes back to the same
address, search is live, ＋ Filter makes a filter's own key, and a totals view's ▸
loads its group's rows over HTMX (no hand-written fetch)."""

import re
from pathlib import Path

import pytest

from strata.services import query_filter
from tests.conftest import Strata
from tests.test_totals import _setup as _totals_setup

HX = {"HX-Request": "true"}
ARGS = [{"name": "region", "type": "text", "widget": "input", "default": "", "required": ""}]


@pytest.fixture
def rpt(strata: Strata) -> str:
    dm_uuid = strata.new_datamodule()
    strata.build(dm_uuid)
    return strata.new_report(dm_uuid)


def test_a_swap_brings_the_count_and_the_forms_with_it(strata: Strata, rpt: str) -> None:
    html = strata.client.get(f"/r/{rpt}.html?region__eq=North", headers=HX).get_data(as_text=True)
    assert "<html" not in html
    assert "<tr><th>Result</th><td>2 rows</td></tr>" in html  # was outside the swap
    assert 'name="next" value="/r/' in html and "region__eq=North" in html  # Build now
    assert "Save a run" in html


def test_the_arguments_form_keeps_the_views_other_keys(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule()
    strata.build(dm_uuid)
    rpt = strata.new_report(
        dm_uuid, body="SELECT * FROM sales WHERE $region IS NULL OR region = $region", args=ARGS
    )
    page = strata.client.get(
        f"/r/{rpt}.html?region=North&product__ne=Z&sort=-revenue&q=a&page=2"
    ).get_data(as_text=True)
    form = page[
        page.index("<legend>Arguments</legend>") - 900 : page.index("<legend>Arguments</legend>")
    ]
    hidden = re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form)
    assert hidden == [("product__ne", "Z"), ("sort", "-revenue"), ("q", "a")]  # no page, no args
    assert 'hx-target="#report-container"' in form and 'hx-push-url="true"' in form


def test_build_now_comes_back_to_the_same_address(strata: Strata, rpt: str) -> None:
    here = f"/r/{rpt}.html?sort=-revenue&region__eq=North"
    resp = strata.client.post(f"/r/{rpt}/build", data={"next": here})
    assert resp.status_code == 302 and resp.headers["Location"].endswith(here)
    bare = f"/r/{rpt}.html"
    for elsewhere in (
        "https://evil.example/r/x.html",
        "//evil.example" + bare,
        "/datamodules/",
        "/r/00000000-0000-0000-0000-000000000000.html?sort=a",
        "/r\\\\evil.example",
    ):
        resp = strata.client.post(f"/r/{rpt}/build", data={"next": elsewhere})
        assert resp.headers["Location"].endswith(bare), elsewhere


def test_search_is_live_and_edits_the_last_fragment(strata: Strata, rpt: str) -> None:
    page = strata.client.get(f"/r/{rpt}.html?q=nor&q=wid").get_data(as_text=True)
    form = page[
        page.index('class="search-form"') : page.index("</form>", page.index('class="search-form"'))
    ]
    assert 'hx-trigger="input delay:500ms, search, submit"' in form
    assert 'hx-sync="this:replace"' in form
    assert 'id="report-search" value="wid"' in form
    assert '<input type="hidden" name="q" value="nor">' in form
    assert 'name="q" value="wid">' not in form.replace('id="report-search" value="wid"', "")


def test_the_filter_menu_makes_the_filters_own_key(strata: Strata, rpt: str) -> None:
    resp = strata.client.get(
        f"/r/{rpt}.html?sort=-revenue&f_col=region&f_op=eq&f_val=North", headers=HX
    )
    assert resp.status_code == 200
    assert resp.headers["HX-Push-Url"] == f"/r/{rpt}.html?sort=-revenue&region__eq=North"
    assert "<tr><th>Result</th><td>2 rows</td></tr>" in resp.get_data(as_text=True)
    plain = strata.client.get(f"/r/{rpt}.html?f_col=revenue&f_op=between&f_val=80&f_val2=300")
    assert plain.status_code == 302
    assert plain.headers["Location"].endswith(f"/r/{rpt}.html?revenue__between=80%2C300")
    blank = strata.client.get(f"/r/{rpt}.html?f_col=region&f_op=isnull&f_val=x")
    assert blank.headers["Location"].endswith("?region__isnull=true")
    contains = strata.client.get(f"/r/{rpt}.html?f_col=product&f_op=contains&f_val=B")
    assert contains.headers["Location"].endswith("?product__contains=B")


@pytest.mark.parametrize(
    ("query", "problem"),
    [
        ("f_col=region&f_op=eq&f_val=", "type the value to compare with"),
        ("f_col=revenue&f_op=between&f_val=1", "between needs a value at each end"),
        ("f_col=&f_op=eq&f_val=1", "pick a column and how to compare it"),
        ("f_col=region&f_op=like&f_val=1", "pick a column and how to compare it"),
    ],
)
def test_a_filter_the_menu_cannot_make_says_why(
    strata: Strata, rpt: str, query: str, problem: str
) -> None:
    resp = strata.client.get(f"/r/{rpt}.html?{query}", headers=HX)
    assert resp.status_code == 200 and "HX-Push-Url" not in resp.headers
    assert problem in resp.get_data(as_text=True)


def test_the_filter_menu_offers_what_suits_each_column(strata: Strata, rpt: str) -> None:
    page = strata.client.get(f"/r/{rpt}.html?region__eq=North").get_data(as_text=True)
    menu = page[
        page.index('class="filter-menu"') : page.index(
            "</details>", page.index('class="filter-menu"')
        )
    ]
    assert re.findall(r'<option value="([^"]+)" data-kind="([^"]+)"', menu) == [
        ("region", "text"),
        ("product", "text"),
        ("revenue", "decimal"),
        ("sold_on", "date"),
    ]
    assert '<option value="contains" data-kinds="text">contains</option>' in menu
    assert '<input type="hidden" name="region__eq" value="North">' in menu  # adds to the view


def test_a_totals_views_group_loads_its_rows_by_htmx(
    strata: Strata, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(query_filter, "PAGE_SIZE", 2)
    rpt = _totals_setup(strata)
    page = strata.client.get(f"/r/{rpt}.html?show=Company").get_data(as_text=True)
    [au] = re.findall(r'hx-get="([^"]*Company__eq=AU[^"]*)"', page)
    assert "X-Strata-Rows" in page and 'hx-target="closest tr" hx-swap="afterend"' in page
    rows = strata.client.get(au.replace("&amp;", "&"), headers=HX | {"X-Strata-Rows": "1"})
    html = rows.get_data(as_text=True)
    assert html.count('<tr class="group-rows">') == 3  # a page of 2, then the link
    assert re.search(r'<a href="[^"]*Company__eq=AU[^"]*">All 3 rows</a>', html)
    assert "subtotal" not in html and "<html" not in html
    # Loading a group's rows is not a change of the person's view.
    with strata.app.app_context():
        from strata.models.report import Report
        from strata.services import views

        report = Report.get_by_uuid(rpt)
        assert report is not None
        state = views.load(report.id, "tester")
    assert state is not None and state.query == [("show", "Company")]


def test_no_hand_written_fetch_is_left() -> None:
    """Page updates go through htmx (user, 2026-11-27; the Format page's preview since
    S10h). The one agreed exception: Tom Select's people search (people.js)."""
    js = Path(__file__).parent.parent / "src" / "strata" / "static" / "js"
    scripts = [f for f in js.glob("*.js") if f.name != "people.js"]
    assert {f.name for f in scripts} >= {"app.js", "format.js", "sql-editor.js"}
    for script in scripts:
        text = script.read_text()
        assert "fetch(" not in text and "DOMParser" not in text, script.name
