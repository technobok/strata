"""Deleting datamodules and reports (services/delete_service.py): one path for the
Delete button and ``strata-admin delete``. A delete removes everything of what it
deletes at once (rows, files, read-audit rows) after writing its definition file to
``DATA_ROOT/_deleted/``; it is refused, with nothing deleted, while a datamodule
left out depends on one deleted or one is building."""

import re
from pathlib import Path
from typing import Any

import apsw
import pytest
from click.testing import CliRunner

from tests.conftest import Strata
from tests.test_checks import _run_now

CHILD_SCRIPT = "CREATE TABLE copy AS SELECT * FROM parent.sales"


def _dm(strata: Strata, path: str) -> Any:
    with strata.app.app_context():
        from strata.models.datamodule import Datamodule

        return Datamodule.get_by_path(path)


def _family(strata: Strata) -> tuple[str, str]:
    """test/parent (built) and test/child, which uses it as ``parent``."""
    parent = strata.new_datamodule("test/parent")
    strata.build(parent)
    child = strata.new_datamodule("test/child", script=CHILD_SCRIPT)
    strata.add_dependency(child, parent, "parent")
    strata.build(child)
    return parent, child


def _delete(strata: Strata, *paths: str, dry_run: bool = False) -> Any:
    from strata.services import delete_service

    with strata.app.app_context():
        dms = [_dm(strata, p) for p in paths]
        return delete_service.delete_datamodules(dms, "tester", dry_run=dry_run)


def _data_dir(strata: Strata, dm_uuid: str) -> Path:
    with strata.app.app_context():
        from strata.services import datamodule_service

        return datamodule_service.dm_dir(dm_uuid)


def _reads_of(strata: Strata, column: str, value: int) -> int:
    with strata.app.app_context():
        from strata.db import get_db

        row = get_db().execute(f"SELECT COUNT(*) FROM read_log WHERE {column} = ?", (value,))
        return int(row.fetchone()[0])


def test_a_dependant_left_out_refuses_the_delete_and_is_named(strata: Strata) -> None:
    parent, _child = _family(strata)
    resp = strata.client.post(f"/datamodules/{parent}/delete")
    assert resp.status_code == 409
    page = resp.get_data(as_text=True)
    assert 'class="error-box delete-refused"' in page
    assert "test/child uses test/parent as parent" in page
    assert _dm(strata, "test/parent") is not None
    assert _data_dir(strata, parent).exists()


def test_nothing_is_written_or_deleted_when_refused(strata: Strata, tmp_path: Path) -> None:
    _family(strata)
    result = _delete(strata, "test/parent")
    assert result.refused == ["test/child uses test/parent as parent"]
    assert result.deleted == [] and result.backup_dir is None
    assert not (tmp_path / "data" / "_deleted").exists()


def test_a_parent_and_its_child_go_together(strata: Strata, tmp_path: Path) -> None:
    parent, child = _family(strata)
    result = _delete(strata, "test/parent", "test/child")
    assert result.deleted == ["test/child", "test/parent"]  # children first
    assert _dm(strata, "test/parent") is None and _dm(strata, "test/child") is None
    assert not _data_dir(strata, parent).exists()
    assert not _data_dir(strata, child).exists()
    # Each definition file was kept first, and imports back.
    backup = result.backup_dir
    assert backup is not None and backup.parent == tmp_path / "data" / "_deleted"
    assert re.fullmatch(r"\d{8}T\d{6}Z", backup.name)
    assert sorted(p.relative_to(backup).as_posix() for p in backup.rglob("*.toml")) == [
        "test/child.toml",
        "test/parent.toml",
    ]
    from strata.services import definitions

    with strata.app.app_context():
        defs, unreadable = definitions.read_files([backup])
        outcomes = definitions.import_definitions(defs, "tester")
    assert unreadable == [] and [o.action for o in outcomes] == ["create", "create"]


def test_the_delete_button_removes_everything(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule()
    strata.build(dm_uuid)
    rpt = strata.new_report(dm_uuid)
    _run_now(strata, rpt)
    folder = _data_dir(strata, dm_uuid)
    assert any((folder / "runs").iterdir())
    resp = strata.client.post(f"/datamodules/{dm_uuid}/delete")
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/datamodules/")
    assert ("success", "Datamodule 'test/sales' deleted.") in strata.flashes()
    assert not folder.exists()
    assert not folder.parent.exists()  # its fan-out folder was left empty
    with strata.app.app_context():
        from strata.db import get_db

        db = get_db()
        for table in ("report", "report_run", "api_key", "datamodule_version", "build_job"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table


def test_its_reads_go_and_a_new_datamodule_at_the_path_has_none(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule()
    strata.build(dm_uuid)
    rpt = strata.new_report(dm_uuid)
    assert strata.client.get(f"/r/{rpt}.html").status_code == 200
    old_id = strata.datamodule(dm_uuid).id
    assert _reads_of(strata, "datamodule_id", old_id) == 1
    strata.client.post(f"/datamodules/{dm_uuid}/delete")
    assert _reads_of(strata, "datamodule_id", old_id) == 0
    again = strata.new_datamodule()
    assert strata.datamodule(again).id == old_id  # ids are reused: why the reads must go
    page = strata.client.get(f"/datamodules/{again}/reads").get_data(as_text=True)
    assert "No reads" in page


def test_a_report_delete_removes_its_reads_and_a_key_delete_keeps_them(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule()
    strata.build(dm_uuid)
    kept = strata.new_report(dm_uuid, name="Kept")
    gone = strata.new_report(dm_uuid, name="Gone")
    token = strata.new_api_key(dm_uuid, name="soon deleted")
    for rpt in (kept, gone):
        strata.client.get(f"/r/{rpt}.csv?key={token}", headers={"X-Anon": "1"})
    with strata.app.app_context():
        from strata.models.api_key import ApiKey
        from strata.models.report import Report

        gone_id = Report.get_by_uuid(gone).id  # type: ignore[union-attr]
        kept_id = Report.get_by_uuid(kept).id  # type: ignore[union-attr]
        key = next(
            k
            for k in ApiKey.get_for_datamodule(strata.datamodule(dm_uuid).id)
            if k.name == "soon deleted"
        )
    strata.client.post(f"/datamodules/reports/{gone}/delete")
    assert _reads_of(strata, "report_id", gone_id) == 0
    strata.client.post(f"/datamodules/apikeys/{key.uuid}/delete")
    assert _reads_of(strata, "report_id", kept_id) == 1  # the datamodule still exists


@pytest.mark.parametrize("busy", ["lease", "running job"])
def test_a_datamodule_that_is_building_is_not_deleted(strata: Strata, busy: str) -> None:
    dm_uuid = strata.new_datamodule()
    strata.build(dm_uuid)
    dm = strata.datamodule(dm_uuid)
    with strata.app.app_context():
        from strata.db import transaction
        from strata.services.datamodule_service import BuildLease

        lease = None
        if busy == "lease":
            lease = BuildLease.try_acquire(dm.id)
            assert lease is not None
        else:
            with transaction() as cur:
                cur.execute(
                    "INSERT INTO build_job (datamodule_id, reason, force, status, requested_at, "
                    "run_after) VALUES (?, 'test', 1, 'running', '2026-11-27', '2026-11-27')",
                    (dm.id,),
                )
        try:
            resp = strata.client.post(f"/datamodules/{dm_uuid}/delete")
        finally:
            if lease is not None:
                lease.release()
    assert resp.status_code == 409
    assert "test/sales is building or saving a run" in resp.get_data(as_text=True)
    assert _dm(strata, "test/sales") is not None
    # Once it has finished, the delete goes ahead.
    if busy == "lease":
        assert strata.client.post(f"/datamodules/{dm_uuid}/delete").status_code == 302


def test_a_build_that_ends_after_its_datamodule_was_deleted_is_discarded(
    strata: Strata, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service refuses a delete while the lease is held; a row deleted some other
    way must still not crash the builder (it used to assert)."""
    from strata.services import datamodule_service

    dm_uuid = strata.new_datamodule()
    dm = strata.datamodule(dm_uuid)
    real = datamodule_service._require_something_built

    def deleted_meanwhile(conn: Any) -> None:
        real(conn)
        from strata.db import transaction

        with transaction() as cur:
            cur.execute("DELETE FROM datamodule WHERE id = ?", (dm.id,))

    monkeypatch.setattr(datamodule_service, "_require_something_built", deleted_meanwhile)
    with strata.app.app_context():
        with pytest.raises(datamodule_service.DatamoduleGone):
            datamodule_service.build_datamodule(dm, "manual:tester")
        # A builder that then waits for the lease is told, instead of waiting forever.
        with pytest.raises(datamodule_service.DatamoduleGone):
            datamodule_service.BuildLease.acquire_waiting(dm.id)
    versions = _data_dir(strata, dm_uuid) / "versions"
    assert not any(versions.glob("*.duckdb"))


def test_the_database_refuses_deleting_a_datamodule_others_depend_on(strata: Strata) -> None:
    _family(strata)
    parent = _dm(strata, "test/parent")
    with strata.app.app_context():
        from strata.db import transaction

        with pytest.raises(apsw.ConstraintError), transaction() as cur:
            cur.execute("DELETE FROM datamodule WHERE id = ?", (parent.id,))
    assert _dm(strata, "test/parent") is not None


def test_prune_removes_a_pruned_reports_run_files(strata: Strata) -> None:
    from strata.services import definitions

    dm_uuid = strata.new_datamodule()
    strata.build(dm_uuid)
    rpt = strata.new_report(dm_uuid, name="Old")
    _run_now(strata, rpt)
    runs = _data_dir(strata, dm_uuid) / "runs"
    [snapshot] = list(runs.iterdir())
    with strata.app.app_context():
        text = definitions.export_datamodule(strata.datamodule(dm_uuid))
    text = text[: text.index("[[report]]")] + "report = []\n"
    with strata.app.app_context():
        dry = definitions.import_definitions(
            [definitions.parse(text)], "tester", dry_run=True, prune=True
        )
        assert "report 'Old' removed" in dry[0].changes
        assert snapshot.exists()  # a dry run removes nothing
        [done] = definitions.import_definitions([definitions.parse(text)], "tester", prune=True)
    assert "report 'Old' removed" in done.changes
    assert not snapshot.exists()


def test_the_cli_lists_what_goes_and_refuses(strata: Strata) -> None:
    from strata.cli import main

    parent, _child = _family(strata)
    strata.new_report(parent)
    runner = CliRunner()
    refused = runner.invoke(main, ["delete", "--as", "tester", "test/parent"])
    assert refused.exit_code == 1, refused.output
    assert "REFUSED: test/child uses test/parent as parent" in refused.output
    assert "nothing was deleted" in refused.output

    dry = runner.invoke(main, ["delete", "--dry-run", "--as", "tester", "--only", "test/*"])
    assert dry.exit_code == 0, dry.output
    assert "would delete 2 datamodule(s):\n  test/child\n  test/parent\n" in dry.output
    assert "with 1 report(s), 0 schedule(s), 0 run(s)" in dry.output
    assert "key whose links stop working: test/parent: " in dry.output
    assert "dry run, nothing was deleted" in dry.output
    assert _dm(strata, "test/parent") is not None

    done = runner.invoke(main, ["delete", "--as", "tester", "--only", "test/*"])
    assert done.exit_code == 0, done.output
    assert "deleted 2 datamodule(s)" in done.output and "definition files kept in" in done.output
    assert _dm(strata, "test/parent") is None

    usage = runner.invoke(main, ["delete", "--as", "tester", "a", "--tag", "x"])
    assert usage.exit_code == 2 and "one way" in usage.output
    missing = runner.invoke(main, ["delete", "--as", "tester", "no/such"])
    assert missing.exit_code == 1 and "no datamodule no/such" in missing.output


def test_the_cli_deletes_by_tag(strata: Strata) -> None:
    from strata.cli import main

    tagged = strata.new_datamodule("test/tagged")
    strata.new_datamodule("test/other")
    with strata.app.app_context():
        from strata.models.tag import Tag
        from strata.services import authoring

        Tag.set_for_datamodule(
            strata.datamodule(tagged).id, authoring.tag_ids(["Testrunner"], create=True)
        )
    done = CliRunner().invoke(main, ["delete", "--as", "tester", "--tag", "testrunner"])
    assert done.exit_code == 0, done.output
    assert _dm(strata, "test/tagged") is None and _dm(strata, "test/other") is not None


def test_migration_0016_drops_reads_of_what_was_deleted_before(tmp_path: Path) -> None:
    from strata import db

    path = str(tmp_path / "old.sqlite3")
    conn = apsw.Connection(path)
    conn.execute("PRAGMA foreign_keys = ON;")
    real = db._migration_files
    try:
        db._migration_files = lambda: [(v, p) for v, p in real() if v < 16]  # type: ignore[assignment]
        db.apply_migrations(conn)
    finally:
        db._migration_files = real  # type: ignore[assignment]
    conn.execute(
        "INSERT INTO datamodule (id, uuid, path, build_status, created_by, modified_by, "
        "created_at, modified_at) VALUES (1, 'u1', 'kept', 'never', 'a', 'a', 'x', 'x')"
    )
    for dm_id, report_id in ((1, None), (2, None), (None, None), (1, 99)):
        conn.execute(
            "INSERT INTO read_log (at, kind, datamodule_id, report_id) VALUES ('x', 'page', ?, ?)",
            (dm_id, report_id),
        )
    db.apply_migrations(conn)
    left = conn.execute("SELECT datamodule_id, report_id FROM read_log ORDER BY id").fetchall()
    assert left == [(1, None), (None, None)]
    conn.close()


def test_a_build_starting_after_the_check_still_stops_the_delete(
    strata: Strata, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The refusals are checked again in the deleting transaction: a build that
    takes its lease after the first check (while the backup is written) wins."""
    from strata.services import delete_service
    from strata.services.datamodule_service import BuildLease

    dm_uuid = strata.new_datamodule()
    dm = strata.datamodule(dm_uuid)
    real = delete_service._write_backup
    leases: list[BuildLease] = []

    def build_starts_meanwhile(dms: list[Any]) -> Path:
        folder = real(dms)
        lease = BuildLease.try_acquire(dm.id)
        assert lease is not None
        leases.append(lease)
        return folder

    monkeypatch.setattr(delete_service, "_write_backup", build_starts_meanwhile)
    try:
        result = _delete(strata, "test/sales")
    finally:
        with strata.app.app_context():
            for lease in leases:
                lease.release()
    assert result.refused == [
        "test/sales is building or saving a run: delete it once that has finished"
    ]
    assert _dm(strata, "test/sales") is not None
    assert list((tmp_path / "data" / "_deleted").iterdir()) == []  # its backup was taken back
