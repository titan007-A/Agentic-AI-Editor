"""A job YouTube turns away ("confirm you're not a bot") waits and tries again by itself."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agentic_editor import download, eta, jobs
from agentic_editor.backends import Backends
from agentic_editor.db import Event, Job, make_sessionmaker
from agentic_editor.settings import ROOT, Settings

NOW = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)


@pytest.fixture
def queue(tmp_path, monkeypatch):
    """A database with one queued job, j1, and the turns scheduled for later."""
    Session = make_sessionmaker(tmp_path / "app.db")
    with Session() as db:
        db.add(Job(id="j1", source="https://www.youtube.com/watch?v=x", presets=["square-1x1"],
                   created_at=NOW - timedelta(minutes=1)))  # fmt: skip
        db.commit()
    later = []
    monkeypatch.setattr(jobs.process, "schedule", lambda args, delay: later.append((args, delay)))
    monkeypatch.setattr(jobs, "get_backends", lambda: Backends("cpu", "cpu", "x264", "h264"))
    settings = Settings(presets_dir=ROOT / "presets", media_dir=tmp_path / "media")
    return SimpleNamespace(Session=Session, later=later, settings=settings)


def busy(until: datetime) -> download.YouTubeBusy:
    return download.YouTubeBusy(
        'YouTube asked this computer to "confirm you\'re not a bot".', until
    )


def turned_away(until: datetime):
    def run(source, presets, settings, backends, notes, progress, run_id):
        progress("download", f"fetching {source}")
        raise busy(until)

    return run


def test_a_job_youtube_turns_away_waits_and_tries_again_by_itself(queue, monkeypatch):
    rest = datetime.now(UTC) + timedelta(minutes=20)
    jobs.run_job("j1", queue.Session, queue.settings, turned_away(rest))
    with queue.Session() as db:
        job = db.get(Job, "j1")
        assert (job.status, job.stage, job.error, job.progress) == ("queued", jobs.WAITING, None, 0)
        # Not before YouTube's rest is over (20 min), though a first wait is 15.
        assert abs((jobs._utc(job.wait_until) - rest).total_seconds()) < 1
        said = db.query(Event).filter_by(job_id="j1", stage=jobs.WAITING).one().message
        assert "not a bot" in said and "tries again by itself in 20 minutes" in said
        assert jobs.next_turn(db, datetime.now(UTC)) is None  # its time hasn't come
        assert jobs.next_turn(db, rest + timedelta(seconds=1)) == ("job", "j1")
    [(args, delay)] = queue.later
    assert args == ("j1",) and 20 * 60 < delay < 20 * 60 + 5

    # Turned away again: it waits longer each time (30 min, then an hour).
    jobs.run_job("j1", queue.Session, queue.settings, turned_away(datetime.now(UTC)))
    jobs.run_job("j1", queue.Session, queue.settings, turned_away(datetime.now(UTC)))
    jobs.run_job("j1", queue.Session, queue.settings, turned_away(datetime.now(UTC)))
    assert [round(d / 60) for _, d in queue.later[1:]] == [30, 60, 60]
    with queue.Session() as db:
        assert db.get(Job, "j1").status == "queued"


def test_a_job_that_waited_for_youtube_twelve_hours_fails(queue):
    with queue.Session() as db:
        db.get(Job, "j1").created_at = datetime.now(UTC) - timedelta(hours=13)
        db.add(Event(job_id="j1", stage=jobs.WAITING, message="waits",
                     created_at=datetime.now(UTC) - jobs.YOUTUBE_PATIENCE))  # fmt: skip
        db.commit()
    jobs.run_job("j1", queue.Session, queue.settings, turned_away(datetime.now(UTC)))
    with queue.Session() as db:
        job = db.get(Job, "j1")
        assert job.status == "failed" and "not a bot" in job.error
        assert job.wait_until is None
    assert queue.later == []


def test_retry_starts_the_patience_over(queue):
    """Waits from before the job was asked for again (Retry moves created_at) don't count."""
    with queue.Session() as db:
        db.add(Event(job_id="j1", stage=jobs.WAITING, message="waits",
                     created_at=NOW - timedelta(days=1)))  # fmt: skip
        db.commit()
    jobs.run_job("j1", queue.Session, queue.settings, turned_away(datetime.now(UTC)))
    with queue.Session() as db:
        assert db.get(Job, "j1").status == "queued"
    assert round(queue.later[0][1] / 60) == 15


def test_a_job_that_ran_after_waiting_forgets_its_wait(queue):
    with queue.Session() as db:
        db.get(Job, "j1").wait_until = NOW
        db.commit()

    def run(source, presets, settings, backends, notes, progress, run_id):
        with queue.Session() as db:
            assert db.get(Job, "j1").wait_until is None
        from agentic_editor import pipeline

        return pipeline.Result("A song", [])

    jobs.run_job("j1", queue.Session, queue.settings, run)
    with queue.Session() as db:
        assert db.get(Job, "j1").status == "done"


def test_a_turn_asked_before_a_waiting_jobs_time_keeps_it_for_then(queue, monkeypatch):
    until = datetime.now(UTC) + timedelta(minutes=10)
    with queue.Session() as db:
        job = db.get(Job, "j1")
        job.stage, job.wait_until = jobs.WAITING, until
        db.commit()
    ran = []
    monkeypatch.setattr(jobs, "sessions", lambda: queue.Session)
    monkeypatch.setattr(jobs, "run_job", lambda job_id, *a: ran.append(job_id))
    jobs.process.call_local("j1")
    assert ran == []
    [(args, delay)] = queue.later
    assert args == ("j1",) and 10 * 60 - 5 < delay < 10 * 60 + 5


def test_a_restart_gives_a_waiting_job_its_turn_at_its_time(queue, monkeypatch):
    until = datetime.now(UTC) + timedelta(minutes=30)
    with queue.Session() as db:
        db.get(Job, "j1").wait_until = until
        db.add(Job(id="j2", source="https://x.test/2", presets=["p"]))
        db.commit()
    monkeypatch.setattr(jobs, "huey", SimpleNamespace(pending=lambda: [], scheduled=lambda: []))
    started = []
    monkeypatch.setattr(jobs, "process", _Process(started, queue.later))
    jobs.recover(queue.Session)
    assert started == ["j2"]
    [(args, delay)] = queue.later
    assert args == ("j1",) and 30 * 60 - 5 < delay < 30 * 60 + 5


class _Process:
    """jobs.process: called queues a turn now, .schedule one for later."""

    def __init__(self, now, later):
        self.now, self.later = now, later

    def __call__(self, job_id):
        self.now.append(job_id)

    def schedule(self, args, delay):
        self.later.append((args, delay))


def test_a_waiting_jobs_time_left_counts_from_its_time(tmp_path):
    Session = make_sessionmaker(tmp_path / "app.db")
    start = NOW - timedelta(hours=2)
    with Session() as db:
        db.add(
            Job(
                id="done",
                source="x",
                presets=["vocal"],
                status="done",
                stage="done",
                started_at=start,
                updated_at=start + timedelta(seconds=100),
            )
        )
        db.add(
            Job(
                id="waits",
                source="x",
                presets=["vocal"],
                status="queued",
                stage=jobs.WAITING,
                wait_until=NOW + timedelta(minutes=20),
                created_at=NOW - timedelta(minutes=5),
            )
        )
        db.add(Job(id="next", source="x", presets=["vocal"], status="queued",
                   created_at=NOW - timedelta(minutes=1)))  # fmt: skip
        db.commit()
        got = eta.estimates(db, workers=1, now=NOW)
    assert got["waits"] == 20 * 60 + 100
    assert got["next"] == 100  # not held up by the waiting one
