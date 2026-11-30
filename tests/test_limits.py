import json
from datetime import UTC, datetime, timedelta

from agentic_editor import limits
from agentic_editor.animate import schedule
from agentic_editor.db import Animation, AnimationAutopilot, Job, Setting, User
from tests import test_api
from tests.test_animate_api import studio_on
from tests.test_api import employee, start

env = test_api.env  # the editor with a signed-in admin (a fixture)


def limits_on(env, users=("admin",)):
    with env.sessions() as db:
        db.merge(Setting(key=f"feature:{limits.FEATURE}", value=json.dumps(list(users))))
        db.commit()


def set_limit(env, account_id, n):
    return env.client.put(f"/api/admin/users/{account_id}/limits", json={"daily_videos": n})


def test_a_day_is_india_s_day():
    # 00:10 in India on 1 December is 18:40 UTC on 30 November.
    late = datetime(2026, 11, 30, 18, 40, tzinfo=UTC)
    assert limits.day_start(late) == datetime(2026, 11, 30, 18, 30)
    early = datetime(2026, 11, 30, 18, 20, tzinfo=UTC)  # still 30 November there
    assert limits.day_start(early) == datetime(2026, 11, 29, 18, 30)


def test_edits_and_animations_count_but_failures_renders_and_yesterday_dont(env):
    now = datetime.now(UTC)
    yesterday = limits.day_start(now) - timedelta(minutes=1)
    with env.sessions() as db:
        db.add(User(id="u1", username="user1", password_hash="x"))
        for status, source, at in [
            ("done", "https://x.test/1", now),
            ("queued", "https://x.test/2", now),
            ("failed", "https://x.test/3", now),  # failed: doesn't use a place
            ("done", "animation:abc", now),  # an animation's render: the animation counts
            ("done", "https://x.test/4", yesterday),
        ]:
            db.add(Job(source=source, title="", presets=[], status=status, owner_id="u1",
                       created_at=at))  # fmt: skip
        db.add(Animation(owner_id="u1", idea="countries", status="ready"))
        db.add(Animation(owner_id="u1", idea="broken", status="failed"))
        db.add(Animation(owner_id="someone", idea="theirs", status="ready"))
        db.commit()
        assert limits.made_today(db, "u1") == 3
        account = db.get(User, "u1")
        assert limits.left(db, account) is None  # no limit set
        account.daily_videos = 3
        assert limits.left(db, account) == 0
        account.daily_videos = 5
        assert limits.left(db, account) == 2
        limits.check(db, account, 2)
        try:
            limits.check(db, account, 3)
            raise AssertionError("three more went past the limit")
        except limits.LimitReached as exc:
            assert "2 more videos today" in str(exc)


def test_an_employee_makes_only_their_daily_videos(env):
    limits_on(env)
    riya, client = employee(env)
    assert client.get("/api/me").json()["daily_videos"] is None
    assert set_limit(env, riya["id"], 3).json() == {"daily_videos": 3, "made_today": 0}

    start(client)
    start(client, sources=("https://x.test/a", "https://x.test/b"))
    me = client.get("/api/me").json()
    assert me["daily_videos"] == {"limit": 3, "made": 3}
    more = client.post(
        "/api/jobs", json={"sources": ["https://x.test/c"], "presets": ["square-1x1"]}
    )
    assert more.status_code == 409 and "made them all today" in more.json()["detail"]
    # Asking for more at once than are left starts none of them.
    assert set_limit(env, riya["id"], 4).status_code == 200
    two = client.post(
        "/api/jobs",
        json={"sources": ["https://x.test/c", "https://x.test/d"], "presets": ["square-1x1"]},
    )
    assert two.status_code == 409 and "1 more video today" in two.json()["detail"]
    job = client.get("/api/jobs").json()[0]
    assert len(client.get("/api/jobs").json()) == 3

    # A regenerate is another video, also when an admin asks for it on her job.
    assert (
        client.post(f"/api/jobs/{job['id']}/regenerate", json={"preset": "square-1x1"}).status_code
        == 200
    )
    again = env.client.post(f"/api/jobs/{job['id']}/regenerate", json={"preset": "square-1x1"})
    assert again.status_code == 409

    # The People page shows it; no limit again, and she goes on.
    row = next(a for a in env.client.get("/api/admin/users").json() if a["id"] == riya["id"])
    assert row["daily_videos"] == 4 and row["made_today"] == 4
    assert set_limit(env, riya["id"], None).json()["daily_videos"] is None
    start(client, sources=("https://x.test/e",))
    assert client.get("/api/me").json()["daily_videos"] is None


def test_only_admins_with_the_feature_set_limits_and_never_their_own(env):
    riya, client = employee(env)
    assert set_limit(env, riya["id"], 3).status_code == 403  # the feature is off for admin
    limits_on(env)
    me = env.client.get("/api/me").json()
    assert "video_limits" in me["features"]
    assert set_limit(env, me["id"], 3).status_code == 422
    assert (
        client.put(f"/api/admin/users/{riya['id']}/limits", json={"daily_videos": 1}).status_code
        == 403
    )
    assert set_limit(env, riya["id"], -1).status_code == 422
    assert set_limit(env, riya["id"], 0).json()["daily_videos"] == 0  # none at all
    assert (
        client.post(
            "/api/jobs", json={"sources": ["https://x.test/a"], "presets": ["square-1x1"]}
        ).status_code
        == 409
    )


def test_a_world_map_only_account_makes_world_maps_within_its_limit(env, monkeypatch):
    from agentic_editor import jobs
    from tests.test_animate import long_plan

    drafted = []
    monkeypatch.setattr(jobs, "animate", drafted.append)  # left waiting for its draft
    limits_on(env)
    riya, client = employee(env)
    studio_on(env)
    with env.sessions() as db:
        account = db.get(User, riya["id"])
        account.animation_styles, account.daily_videos = ["map"], 2
        db.commit()
    assert client.get("/api/me").json()["animation_styles"] == ["map"]

    glow = client.post("/api/animations", json={"idea": "the lost city of Ubar", "style": "glow"})
    assert glow.status_code == 422 and "World map" in glow.json()["detail"]
    made = client.post("/api/animations", json={"idea": "countries of the world"})
    assert made.status_code == 200, made.text
    a = made.json()
    with env.sessions() as db:
        found = db.get(Animation, a["id"])
        assert found.style == "map"  # "auto" became the one it may use
        found.status, found.plan = "ready", long_plan().model_dump(mode="json")
        db.commit()
    changed = client.patch(f"/api/animations/{a['id']}", json={"style": "paper"})
    assert changed.status_code == 422 and "World map" in changed.json()["detail"]
    pilot = client.put("/api/animation-autopilot", json={"style": "glow"})
    assert pilot.status_code == 422

    # An edit is a video too: two made, a third is refused.
    start(client)
    third = client.post("/api/animations", json={"idea": "rivers of Europe"})
    assert third.status_code == 409 and "made them all today" in third.json()["detail"]
    assert len(drafted) == 1


def test_an_animation_autopilot_stops_for_the_day_at_the_limit(env):
    with env.sessions() as db:
        db.add(User(id="u1", username="user1", password_hash="x", daily_videos=1))
        db.merge(Setting(key="feature:animation_studio", value=json.dumps(["user1"])))
        db.add(AnimationAutopilot(owner_id="u1", active=True, per_day=3, hour=0, style="map"))
        db.commit()
    queued = []
    first = schedule.start_due(
        env.sessions, queue=queued.append, now=datetime.now().replace(hour=23)
    )
    assert len(first) == 1
    with env.sessions() as db:
        db.get(Animation, first[0]).status = "ready"
        db.commit()
    later = schedule.start_due(
        env.sessions, queue=queued.append, now=datetime.now().replace(hour=23)
    )
    assert later == []
