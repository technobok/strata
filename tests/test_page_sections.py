"""The datamodule page saves in place (S10, 2026-12-07): a section's form posts over
HTMX with hx-swap="none" and is answered with the sections it changed, out of band,
and the flash messages; a refusal comes back in its own section with what was typed.
A plain post (no JavaScript) still redirects as before (the other test files)."""

import io
import json
import re

from tests.conftest import Strata
from tests.test_connections import _new_connection

HX = {"HX-Request": "true"}


def _oob_ids(html: str) -> list[str]:
    return re.findall(r'<\w+ id="([^"]+)"[^>]*? hx-swap-oob="true"', html)


def _section(html: str, section_id: str) -> str:
    start = html.index(f'id="{section_id}"')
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


def _excel_key_uuid(strata: Strata, dm_uuid: str) -> str:
    with strata.app.app_context():
        from strata.models.api_key import ApiKey
        from strata.models.datamodule import Datamodule

        dm = Datamodule.get_by_uuid(dm_uuid)
        assert dm is not None
        [key] = [k for k in ApiKey.get_for_datamodule(dm.id) if k.excel_link]
        return key.uuid


def test_the_excel_key_is_replaced_and_disabled_in_place(strata: Strata) -> None:
    dm = strata.new_datamodule()
    strata.build(dm)
    strata.new_report(dm)
    before = strata.client.get(f"/datamodules/{dm}/edit").get_data(as_text=True)
    old_link = re.search(r'class="outline small excel-link" data-copy="([^"]+)"', before)
    assert old_link is not None
    key = _excel_key_uuid(strata, dm)
    replaced = strata.client.post(f"/datamodules/apikeys/{key}/rotate", headers=HX)
    html = replaced.get_data(as_text=True)
    assert _oob_ids(html) == ["dm-reports", "flash-messages"]
    new_link = re.search(r'class="outline small excel-link" data-copy="([^"]+)"', html)
    assert new_link is not None and new_link.group(1) != old_link.group(1)
    assert "The Excel key was replaced" in _flash(html)
    disabled = strata.client.post(f"/datamodules/apikeys/{key}/toggle", headers=HX)
    assert "<strong>disabled</strong>" in _section(disabled.get_data(as_text=True), "dm-reports")


def test_a_named_key_is_made_refused_and_deleted_in_place(strata: Strata) -> None:
    dm = strata.new_datamodule()
    strata.build(dm)
    strata.new_report(dm)
    refused = strata.client.post(
        f"/datamodules/{dm}/apikeys",
        data={"name": "team", "fixed_args": "no equals sign", "whitelist": "", "expires": ""},
        headers=HX,
    )
    html = refused.get_data(as_text=True)
    assert _oob_ids(html) == ["named-keys", "flash-messages"]
    assert '<details id="named-keys" class="section-details" hx-swap-oob="true" open>' in html
    assert 'value="team"' in html and ">no equals sign</textarea>" in html
    assert 'class="error-box section-error"' in html
    made = strata.client.post(
        f"/datamodules/{dm}/apikeys",
        data={"name": "team", "fixed_args": "", "whitelist": "", "expires": ""},
        headers=HX,
    )
    html = made.get_data(as_text=True)
    assert "<td>team</td>" in html and "Copy: Sales" in html
    assert 'value="team"' not in html  # the form starts again empty
    key_uuid = re.search(r"/apikeys/([0-9a-f-]{36})/delete", html).group(1)  # type: ignore[union-attr]
    gone = strata.client.post(f"/datamodules/apikeys/{key_uuid}/delete", headers=HX)
    assert "<td>team</td>" not in gone.get_data(as_text=True)
    assert "Key &#39;team&#39; deleted." in _flash(gone.get_data(as_text=True))


def test_build_now_answers_with_what_the_build_changed(strata: Strata) -> None:
    dm = strata.new_datamodule()
    resp = strata.client.post(f"/datamodules/{dm}/build", headers=HX)  # inline: done
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200 and "Location" not in resp.headers
    assert _oob_ids(html) == [
        "dm-status",
        "dm-problems",
        "dm-actions",
        "dm-jobs",
        "dm-versions",
        "dm-reports",
        "dm-files",
        "flash-messages",
    ]
    assert "Build finished." in _flash(html) and "Status: <strong>ready</strong>" in html


def test_a_queued_build_starts_the_status_poll(strata: Strata) -> None:
    strata.app.config["WORKER_INLINE"] = False
    dm = strata.new_datamodule()
    html = strata.client.post(f"/datamodules/{dm}/build", headers=HX).get_data(as_text=True)
    assert _oob_ids(html) == ["dm-status", "dm-jobs", "flash-messages"]
    assert 'hx-trigger="every 2s"' in _section(html, "dm-status")
    assert "Build queued; the worker will run it." in _flash(html)


def test_nothing_to_build_is_said_in_the_actions(strata: Strata) -> None:
    dm = strata.new_datamodule(script="-- nothing yet")
    html = strata.client.post(f"/datamodules/{dm}/build", headers=HX).get_data(as_text=True)
    assert _oob_ids(html) == ["dm-actions", "flash-messages"]
    assert '<div class="error-box section-error">' in _section(html, "dm-actions")


def _schedule(strata: Strata, url: str, **extra: str) -> str:
    data = {
        "name": "nightly",
        "kind": "daily",
        "times": "02:00",
        "timezone": "UTC",
        "enabled_present": "1",
        "enabled": "1",
        **extra,
    }
    assert strata.client.post(url, data=data).status_code == 302
    page = strata.client.get(url.split("/schedules/new")[0] + "/edit").get_data(as_text=True)
    found = re.search(r"/schedules/([0-9a-f-]{36})/toggle", page)
    assert found is not None
    return found.group(1)


def test_a_rebuild_schedule_is_toggled_and_deleted_in_place(strata: Strata) -> None:
    dm = strata.new_datamodule()
    schedule = _schedule(strata, f"/datamodules/{dm}/schedules/new")
    off = strata.client.post(f"/datamodules/schedules/{schedule}/toggle", headers=HX)
    html = off.get_data(as_text=True)
    assert _oob_ids(html) == ["dm-schedules", "flash-messages"]
    assert "<small>disabled</small>" in html and "Schedule &#39;nightly&#39; disabled." in html
    gone = strata.client.post(f"/datamodules/schedules/{schedule}/delete", headers=HX)
    assert "No schedules: this datamodule is rebuilt only on demand" in gone.get_data(as_text=True)


def test_a_report_schedule_is_toggled_in_the_report_forms_section(strata: Strata) -> None:
    dm = strata.new_datamodule()
    strata.build(dm)
    rpt = strata.new_report(dm)
    schedule = _schedule(
        strata, f"/datamodules/reports/{rpt}/schedules/new", recipients="ops@example.com"
    )
    html = strata.client.post(f"/datamodules/schedules/{schedule}/toggle", headers=HX).get_data(
        as_text=True
    )
    assert _oob_ids(html) == ["report-schedules", "flash-messages"]
    assert "<code>ops@example.com</code>" in html and "<small>disabled</small>" in html
    page = strata.client.get(f"/datamodules/reports/{rpt}/edit").get_data(as_text=True)
    assert '<div id="report-schedules">' in page
    assert 'hx-confirm="Delete schedule nightly?"' in page


def _main_form(strata: Strata, dm: str) -> dict:
    """The main form's fields as the page has them (what a browser would post)."""
    with strata.app.app_context():
        from strata.models.datamodule import Datamodule

        found = Datamodule.get_by_uuid(dm)
        assert found is not None
    return {
        "path": found.path,
        "description": "",
        "tags_present": "1",
        "tags": "",
        "ttl_seconds": "",
        "retention_kind": "count",
        "retention_count": "5",
        "retention_age_seconds": "",
        "build_queue": "default",
        "build_script": found.build_script,
    }


def test_the_main_form_saves_in_place(strata: Strata) -> None:
    dm = strata.new_datamodule()
    strata.build(dm)
    form = _main_form(strata, dm) | {
        "path": "test/renamed",
        "build_script": "CREATE TABLE t AS SELECT 2 AS x",
    }
    resp = strata.client.post(f"/datamodules/{dm}/edit", data=form, headers=HX)
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200 and "Location" not in resp.headers
    assert _oob_ids(html) == [
        "dm-title",
        "dm-status",
        "dm-problems",
        "dm-form-error",
        "dm-actions",
        "flash-messages",
    ]
    assert '<h1 id="dm-title" hx-swap-oob="true">test/renamed</h1>' in html
    assert "<strong>stale</strong>" in _section(html, "dm-status")  # the script changed
    assert "Its build script changed" in _flash(html)
    assert json.loads(resp.headers["HX-Trigger"]) == {
        "form-saved": {"title": "test/renamed — Strata"}
    }


def test_a_refused_main_form_answers_with_the_reason_only(strata: Strata) -> None:
    dm = strata.new_datamodule()
    form = _main_form(strata, dm) | {"path": "bad path!"}
    resp = strata.client.post(f"/datamodules/{dm}/edit", data=form, headers=HX)
    html = resp.get_data(as_text=True)
    assert _oob_ids(html) == ["dm-form-error", "flash-messages"]  # the form is not swapped
    assert '<div class="error-box datamodule-error">Not saved: ' in html
    assert "HX-Trigger" not in resp.headers
    page = strata.client.get(f"/datamodules/{dm}/edit").get_data(as_text=True)
    form_html = page.split("data-unsaved-warning", 1)[1].split("</form>", 1)[0]
    assert '<div id="dm-form-error">' in form_html  # beside Save, inside the form
    assert 'hx-swap="none"' in page.split("data-unsaved-warning", 1)[1].split(">", 1)[0]


def _report_form(name: str, body: str, **extra: str) -> dict:
    return {"name": name, "description": "", "body_sql": body, **extra}


def test_the_report_form_saves_in_place(strata: Strata) -> None:
    dm = strata.new_datamodule()
    strata.build(dm)
    rpt = strata.new_report(dm)
    page = strata.client.get(f"/datamodules/reports/{rpt}/edit").get_data(as_text=True)
    assert f'hx-post="/datamodules/reports/{rpt}/edit" hx-swap="none"' in page
    form_html = page.split("data-unsaved-warning", 1)[1].split("</form>", 1)[0]
    assert '<div id="report-error">' in form_html  # beside Save
    resp = strata.client.post(
        f"/datamodules/reports/{rpt}/edit",
        data=_report_form("Renamed", "SELECT region FROM sales"),
        headers=HX,
    )
    html = resp.get_data(as_text=True)
    assert _oob_ids(html) == ["report-title", "report-problem", "report-error", "flash-messages"]
    assert '<h1 id="report-title" hx-swap-oob="true">Renamed</h1>' in html
    assert "Report saved." in _flash(html)
    assert json.loads(resp.headers["HX-Trigger"]) == {"form-saved": {"title": "Renamed — Strata"}}


def test_a_refused_report_form_answers_with_the_reason_only(strata: Strata) -> None:
    dm = strata.new_datamodule()
    strata.build(dm)
    rpt = strata.new_report(dm)
    resp = strata.client.post(
        f"/datamodules/reports/{rpt}/edit",
        data=_report_form("Sales", "SELECT * FROM no_such_table"),
        headers=HX,
    )
    html = resp.get_data(as_text=True)
    assert _oob_ids(html) == ["report-error"] and "no_such_table" in html
    assert "HX-Trigger" not in resp.headers


def test_save_and_run_over_htmx_opens_the_run_or_the_report(strata: Strata) -> None:
    dm = strata.new_datamodule()
    strata.build(dm)
    rpt = strata.new_report(dm)
    ran = strata.client.post(
        f"/datamodules/reports/{rpt}/edit",
        data=_report_form("Sales", "SELECT * FROM sales", then="run"),
        headers=HX,
    )
    assert ran.status_code == 200 and ran.headers["HX-Redirect"].startswith("/runs/")
    asks = strata.client.post(
        f"/datamodules/reports/{rpt}/edit",
        data=_report_form("Sales", "SELECT * FROM sales WHERE region = $region", then="run")
        | {
            "arg_name": ["region"],
            "arg_type": ["text"],
            "arg_widget": ["input"],
            "arg_required": ["yes"],
            "arg_default": [""],
            "arg_constraint": [""],
            "arg_description": [""],
        },
        headers=HX,
    )
    assert asks.headers["HX-Redirect"] == f"/r/{rpt}.html"
