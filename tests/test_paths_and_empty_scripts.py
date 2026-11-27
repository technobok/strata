"""Datamodule path rules (authoring.path_problem) and "nothing to build"
(script_template.is_empty_script): user decisions 17 and 20, 2026-11-27.

Paths: parts of letters, digits, ``_``, ``-`` and ``.`` separated by single ``/``,
unique ignoring case; a path saved before the rules keeps working and is listed.
An empty or comments-only script queues no build or run anywhere, fails nothing and
alerts nobody."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from tests.conftest import Strata
from tests.test_schedules import _due, _jobs, _tick

COMMENTS_ONLY = "-- switched off in webreports\n-- select 1\n/* nothing */\n"


@pytest.mark.parametrize(
    ("path", "problem"),
    [
        ("finance/monthly", None),
        ("checks/bad-item_adm.v2", None),
        ("A/b/C9", None),
        ("", "Path is required."),
        ("finance/my report", "no spaces"),
        ("/finance", "no '/' at the start or the end"),
        ("finance/", "no '/' at the start or the end"),
        ("finance//monthly", "one '/' between parts"),
        ("finance/../x", "no part may be '.' or '..'"),
        ("./x", "no part may be '.' or '..'"),
        ("finance/år", "'å' cannot be used"),
        ("a:b?c", "':' '?' cannot be used"),
    ],
)
def test_the_path_rules(path: str, problem: str | None) -> None:
    from strata.services import authoring

    found = authoring.path_rule_problem(path)
    if problem is None:
        assert found is None
    else:
        assert found is not None and problem in found, found


def _raw_datamodule(strata: Strata, path: str) -> None:
    """A datamodule saved before the path rules (as an old database holds it)."""
    with strata.app.app_context():
        from strata.db import transaction

        with transaction() as cur:
            cur.execute(
                "INSERT INTO datamodule (uuid, path, build_status, created_by, modified_by, "
                "created_at, modified_at, owners_json, viewers_json) VALUES "
                "(lower(hex(randomblob(4))) || '-0000-4000-8000-' || lower(hex(randomblob(6))), "
                "?, 'never', 'a', 'a', 'x', 'x', '[\"@strata-admins\"]', '[\"*\"]')",
                (path,),
            )


def test_the_forms_refuse_a_bad_path_and_keep_what_was_typed(strata: Strata) -> None:
    resp = strata.client.post(
        "/datamodules/new", data={"path": "my checks/x", "build_script": "SELECT 42"}
    )
    page = resp.get_data(as_text=True)
    assert resp.status_code == 200 and "Not saved: Path: no spaces" in page
    assert "SELECT 42" in page and 'value="my checks/x"' in page
    dm_uuid = strata.new_datamodule()
    resp = strata.client.post(
        f"/datamodules/{dm_uuid}/edit", data={"path": "test//sales", "build_script": "x"}
    )
    assert "Not saved: Path: one &#39;/&#39; between parts" in resp.get_data(as_text=True)
    assert strata.datamodule(dm_uuid).path == "test/sales"


def test_paths_are_unique_ignoring_case(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule("test/sales")
    resp = strata.client.post("/datamodules/new", data={"path": "Test/Sales", "build_script": ""})
    assert (
        "A datamodule with path &#39;test/sales&#39; already exists (paths are the same "
        "ignoring case)." in resp.get_data(as_text=True)
    )
    # A datamodule may change the case of its own path.
    resp = strata.client.post(
        f"/datamodules/{dm_uuid}/edit", data={"path": "Test/Sales", "build_script": ""}
    )
    assert resp.status_code == 302 and strata.datamodule(dm_uuid).path == "Test/Sales"


def test_a_race_for_a_path_reads_like_the_check(
    strata: Strata, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two saves both pass the check; the database's UNIQUE refuses the second, and
    the form says the path is taken (it used to be a 500)."""
    from strata.models.datamodule import Datamodule

    strata.new_datamodule("test/sales")
    monkeypatch.setattr(Datamodule, "get_by_path_nocase", staticmethod(lambda path: []))
    resp = strata.client.post("/datamodules/new", data={"path": "test/sales", "build_script": ""})
    assert resp.status_code == 200
    assert "A datamodule with path &#39;test/sales&#39; already exists." in resp.get_data(
        as_text=True
    )
    other = strata.new_datamodule("test/other")
    resp = strata.client.post(
        f"/datamodules/{other}/edit", data={"path": "test/sales", "build_script": ""}
    )
    assert resp.status_code == 200 and "already exists" in resp.get_data(as_text=True)


def test_a_path_from_before_the_rules_keeps_working_and_is_listed(strata: Strata) -> None:
    from strata.cli import main

    _raw_datamodule(strata, "old reports/sales")
    _raw_datamodule(strata, "x/A")
    _raw_datamodule(strata, "x/a")
    with strata.app.app_context():
        from strata.models.datamodule import Datamodule

        old = Datamodule.get_by_path("old reports/sales")
    assert old is not None
    page = strata.client.get(f"/datamodules/{old.uuid}/edit").get_data(as_text=True)
    assert 'class="notice path-problem"' in page and "Path: no spaces" in page
    # Saving it with its path unchanged still works.
    resp = strata.client.post(
        f"/datamodules/{old.uuid}/edit",
        data={"path": "old reports/sales", "build_script": "", "description": "kept"},
    )
    assert resp.status_code == 302
    out = CliRunner().invoke(main, ["init-db"]).output
    assert "Rename datamodule old reports/sales: Path: no spaces" in out
    assert "Rename datamodule x/A: Path: the same ignoring case as x/a." in out
    assert "Rename datamodule x/a: Path: the same ignoring case as x/A." in out


def test_import_follows_the_path_rules(strata: Strata) -> None:
    from strata.services import definitions

    strata.new_datamodule("test/sales")
    with strata.app.app_context():
        bad, twin = definitions.import_definitions(
            [
                definitions.parse('path = "bad path/x"\nscript = ""\n'),
                definitions.parse('path = "Test/Sales"\nscript = ""\n'),
            ],
            "tester",
        )
    assert bad.refused is not None and "Path: no spaces" in bad.refused
    assert twin.refused == (
        "A datamodule with path 'test/sales' already exists (paths are the same ignoring case)."
    )


@pytest.mark.parametrize(
    ("script", "empty"),
    [
        ("", True),
        (" \n\t\n", True),
        (COMMENTS_ONLY, True),
        ("{# a Jinja note #}\n-- and SQL", True),
        ("{% raw %}\n-- select {{ x }} from t\n{% endraw %}\n", True),
        ("{%- raw -%}-- a{%- endraw -%}", True),
        ("SELECT 1", False),
        ("-- a note\nCREATE TABLE t AS SELECT 1", False),
        ("{{ x }}", False),
        ("/* not closed", False),
    ],
)
def test_what_counts_as_nothing_to_build(script: str, empty: bool) -> None:
    from strata.services import script_template

    assert script_template.is_empty_script(script) is empty


def _empty(strata: Strata, path: str = "test/sales") -> tuple[str, str]:
    """A datamodule whose script is only comments, with a report."""
    dm_uuid = strata.new_datamodule(path, script=COMMENTS_ONLY)
    rpt = strata.new_report(dm_uuid, body="SELECT 1 AS x")
    return dm_uuid, rpt


def test_the_build_buttons_say_nothing_to_build(strata: Strata) -> None:
    dm_uuid, rpt = _empty(strata)
    page = strata.client.get(f"/datamodules/{dm_uuid}/edit").get_data(as_text=True)
    assert 'class="notice nothing-to-build"' in page
    assert f'/datamodules/{dm_uuid}/build"' not in page
    edit = strata.client.get(f"/datamodules/reports/{rpt}/edit").get_data(as_text=True)
    assert f"/reports/{rpt}/run" not in edit
    # A post that gets there anyway (an old page) queues nothing.
    resp = strata.client.post(f"/datamodules/{dm_uuid}/build")
    assert resp.status_code == 302
    assert ("error", "Nothing to build: the build script is empty or only comments.") in (
        strata.flashes()
    )
    assert _jobs(strata, dm_uuid) == []
    assert strata.versions(dm_uuid) == []
    assert strata.datamodule(dm_uuid).build_status == "never"


def test_a_report_of_it_says_nothing_to_build(strata: Strata) -> None:
    dm_uuid, rpt = _empty(strata)
    page = strata.client.get(f"/r/{rpt}.html")
    html = page.get_data(as_text=True)
    assert page.status_code == 503 and "Retry-After" not in page.headers
    assert 'class="freshness-banner nothing-to-build"' in html
    assert 'http-equiv="refresh"' not in html
    data = strata.client.get(f"/r/{rpt}.csv")
    assert data.status_code == 503 and "Retry-After" not in data.headers
    assert data.get_data(as_text=True) == (
        "Nothing to build: the build script is empty or only comments. This report has no data."
    )
    assert strata.client.post(f"/r/{rpt}/build").status_code == 302
    assert strata.client.post(f"/reports/{rpt}/run").status_code == 302
    assert _jobs(strata, dm_uuid) == []
    with strata.app.app_context():
        from strata.db import get_db

        assert get_db().execute("SELECT COUNT(*) FROM report_run").fetchone()[0] == 0


def test_a_script_emptied_after_a_build_keeps_its_data(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule()
    strata.build(dm_uuid)
    rpt = strata.new_report(dm_uuid)
    strata.set_script(dm_uuid, COMMENTS_ONLY)  # marks it stale
    page = strata.client.get(f"/r/{rpt}.html")
    assert page.status_code == 200 and "North" in page.get_data(as_text=True)
    assert 'class="notice nothing-to-build"' in page.get_data(as_text=True)
    assert len(strata.versions(dm_uuid)) == 1


def test_schedules_of_it_are_skipped(strata: Strata, mail: list[Any]) -> None:
    from tests.test_notify import _schedule

    strata.app.config["WORKER_INLINE"] = False
    dm_uuid, rpt = _empty(strata)
    assert _schedule(strata, rpt, "jsmith").status_code == 302  # a report's run
    _due(strata, dm_uuid, timedelta(minutes=1))  # a rebuild (marks both overdue)
    assert _tick(strata) == []
    assert _jobs(strata, dm_uuid) == [] and mail == []


def test_dependants_use_its_data_or_say_why_there_is_none(strata: Strata) -> None:
    parent = strata.new_datamodule("test/parent", script=COMMENTS_ONLY)
    child = strata.new_datamodule("test/child", script="CREATE TABLE c AS SELECT * FROM p.sales")
    strata.add_dependency(child, parent, "p")
    strata.build(child)
    error = strata.datamodule(child).last_build_error
    assert (
        error is not None
        and (
            "dependency 'p': 'test/parent' has nothing to build (its build script is empty or "
            "only comments), so it has no data"
        )
        in error
    )
    # Built once, then emptied: the dependant keeps using that data.
    from tests.conftest import SALES_SCRIPT

    strata.set_script(parent, SALES_SCRIPT)
    strata.build(parent)
    strata.set_script(parent, COMMENTS_ONLY)
    strata.build(child)
    assert strata.datamodule(child).build_status == "ready"
    strata.build(child)  # with all dependencies: the same
    resp = strata.client.post(f"/datamodules/{child}/build", data={"cascade": "1"})
    assert resp.status_code == 302 and strata.datamodule(child).build_status == "ready"


def test_import_build_skips_it(strata: Strata, tmp_path: Path) -> None:
    from strata.cli import main

    (tmp_path / "off.toml").write_text(f'path = "checks/off"\nscript = """{COMMENTS_ONLY}"""\n')
    (tmp_path / "on.toml").write_text(
        'path = "checks/on"\nscript = "CREATE TABLE t AS SELECT 1 AS x"\n'
    )
    runner = CliRunner()
    dry = runner.invoke(main, ["import", "--dry-run", "--build", str(tmp_path)])
    assert dry.exit_code == 0, dry.output
    assert (
        "create checks/off\n  note: not built: Nothing to build: the build script is empty "
        "or only comments.\n" in dry.output
    )
    done = runner.invoke(main, ["import", "--build", str(tmp_path)])
    assert done.exit_code == 0, done.output
    with strata.app.app_context():
        from strata.models.datamodule import Datamodule

        off, on = Datamodule.get_by_path("checks/off"), Datamodule.get_by_path("checks/on")
    assert off is not None and on is not None
    assert _jobs(strata, off.uuid) == []  # the CLI queues for the worker
    assert [j.reason for j in _jobs(strata, on.uuid)] == ["manual:strata-admin"]


def test_a_run_queued_before_the_script_was_emptied_is_skipped(
    strata: Strata, mail: list[Any]
) -> None:
    from strata.models.build_job import BuildJob
    from strata.models.report import Report
    from strata.models.schedule import Schedule
    from strata.services import build_queue
    from tests.test_notify import _schedule

    dm_uuid = strata.new_datamodule()
    strata.build(dm_uuid)
    rpt = strata.new_report(dm_uuid)
    assert _schedule(strata, rpt, "jsmith").status_code == 302
    strata.app.config["WORKER_INLINE"] = False
    with strata.app.app_context():
        report = Report.get_by_uuid(rpt)
        assert report is not None
        [schedule] = Schedule.for_report(report.id)
        job = build_queue.request_run(strata.datamodule(dm_uuid), report, schedule)
    strata.set_script(dm_uuid, COMMENTS_ONLY)
    with strata.app.app_context():
        claimed = BuildJob.get_by_id(job.id)
        assert claimed is not None and claimed.claim("w1")
        build_queue.run_claimed(claimed)
        done = BuildJob.get_by_id(job.id)
    assert done is not None and done.status == "skipped"
    assert done.error == "Nothing to build: the build script is empty or only comments."
    assert mail == []
