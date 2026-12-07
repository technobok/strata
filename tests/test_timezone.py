"""Times on pages are in the reader's timezone: the browser sends it as the `tz`
cookie (full pages, set by app.js) or the X-Timezone header (HTMX). A page rendered
without either shows UTC and carries #tz-unknown, so app.js reloads it once the
cookie is set (2026-12-07: the first page of a browser session showed UTC)."""

from tests.conftest import Strata
from tests.test_checks import _run_now

MARK = '<div id="tz-unknown" hidden></div>'


def _run_page(strata: Strata) -> str:
    dm_uuid = strata.new_datamodule()
    strata.build(dm_uuid)
    run = _run_now(strata, strata.new_report(dm_uuid))
    return f"/runs/{run.uuid}"


def test_a_page_with_no_timezone_yet_shows_utc_and_asks_for_a_reload(strata: Strata) -> None:
    page = strata.client.get(_run_page(strata)).get_data(as_text=True)
    assert " UTC by tester" in page and MARK in page


def test_the_cookie_or_header_gives_local_times_and_no_reload(strata: Strata) -> None:
    url = _run_page(strata)
    strata.client.set_cookie("tz", "Australia/Brisbane")
    page = strata.client.get(url).get_data(as_text=True)
    assert " AEST by tester" in page and MARK not in page
    strata.client.delete_cookie("tz")
    page = strata.client.get(url, headers={"X-Timezone": "Pacific/Auckland"}).get_data(as_text=True)
    assert " by tester" in page and " UTC by tester" not in page and MARK not in page


def test_a_page_without_times_is_not_reloaded(strata: Strata) -> None:
    resp = strata.client.get("/help/")
    assert resp.status_code == 200 and MARK not in resp.get_data(as_text=True)


def test_an_unknown_timezone_name_is_utc_without_a_reload(strata: Strata) -> None:
    url = _run_page(strata)
    strata.client.set_cookie("tz", "Not/AZone")
    page = strata.client.get(url).get_data(as_text=True)
    assert " UTC by tester" in page and MARK not in page  # a reload would not help
