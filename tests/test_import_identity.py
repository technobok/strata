"""Import identity (user decision 18, 2026-11-27): a definition file's ``uuid`` says
which datamodule it is, whatever its path. Matched by uuid first, then by path; the
file's path wins (the datamodule moves); export writes the uuids. Reports are still
matched by name; a report's uuid is used when it is made."""

import pytest

from tests.conftest import Strata
from tests.test_definitions import _import

U1 = "6f1d3c1e-58a4-5e3b-9a43-2b8c0e1f7a10"
U2 = "0f8fad5b-d9cb-469f-a165-70867728950e"
R1 = "1b4e28ba-2fa1-11d2-883f-0016d3cca427"


def _file(path: str, uuid: str | None = None, report_uuid: str | None = None) -> str:
    text = f'path = "{path}"\n'
    if uuid:
        text += f'uuid = "{uuid}"\n'
    text += 'script = "CREATE TABLE t AS SELECT 1 AS x"\n[[report]]\nname = "All"\n'
    if report_uuid:
        text += f'uuid = "{report_uuid}"\n'
    return text + 'body = "SELECT * FROM t"\n'


def _dm(strata: Strata, path: str):
    with strata.app.app_context():
        from strata.models.datamodule import Datamodule

        return Datamodule.get_by_path(path)


def _report(strata: Strata, path: str):
    with strata.app.app_context():
        from strata.models.report import Report

        [report] = Report.get_for_datamodule(_dm(strata, path).id)
        return report


@pytest.mark.parametrize(
    "bad", ["6F1D3C1E-58A4-5E3B-9A43-2B8C0E1F7A10", "{" + U1 + "}", U1.replace("-", ""), "x"]
)
def test_a_uuid_must_be_written_as_strata_shows_it(strata: Strata, bad: str) -> None:
    from strata.services import definitions

    with pytest.raises(definitions.DefinitionError, match="'uuid' must be a uuid in lowercase"):
        definitions.parse(_file("test/a", bad))


def test_an_unknown_uuid_at_a_new_path_makes_the_datamodule_with_it(strata: Strata) -> None:
    (made,) = _import(strata, _file("test/a", U1, report_uuid=R1))
    assert (made.action, made.datamodule_uuid) == ("create", U1)
    assert _report(strata, "test/a").uuid == R1


def test_the_files_path_wins_and_moves_the_datamodule(strata: Strata) -> None:
    _import(strata, _file("test/old", U1, report_uuid=R1))
    strata.build(U1)
    assert strata.client.get(f"/r/{R1}.csv").status_code == 200
    would = _import(strata, _file("test/new", U1, report_uuid=R1), dry_run=True)
    assert [(o.action, o.changes) for o in would] == [("update", ["moves test/old → test/new"])]
    assert _dm(strata, "test/old") is not None  # a dry run moves nothing
    (moved,) = _import(strata, _file("test/new", U1, report_uuid=R1))
    assert (moved.action, moved.changes) == ("update", ["moves test/old → test/new"])
    assert _dm(strata, "test/old") is None and _dm(strata, "test/new").uuid == U1
    # Storage is by uuid: the data and the report's links are where they were.
    assert strata.client.get(f"/r/{R1}.csv").status_code == 200
    (again,) = _import(strata, _file("test/new", U1, report_uuid=R1))
    assert (again.action, again.changes, again.notes) == ("unchanged", [], [])


def test_a_move_is_refused_onto_a_taken_or_bad_path(strata: Strata) -> None:
    _import(strata, _file("test/old", U1))
    strata.new_datamodule("test/taken")
    (taken,) = _import(strata, _file("Test/Taken", U1))
    assert taken.refused == (
        "Cannot move test/old to Test/Taken: A datamodule with path 'test/taken' already "
        "exists (paths are the same ignoring case)."
    )
    (bad,) = _import(strata, _file("test/no good", U1))
    assert bad.refused is not None and bad.refused.startswith(
        "Cannot move test/old to test/no good: Path: no spaces"
    )
    assert _dm(strata, "test/old").uuid == U1


def test_an_unknown_uuid_at_an_existing_path_updates_that_one(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule("test/a")
    (out,) = _import(strata, _file("test/a", U2))
    assert out.action == "update" and out.datamodule_uuid == dm_uuid
    assert out.notes == [f"file uuid ignored: test/a exists with uuid {dm_uuid}"]
    assert _dm(strata, "test/a").uuid == dm_uuid


def test_a_report_keeps_its_uuid_and_the_files_is_noted(strata: Strata) -> None:
    _import(strata, _file("test/a", U1))
    first = _report(strata, "test/a").uuid
    (out,) = _import(strata, _file("test/a", U1, report_uuid=R1))
    assert out.notes == [f"report 'All': file uuid ignored ({first} is report 'All')"]
    assert _report(strata, "test/a").uuid == first
    # A uuid another report has is not taken from it.
    (other,) = _import(strata, _file("test/b", report_uuid=first))
    assert other.action == "create"
    assert other.notes == [f"report 'All': file uuid ignored ({first} is report 'All')"]
    assert _report(strata, "test/b").uuid != first


def test_two_files_with_one_uuid_refuse_the_second(strata: Strata) -> None:
    first, second = _import(strata, _file("test/a", U1), _file("test/b", U1))
    assert first.action == "create"
    assert second.refused is not None and second.refused.startswith("its uuid is also in")
    assert _dm(strata, "test/b") is None


def test_a_dry_run_follows_a_parent_moved_earlier_in_it(strata: Strata) -> None:
    _import(strata, _file("ref/old", U1))
    child = (
        'path = "test/child"\nscript = "CREATE TABLE c AS SELECT * FROM p.t"\n'
        '[dependencies]\np = "ref/new"\n'
    )
    parent, kid = _import(strata, _file("ref/new", U1), child, dry_run=True)
    assert parent.changes == ["moves ref/old → ref/new"]
    assert kid.refused is None and "made or moved by an earlier file" in kid.notes[0]
