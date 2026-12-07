"""The Datamodules page (user decisions 13, 14, 16, 19, 2026-11-27): full-text search
(FTS5 trigram, kept fresh by triggers), tag and folder filters swapped over HTMX,
bulk delete through a confirmation page, and the datamodule page's Files line."""

import re
from pathlib import Path

import apsw
import pytest

from tests.conftest import Strata, as_user
from tests.test_delete import CHILD_SCRIPT, _dm

HX = {"HX-Request": "true"}
ALICE = as_user("alice", "strata-writers")


def _listed(strata: Strata, query: str = "", headers: dict | None = None) -> list[str]:
    page = strata.client.get(f"/datamodules/?{query}", headers=headers or {}).get_data(as_text=True)
    return re.findall(r'name="uuid" value="[^"]+" aria-label="Select ([^"]+)"', page)


def test_search_finds_text_in_the_script_and_a_reports_sql(strata: Strata) -> None:
    a = strata.new_datamodule("checks/baditemadm", script="CREATE TABLE t AS SELECT 1 AS Item")
    strata.new_datamodule("checks/other", script="CREATE TABLE t AS SELECT 2 AS x")
    strata.new_report(a, name="Plain", body="SELECT * FROM t")
    b = strata.new_datamodule("ref/companies", script="CREATE TABLE c AS SELECT 1 AS z")
    strata.new_report(b, name="Firms", body="SELECT z AS xsyscompany FROM c")
    assert _listed(strata, "q=ITEM") == ["checks/baditemadm"]  # substring, any case
    assert _listed(strata, "q=syscomp") == ["ref/companies"]  # in a report's SQL
    page = strata.client.get("/datamodules/?q=syscomp").get_data(as_text=True)
    assert "a report: " in page and "<mark>syscomp</mark>" in page
    assert _listed(strata, "q=checks+other") == ["checks/other"]  # every word


def test_a_snippet_is_escaped(strata: Strata) -> None:
    strata.new_datamodule("test/x", script="CREATE TABLE t AS SELECT '<b>bold</b>' AS needle")
    page = strata.client.get("/datamodules/?q=needle").get_data(as_text=True)
    assert "&lt;b&gt;bold&lt;/b&gt;" in page and "<b>bold</b>" not in page


def test_fewer_than_three_characters_searches_nothing(strata: Strata) -> None:
    strata.new_datamodule("test/a")
    strata.new_datamodule("test/b")
    page = strata.client.get("/datamodules/?q=ab").get_data(as_text=True)
    assert "Type at least 3 characters to search." in page
    assert _listed(strata, "q=ab") == ["test/a", "test/b"]


def test_the_index_follows_every_change(strata: Strata) -> None:
    from strata.services import definitions

    dm_uuid = strata.new_datamodule("test/a", script="CREATE TABLE t AS SELECT 1 AS first")
    assert _listed(strata, "q=first") == ["test/a"]
    strata.set_script(dm_uuid, "CREATE TABLE t AS SELECT 1 AS second")
    assert _listed(strata, "q=first") == [] and _listed(strata, "q=second") == ["test/a"]
    strata.client.post(
        f"/datamodules/{dm_uuid}/edit",
        data={"path": "test/renamed", "build_script": "x", "description": "quarterly"},
    )
    assert _listed(strata, "q=renamed") == ["test/renamed"]
    assert _listed(strata, "q=quarterly") == ["test/renamed"]
    rpt = strata.new_report(dm_uuid, name="Margins", body="SELECT 1 AS gross")
    assert _listed(strata, "q=margins") == ["test/renamed"]
    strata.client.post(
        f"/datamodules/reports/{rpt}/edit", data={"name": "Margins", "body_sql": "SELECT 1 AS net"}
    )
    assert _listed(strata, "q=gross") == [] and _listed(strata, "q=net") == ["test/renamed"]
    strata.client.post(f"/datamodules/reports/{rpt}/delete")
    assert _listed(strata, "q=margins") == []
    with strata.app.app_context():
        from strata.models.tag import Tag
        from strata.services import authoring

        dm_id = strata.datamodule(dm_uuid).id
        Tag.set_for_datamodule(dm_id, authoring.tag_ids(["navision"], create=True))
        assert _listed(strata, "q=navision") == ["test/renamed"]
        tag = Tag.get_by_name("navision")
        assert tag is not None
        tag.update(name="nav-db")
        assert _listed(strata, "q=nav-db") == ["test/renamed"]
        tag.delete()
        assert _listed(strata, "q=nav-db") == []
        definitions.import_definitions(
            [definitions.parse('path = "test/imported"\ndescription = "from a file"\n')],
            "tester",
        )
    assert _listed(strata, "q=from+a+file") == ["test/imported"]
    strata.client.post(f"/datamodules/{dm_uuid}/delete")
    with strata.app.app_context():
        from strata.db import get_db

        rows = get_db().execute("SELECT rowid FROM datamodule_search").fetchall()
    assert rows == [(_dm(strata, "test/imported").id,)]


def test_reindex_rebuilds_it(strata: Strata) -> None:
    from click.testing import CliRunner

    from strata.cli import main

    strata.new_datamodule("test/a")
    with strata.app.app_context():
        from strata.db import transaction

        with transaction() as cur:
            cur.execute("DELETE FROM datamodule_search")
    assert _listed(strata, "q=test") == []
    out = CliRunner().invoke(main, ["reindex"])
    assert out.exit_code == 0 and "reindex: 1 datamodule(s) indexed" in out.output
    assert _listed(strata, "q=test") == ["test/a"]


def test_migration_0017_indexes_what_is_already_there(tmp_path: Path) -> None:
    from strata import db

    path = str(tmp_path / "old.sqlite3")
    conn = apsw.Connection(path)
    conn.execute("PRAGMA foreign_keys = ON;")
    real = db._migration_files
    try:
        db._migration_files = lambda: [(v, p) for v, p in real() if v < 17]  # type: ignore[assignment]
        db.apply_migrations(conn)
    finally:
        db._migration_files = real  # type: ignore[assignment]
    conn.execute(
        "INSERT INTO datamodule (id, uuid, path, build_script, build_status, created_by, "
        "modified_by, created_at, modified_at) "
        "VALUES (7, 'u', 'old/one', 'SELECT 42 AS answer', 'never', 'a', 'a', 'x', 'x')"
    )
    db.apply_migrations(conn)
    found = conn.execute(
        "SELECT rowid FROM datamodule_search WHERE datamodule_search MATCH '\"answer\"'"
    ).fetchall()
    assert found == [(7,)]
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'datamodule_fts'").fetchall()
    conn.close()


def test_folders_and_tag_filter_the_list(strata: Strata) -> None:
    strata.new_datamodule("checks/a")
    strata.new_datamodule("checks/deep/b")
    strata.new_datamodule("Checksum/c")
    strata.new_datamodule("ref/companies")
    assert _listed(strata, "prefix=checks/") == ["checks/a", "checks/deep/b"]
    assert _listed(strata, "prefix=checks/deep/") == ["checks/deep/b"]
    page = strata.client.get("/datamodules/").get_data(as_text=True)
    assert '<a class="folder" href="/datamodules/?prefix=checks/deep/"' in page  # each part
    assert 'title="Only checks/"' in page


def test_an_htmx_request_gets_the_list_only(strata: Strata) -> None:
    strata.new_datamodule("test/a")
    resp = strata.client.get("/datamodules/?q=test", headers=HX)
    html = resp.get_data(as_text=True)
    assert "<html" not in html and 'aria-label="Select test/a"' in html
    page = strata.client.get("/datamodules/?q=test").get_data(as_text=True)
    assert (
        "hx-trigger=\"input changed delay:500ms from:find input[name='q'], change, search, submit\""
        in page
    )
    assert 'value="test"' in page


def _bulk(strata: Strata, *paths: str, confirm: bool = False, headers: dict | None = None):
    data: dict = {"uuid": [_dm(strata, p).uuid for p in paths]}
    if confirm:
        data["confirm"] = "1"
    return strata.client.post("/datamodules/delete", data=data, headers=headers or {})


def test_bulk_delete_shows_what_goes_then_deletes(strata: Strata) -> None:
    parent = strata.new_datamodule("test/parent")
    strata.build(parent)
    strata.new_report(parent)
    child = strata.new_datamodule("test/child", script=CHILD_SCRIPT)
    strata.add_dependency(child, parent, "parent")
    page = _bulk(strata, "test/parent", "test/child")
    html = page.get_data(as_text=True)
    assert page.status_code == 200 and "<h1>Delete 2 datamodules</h1>" in html
    assert "1 report, 0 schedules, 0 saved runs" in html
    from strata.models.api_key import EXCEL_LINK_NAME

    assert f"test/child: {EXCEL_LINK_NAME}, test/parent: {EXCEL_LINK_NAME}" in html
    assert _dm(strata, "test/parent") is not None  # nothing yet
    done = _bulk(strata, "test/parent", "test/child", confirm=True)
    assert done.status_code == 302
    assert ("success", "Deleted 2 datamodule(s): test/child, test/parent.") in strata.flashes()
    assert _dm(strata, "test/parent") is None and _dm(strata, "test/child") is None


def test_bulk_delete_is_refused_with_the_reasons(strata: Strata) -> None:
    parent = strata.new_datamodule("test/parent")
    strata.build(parent)
    child = strata.new_datamodule("test/child", script=CHILD_SCRIPT)
    strata.add_dependency(child, parent, "parent")
    strata.new_datamodule("test/alone")
    page = _bulk(strata, "test/parent", "test/alone").get_data(as_text=True)
    assert "test/child uses test/parent as parent" in page
    assert ">Delete 2</button>" not in page  # no confirm button while refused
    refused = _bulk(strata, "test/parent", "test/alone", confirm=True)
    assert refused.status_code == 409
    assert _dm(strata, "test/alone") is not None and _dm(strata, "test/parent") is not None


def test_bulk_delete_needs_every_one_owned(strata: Strata) -> None:
    mine = strata.new_datamodule("test/mine")
    strata.set_access(mine, owners="alice", viewers="*")
    theirs = strata.new_datamodule("test/theirs")
    strata.set_access(theirs, owners="bob", viewers="*")
    resp = _bulk(strata, "test/mine", "test/theirs", confirm=True, headers=ALICE)
    assert resp.status_code == 403
    assert "test/theirs" in resp.get_data(as_text=True)
    assert _dm(strata, "test/mine") is not None
    ok = _bulk(strata, "test/mine", confirm=True, headers=ALICE)
    assert ok.status_code == 302 and _dm(strata, "test/mine") is None


def test_bulk_delete_with_nothing_ticked(strata: Strata) -> None:
    resp = strata.client.post("/datamodules/delete", data={})
    assert resp.status_code == 302
    assert ("error", "Tick the datamodules to delete first.") in strata.flashes()


def test_the_single_delete_shows_what_goes_first(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule()
    page = strata.client.get(f"/datamodules/{dm_uuid}/edit").get_data(as_text=True)
    assert f'href="/datamodules/{dm_uuid}/delete" role="button"' in page
    confirm = strata.client.get(f"/datamodules/{dm_uuid}/delete").get_data(as_text=True)
    assert "<h1>Delete test/sales</h1>" in confirm
    assert f'action="/datamodules/{dm_uuid}/delete"' in confirm
    assert _dm(strata, "test/sales") is not None


@pytest.mark.parametrize("admin", [True, False])
def test_the_files_line(strata: Strata, tmp_path: Path, admin: bool) -> None:
    dm_uuid = strata.new_datamodule()
    strata.build(dm_uuid)
    strata.upload_source(dm_uuid, "a.csv", b"x\n1\n")
    strata.set_access(dm_uuid, owners="alice", viewers="*")
    headers = {} if admin else ALICE
    page = strata.client.get(f"/datamodules/{dm_uuid}/edit", headers=headers).get_data(as_text=True)
    line = page[page.index('class="files-line') :]
    line = " ".join(line[: line.index("</table>")].split())
    assert f"<code>{dm_uuid[:2]}/{dm_uuid}/</code>" in line
    assert "<th><code>versions/</code></th><td>1 file (" in line
    assert "<th><code>sources/</code></th><td>1 file (" in line
    assert "<th><code>runs/</code></th><td>0 files</td>" in line
    assert (str(tmp_path / "data") in line) is admin
