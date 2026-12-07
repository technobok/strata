"""The datamodule page saves in place (S10, 2026-12-07): a section's form posts over
HTMX with hx-swap="none" and is answered with the sections it changed, out of band,
and the flash messages; a refusal comes back in its own section with what was typed.
A plain post (no JavaScript) still redirects as before (the other test files)."""

import io
import re

from tests.conftest import Strata
from tests.test_connections import _new_connection

HX = {"HX-Request": "true"}


def _oob_ids(html: str) -> list[str]:
    return re.findall(r'id="([^"]+)" hx-swap-oob="true"', html)


def _section(html: str, section_id: str) -> str:
    start = html.index(f'id="{section_id}" hx-swap-oob="true"')
    return html[start:]


def _flash(html: str) -> str:
    return html.split('<div id="flash-messages" hx-swap-oob="true">', 1)[1]


def test_section_buttons_post_over_htmx_with_htmx_confirm(strata: Strata) -> None:
    dm = strata.new_datamodule()
    strata.client.post(
        f"/datamodules/{dm}/sources",
        data={"file": (io.BytesIO(b"a\n1\n"), "x.csv")},
        content_type="multipart/form-data",
    )
    page = strata.client.get(f"/datamodules/{dm}/edit").get_data(as_text=True)
    delete = re.search(r'<form method="post" action="[^"]+/sources/\d+/delete"[^>]*>', page)
    assert delete is not None
    assert 'hx-swap="none"' in delete.group(0)
    assert 'hx-confirm="Delete this source file?"' in delete.group(0)
    assert "data-confirm" not in delete.group(0)  # htmx sends before that listener runs
    assert 'hx-encoding="multipart/form-data"' in page


def test_a_source_uploads_and_goes_in_place(strata: Strata) -> None:
    dm = strata.new_datamodule()
    resp = strata.client.post(
        f"/datamodules/{dm}/sources",
        data={"file": (io.BytesIO(b"a\n1\n"), "x.csv")},
        content_type="multipart/form-data",
        headers=HX,
    )
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200 and "Location" not in resp.headers
    assert _oob_ids(html) == ["dm-sources", "dm-files", "flash-messages"]
    assert "x.csv" in _section(html, "dm-sources") and "Uploaded &#39;x.csv&#39;." in _flash(html)
    source_id = re.search(r"/sources/(\d+)/delete", html).group(1)  # type: ignore[union-attr]
    gone = strata.client.post(f"/datamodules/{dm}/sources/{source_id}/delete", headers=HX)
    assert "x.csv" not in _section(gone.get_data(as_text=True), "dm-sources").split("</div>")[0]
    empty = strata.client.post(f"/datamodules/{dm}/sources", data={}, headers=HX)
    assert _oob_ids(empty.get_data(as_text=True)) == ["dm-sources", "flash-messages"]
    assert '<div class="error-box section-error">Choose a file to upload.</div>' in empty.get_data(
        as_text=True
    )


def test_a_dependency_is_added_refused_and_removed_in_place(strata: Strata) -> None:
    parent = strata.new_datamodule(path="ref/parent")
    dm = strata.new_datamodule()
    bad = strata.client.post(
        f"/datamodules/{dm}/dependencies",
        data={"depends_on_uuid": parent, "local_name": "not a name"},
        headers=HX,
    )
    html = bad.get_data(as_text=True)
    assert _oob_ids(html) == ["dm-dependencies", "flash-messages"]
    assert "Local name must be a letter/underscore identifier." in html
    assert (
        'value="not a name"' in html
        and f'value="{parent}" data-local-name="parent" selected' in html
    )

    good = strata.client.post(
        f"/datamodules/{dm}/dependencies",
        data={"depends_on_uuid": parent, "local_name": "parent"},
        headers=HX,
    )
    html = good.get_data(as_text=True)
    assert _oob_ids(html) == ["dm-dependencies", "dm-actions", "flash-messages"]
    assert "<code>parent</code>" in _section(html, "dm-dependencies")
    assert "Build with all dependencies" in _section(html, "dm-actions")  # it has one now
    assert 'value="not a name"' not in html  # the form starts again empty
    dep_id = re.search(r"/dependencies/(\d+)/delete", html).group(1)  # type: ignore[union-attr]
    removed = strata.client.post(f"/datamodules/{dm}/dependencies/{dep_id}/delete", headers=HX)
    html = removed.get_data(as_text=True)
    assert "Build with all dependencies" not in _section(html, "dm-actions").split("dm-sources")[0]
    assert "Dependency removed." in _flash(html)


def test_a_connection_is_bound_refused_and_removed_in_place(strata: Strata, tmp_path) -> None:
    _new_connection(strata, "local_db", "sqlite", path=str(tmp_path / "x.sqlite3"))
    dm = strata.new_datamodule()
    page = strata.client.get(f"/datamodules/{dm}/edit").get_data(as_text=True)
    conn_id = re.search(r'<option value="(\d+)" data-local-name="local_db"', page).group(1)  # type: ignore[union-attr]
    bad = strata.client.post(
        f"/datamodules/{dm}/connections",
        data={"connection_id": conn_id, "local_name": "1bad"},
        headers=HX,
    )
    html = bad.get_data(as_text=True)
    assert _oob_ids(html) == ["dm-connections", "flash-messages"]
    assert (
        'value="1bad"' in html
        and f'<option value="{conn_id}" data-local-name="local_db" selected' in html
    )
    good = strata.client.post(
        f"/datamodules/{dm}/connections",
        data={"connection_id": conn_id, "local_name": "ext"},
        headers=HX,
    )
    html = good.get_data(as_text=True)
    assert "<code>ext</code>" in _section(html, "dm-connections")
    assert "Bound connection &#39;local_db&#39; as &#39;ext&#39;." in _flash(html)
    link_id = re.search(r"/connections/(\d+)/delete", html).group(1)  # type: ignore[union-attr]
    removed = strata.client.post(f"/datamodules/{dm}/connections/{link_id}/delete", headers=HX)
    assert "<code>ext</code>" not in removed.get_data(as_text=True)
