"""Build jobs: coalescing, claiming, the worker loop, and orphan reaping."""

import re
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from tests.conftest import Strata


@pytest.fixture
def queued(strata: Strata) -> Strata:
    """No inline builds: requests only queue jobs, as in production."""
    strata.app.config["WORKER_INLINE"] = False
    return strata


def _enqueue(strata: Strata, dm_uuid: str, force: bool, reason: str = "test"):
    with strata.app.app_context():
        from strata.models.build_job import BuildJob

        return BuildJob.enqueue(strata.datamodule(dm_uuid).id, "default", reason, force)


def _jobs(strata: Strata, dm_uuid: str):
    with strata.app.app_context():
        from strata.models.build_job import BuildJob

        return BuildJob.recent_for_datamodule(strata.datamodule(dm_uuid).id)


def _worker(strata: Strata, queues: list[str] | None = None):
    from strata.worker import Worker

    return Worker(strata.app, queues or ["default"], concurrency=1)


def _set_running(strata: Strata, job_id: int, worker_id: str = "w1") -> None:
    with strata.app.app_context():
        from strata.db import transaction

        with transaction() as cur:
            cur.execute(
                "UPDATE build_job SET status = 'running', started_at = ?, worker_id = ? WHERE id = ?",
                ((datetime.now(UTC) - timedelta(minutes=10)).isoformat(), worker_id, job_id),
            )


def test_requests_coalesce_into_one_queued_job(queued: Strata) -> None:
    dm_uuid = queued.new_datamodule()
    a = _enqueue(queued, dm_uuid, force=False)
    b = _enqueue(queued, dm_uuid, force=False)
    c = _enqueue(queued, dm_uuid, force=True)
    assert a.id == b.id == c.id
    [job] = _jobs(queued, dm_uuid)
    assert job.status == "queued" and job.force


def test_a_running_job_absorbs_reads_but_not_forced_requests(queued: Strata) -> None:
    dm_uuid = queued.new_datamodule()
    first = _enqueue(queued, dm_uuid, force=False)
    _set_running(queued, first.id)
    assert _enqueue(queued, dm_uuid, force=False).id == first.id
    follow_up = _enqueue(queued, dm_uuid, force=True)
    assert follow_up.id != first.id and follow_up.status == "queued"


def test_build_button_queues_and_the_worker_builds(queued: Strata) -> None:
    dm_uuid = queued.new_datamodule()
    queued.build(dm_uuid)
    assert any("queued" in msg for _, msg in queued.flashes())
    assert queued.versions(dm_uuid) == []
    [job] = _jobs(queued, dm_uuid)
    assert job.status == "queued" and job.reason == "manual:tester"

    assert _worker(queued).drain() == 1
    [job] = _jobs(queued, dm_uuid)
    assert job.status == "done" and job.version_id is not None
    assert queued.datamodule(dm_uuid).build_status == "ready"
    [version] = queued.versions(dm_uuid)
    assert version.triggered_by == "manual:tester"


def test_a_failed_build_fails_its_job(queued: Strata) -> None:
    dm_uuid = queued.new_datamodule(script="SELECT * FROM missing_table")
    queued.build(dm_uuid)
    _worker(queued).drain()
    [job] = _jobs(queued, dm_uuid)
    assert job.status == "failed" and "missing_table" in (job.error or "")


def test_an_unforced_job_skips_a_fresh_datamodule(queued: Strata) -> None:
    dm_uuid = queued.new_datamodule()  # ttl blank: never stale once built
    queued.build(dm_uuid)
    _worker(queued).drain()
    _enqueue(queued, dm_uuid, force=False, reason="stale-read")
    _worker(queued).drain()
    jobs = _jobs(queued, dm_uuid)
    assert [j.status for j in jobs] == ["skipped", "done"]
    assert len(queued.versions(dm_uuid)) == 1


def test_one_running_job_per_datamodule_and_queues_are_separate(queued: Strata) -> None:
    a = queued.new_datamodule(path="a")
    b = queued.new_datamodule(path="b")
    resp = queued.client.post(
        f"/datamodules/{b}/edit",
        data={"path": "b", "build_script": "SELECT 1", "build_queue": "long"},
    )
    assert resp.status_code == 302
    job_a = _enqueue(queued, a, force=True)
    _set_running(queued, job_a.id)
    _enqueue(queued, a, force=True)  # follow-up behind the running job
    queued.build(b)  # goes to queue 'long'
    with queued.app.app_context():
        from strata.models.build_job import BuildJob

        assert BuildJob.claim_next(["default"], "w2") is None  # a is busy; b is on 'long'
        claimed = BuildJob.claim_next(["long"], "w2")
        assert claimed is not None and claimed.datamodule_id == queued.datamodule(b).id


def test_concurrent_claims_never_take_the_same_job(queued: Strata) -> None:
    dms = [queued.new_datamodule(path=f"dm{i}") for i in range(6)]
    for dm_uuid in dms:
        _enqueue(queued, dm_uuid, force=True)
    claimed: list[int] = []
    lock = threading.Lock()

    def claim_all(name: str) -> None:
        with queued.app.app_context():
            from strata.models.build_job import BuildJob

            while (job := BuildJob.claim_next(["default"], name)) is not None:
                with lock:
                    claimed.append(job.id)

    threads = [threading.Thread(target=claim_all, args=(f"w{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(claimed) == 6 and len(set(claimed)) == 6


def test_sweep_fails_jobs_of_a_vanished_worker(queued: Strata) -> None:
    dm_uuid = queued.new_datamodule()
    job = _enqueue(queued, dm_uuid, force=True)
    _set_running(queued, job.id, worker_id="ghost:1:abc")
    _worker(queued).sweep()
    [job] = _jobs(queued, dm_uuid)
    assert job.status == "failed" and "stopped" in (job.error or "")


def test_sweep_spares_a_running_job_whose_build_holds_the_lease(queued: Strata) -> None:
    dm_uuid = queued.new_datamodule()
    job = _enqueue(queued, dm_uuid, force=True)
    _set_running(queued, job.id, worker_id="inline:web:1")
    with queued.app.app_context():
        from strata.services.datamodule_service import BuildLease

        lease = BuildLease.try_acquire(queued.datamodule(dm_uuid).id)
        assert lease is not None
        try:
            _worker(queued).sweep()
        finally:
            lease.release()
    [job] = _jobs(queued, dm_uuid)
    assert job.status == "running"


def test_worker_registers_and_unregisters(queued: Strata) -> None:
    worker = _worker(queued)
    worker.stop.set()  # run() registers, sees stop, and exits cleanly
    seen: list[list[str]] = []
    from strata.models import worker_process

    original = worker_process.WorkerProcess.register

    def spy(*args, **kwargs):
        original(*args, **kwargs)
        seen.append([w.id for w in worker_process.WorkerProcess.alive()])

    worker_process.WorkerProcess.register = staticmethod(spy)  # type: ignore[method-assign]
    try:
        worker.run()
    finally:
        worker_process.WorkerProcess.register = staticmethod(original)  # type: ignore[method-assign]
    assert seen == [[worker.id]]
    with queued.app.app_context():
        assert worker_process.WorkerProcess.alive() == []


def test_sweep_keeps_jobs_of_a_live_worker(queued: Strata) -> None:
    dm_uuid = queued.new_datamodule()
    job = _enqueue(queued, dm_uuid, force=True)
    _set_running(queued, job.id, worker_id="alive:1:abc")
    with queued.app.app_context():
        from strata.models.worker_process import WorkerProcess

        WorkerProcess.register("alive:1:abc", "alive", 1, ["default"], 1)
        WorkerProcess.register("ghost:2:def", "ghost", 2, ["default"], 1)
    _worker(queued).sweep()
    [job] = _jobs(queued, dm_uuid)
    assert job.status == "running"


def test_edit_page_shows_jobs_and_a_missing_worker(queued: Strata) -> None:
    dm_uuid = queued.new_datamodule()
    queued.build(dm_uuid)
    page = queued.client.get(f"/datamodules/{dm_uuid}/edit").get_data(as_text=True)
    assert "manual:tester" in page
    assert "No strata-worker has checked in" in page
    assert 'hx-trigger="every 2s"' in page  # polls while the build is queued


def test_an_unchanged_status_line_is_not_sent_again(queued: Strata) -> None:
    dm_uuid = queued.new_datamodule()
    queued.build(dm_uuid)
    page = queued.client.get(f"/datamodules/{dm_uuid}/edit").get_data(as_text=True)
    match = re.search(r"""hx-vals='\{"seen": "([0-9a-f]+)"\}'""", page)
    assert match
    url = f"/datamodules/{dm_uuid}/status"
    same = queued.client.get(url, query_string={"seen": match.group(1)})
    assert same.status_code == 204 and same.get_data() == b""  # htmx swaps nothing
    with queued.app.app_context():
        from strata.models.worker_process import WorkerProcess

        WorkerProcess.register("box:42:abc", "box", 42, ["default"], 1)
    changed = queued.client.get(url, query_string={"seen": match.group(1)})
    assert changed.status_code == 200 and "No strata-worker" not in changed.get_data(as_text=True)


def test_the_status_poll_brings_the_build_sections_when_the_build_is_done(
    queued: Strata,
) -> None:
    # S10d (2026-12-07): no page reload when a build ends (it lost what the main form
    # held); the poll's answer carries every section a build changes, out of band.
    dm_uuid = queued.new_datamodule()
    queued.build(dm_uuid)
    busy = queued.client.get(f"/datamodules/{dm_uuid}/status").get_data(as_text=True)
    assert 'hx-trigger="every 2s"' in busy  # still polling
    assert re.findall(r'<div id="([\w-]+)" hx-swap-oob="true"', busy) == ["dm-jobs"]
    _worker(queued).drain()
    idle = queued.client.get(f"/datamodules/{dm_uuid}/status")
    assert "HX-Refresh" not in idle.headers
    html = idle.get_data(as_text=True)
    assert html.lstrip().startswith('<p id="dm-status"')  # the poll's own target
    assert "hx-trigger" not in html.split("</p>")[0]  # and it stops polling
    assert re.findall(r'<div id="([\w-]+)" hx-swap-oob="true"', html) == [
        "dm-problems",
        "dm-actions",
        "dm-jobs",
        "dm-versions",
        "dm-reports",
        "dm-files",
    ]  # no flash block: an empty one would clear a message on the page
    assert "Status: <strong>ready</strong>" in html and "live" in html


def test_admin_page_lists_live_workers(queued: Strata) -> None:
    assert "No strata-worker" in queued.client.get("/admin/").get_data(as_text=True)
    with queued.app.app_context():
        from strata.models.worker_process import WorkerProcess

        WorkerProcess.register("box:42:abc", "box", 42, ["default", "long"], 3)
    page = queued.client.get("/admin/").get_data(as_text=True)
    assert "box:42:abc" in page and "default,long" in page


def test_the_sweep_interval_applies_without_a_restart(
    queued: Strata, monkeypatch: pytest.MonkeyPatch
) -> None:
    from strata import worker as worker_module

    monkeypatch.setattr(worker_module, "HEARTBEAT_SECONDS", 0.02)
    monkeypatch.setattr(worker_module, "JOB_POLL_SECONDS", 0.02)
    queued.set_config({"worker.poll_interval": 3600})
    worker = _worker(queued)
    sweeps: list[float] = []
    monkeypatch.setattr(worker, "sweep", lambda: sweeps.append(time.monotonic()))

    def wait_for_sweeps(n: int) -> None:
        deadline = time.monotonic() + 5
        while len(sweeps) < n and time.monotonic() < deadline:
            time.sleep(0.02)

    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        wait_for_sweeps(1)  # the first beat sweeps; the next is an hour away
        time.sleep(0.2)
        assert len(sweeps) == 1
        # Shortened while running: it applies at the next beat, not in an hour.
        queued.set_config({"worker.poll_interval": 0})
        wait_for_sweeps(3)
        assert len(sweeps) >= 3
    finally:
        worker.stop.set()
        thread.join(timeout=10)
    assert not thread.is_alive()
