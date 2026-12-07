"""The admin SQL console runs one read-only statement at a time, and exports its
result as an Excel workbook (2026-12-07, as the other apps' consoles do)."""

import io
import re

from openpyxl import load_workbook

from tests.conftest import Strata, as_user


def _run(strata: Strata, query: str) -> str:
    resp = strata.client.post("/admin/sql", data={"query": query})
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def _api_key_count(strata: Strata) -> int:
    with strata.app.app_context():
        from strata.db import get_db

        row = get_db().execute("SELECT count(*) FROM api_key").fetchone()
        return int(row[0]) if row else 0


def test_select_runs(strata: Strata) -> None:
    body = _run(strata, "SELECT 40 + 2 AS answer")
    assert "answer" in body and "42" in body


def test_a_second_statement_is_refused_not_run(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule()
    strata.new_api_key(dm_uuid)
    keys = _api_key_count(strata)  # its Excel link and that key
    body = _run(strata, "SELECT 1; DELETE FROM api_key")
    assert "one statement at a time" in body
    assert _api_key_count(strata) == keys == 2


def test_writes_are_refused_by_the_connection(strata: Strata) -> None:
    # The first-word check lets PRAGMA through; the read-only connection must
    # still refuse a PRAGMA that writes.
    _run(strata, "PRAGMA user_version = 7")
    with strata.app.app_context():
        from strata.db import get_db

        row = get_db().execute("PRAGMA user_version").fetchone()
    assert row is not None and row[0] == 0


def test_attach_is_refused(strata: Strata) -> None:
    """The first-word check already refuses ATTACH; the connection refuses it too."""
    import apsw
    import pytest

    from strata.blueprints.admin import _run_readonly

    db_path = strata.app.config["DATABASE_PATH"]
    with strata.app.app_context(), pytest.raises(apsw.AuthError):
        _run_readonly(f"ATTACH '{db_path}' AS x")


def test_non_admin_cannot_use_the_console(strata: Strata) -> None:
    resp = strata.client.post(
        "/admin/sql", data={"query": "SELECT 1"}, headers={"X-User": "viewer"}
    )
    assert resp.status_code == 302


def test_export_xlsx_gives_the_result_as_a_workbook(strata: Strata) -> None:
    page = strata.client.get("/admin/sql").get_data(as_text=True)
    assert 'formaction="/admin/sql/export"' in page and "Export XLSX" in page
    strata.new_datamodule()
    resp = strata.client.post(
        "/admin/sql/export", data={"query": "SELECT path, build_status FROM datamodule"}
    )
    assert resp.status_code == 200
    assert resp.headers["Content-Disposition"] == 'attachment; filename="query.xlsx"'
    sheet = load_workbook(io.BytesIO(resp.data)).active
    assert sheet is not None
    assert [[c.value for c in row] for row in sheet.iter_rows()] == [
        ["path", "build_status"],
        ["test/sales", "never"],
    ]


def test_export_of_a_refused_or_empty_statement_stays_on_the_console(strata: Strata) -> None:
    refused = strata.client.post("/admin/sql/export", data={"query": "DELETE FROM report"})
    assert refused.status_code == 200
    assert "Only SELECT, PRAGMA, and EXPLAIN queries are allowed." in refused.get_data(as_text=True)
    nothing = strata.client.post("/admin/sql/export", data={"query": "PRAGMA cache_size = 100"})
    assert "That statement returned no result set to export." in nothing.get_data(as_text=True)


def test_export_is_for_admins_only(strata: Strata) -> None:
    resp = strata.client.post(
        "/admin/sql/export", data={"query": "SELECT 1"}, headers=as_user("someone")
    )
    assert resp.status_code == 302 and resp.headers["Location"] == "/"  # admin_required
    assert "Content-Disposition" not in resp.headers


def test_execute_swaps_the_result_in_place_and_shows_at_most_1000_rows(strata: Strata) -> None:
    # S10j: over HTMX the answer is the result only (the editor stays as it is).
    page = strata.client.get("/admin/sql").get_data(as_text=True)
    assert 'hx-post="/admin/sql" hx-target="#sql-results" hx-swap="outerHTML">Execute' in page
    many = "SELECT 1 AS n FROM sqlite_master a, sqlite_master b"
    resp = strata.client.post("/admin/sql", data={"query": many}, headers={"HX-Request": "true"})
    html = resp.get_data(as_text=True)
    assert '<div id="sql-results">' in html
    assert "<textarea" not in html and "<html" not in html
    assert html.count("<tr>") == 1 + 1000  # the heading row and the first 1,000
    total = re.search(r"([\d,]+) rows returned\. The first 1,000 are shown", html)
    assert total is not None and int(total.group(1).replace(",", "")) > 1000
    assert "<strong>Export XLSX</strong> downloads them all." in html
