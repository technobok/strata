"""Deleting datamodules and reports: the one path every caller takes.

The datamodule page's Delete button, the Datamodules page's bulk delete and
``strata-admin delete`` all call ``delete_datamodules``; a report's Delete button
and ``import --prune`` call ``delete_report``.

Deleting a datamodule removes ALL of it (user decision 2026-11-27, "no
exceptions"): its rows (reports, formats, schedules, runs, keys, tag links,
jobs, versions, sources), its read-audit rows, and its directory at once. A new
datamodule at the same path inherits nothing. Its definition file is written to
``DATA_ROOT/_deleted/<UTC stamp>/`` first, so ``strata-admin import`` can bring
the setup back (the data then rebuilds).

A delete is refused, with nothing deleted, while a datamodule outside the set
depends on one inside it (each named, ``checks/x uses ref/companies as
companies``) or while one in the set is building or saving a run.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import apsw

from strata.db import get_db, transaction
from strata.models.datamodule import Datamodule
from strata.models.report import Report
from strata.services import datamodule_service, definitions, run_service

log = logging.getLogger(__name__)

BACKUP_DIR = "_deleted"


@dataclass
class DeletePlan:
    """What deleting a set of datamodules removes, and what stops it."""

    datamodules: list[Datamodule]  # children before their parents
    reports: int = 0
    schedules: int = 0
    runs: int = 0
    keys: list[str] = field(default_factory=list)  # "<path>: <key name>", links that stop
    dependants: list[str] = field(default_factory=list)  # "<child> uses <parent> as <name>"
    busy: list[str] = field(default_factory=list)  # building or saving a run

    @property
    def blocked_by(self) -> list[str]:
        """Every reason it cannot go ahead now; empty = it may."""
        return self.dependants + self.busy

    @property
    def paths(self) -> list[str]:
        return [dm.path for dm in self.datamodules]


@dataclass
class DeleteResult:
    plan: DeletePlan
    deleted: list[str] = field(default_factory=list)  # paths; empty when refused
    backup_dir: Path | None = None

    @property
    def refused(self) -> list[str]:
        return [] if self.deleted else self.plan.blocked_by


def _marks(ids: list[int]) -> str:
    return ", ".join("?" for _ in ids)


def _check(cur: apsw.Cursor, plan: DeletePlan, ids: list[int]) -> None:
    """Why the set cannot be deleted now: outside dependants, builds and runs."""
    marks = _marks(ids)
    plan.dependants = [
        f"{child} uses {parent} as {local_name}"
        for child, parent, local_name in cur.execute(
            "SELECT c.path, p.path, d.local_name FROM dependency d "
            "JOIN datamodule c ON c.id = d.datamodule_id "
            "JOIN datamodule p ON p.id = d.depends_on_id "
            f"WHERE d.depends_on_id IN ({marks}) AND d.datamodule_id NOT IN ({marks}) "
            "ORDER BY c.path, d.local_name",
            (*ids, *ids),
        ).fetchall()
    ]
    now = datetime.now(UTC).isoformat()
    plan.busy = [
        f"{path} is building or saving a run: delete it once that has finished"
        for (path,) in cur.execute(
            "SELECT path FROM datamodule d "
            f"WHERE d.id IN ({marks}) AND ("
            "(d.build_token IS NOT NULL AND d.build_lease_until >= ?) "
            "OR EXISTS (SELECT 1 FROM build_job j "
            "WHERE j.datamodule_id = d.id AND j.status = 'running')) ORDER BY path",
            (*ids, now),
        ).fetchall()
    ]


def _two_ids(row: tuple[Any, ...]) -> tuple[int, int]:
    return int(row[0]), int(row[1])


def _children_first(cur: apsw.Cursor, dms: list[Datamodule]) -> list[Datamodule]:
    """The set ordered so each datamodule comes before the ones it depends on (the
    RESTRICT foreign key refuses a parent deleted while a dependant is left)."""
    by_id = {dm.id: dm for dm in dms}
    ids = list(by_id)
    marks = _marks(ids)
    parents: dict[int, set[int]] = {i: set() for i in ids}
    dependants: dict[int, set[int]] = {i: set() for i in ids}
    edges = cur.execute(
        "SELECT datamodule_id, depends_on_id FROM dependency "
        f"WHERE datamodule_id IN ({marks}) AND depends_on_id IN ({marks})",
        (*ids, *ids),
    ).fetchall()
    for child, parent in map(_two_ids, edges):
        parents[child].add(parent)
        dependants[parent].add(child)
    ordered: list[Datamodule] = []
    ready = sorted((i for i in ids if not dependants[i]), key=lambda i: by_id[i].path)
    while ready:
        current = ready.pop(0)
        ordered.append(by_id[current])
        for parent in sorted(parents[current], key=lambda i: by_id[i].path):
            dependants[parent].discard(current)
            if not dependants[parent]:
                ready.append(parent)
    # Dependencies never form a cycle (adding one is refused); anything left is kept
    # in path order so the foreign key, not a silent skip, reports it.
    ordered += sorted((by_id[i] for i in ids if by_id[i] not in ordered), key=lambda d: d.path)
    return ordered


def _count(cur: apsw.Cursor, sql: str, ids: list[int]) -> int:
    row = cur.execute(sql.format(marks=_marks(ids)), ids).fetchone()
    return int(row[0]) if row else 0


def _plan(cur: apsw.Cursor, dms: list[Datamodule]) -> DeletePlan:
    ids = [dm.id for dm in dms]
    plan = DeletePlan(datamodules=_children_first(cur, dms))
    _check(cur, plan, ids)
    plan.reports = _count(cur, "SELECT COUNT(*) FROM report WHERE datamodule_id IN ({marks})", ids)
    plan.schedules = _count(
        cur, "SELECT COUNT(*) FROM schedule WHERE datamodule_id IN ({marks})", ids
    )
    plan.runs = _count(
        cur,
        "SELECT COUNT(*) FROM report_run r JOIN report p ON p.id = r.report_id "
        "WHERE p.datamodule_id IN ({marks})",
        ids,
    )
    marks = _marks(ids)
    plan.keys = [
        f"{path}: {name}"
        for path, name in cur.execute(
            "SELECT d.path, k.name FROM api_key k "
            "LEFT JOIN report r ON r.id = k.report_id "
            "JOIN datamodule d ON d.id = COALESCE(k.datamodule_id, r.datamodule_id) "
            f"WHERE d.id IN ({marks}) ORDER BY d.path, k.name",
            ids,
        ).fetchall()
    ]
    return plan


def delete_plan(dms: list[Datamodule]) -> DeletePlan:
    """What deleting ``dms`` would remove and what stops it (nothing is changed)."""
    if not dms:
        return DeletePlan(datamodules=[])
    return _plan(get_db().cursor(), dms)


def _backup_folder() -> Path:
    """A new folder under ``DATA_ROOT/_deleted/`` named by the UTC time."""
    root = datamodule_service.data_root() / BACKUP_DIR
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    folder, n = root / stamp, 1
    while folder.exists():
        n += 1
        folder = root / f"{stamp}-{n}"
    folder.mkdir(parents=True)
    return folder


def _write_backup(dms: list[Datamodule]) -> Path:
    folder = _backup_folder()
    for dm in dms:
        target = definitions.export_path(folder, dm)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(definitions.export_datamodule(dm), encoding="utf-8")
    return folder


def _remove_files(dm: Datamodule) -> None:
    """Remove a deleted datamodule's directory; a failure is logged (reconcile
    sweeps a directory no datamodule owns)."""
    directory = datamodule_service.dm_dir(dm.uuid)
    try:
        shutil.rmtree(directory)
    except FileNotFoundError:
        return
    except OSError as exc:
        log.warning("deleted datamodule's files not removed (%s): %s", directory, exc)
        return
    try:
        directory.parent.rmdir()  # the fan-out folder, only when empty
    except OSError:
        pass


def delete_datamodules(dms: list[Datamodule], actor: str, dry_run: bool = False) -> DeleteResult:
    """Delete ``dms`` and everything of theirs, or nothing: see the module docstring.

    The definition files are written first; the refusals are checked again inside
    the write transaction that deletes, so a build cannot start between the check
    and the delete (a build takes its lease in its own write transaction).
    """
    plan = delete_plan(dms)
    result = DeleteResult(plan=plan)
    if not dms or plan.blocked_by or dry_run:
        return result
    backup = _write_backup(plan.datamodules)
    with transaction() as cur:
        _check(cur, plan, [dm.id for dm in dms])
        if not plan.blocked_by:
            for dm in plan.datamodules:
                cur.execute("DELETE FROM read_log WHERE datamodule_id = ?", (dm.id,))
                cur.execute("DELETE FROM datamodule WHERE id = ?", (dm.id,))
    if plan.blocked_by:
        shutil.rmtree(backup, ignore_errors=True)
        return result
    for dm in plan.datamodules:
        _remove_files(dm)
    result.deleted = plan.paths
    result.backup_dir = backup
    log.info(
        "deleted %d datamodule(s) by %s: %s (definition files in %s)",
        len(result.deleted),
        actor,
        ", ".join(result.deleted),
        backup,
    )
    return result


def delete_report_rows(report: Report) -> list[Path]:
    """Delete a report's row and its read-audit rows (its other rows cascade with
    it); return its runs' files, which the caller removes once that is committed."""
    dm = Datamodule.get_by_id(report.datamodule_id)
    files = run_service.files_for_report(report, dm.uuid) if dm is not None else []
    with transaction() as cur:
        cur.execute("DELETE FROM read_log WHERE report_id = ?", (report.id,))
        cur.execute("DELETE FROM report WHERE id = ?", (report.id,))
    return files


def remove_files(files: list[Path]) -> None:
    for f in files:
        f.unlink(missing_ok=True)


def delete_report(report: Report) -> None:
    """Delete a report with its runs' files and its read-audit rows."""
    remove_files(delete_report_rows(report))
