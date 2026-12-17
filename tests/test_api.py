import io
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import event, select

from agentic_editor import api, autopilot, features, jobs, pipeline, style
from agentic_editor.api import create_app
from agentic_editor.auth import hash_password
from agentic_editor.backends import Backends
from agentic_editor.db import Event, Job, Output, Research, make_sessionmaker
from agentic_editor.edl import EDL, Clip
from agentic_editor.presets import Preset, save_preset
from agentic_editor.settings import ROOT, Settings

PASSWORD = "correct horse"


@pytest.fixture
def env(tmp_path, monkeypatch):
    presets = tmp_path / "presets"
    shutil.copytree(ROOT / "presets", presets)
    settings = Settings(
        media_dir=tmp_path / "media",
        presets_dir=presets,
        database=tmp_path / "app.db",
        web_dir=tmp_path / "web",
        password_hash=hash_password(PASSWORD),
        secret_key="test-secret",
    )
    sessions = make_sessionmaker(settings.database)
    calls = []

    def fake_run(source, presets, settings, backends, notes, progress, run_id=None):
        calls.append(
            {
                "source": source,
                "presets": [p.name for p in presets],
                "labels": [p.label for p in presets],
                "notes": notes,
            }
        )
        progress("download", f"fetching {source}")
        progress("plan", "planning")
        outputs = []
        for preset in presets:
            path = settings.media_dir / f"{preset.name}.mp4"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fake video")
            edl = EDL(clips=[Clip(start=1, end=21)], title="A title")
            outputs.append(pipeline.Output(preset.name, path, edl, "fake-model"))
            progress("done", f"{preset.name} -> {path}")
        return pipeline.Result("Sample song", outputs)

    env = SimpleNamespace(calls=calls, settings=settings, run=fake_run, sessions=sessions)
    monkeypatch.setattr(jobs, "get_backends", lambda: Backends("cpu", "cpu", "x264", "h264"))
    monkeypatch.setattr(
        jobs, "process", lambda job_id: jobs.run_job(job_id, sessions, settings, env.run)
    )

    def fake_learn(source, settings, backends, name, progress):
        progress("read", "reading the text on 6 frames")
        if "broken" in source:
            raise ValueError("no picture in it")
        preset = Preset(
            name=name or "shorts-9x16", label="Talking short", min_duration=10, max_duration=30
        )
        return style.Draft(preset, ["Captions: none"])

    monkeypatch.setattr(
        jobs,
        "learn_style",
        lambda draft_id: jobs.run_learning(draft_id, sessions, settings, fake_learn),
    )
    with TestClient(create_app(settings, sessions, start_worker=False)) as client:
        env.client = client
        login(client)
        yield env


def start(client, sources=("https://x.test/v",), presets=("square-1x1",)):
    response = client.post("/api/jobs", json={"sources": list(sources), "presets": list(presets)})
    assert response.status_code == 200, response.text
    return response.json()


def login(client):
    assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200


def test_everything_needs_a_login(env):
    env.client.post("/api/logout")
    assert env.client.get("/api/jobs").status_code == 401
    assert env.client.get("/api/presets").status_code == 401


def test_wrong_password_is_rejected(env):
    env.client.post("/api/logout")
    assert env.client.post("/api/login", json={"password": "nope"}).status_code == 401
    assert env.client.get("/api/me").status_code == 401


def test_wrong_passwords_one_after_another_have_to_wait(env, monkeypatch):
    monkeypatch.setattr(api, "FAILED_LOGIN_DELAY", 0)
    now = [1000.0]
    env.client.app.state.logins.clock = lambda: now[0]
    env.client.post("/api/logout")
    for _ in range(5):
        assert env.client.post("/api/login", json={"password": "nope"}).status_code == 401
    # Even the right password waits, or a guesser could tell when it found it.
    refused = env.client.post("/api/login", json={"password": PASSWORD})
    assert refused.status_code == 429 and refused.headers["retry-after"] == "30"
    now[0] += 31
    assert env.client.post("/api/login", json={"password": "nope"}).status_code == 401
    now[0] += 31
    assert env.client.post("/api/login", json={"password": PASSWORD}).status_code == 429
    now[0] += 30  # twice as long after another wrong one
    assert env.client.post("/api/login", json={"password": PASSWORD}).status_code == 200


def test_usage_notice_is_accepted_once(env):
    assert env.client.get("/api/me").json()["notice_accepted"] is False
    env.client.post("/api/notice")
    assert env.client.get("/api/me").json()["notice_accepted"] is True


def test_batch_creates_one_job_per_link_and_records_outputs(env):
    links = ["https://example.com/a", "https://example.com/b", "https://example.com/a"]
    created = start(env.client, links, ["vocal-music-9x16"])
    assert len(created) == 2
    assert [c["source"] for c in env.calls] == ["https://example.com/a", "https://example.com/b"]

    job = env.client.get(f"/api/jobs/{created[0]['id']}").json()
    assert job["status"] == "done" and job["progress"] == 1.0
    assert job["title"] == "Sample song"
    assert [o["preset"] for o in job["outputs"]] == ["vocal-music-9x16"]
    assert job["outputs"][0]["planner"] == "fake-model"


def test_progress_streams_as_server_sent_events(env):
    job_id = start(env.client)[0]["id"]
    with env.client.stream("GET", f"/api/jobs/{job_id}/events") as response:
        body = "".join(response.iter_text())
    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    assert [e.get("stage") for e in events[:-1]] == ["download", "plan", "done", "finished"]
    assert events[-1] == {"status": "done"}


def test_a_job_that_waited_for_the_gpu_is_back_at_its_stage(tmp_path):
    Session = make_sessionmaker(tmp_path / "app.db")
    with Session() as db:
        db.add(Job(id="j1", source="https://x.test/v", presets=["square-1x1"]))
        db.commit()
    track = jobs.Tracker(Session, "j1", 1)

    def stage():
        with Session() as db:
            return db.get(Job, "j1").stage

    track("transcribe", "transcribing")
    track("wait", "waiting for the GPU to transcribe")
    assert stage() == "wait"
    track("resume", "got the GPU after 42s")
    assert stage() == "transcribe"
    with Session() as db:
        logged = db.query(Event).filter_by(job_id="j1").order_by(Event.id).all()
    assert [(e.stage, e.message) for e in logged][-1] == ("transcribe", "got the GPU after 42s")


def test_rejects_unknown_presets_and_non_links(env):
    jobs_url = "/api/jobs"
    unknown = {"sources": ["https://x.test"], "presets": ["nope"]}
    assert env.client.post(jobs_url, json=unknown).status_code == 422
    local_path = {"sources": ["/etc/passwd"], "presets": ["square-1x1"]}
    assert env.client.post(jobs_url, json=local_path).status_code == 422


def test_a_batch_with_one_bad_source_starts_nothing(env):
    batch = {"sources": ["https://x.test/a", "not a link"], "presets": ["square-1x1"]}
    assert env.client.post("/api/jobs", json=batch).status_code == 422
    assert env.client.get("/api/jobs").json() == [] and env.calls == []


def test_failed_run_marks_the_job_failed(env):
    def broken(*args, **kwargs):
        raise RuntimeError("download blocked")

    env.run = broken
    job = env.client.get(f"/api/jobs/{start(env.client)[0]['id']}").json()
    assert job["status"] == "failed"
    assert "download blocked" in job["error"]


def test_regenerate_reuses_the_source_with_new_notes(env):
    first = start(env.client)[0]
    again = env.client.post(
        f"/api/jobs/{first['id']}/regenerate", json={"preset": "shorts-9x16", "notes": "shorter"}
    ).json()
    assert again["parent_id"] == first["id"]
    assert {k: v for k, v in env.calls[-1].items() if k != "labels"} == {
        "source": "https://x.test/v",
        "presets": ["shorts-9x16"],
        "notes": "shorter",
    }


def test_regenerating_keeps_the_earlier_instruction(env):
    response = env.client.post(
        "/api/jobs",
        json={"sources": ["https://x.test/v"], "presets": ["square-1x1"], "notes": "warm look"},
    )
    first = response.json()[0]
    env.client.post(
        f"/api/jobs/{first['id']}/regenerate", json={"preset": "square-1x1", "notes": "start later"}
    )
    assert env.calls[-1]["notes"] == "warm look\nstart later"


def test_preset_edits_are_validated_before_saving(env):
    presets = env.client.get("/api/presets").json()
    preset = next(p for p in presets if p["name"] == "square-1x1")
    preset["max_duration"] = 5
    assert env.client.put("/api/presets/square-1x1", json=preset).status_code == 422

    preset["max_duration"] = 45
    assert env.client.put("/api/presets/square-1x1", json=preset).status_code == 200
    assert "max_duration: 45" in (env.settings.presets_dir / "square-1x1.yaml").read_text()


def test_lists_the_bundled_fonts(env):
    assert "OpenSans-ExtraBold" in env.client.get("/api/fonts").json()


def test_uploads_are_stored_by_content_hash_under_their_own_name(env):
    def upload(name, data):
        return env.client.post("/api/uploads", files={"file": (name, data)})

    first = upload("clip.mp4", b"same bytes").json()
    second = upload("other.mp4", b"same bytes").json()
    assert first["source"] != second["source"]
    assert first["source"].split("/")[0] == second["source"].split("/")[0]
    assert first["source"].endswith("/clip.mp4")
    assert upload("notes.txt", b"x").status_code == 400


def test_an_upload_keeps_the_name_it_was_sent_with_as_its_title(env):
    from agentic_editor.pipeline import resolve_source

    sent = env.client.post(
        "/api/uploads", files={"file": ("Felicità — Al Bano & Romina.mp4", b"video bytes")}
    ).json()
    assert resolve_source(sent["source"], env.settings).title == "Felicità — Al Bano & Romina"


def test_upload_references_cannot_escape_the_upload_folder(env):
    for ref in ["upload:../../etc/passwd", "upload:0123456789abcdef0123/../x.mp4"]:
        body = {"sources": [ref], "presets": ["square-1x1"]}
        assert env.client.post("/api/jobs", json=body).status_code == 422


def test_rendered_video_downloads_with_a_readable_name(env):
    job_id = start(env.client)[0]["id"]
    output_id = env.client.get(f"/api/jobs/{job_id}").json()["outputs"][0]["id"]
    response = env.client.get(f"/api/outputs/{output_id}/video?download=true")
    assert response.content == b"fake video"
    assert 'filename="Sample-song-square-1x1.mp4"' in response.headers["content-disposition"]


def test_cards_get_a_small_thumbnail_and_downloads_the_full_one(env):
    from PIL import Image

    job_id = start(env.client)[0]["id"]
    output_id = env.client.get(f"/api/jobs/{job_id}").json()["outputs"][0]["id"]
    full = env.settings.media_dir / "square-1x1.jpg"
    Image.new("RGB", (1080, 1920), "tan").save(full)
    with env.sessions() as db:
        db.get(Output, output_id).thumbnail = str(full)
        db.commit()
    small = env.client.get(f"/api/outputs/{output_id}/thumbnail?width=480")
    assert Image.open(io.BytesIO(small.content)).size == (480, 853)
    assert "max-age" in small.headers["cache-control"]
    whole = env.client.get(f"/api/outputs/{output_id}/thumbnail")
    assert Image.open(io.BytesIO(whole.content)).size == (1080, 1920)
    assert env.client.get(f"/api/outputs/{output_id}/thumbnail?width=5000").status_code == 422


def test_subtitles_download_next_to_the_video(env):
    job_id = start(env.client)[0]["id"]
    output = env.client.get(f"/api/jobs/{job_id}").json()["outputs"][0]
    assert output["has_subtitles"] is False
    assert env.client.get(f"/api/outputs/{output['id']}/subtitles").status_code == 404

    (env.settings.media_dir / "square-1x1.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n")
    output = env.client.get(f"/api/jobs/{job_id}").json()["outputs"][0]
    assert output["has_subtitles"] is True
    response = env.client.get(f"/api/outputs/{output['id']}/subtitles")
    assert response.text.endswith("hi\n")
    assert 'filename="Sample-song-square-1x1.srt"' in response.headers["content-disposition"]


def add_folder_feed(env, folder, **fields):
    body = {"name": "Drafts", "kind": "folder", "location": str(folder), "presets": ["square-1x1"]}
    return env.client.post("/api/feeds", json={**body, **fields})


def test_a_folder_feed_edits_what_it_holds_into_the_ready_pile(env, tmp_path):
    folder = tmp_path / "drafts"
    folder.mkdir()
    for name in ("one.mp4", "two.mov"):
        (folder / name).write_bytes(b"x")
        os.utime(folder / name, (1000, 1000))
    response = add_folder_feed(env, folder, include_existing=True, notes="warm look")
    assert response.status_code == 200, response.text
    feed = response.json()
    assert feed["counts"] == {"done": 2} and feed["last_result"] == "started 2 new video(s)"
    assert {c["source"] for c in env.calls} == {str(folder / "one.mp4"), str(folder / "two.mov")}
    assert all(c["notes"] == "warm look" for c in env.calls)

    ready = env.client.get("/api/piles/ready").json()
    assert len(ready) == 2 and all(len(j["outputs"]) == 1 for j in ready)
    # Checking again starts nothing: no video is edited twice.
    again = env.client.post(f"/api/feeds/{feed['id']}/check").json()
    assert again["last_result"] == "started 0 new video(s)" and len(env.calls) == 2


def test_a_topic_feed_edits_only_videos_about_it_into_its_folder(env, tmp_path, monkeypatch):

    folder = tmp_path / "clips"
    folder.mkdir()
    for name in ("gta-heist.mp4", "quiz.mp4"):
        (folder / name).write_bytes(b"x")
        os.utime(folder / name, (1000, 1000))

    gate = threading.Event()

    def judge(topic, found, settings=None, router=None):
        assert topic == "GTA 5"
        gate.wait(5)  # still looking when the page has its answer
        return [
            autopilot.Verdict(True, "a heist") if "gta" in e.title else
            autopilot.Verdict(False, "a quiz show")
            for e in found
        ]  # fmt: skip

    monkeypatch.setattr(autopilot, "judge_topic", judge)
    body = {"name": "GTA", "kind": "folder", "location": str(folder), "presets": ["square-1x1"]}
    extra = {"include_existing": True, "topic": "  GTA   5 ", "folder": " GTA-kick "}
    response = env.client.post("/api/feeds", json={**body, **extra})
    assert response.status_code == 200, response.text
    feed = response.json()
    assert (feed["topic"], feed["folder"]) == ("GTA 5", "GTA-kick")
    # The page's answer, or the check's own word once it has listed the folder.
    assert feed["last_result"] in (
        "looking at the feed; this takes a few minutes",
        "looking at the new videos for GTA 5; this takes a few minutes",
    )
    gate.set()
    for _ in range(100):  # looked at on its own, then the job runs
        feed = env.client.get("/api/feeds").json()[0]
        if feed["counts"].get("done"):
            break
        time.sleep(0.05)
    assert feed["last_result"] == "started 1 new video(s) about GTA 5, passed over 1"
    assert feed["counts"] == {"done": 1, "passed over": 1}
    passed = next(i for i in feed["recent"] if i["status"] == "passed over")
    assert passed["title"] == "quiz" and passed["reason"] == "not GTA 5: a quiz show"
    assert [c["source"] for c in env.calls] == [str(folder / "gta-heist.mp4")]

    # In the feed's folder, inside it the day's (the owner sees each day's videos apart).
    folders = {f["name"]: f for f in env.client.get("/api/pile-folders").json()}
    day = autopilot.day_tag()
    assert set(folders) == {"GTA-kick", day}
    assert {f["preset"] for f in folders.values()} == {"square-1x1"}
    assert folders[day]["parent_id"] == folders["GTA-kick"]["id"]
    ready = env.client.get("/api/piles/ready").json()
    assert [o["folder_id"] for j in ready for o in j["outputs"]] == [folders[day]["id"]]

    body = {**{k: feed[k] for k in ("name", "kind", "location", "presets")}, "folder": "a/b"}
    refused = env.client.put(f"/api/feeds/{feed['id']}", json=body)
    assert refused.status_code == 422 and "/" in refused.json()["detail"]
    cleared = env.client.put(f"/api/feeds/{feed['id']}", json={**body, "folder": "  "}).json()
    assert (cleared["topic"], cleared["folder"]) == (None, None)


def test_a_feed_moved_somewhere_else_notes_what_is_already_there(env, tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    for folder in (first, second):
        folder.mkdir()
        (folder / "old.mp4").write_bytes(b"x")
        os.utime(folder / "old.mp4", (1000, 1000))
    feed = add_folder_feed(env, first).json()
    body = {"name": "Drafts", "kind": "folder", "location": str(second), "presets": ["square-1x1"]}
    assert env.client.put(f"/api/feeds/{feed['id']}", json=body).status_code == 200
    again = env.client.post(f"/api/feeds/{feed['id']}/check").json()
    assert again["last_result"].startswith("1 video(s) already there") and env.calls == []


def test_an_instagram_account_feed_is_looked_through_without_holding_the_page(env, monkeypatch):

    reels = [autopilot.Entry("Instagram-OLD", "Adele old", "https://www.instagram.com/reel/OLD/")]
    gate = threading.Event()

    def instagram_entries(handle):
        assert handle == "adele___official"
        gate.wait(5)  # the search engines take their time: the page has its answer by then
        return list(reels)

    monkeypatch.setattr(autopilot, "instagram_entries", instagram_entries)
    body = {
        "name": "adele",
        "kind": "link",
        "location": "https://www.instagram.com/adele___official?cplk=NWl5aXJoMmxpMDV1",
        "presets": ["square-1x1"],
    }
    response = env.client.post("/api/feeds", json=body)
    assert response.status_code == 200, response.text
    feed = response.json()
    assert feed["last_result"] == "looking for the account's reels; this takes a minute"

    def result():
        for _ in range(100):
            now = env.client.get("/api/feeds").json()[0]["last_result"]
            if not now.startswith("looking"):
                return now
            time.sleep(0.05)
        raise AssertionError("the check never finished")

    gate.set()
    assert result() == "1 video(s) already there; only new ones will be edited"
    reels.insert(
        0, autopilot.Entry("Instagram-NEW", "Adele new", "https://www.instagram.com/reel/NEW/")
    )
    env.client.post(f"/api/feeds/{feed['id']}/check")
    assert result() == "started 1 new video(s)"
    for _ in range(100):  # the job starts once the check has noted it
        if env.calls:
            break
        time.sleep(0.05)
    assert [c["source"] for c in env.calls] == ["https://www.instagram.com/reel/NEW/"]


def test_outputs_with_doubts_need_a_look_until_the_editor_says_otherwise(env):
    def doubtful(source, presets, settings, backends, notes, progress, run_id):
        result = env_run(source, presets, settings, backends, notes, progress)
        result.outputs[0].confidence, result.outputs[0].doubts = 0.8, ["8s without voice at 18s"]
        return result

    env_run = env.run
    env.run = doubtful
    start(env.client)
    assert env.client.get("/api/piles").json() == {"ready": 0, "look": 1}
    (job,) = env.client.get("/api/piles/look").json()
    output_id = job["outputs"][0]["id"]

    env.client.post(f"/api/outputs/{output_id}/verdict", json={"verdict": "approved"})
    assert env.client.get("/api/piles").json() == {"ready": 1, "look": 0}
    env.client.post(f"/api/outputs/{output_id}/verdict", json={"verdict": "posted"})
    assert env.client.get("/api/piles").json() == {"ready": 0, "look": 0}


def add_outputs(env, count: int) -> None:
    with env.sessions() as db:
        for i in range(count):
            job = Job(source=f"https://x.test/{i}", presets=["square-1x1"], status="done")
            db.add(job)
            db.flush()
            doubts = ["8s without voice"] if i % 2 else []
            db.add(Output(job_id=job.id, preset="square-1x1", path=f"/x/{i}.mp4", duration=20,
                          planner="fake-model", edl={}, doubts=doubts))  # fmt: skip
        db.commit()


def queries(env, url: str) -> int:
    engine, count = env.sessions.kw["bind"], [0]

    def counted(*args):
        count[0] += 1

    event.listen(engine, "before_cursor_execute", counted)
    assert env.client.get(url).status_code == 200
    event.remove(engine, "before_cursor_execute", counted)
    return count[0]


def test_lists_take_the_same_few_queries_however_long_they_are(env):
    urls = ["/api/jobs", "/api/piles", "/api/piles/ready", "/api/piles/look", "/api/feeds"]
    add_outputs(env, 3)
    few = [queries(env, url) for url in urls]
    add_outputs(env, 30)
    assert [queries(env, url) for url in urls] == few


def test_the_piles_sort_outputs_as_each_output_says(env):
    with env.sessions() as db:
        job = Job(source="https://x.test/v", presets=["square-1x1"], status="done")
        db.add(job)
        db.flush()
        for verdict in (None, "approved", "posted", "dismissed"):
            for doubts in ([], ["a doubt"]):
                for issues in ([], ["an issue"]):
                    db.add(Output(job_id=job.id, preset="square-1x1", path="/x.mp4", duration=1,
                                  planner="m", edl={}, verdict=verdict, doubts=doubts,
                                  issues=issues))  # fmt: skip
        db.commit()
        outputs = db.query(Output).all()
        expected = {pile: {o.id for o in outputs if o.pile == pile} for pile in ("ready", "look")}
    for pile, ids in expected.items():
        listed = env.client.get(f"/api/piles/{pile}").json()
        assert {j["outputs"][0]["id"] for j in listed} == ids
    counts = env.client.get("/api/piles").json()
    assert counts == {pile: len(ids) for pile, ids in expected.items()}


def test_folders_inside_a_presets_folder_sort_its_videos(env):
    add_outputs(env, 3)  # square-1x1: two ready, one needs a look
    client = env.client
    ready = [j["outputs"][0] for j in client.get("/api/piles/ready").json()]
    (look,) = [j["outputs"][0] for j in client.get("/api/piles/look").json()]
    assert all(o["folder_id"] is None for o in [*ready, look])

    made = client.post("/api/pile-folders", json={"preset": "square-1x1", "name": "  Monday  "})
    monday = made.json()
    assert made.status_code == 200 and monday["name"] == "Monday" and monday["parent_id"] is None
    inner = client.post(
        "/api/pile-folders",
        json={"preset": "square-1x1", "parent_id": monday["id"], "name": "Funny"},
    )
    funny = inner.json()
    assert funny["parent_id"] == monday["id"]
    # Two folders side by side can't share a name; the same name elsewhere is fine.
    again = {"preset": "square-1x1", "name": "monday"}
    assert client.post("/api/pile-folders", json=again).status_code == 409
    other = client.post("/api/pile-folders", json={"preset": "vocal-music-9x16", "name": "Monday"})
    assert other.status_code == 200
    # A folder holds only its own preset's videos and folders.
    wrong = {"preset": "vocal-music-9x16", "parent_id": monday["id"], "name": "x"}
    assert client.post("/api/pile-folders", json=wrong).status_code == 422
    moved = client.post(f"/api/outputs/{ready[0]['id']}/folder",
                        json={"folder_id": other.json()["id"]})  # fmt: skip
    assert moved.status_code == 422
    blank = client.post("/api/pile-folders", json={"preset": "square-1x1", "name": " "})
    assert blank.status_code == 422
    assert client.post("/api/outputs/1/folder", json={"folder_id": 9999}).status_code == 404

    # Videos go in; one keeps its folder when it moves from "needs a look" to ready.
    put = client.post(f"/api/outputs/{ready[0]['id']}/folder", json={"folder_id": funny["id"]})
    assert put.json()["outputs"][0]["folder_id"] == funny["id"]
    client.post(f"/api/outputs/{look['id']}/folder", json={"folder_id": monday["id"]})
    client.post(f"/api/outputs/{look['id']}/verdict", json={"verdict": "approved"})
    placed = {j["outputs"][0]["id"]: j["outputs"][0]["folder_id"]
              for j in client.get("/api/piles/ready").json()}  # fmt: skip
    assert placed == {ready[0]["id"]: funny["id"], ready[1]["id"]: None, look["id"]: monday["id"]}

    renamed = client.patch(f"/api/pile-folders/{funny['id']}", json={"name": "Funny ones"})
    assert renamed.json()["name"] == "Funny ones"
    names = {f["name"] for f in client.get("/api/pile-folders").json()}
    assert names == {"Monday", "Funny ones"}  # and vocal's Monday
    assert len(client.get("/api/pile-folders").json()) == 3

    # Deleting a folder moves what it holds up into the folder it was in.
    assert client.delete(f"/api/pile-folders/{monday['id']}").status_code == 200
    placed = {j["outputs"][0]["id"]: j["outputs"][0]["folder_id"]
              for j in client.get("/api/piles/ready").json()}  # fmt: skip
    assert placed[look["id"]] is None and placed[ready[0]["id"]] == funny["id"]
    left = {f["id"]: f for f in client.get("/api/pile-folders").json()}
    assert monday["id"] not in left and left[funny["id"]]["parent_id"] is None
    # Out of a folder again.
    out = client.post(f"/api/outputs/{ready[0]['id']}/folder", json={"folder_id": None})
    assert out.json()["outputs"][0]["folder_id"] is None


def test_cut_videos_and_folders_are_pasted_into_another_folder(env):
    add_outputs(env, 4)
    client = env.client
    videos = [j["outputs"][0]["id"] for j in client.get("/api/piles/ready").json()]
    videos += [j["outputs"][0]["id"] for j in client.get("/api/piles/look").json()]

    def make(name, parent=None, preset="square-1x1"):
        body = {"preset": preset, "name": name, "parent_id": parent}
        made = client.post("/api/pile-folders", json=body)
        assert made.status_code == 200, made.text
        return made.json()["id"]

    a, b = make("A"), make("B")
    a1 = make("Inner", a)

    def paste(**body):
        return client.post("/api/pile-folders/paste", json={"preset": "square-1x1", **body})

    # Two videos (one from each pile) and a folder into B, all at once.
    done = paste(output_ids=[videos[0], videos[-1]], folder_ids=[a1], to=b)
    assert done.json() == {"videos": 2, "folders": 1}
    placed = {
        j["outputs"][0]["id"]: j["outputs"][0]["folder_id"]
        for pile in ("ready", "look")
        for j in client.get(f"/api/piles/{pile}").json()
    }
    assert placed[videos[0]] == b and placed[videos[-1]] == b and placed[videos[1]] is None
    folders = {f["id"]: f for f in client.get("/api/pile-folders").json()}
    assert folders[a1]["parent_id"] == b
    # Back out to the preset's folder.
    assert paste(output_ids=[videos[0]], to=None).json() == {"videos": 1, "folders": 0}
    # A folder can't go inside itself or a folder inside it.
    assert paste(folder_ids=[b], to=b).status_code == 422
    assert paste(folder_ids=[b], to=a1).status_code == 422
    # Names can't clash beside each other: another "Inner" can't join B's.
    other_inner = make("Inner", a)
    clash = paste(folder_ids=[other_inner], to=b)
    assert clash.status_code == 409 and "Inner" in clash.json()["detail"]
    assert folders[a1]["parent_id"] == b  # nothing moved by the refused paste
    # Another preset's folder or video: refused, and nothing moves.
    vocal = make("V", preset="vocal-music-9x16")
    assert paste(output_ids=[videos[1]], to=vocal).status_code == 422
    assert paste(folder_ids=[vocal], to=None).status_code == 422
    assert paste(output_ids=[videos[1]], folder_ids=[a], to=b).json() == {"videos": 1, "folders": 1}
    assert paste().status_code == 422  # nothing to paste
    assert paste(output_ids=[999999], to=None).status_code == 404


def test_an_employee_sees_and_uses_only_their_own_pile_folders(env):
    _, riya = employee(env, presets=["square-1x1"])
    mine = env.client.post("/api/pile-folders", json={"preset": "square-1x1", "name": "Boss"})
    theirs = riya.post("/api/pile-folders", json={"preset": "square-1x1", "name": "Riya's"})
    assert theirs.status_code == 200
    assert [f["name"] for f in riya.get("/api/pile-folders").json()] == ["Riya's"]
    # The admin sees everyone's.
    assert {f["name"] for f in env.client.get("/api/pile-folders").json()} == {"Boss", "Riya's"}
    boss = mine.json()["id"]
    assert riya.patch(f"/api/pile-folders/{boss}", json={"name": "x"}).status_code == 404
    assert riya.delete(f"/api/pile-folders/{boss}").status_code == 404
    inside = {"preset": "square-1x1", "parent_id": boss, "name": "x"}
    assert riya.post("/api/pile-folders", json=inside).status_code == 404
    # The admin's own video can't be moved by the employee.
    add_outputs(env, 1)
    (job,) = env.client.get("/api/piles/ready").json()
    moved = riya.post(f"/api/outputs/{job['outputs'][0]['id']}/folder",
                      json={"folder_id": theirs.json()["id"]})  # fmt: skip
    assert moved.status_code == 404


def test_feeds_are_checked_before_they_are_saved(env, tmp_path):
    assert add_folder_feed(env, tmp_path / "missing").status_code == 422
    link = {"name": "x", "kind": "link", "location": "not a link", "presets": ["square-1x1"]}
    assert env.client.post("/api/feeds", json=link).status_code == 422
    assert add_folder_feed(env, tmp_path, active_from=23).status_code == 422
    assert add_folder_feed(env, tmp_path, active_from=7, active_to=7).status_code == 422
    assert add_folder_feed(env, tmp_path, presets=["nope"]).status_code == 422


def learned(client, **body) -> dict:
    response = client.post("/api/styles", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "queued"
    return client.get(f"/api/styles/{response.json()['id']}").json()


def test_a_style_is_learned_into_a_draft_preset_that_is_not_saved(env):
    draft = learned(env.client, source="https://x.test/reel")
    assert draft["status"] == "done" and draft["notes"] == ["Captions: none"]
    # Named after its label, without taking the name of a preset that exists.
    assert draft["preset"]["name"] == "shorts-9x16-2"
    assert "shorts-9x16-2" not in {p["name"] for p in env.client.get("/api/presets").json()}
    assert learned(env.client, source="https://x.test/r", name="mine")["preset"]["name"] == "mine"


def test_a_reel_that_cannot_be_learned_from_says_why(env):
    draft = learned(env.client, source="https://x.test/broken")
    assert draft["status"] == "failed" and "no picture in it" in draft["error"]
    assert env.client.post("/api/styles", json={"source": "/home/x.mp4"}).status_code == 422
    bad_name = {"source": "https://x.test/r", "name": "Not A Name"}
    assert env.client.post("/api/styles", json=bad_name).status_code == 422
    assert env.client.get("/api/styles/nope").status_code == 404


def test_a_job_with_some_versions_failed_is_done_and_says_which(env):
    made = env.run

    def partly(*args, run_id=None):
        result = made(*args)
        result.failures.append("vocal-music-9x16: RuntimeError: encoder crashed")
        return result

    env.run = partly
    created = start(env.client, presets=["square-1x1"])
    job = env.client.get(f"/api/jobs/{created[0]['id']}").json()
    assert job["status"] == "done" and len(job["outputs"]) == 1
    assert job["error"] == "vocal-music-9x16: RuntimeError: encoder crashed"


def employee(env, name="riya", password="employee-pass-1", presets=None):
    """An employee made by the admin, and a client signed in as them. The admin sends them
    `presets` (every one of the admin's when None)."""
    made = env.client.post("/api/admin/users", json={"username": name, "password": password})
    assert made.status_code == 200, made.text
    if presets is None:
        presets = [p["name"] for p in env.client.get("/api/presets").json()]
    for preset in presets:
        sent = env.client.post(f"/api/presets/{preset}/share", json={"to": [made.json()["id"]]})
        assert sent.json()["sent_to"] == [name], sent.text
    made = next(a for a in env.client.get("/api/admin/users").json() if a["username"] == name)
    client = TestClient(env.client.app)
    login = client.post("/api/login", json={"username": name, "password": password})
    assert login.status_code == 200, login.text
    return made, client


def test_a_new_employee_sees_only_the_presets_the_admin_sends_them(env):
    account, riya = employee(env, presets=[])
    assert account["role"] == "member" and account["presets"] == 0
    assert riya.get("/api/presets").json() == []
    env.client.post("/api/presets/square-1x1/share", json={"to": [account["id"]]})
    assert [p["name"] for p in riya.get("/api/presets").json()] == ["square-1x1"]


def test_an_employees_copy_of_a_preset_is_their_own(env):
    account, riya = employee(env)
    assert account["role"] == "member" and account["presets"] > 0
    assert riya.get("/api/me").json()["role"] == "member"
    mine = {p["name"]: p for p in riya.get("/api/presets").json()}
    preset = mine["square-1x1"] | {"label": "Riya's square"}
    assert riya.put("/api/presets/square-1x1", json=preset).status_code == 200
    # The admin's own preset is untouched; theirs is changed, and the admin can see it.
    admins = {p["name"]: p for p in env.client.get("/api/presets").json()}
    assert admins["square-1x1"]["label"] != "Riya's square"
    theirs = env.client.get(f"/api/presets?owner={account['id']}").json()
    assert {p["name"]: p for p in theirs}["square-1x1"]["label"] == "Riya's square"


def test_the_admin_edits_and_deletes_an_employees_presets(env):
    account, riya = employee(env)
    preset = env.client.get(f"/api/presets?owner={account['id']}").json()[0]
    edited = preset | {"label": "Set by the admin"}
    url = f"/api/presets/{preset['name']}?owner={account['id']}"
    assert env.client.put(url, json=edited).status_code == 200
    labels = {p["name"]: p["label"] for p in riya.get("/api/presets").json()}
    assert labels[preset["name"]] == "Set by the admin"
    assert env.client.delete(url).status_code == 200
    assert preset["name"] not in {p["name"] for p in riya.get("/api/presets").json()}


def test_the_admin_ticks_which_presets_one_employee_has(env):
    account, riya = employee(env, presets=[])
    mine = [p["name"] for p in env.client.get("/api/presets").json()]
    assert len(mine) >= 2
    url = f"/api/admin/users/{account['id']}/presets"
    assert not any(p["has"] for p in env.client.get(url).json()["presets"])
    # One of their own, which assigning never touches.
    own = env.client.get("/api/presets").json()[0] | {"label": "Riya's own"}
    assert riya.put("/api/presets/riya-own", json=own).status_code == 200

    shown = env.client.put(url, json={"names": mine[:2]}).json()
    assert [p["name"] for p in shown["presets"] if p["has"]] == mine[:2]
    assert shown["own"] == [{"name": "riya-own", "label": "Riya's own"}]
    assert {p["name"] for p in riya.get("/api/presets").json()} == {*mine[:2], "riya-own"}

    # Their edits survive being assigned again; replace brings the admin's version back.
    edited = riya.get("/api/presets").json()
    first = next(p for p in edited if p["name"] == mine[0]) | {"label": "Riya's edit"}
    riya.put(f"/api/presets/{mine[0]}", json=first)
    env.client.put(url, json={"names": [mine[0]]})
    labels = {p["name"]: p["label"] for p in riya.get("/api/presets").json()}
    assert labels == {mine[0]: "Riya's edit", "riya-own": "Riya's own"}
    env.client.put(url, json={"names": [mine[0]], "replace": True})
    labels = {p["name"]: p["label"] for p in riya.get("/api/presets").json()}
    assert labels[mine[0]] != "Riya's edit"


def test_presets_are_assigned_only_to_employees_and_only_the_admins(env):
    account, riya = employee(env, presets=[])
    me = env.client.get("/api/me").json()
    url = f"/api/admin/users/{account['id']}/presets"
    assert env.client.put(url, json={"names": ["nope"]}).status_code == 422
    assert env.client.get(f"/api/admin/users/{me['id']}/presets").status_code == 422
    assert riya.get(url).status_code == 403
    assert riya.put(url, json={"names": []}).status_code == 403


def test_an_employee_cant_reach_anyone_elses_presets_or_the_people_page(env):
    first, _ = employee(env, "riya")
    _, aman = employee(env, "aman")
    me = env.client.get("/api/me").json()
    for owner in (first["id"], me["id"]):
        assert aman.get(f"/api/presets?owner={owner}").status_code == 403
    assert aman.get("/api/admin/users").status_code == 403
    made = aman.post("/api/admin/users", json={"username": "x-man", "password": "12345678"})
    assert made.status_code == 403


def test_an_employee_sees_only_their_own_jobs_and_the_admin_sees_who_made_each(env):
    _, riya = employee(env)
    admins_job = start(env.client)[0]["id"]
    preset = {p["name"]: p for p in riya.get("/api/presets").json()}["square-1x1"]
    riya.put("/api/presets/square-1x1", json=preset | {"label": "Riya's square"})
    riyas_job = start(riya)[0]["id"]
    assert env.calls[-1]["labels"] == ["Riya's square"]  # run with her own preset
    assert [j["id"] for j in riya.get("/api/jobs").json()] == [riyas_job]
    assert riya.get(f"/api/jobs/{admins_job}").status_code == 404
    output = env.client.get(f"/api/jobs/{admins_job}").json()["outputs"][0]["id"]
    assert riya.get(f"/api/outputs/{output}/video").status_code == 404
    seen = {j["id"]: j["owner"] for j in env.client.get("/api/jobs").json()}
    assert seen[riyas_job] == "riya" and seen[admins_job] == "admin"
    assert riya.get("/api/jobs").json()[0]["owner"] is None


def test_a_new_password_signs_the_employee_out_everywhere(env):
    account, riya = employee(env)
    reset = env.client.post(
        f"/api/admin/users/{account['id']}/password", json={"password": "brand-new-pass"}
    )
    assert reset.status_code == 200
    assert riya.get("/api/me").status_code == 401
    again = riya.post("/api/login", json={"username": "riya", "password": "brand-new-pass"})
    assert again.status_code == 200


def test_removing_an_employee_keeps_their_jobs_for_the_admin_unless_asked(env):
    account, riya = employee(env)
    job = start(riya)[0]["id"]
    assert env.client.delete(f"/api/admin/users/{account['id']}").status_code == 200
    assert riya.get("/api/me").status_code == 401
    assert env.client.get(f"/api/jobs/{job}").json()["owner"] == "admin"
    other, aman = employee(env, "aman")
    gone = start(aman)[0]["id"]
    assert env.client.delete(f"/api/admin/users/{other['id']}?delete_work=true").status_code == 200
    assert env.client.get(f"/api/jobs/{gone}").status_code == 404


def test_the_web_makes_employees_unless_asked_and_never_removes_an_admin(env):
    me = env.client.get("/api/me").json()
    assert env.client.delete(f"/api/admin/users/{me['id']}").status_code == 422
    made = env.client.post("/api/admin/users", json={"username": "boss", "password": "12345678"})
    assert made.json()["role"] == "member"
    short = env.client.post("/api/admin/users", json={"username": "kid", "password": "short"})
    assert short.status_code == 422


def test_an_admin_is_made_from_the_web_only_with_the_admins_own_password(env, monkeypatch):
    monkeypatch.setattr(api, "FAILED_LOGIN_DELAY", 0)
    ask = {"username": "arham", "password": "arham-pass-1", "role": "admin"}
    assert env.client.post("/api/admin/users", json=ask).status_code == 403
    wrong = env.client.post("/api/admin/users", json=ask | {"my_password": "nope"})
    assert wrong.status_code == 403 and "your password" in wrong.json()["detail"]
    assert "arham" not in [a["username"] for a in env.client.get("/api/admin/users").json()]
    made = env.client.post("/api/admin/users", json=ask | {"my_password": PASSWORD})
    assert made.status_code == 200 and made.json()["role"] == "admin"
    # The new admin signs in, runs the People page, and shares the admin's presets.
    arham = TestClient(env.client.app)
    signed_in = arham.post("/api/login", json={"username": "arham", "password": "arham-pass-1"})
    assert signed_in.status_code == 200
    assert arham.get("/api/me").json()["role"] == "admin"
    assert arham.get("/api/admin/users").status_code == 200
    shared = {p["name"] for p in env.client.get("/api/presets").json()}
    assert {p["name"] for p in arham.get("/api/presets").json()} == shared
    # An employee can't make one, password or not.
    _, riya = employee(env, presets=[])
    sneaky = ask | {"username": "riya2", "my_password": "employee-pass-1"}
    assert riya.post("/api/admin/users", json=sneaky).status_code == 403


def test_wrong_passwords_for_making_an_admin_wait_like_wrong_logins(env, monkeypatch):
    monkeypatch.setattr(api, "FAILED_LOGIN_DELAY", 0)
    now = [1000.0]
    env.client.app.state.logins.clock = lambda: now[0]
    ask = {"username": "arham", "password": "arham-pass-1", "role": "admin", "my_password": "x"}
    for _ in range(5):
        assert env.client.post("/api/admin/users", json=ask).status_code == 403
    right = ask | {"my_password": PASSWORD}
    assert env.client.post("/api/admin/users", json=right).status_code == 429
    now[0] += 31
    assert env.client.post("/api/admin/users", json=right).status_code == 200


def test_another_admins_password_changes_only_with_the_admins_own(env, monkeypatch):
    monkeypatch.setattr(api, "FAILED_LOGIN_DELAY", 0)
    ask = {"username": "arham", "password": "arham-pass-1", "role": "admin"}
    other = env.client.post("/api/admin/users", json=ask | {"my_password": PASSWORD}).json()
    url = f"/api/admin/users/{other['id']}/password"
    assert env.client.post(url, json={"password": "taken-over-1"}).status_code == 403
    changed = env.client.post(url, json={"password": "new-pass-11", "my_password": PASSWORD})
    assert changed.status_code == 200
    arham = TestClient(env.client.app)
    signed_in = arham.post("/api/login", json={"username": "arham", "password": "new-pass-11"})
    assert signed_in.status_code == 200


def test_only_the_primary_account_makes_changes_and_removes_admins(env, monkeypatch):
    from agentic_editor import accounts
    from agentic_editor.db import User

    monkeypatch.setattr(api, "FAILED_LOGIN_DELAY", 0)
    boss = env.client
    me = boss.get("/api/me").json()
    assert me["primary"] is True  # the first admin, until one is marked
    mine = {"my_password": PASSWORD}
    ask = {"username": "arham", "password": "arham-pass-1", "role": "admin"}
    arham_id = boss.post("/api/admin/users", json=ask | mine).json()["id"]
    listed = {a["username"]: a for a in boss.get("/api/admin/users").json()}
    assert listed[me["user"]]["primary"] and not listed["arham"]["primary"]

    # Another admin: runs employees as before, but no admin's account.
    arham = TestClient(boss.app)
    arham.post("/api/login", json={"username": "arham", "password": "arham-pass-1"})
    theirs = {"my_password": "arham-pass-1"}
    assert arham.get("/api/me").json()["primary"] is False
    no = arham.post("/api/admin/users", json=ask | {"username": "prajjwal"} | theirs)
    assert no.status_code == 403 and "primary account" in no.json()["detail"]
    url = f"/api/admin/users/{me['id']}"
    assert (
        arham.post(f"{url}/password", json={"password": "taken-over-1"} | theirs).status_code == 403
    )
    assert arham.post(f"{url}/role", json={"role": "member"} | theirs).status_code == 403
    assert arham.request("DELETE", url, json=theirs).status_code == 403
    staff = arham.post("/api/admin/users", json={"username": "riya", "password": "riya-pass-1"})
    assert staff.status_code == 200 and staff.json()["role"] == "member"
    riya_url = f"/api/admin/users/{staff.json()['id']}"
    assert arham.post(f"{riya_url}/password", json={"password": "riya-pass-2"}).status_code == 200
    # Its own password it may change, with its own typed again.
    own = arham.post(f"/api/admin/users/{arham_id}/password",
                     json={"password": "arham-pass-2"} | theirs)  # fmt: skip
    assert own.status_code == 200

    # The primary account: an admin to an employee and back, with its own password.
    arham_url = f"/api/admin/users/{arham_id}"
    assert boss.post(f"{arham_url}/role", json={"role": "member"}).status_code == 403
    down = boss.post(f"{arham_url}/role", json={"role": "member"} | mine)
    assert down.status_code == 200 and down.json()["role"] == "member"
    up = boss.post(f"{arham_url}/role", json={"role": "admin"} | mine)
    assert up.json()["role"] == "admin"
    assert boss.post(f"{url}/role", json={"role": "member"} | mine).status_code == 422  # itself
    # Its password, and removing it: their work comes to the primary account.
    assert (
        boss.post(f"{arham_url}/password", json={"password": "arham-pass-3"} | mine).status_code
        == 200
    )
    with env.sessions() as db:
        db.add(Job(source="https://x.test/a", presets=["square-1x1"], status="done",
                   owner_id=arham_id))  # fmt: skip
        db.commit()
    assert boss.request("DELETE", arham_url, json={"my_password": "nope"}).status_code == 403
    assert boss.request("DELETE", arham_url, json=mine).status_code == 200
    with env.sessions() as db:
        assert db.get(User, arham_id) is None
        assert db.query(Job).filter(Job.source == "https://x.test/a").one().owner_id == me["id"]
        # Never the primary account itself, from anywhere.
        primary = db.get(User, me["id"])
        with pytest.raises(accounts.AccountError, match="primary"):
            accounts.remove(db, primary, env.settings.presets_dir)


def test_the_primary_account_is_marked_and_handed_over_on_the_computer(env):
    from agentic_editor import accounts
    from agentic_editor.db import User

    with env.sessions() as db:
        first = accounts.primary(db)
        other = accounts.create(
            db, "prajjwal", "prajjwal-pass-1", "admin", env.settings.presets_dir
        )
        staff = accounts.create(db, "riya", "riya-pass-12", "member", env.settings.presets_dir)
        assert accounts.is_primary(db, first) and not accounts.is_primary(db, other)
        with pytest.raises(accounts.AccountError, match="only an admin"):
            accounts.set_primary(db, staff)
        accounts.set_primary(db, other)
        assert accounts.primary(db).id == other.id and not db.get(User, first.id).is_primary
        with pytest.raises(accounts.AccountError, match="primary"):
            accounts.set_role(db, other, "member", env.settings.presets_dir)
    assert env.client.get("/api/me").json()["primary"] is False


def test_only_the_admin_watches_a_folder_on_the_computer(env, tmp_path):
    _, riya = employee(env)
    feed = {"name": "mine", "kind": "folder", "location": str(tmp_path), "presets": ["square-1x1"]}
    assert riya.post("/api/feeds", json=feed).status_code == 403


def test_a_job_or_feed_takes_one_preset(env):
    body = {"sources": ["https://x.test/v"], "presets": ["square-1x1", "shorts-9x16"]}
    assert env.client.post("/api/jobs", json=body).status_code == 422
    feed = {
        "name": "two",
        "kind": "link",
        "location": "https://x.test/c",
        "presets": ["square-1x1", "shorts-9x16"],
    }
    assert env.client.post("/api/feeds", json=feed).status_code == 422


def test_songs_to_compare_are_one_job_of_all_their_links(env):
    save_preset(
        Preset(name="three", label="3 songs", min_duration=45, max_duration=66,
               songs={"enabled": True}),
        env.settings.presets_dir,
    )  # fmt: skip
    links = [f"https://x.test/{n}" for n in (1, 2, 3)]
    for wrong in (links[:2], [*links, "https://x.test/4"], [links[0], links[0], links[1]]):
        refused = env.client.post("/api/jobs", json={"sources": wrong, "presets": ["three"]})
        assert refused.status_code == 422 and "3 different links" in refused.json()["detail"]
    made = env.client.post("/api/jobs", json={"sources": links, "presets": ["three"]}).json()
    assert len(made) == 1 and made[0]["source"].split("\n") == links
    assert [c["source"] for c in env.calls] == ["\n".join(links)]
    again = env.client.post(f"/api/jobs/{made[0]['id']}/regenerate", json={"preset": "three"})
    assert again.json()["source"].split("\n") == links
    feed = {"name": "one", "kind": "link", "location": "https://x.test/c", "presets": ["three"]}
    refused = env.client.post("/api/feeds", json=feed)
    assert refused.status_code == 422 and "one video at a time" in refused.json()["detail"]


def test_the_admin_sends_a_preset_only_to_the_employees_chosen(env):
    riyas_account, riya = employee(env, "riya", presets=[])
    _, aman = employee(env, "aman", presets=[])
    sent = env.client.post("/api/presets/square-1x1/share", json={"to": [riyas_account["id"]]})
    assert sent.json()["sent_to"] == ["riya"]
    assert [p["name"] for p in riya.get("/api/presets").json()] == ["square-1x1"]
    assert aman.get("/api/presets").json() == []
    me = env.client.get("/api/me").json()["id"]
    for to in ([], [me], ["no-such-id"]):
        refused = env.client.post("/api/presets/square-1x1/share", json={"to": to})
        assert refused.status_code == 422
    assert aman.get("/api/presets").json() == []


def test_the_admin_sends_a_preset_to_every_employee(env):
    _, riya = employee(env, "riya")
    _, aman = employee(env, "aman")
    riyas = {p["name"]: p for p in riya.get("/api/presets").json()}["square-1x1"]
    riya.put("/api/presets/square-1x1", json=riyas | {"label": "Riya's own"})
    mine = {p["name"]: p for p in env.client.get("/api/presets").json()}["square-1x1"]
    env.client.put("/api/presets/square-1x1", json=mine | {"label": "New house style"})
    sent = env.client.post("/api/presets/square-1x1/share").json()
    assert sorted(sent["sent_to"]) == ["aman", "riya"]
    for client in (riya, aman):
        labels = {p["name"]: p["label"] for p in client.get("/api/presets").json()}
        assert labels["square-1x1"] == "New house style"
    assert riya.post("/api/presets/square-1x1/share").status_code == 403
    assert env.client.post("/api/presets/no-such/share").status_code == 404


class CaptionRouter:
    """A ModelRouter whose planner is never asked: the caption steps are faked."""

    def planner(self):
        from contextlib import nullcontext

        return nullcontext(SimpleNamespace(context=None))


def fake_captions(monkeypatch, env, fail=False):
    from agentic_editor import caption

    def identify(llm, title, description, headline):
        if fail:
            raise caption.CaptionError("the video doesn't say which song it is")
        return "Felicità", "Al Bano & Romina Power"

    monkeypatch.setattr(caption, "identify", identify)
    monkeypatch.setattr(caption, "gather", lambda *args: caption.Sources())
    monkeypatch.setattr(jobs, "heard_song", lambda *args: None)  # Shazam doesn't know it
    monkeypatch.setattr(
        caption,
        "write",
        lambda *args, **kwargs: caption.Written(
            "Un éxito de 1982 🎵", [{"title": "Felicità", "url": "u"}], []
        ),
    )
    monkeypatch.setattr(
        jobs,
        "write_caption",
        lambda output_id: jobs.run_caption(output_id, env.sessions, env.settings, CaptionRouter()),
    )


def test_a_caption_is_written_when_asked_for_from_the_video(env, monkeypatch):
    fake_captions(monkeypatch, env)
    (job,) = start(env.client)
    output = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]
    assert output["caption_status"] is None  # square-1x1 doesn't write one by itself
    response = env.client.post(f"/api/outputs/{output['id']}/caption")
    assert response.status_code == 200
    written = env.client.get(f"/api/outputs/{output['id']}").json()["outputs"][0]
    assert written["caption_status"] == "done" and written["caption"] == "Un éxito de 1982 🎵"
    assert written["caption_sources"] == [{"title": "Felicità", "url": "u"}]
    assert written["caption_notes"] == []


def test_a_preset_that_wants_captions_gets_one_after_every_render(env, monkeypatch):
    fake_captions(monkeypatch, env)
    (job,) = start(env.client, presets=("song-stories-es-9x16",))
    output = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]
    assert output["caption_status"] == "done"


def test_a_reel_that_names_its_song_writes_the_caption_about_it(env, monkeypatch):
    from agentic_editor import caption

    fake_captions(monkeypatch, env, fail=True)  # the model would have to guess: it can't
    asked = []
    monkeypatch.setattr(
        caption,
        "gather",
        lambda song, artist, *args: asked.append((song, artist)) or caption.Sources(),
    )
    run = env.run

    def named_run(*args, **kwargs):
        result = run(*args, **kwargs)
        for out in result.outputs:
            out.song = ("Felicità", "Al Bano & Romina Power")
        return result

    env.run = named_run
    (job,) = start(env.client, presets=("song-stories-es-9x16",))
    output = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]
    assert output["caption_status"] == "done"
    assert (output["caption_song"], output["caption_artist"]) == asked[0]
    assert asked == [("Felicità", "Al Bano & Romina Power")]


def test_an_unnamed_song_shazam_doesnt_know_is_written_about_from_the_video(env, monkeypatch):
    from agentic_editor import caption

    fake_captions(monkeypatch, env, fail=True)
    monkeypatch.setattr(
        jobs,
        "caption_from_video",
        lambda *args: caption.Written("Un barco en el mar 🌊 ⛵", [{"title": "v", "url": ""}], []),
    )
    (job,) = start(env.client)
    output_id = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]["id"]
    env.client.post(f"/api/outputs/{output_id}/caption")
    output = env.client.get(f"/api/outputs/{output_id}").json()["outputs"][0]
    assert output["caption_status"] == "done" and output["caption"] == "Un barco en el mar 🌊 ⛵"
    assert output["caption_notes"] == [
        "the video doesn't say which song it is and Shazam didn't recognise it: written about "
        "what the video shows"
    ]


def test_a_caption_that_cant_be_written_says_why(env, monkeypatch):
    from agentic_editor import caption

    fake_captions(monkeypatch, env, fail=True)

    def blind(*args):
        raise caption.CaptionError("nothing is known about the video to write from")

    monkeypatch.setattr(jobs, "caption_from_video", blind)
    (job,) = start(env.client)
    output_id = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]["id"]
    env.client.post(f"/api/outputs/{output_id}/caption")
    output = env.client.get(f"/api/outputs/{output_id}").json()["outputs"][0]
    assert output["caption_status"] == "failed"
    assert output["caption_notes"] == ["nothing is known about the video to write from"]


def test_a_song_named_by_hand_is_the_one_the_caption_is_about(env, monkeypatch):
    from agentic_editor import caption

    fake_captions(monkeypatch, env, fail=True)
    asked = []
    monkeypatch.setattr(
        caption,
        "gather",
        lambda song, artist, *args: asked.append((song, artist)) or caption.Sources(),
    )
    (job,) = start(env.client)
    output_id = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]["id"]
    env.client.post(f"/api/outputs/{output_id}/caption")
    assert (
        env.client.get(f"/api/outputs/{output_id}").json()["outputs"][0]["caption_status"]
        == "failed"
    )

    named = {"song": "“Piano Man”", "artist": "Billy Joel"}
    assert env.client.post(f"/api/outputs/{output_id}/caption", json=named).status_code == 200
    output = env.client.get(f"/api/outputs/{output_id}").json()["outputs"][0]
    assert output["caption_status"] == "done" and asked == [("Piano Man", "Billy Joel")]
    assert (output["caption_song"], output["caption_artist"]) == ("Piano Man", "Billy Joel")
    # Written again, it stays about that song.
    env.client.post(f"/api/outputs/{output_id}/caption")
    assert asked[-1] == ("Piano Man", "Billy Joel")


def test_a_song_named_without_its_artist_is_refused(env, monkeypatch):
    fake_captions(monkeypatch, env)
    (job,) = start(env.client)
    output_id = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]["id"]
    response = env.client.post(f"/api/outputs/{output_id}/caption", json={"song": "Stronger"})
    assert response.status_code == 422


def test_the_song_the_model_found_is_shown(env, monkeypatch):
    fake_captions(monkeypatch, env)
    (job,) = start(env.client)
    output_id = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]["id"]
    env.client.post(f"/api/outputs/{output_id}/caption")
    output = env.client.get(f"/api/outputs/{output_id}").json()["outputs"][0]
    assert (output["caption_song"], output["caption_artist"]) == (
        "Felicità",
        "Al Bano & Romina Power",
    )


def test_a_topic_instead_of_a_song(env, monkeypatch):
    from agentic_editor import caption

    fake_captions(monkeypatch, env, fail=True)
    asked = []
    monkeypatch.setattr(
        caption, "gather_topic", lambda topic, *args: asked.append(topic) or caption.Sources()
    )
    (job,) = start(env.client)
    output_id = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]["id"]
    both = {"song": "Piano Man", "artist": "Billy Joel", "topic": "Burj Khalifa"}
    assert env.client.post(f"/api/outputs/{output_id}/caption", json=both).status_code == 422
    env.client.post(f"/api/outputs/{output_id}/caption", json={"topic": "Burj Khalifa"})
    output = env.client.get(f"/api/outputs/{output_id}").json()["outputs"][0]
    assert output["caption_status"] == "done" and asked == ["Burj Khalifa"]
    assert output["caption_topic"] == "Burj Khalifa" and output["caption_song"] == ""
    # Naming a song again turns it back into a song's caption.
    song = {"song": "Piano Man", "artist": "Billy Joel"}
    env.client.post(f"/api/outputs/{output_id}/caption", json=song)
    output = env.client.get(f"/api/outputs/{output_id}").json()["outputs"][0]
    assert output["caption_topic"] == "" and output["caption_song"] == "Piano Man"


def test_a_job_that_couldnt_name_the_song_says_which_presets_need_it(env):
    made = env.run

    def unnamed(*args, **kwargs):
        raise RuntimeError(
            "voicehq-9x16: UnnamedSong: 'Video by x' doesn't say the song and artist; "
            "add lines 'song: ...' and 'artist: ...' to the notes"
        )

    env.run = unnamed
    (job,) = start(env.client, presets=("voicehq-9x16",))
    failed = env.client.get(f"/api/jobs/{job['id']}").json()
    assert failed["status"] == "failed" and failed["unnamed"] == ["voicehq-9x16"]

    # The job page sends the name as notes lines; the rest of the work goes on.
    env.run = made
    named = {"preset": "voicehq-9x16", "notes": "song: Piano Man\nartist: Billy Joel"}
    again = env.client.post(f"/api/jobs/{job['id']}/regenerate", json=named).json()
    done = env.client.get(f"/api/jobs/{again['id']}").json()
    assert done["status"] == "done" and done["unnamed"] == []
    assert env.calls[-1]["notes"] == "song: Piano Man\nartist: Billy Joel"


class ResearchRouter:
    def planner(self):
        from contextlib import nullcontext

        from tests.test_research import AccountPlanner

        return nullcontext(AccountPlanner())


# What the fake search engines find, whatever is asked: (account, caption, likes).
REELS = {
    "ADAMS1": ("attic", "Bryan Adams - Summer of 69 live", 900),
    "ADAMS2": ("rockblog", "Bryan Adams, Heaven", 300),
    "OTHER1": ("cats", "cat videos", 90_000),
    "OWN001": ("voiceshq", "Bryan Adams vocals only", 5_000),
}


def fake_research(monkeypatch, env, broken=False):
    """Searches that always find the same four reels: two about Bryan Adams, cats, and
    one of @voiceshq's own."""
    from tests.test_research import hit

    def find(query, count):
        if broken:
            raise TimeoutError
        return [hit(code) for code in REELS]

    def info(url):
        channel, caption, likes = REELS[url.rstrip("/").rsplit("/", 1)[1]]
        return {"uploader": channel.title(), "channel": channel, "description": caption,
                "like_count": likes}  # fmt: skip

    monkeypatch.setattr(jobs.research, "PAUSE", 0)
    monkeypatch.setattr(
        jobs,
        "find_reels",
        lambda research_id: jobs.run_research(
            research_id, env.sessions, env.settings, ResearchRouter(), find, info
        ),
    )
    monkeypatch.setattr(
        jobs,
        "read_account",
        lambda account_id: jobs.run_account_learning(
            account_id, env.sessions, env.settings, ResearchRouter(), find, info
        ),
    )
    monkeypatch.setattr(
        jobs,
        "ask_questions",
        lambda research_id: jobs.run_questions(
            research_id, env.sessions, env.settings, ResearchRouter(), find, info
        ),
    )
    monkeypatch.setattr(
        jobs,
        "answer_chat",
        lambda message_id: jobs.run_chat(message_id, env.sessions, env.settings, ResearchRouter()),
    )


def test_the_researcher_asks_first_and_the_answers_become_part_of_the_research(env, monkeypatch):
    fake_research(monkeypatch, env)
    started = env.client.post("/api/research", json={"description": "Bryan Adams"}).json()
    asking = env.client.get(f"/api/research/{started['id']}").json()
    assert asking["status"] == "asking" and asking["message"] == "a few questions first"
    assert asking["questions"] == [
        {"question": "Live or studio?", "choices": ["Live", "Studio"]},
        {"question": "Which era?", "choices": ["80s", "90s"]},
    ]
    answers = {
        "answers": [
            {"question": "Live or studio?", "answer": "Live"},
            {"question": "Which era?", "answer": ""},  # left blank: not kept
            {"question": "Not asked", "answer": "x"},  # not one of its questions
        ]
    }
    answered = env.client.post(f"/api/research/{started['id']}/answers", json=answers)
    assert answered.status_code == 200, answered.text
    found = env.client.get(f"/api/research/{started['id']}").json()
    assert found["status"] == "done" and found["answers"] == [
        {"question": "Live or studio?", "answer": "Live"}
    ]
    again = env.client.post(f"/api/research/{started['id']}/answers", json=answers)
    assert again.status_code == 409  # answered already

    # Skipped: no answers, searched all the same.
    other = env.client.post("/api/research", json={"description": "Queen"}).json()
    skipped = env.client.post(f"/api/research/{other['id']}/answers", json={}).json()
    assert skipped["answers"] == []
    assert env.client.get(f"/api/research/{other['id']}").json()["status"] == "done"


def test_the_chat_answers_from_the_reasoning_or_starts_a_follow_up(env, monkeypatch, all_instagram):
    fake_research(monkeypatch, env)
    body = {"description": "Bryan Adams live", "skip_questions": True}
    found = env.client.post("/api/research", json=body).json()
    asked = env.client.post(f"/api/research/{found['id']}/chat", json={"text": "why #1?"})
    assert asked.status_code == 200, asked.text
    chat = env.client.get(f"/api/research/{found['id']}").json()["messages"]
    assert [(m["role"], m["text"]) for m in chat] == [
        ("user", "why #1?"),
        ("researcher", "#1 fits best: fits."),
    ]
    assert chat[0]["answered"] and chat[1]["follow_up_id"] is None

    env.client.post(f"/api/research/{found['id']}/chat", json={"text": "older concerts"})
    chat = env.client.get(f"/api/research/{found['id']}").json()["messages"]
    assert chat[-1]["text"] == "Looking for older Bryan Adams concerts."
    follow_up = env.client.get(f"/api/research/{chat[-1]['follow_up_id']}").json()
    assert follow_up["parent_id"] == found["id"]
    assert follow_up["description"] == "Bryan Adams live concerts from the 1980s"
    # It never shows the reels the first one did.
    assert follow_up["status"] == "done" and follow_up["items"] == []
    assert follow_up["left_out"]["shown before"] == 3

    asking = env.client.post("/api/research", json={"description": "Queen"}).json()
    early = env.client.post(f"/api/research/{asking['id']}/chat", json={"text": "hi"})
    assert early.status_code == 409  # chat opens once it is done


def test_a_research_ranks_reels_that_fit_first_and_never_shows_one_twice(
    env, monkeypatch, all_instagram
):
    fake_research(monkeypatch, env)
    started = env.client.post(
        "/api/research", json={"description": "Bryan Adams live", "skip_questions": True}
    )
    assert started.status_code == 200, started.text
    found = env.client.get(f"/api/research/{started.json()['id']}").json()
    # The cat video doesn't fit: left out, not shown at the bottom.
    assert found["status"] == "done"
    assert found["message"] == "found 3 reels; left out 1 that didn't fit"
    assert [i["code"] for i in found["items"]] == ["OWN001", "ADAMS1", "ADAMS2"]
    first = found["items"][1]
    assert first["url"] == "https://www.instagram.com/reel/ADAMS1/"
    assert first["relevance"] == 0.9 and first["likes"] == 900 and not first["used"]
    assert (first["account"], first["handle"]) == ("Attic", "attic")
    assert first["song"] == "Bryan Adams - Summer of 69 live"  # as the fake model names it
    assert found["queries"][0] == "Bryan Adams live" and found["considered"] == 4
    assert found["brief"] == "Bryan Adams singing live"

    # Edited from the Researcher: marked used there. The next research brings only new
    # reels: the edited one and the ones shown before are left out.
    start(env.client, sources=(first["url"],))
    again = env.client.get(f"/api/research/{found['id']}").json()
    assert again["items"][1]["used"]
    second = env.client.post(
        "/api/research", json={"description": "Bryan Adams", "skip_questions": True}
    ).json()
    second = env.client.get(f"/api/research/{second['id']}").json()
    assert second["items"] == [] and second["used"] == 1
    assert second["message"] == "found 0 reels; left out 1 that didn't fit and 2 shown before"
    assert second["left_out"] == {"edited": 1, "shown before": 2, "didn't fit": 1}

    listed = env.client.get("/api/research").json()
    assert [r["id"] for r in listed] == [second["id"], found["id"]]
    assert listed[1]["found"] == 3 and listed[1]["items"] == []
    assert env.client.delete(f"/api/research/{found['id']}").status_code == 200
    assert env.client.get(f"/api/research/{found['id']}").status_code == 404


def test_an_instagram_account_is_learned_and_researched_for_with_its_presets(
    env, monkeypatch, all_instagram
):
    fake_research(monkeypatch, env)
    bad = env.client.post("/api/research/accounts", json={"handle": "x y", "presets": ["a"]})
    assert bad.status_code == 422
    unknown = {"handle": "@voiceshq", "presets": ["no-such"]}
    assert env.client.post("/api/research/accounts", json=unknown).status_code == 422
    body = {"handle": "https://www.instagram.com/VoicesHQ/", "presets": ["voicehq-9x16"]}
    added = env.client.post("/api/research/accounts", json=body)
    assert added.status_code == 200, added.text
    assert env.client.post("/api/research/accounts", json=body).status_code == 409
    (account,) = env.client.get("/api/research/accounts").json()
    assert account["handle"] == "voiceshq" and account["presets"] == ["voicehq-9x16"]
    assert account["learn_status"] == "done" and account["own"] == 1
    assert account["summary"].startswith("Isolated vocals") and account["learned_at"]
    assert account["best"][0]["code"] == "OWN001"

    # No description needed: the account says what to find. Its own reel stays out, and
    # each reel says which preset it suits and why.
    assert env.client.post("/api/research", json={"description": ""}).status_code == 422
    started = env.client.post(
        "/api/research", json={"account_id": account["id"], "skip_questions": True}
    ).json()
    found = env.client.get(f"/api/research/{started['id']}").json()
    assert found["handle"] == "voiceshq" and found["account_id"] == account["id"]
    assert "OWN001" not in [i["code"] for i in found["items"]]
    assert found["left_out"] == {"the account's own": 1, "didn't fit": 1}
    item = found["items"][0]
    assert (item["preset"], item["preset_why"], item["matches"]) == (
        "voicehq-9x16",
        "vocals only",
        "vocals",
    )

    changed = env.client.put(
        f"/api/research/accounts/{account['id']}", json={"presets": ["podcast-9x16"]}
    )
    assert changed.json()["presets"] == ["podcast-9x16"]
    learned = env.client.post(f"/api/research/accounts/{account['id']}/learn").json()
    assert learned["learn_status"] == "queued"  # as the page saw it; the fake ran it already
    assert env.client.delete(f"/api/research/accounts/{account['id']}").status_code == 200
    # The research keeps the account's name.
    kept = env.client.get(f"/api/research/{found['id']}").json()
    assert kept["handle"] == "voiceshq" and kept["account_id"] is None

    # An account is its owner's alone, the admin's too.
    _, riya = employee(env)
    mine = env.client.post("/api/research/accounts", json=body).json()
    assert riya.get("/api/research/accounts").json() == []
    assert riya.post("/api/research", json={"account_id": mine["id"]}).status_code == 404
    assert riya.delete(f"/api/research/accounts/{mine['id']}").status_code == 404


def test_feedback_on_reels_teaches_later_researches(env, monkeypatch, all_instagram):
    fake_research(monkeypatch, env)
    body = {"handle": "voiceshq", "presets": ["voicehq-9x16"]}
    account = env.client.post("/api/research/accounts", json=body).json()
    started = env.client.post(
        "/api/research", json={"account_id": account["id"], "skip_questions": True}
    ).json()
    found = env.client.get(f"/api/research/{started['id']}").json()
    good, bad = found["items"]
    assert (good["verdict"], good["verdict_reason"], good["hidden"]) == (None, "", False)

    def feedback(item, **body):
        return env.client.post(f"/api/research/items/{item['id']}/feedback", json=body)

    assert feedback(good, verdict="good", reason="ignored").json()["items"][0]["verdict"] == "good"
    told = feedback(bad, verdict="bad", reason=" Wrong music ", hide_account=True).json()
    after = told["items"][1]
    assert (after["verdict"], after["verdict_reason"], after["hidden"]) == (
        "bad",
        "Wrong music",
        True,
    )
    assert told["items"][0]["verdict_reason"] == "" and not told["items"][0]["hidden"]
    assert feedback({"id": 999}, verdict="good").status_code == 404
    assert env.client.get("/api/research/hidden").json()[0]["handle"] == "rockblog"

    # A later research for the account is told what was liked and what wasn't; one for a
    # description alone only what wasn't, its topic being another; both leave hidden out.
    with env.sessions() as db:
        owner = db.get(Research, found["id"]).owner_id
        later = Research(description="", owner_id=owner, account_id=account["id"])
        alone = Research(description="x", owner_id=owner)
        db.add_all([later, alone])
        db.commit()
        assert jobs.taste(db, later) == {
            "liked": ["Bryan Adams - Summer of 69 live (@attic)"],
            "disliked": ["Bryan Adams, Heaven (@rockblog): Wrong music"],
            "hidden": {"rockblog"},
        }
        assert jobs.taste(db, alone) == {"liked": [], "disliked": [], "hidden": {"rockblog"}}

    # Taken back, and unhidden; an employee can't give feedback on the admin's reels.
    assert feedback(good, verdict=None).json()["items"][0]["verdict"] is None
    assert env.client.delete("/api/research/hidden/rockblog").status_code == 200
    assert env.client.delete("/api/research/hidden/rockblog").status_code == 404
    assert env.client.get(f"/api/research/{found['id']}").json()["items"][1]["hidden"] is False
    _, riya = employee(env)
    assert (
        riya.post(
            f"/api/research/items/{good['id']}/feedback", json={"verdict": "good"}
        ).status_code
        == 404
    )


def test_a_research_searches_instagram_and_youtube_shorts_as_asked(env, monkeypatch):
    fake_research(monkeypatch, env)
    asked = []
    find = jobs.research.search

    def search(queries, find_, pause=None, progress=None, sites=("instagram",), songs=None):
        asked.append(sites)
        return find(queries, find_, pause, progress, sites, lambda q, c: [])

    monkeypatch.setattr(jobs.research, "search", search)
    both = env.client.post("/api/research", json={"description": "Queen", "skip_questions": True})
    assert both.json()["sites"] == ["instagram", "shorts"] and asked[-1] == ("instagram", "shorts")
    body = {"description": "Queen", "skip_questions": True, "sites": ["shorts", "shorts"]}
    shorts = env.client.post("/api/research", json=body).json()
    assert shorts["sites"] == ["shorts"] and asked[-1] == ("shorts",)
    body = {"description": "Queen", "skip_questions": True, "sites": ["instagram", "x"]}
    with_x = env.client.post("/api/research", json=body).json()
    assert with_x["sites"] == ["instagram", "x"] and asked[-1] == ("instagram", "x", "shorts")
    for sites in ([], ["tiktok"]):
        body = {"description": "Queen", "sites": sites}
        assert env.client.post("/api/research", json=body).status_code == 422


def test_tiktok_is_offered_and_taken_only_with_the_tiktok_gateway(env, monkeypatch):
    from agentic_editor.settings import get_settings

    fake_research(monkeypatch, env)
    asked, listed = [], []
    find = jobs.research.search

    def search(queries, find_, pause=None, progress=None, sites=("instagram",), songs=None):
        asked.append(sites)
        return find(queries, find_, pause, progress, sites, lambda q, c: [])

    monkeypatch.setattr(jobs.research, "search", search)
    monkeypatch.setattr(autopilot, "link_entries", lambda url: listed.append(url) or [])
    video = "https://www.tiktok.com/@khaby.lame/video/7234567890123456789"
    body = {"description": "Queen", "skip_questions": True, "sites": ["instagram", "tiktok"]}
    feed = {"name": "khaby", "kind": "link", "location": "https://www.tiktok.com/@khaby.lame",
            "presets": ["square-1x1"]}  # fmt: skip

    # No gateway: nothing changes, and TikTok is refused saying why.
    assert env.client.get("/api/me").json()["tiktok"] is False
    for refused in (
        env.client.post("/api/research", json=body),
        env.client.post("/api/jobs", json={"sources": [video], "presets": ["square-1x1"]}),
        env.client.post("/api/styles", json={"source": video}),
        env.client.post("/api/feeds", json=feed),
    ):
        assert refused.status_code == 422 and "TikTok gateway" in refused.json()["detail"]
    assert env.calls == [] and listed == []
    assert env.client.get("/api/system/tiktok-gateway").json()["set"] is False

    for settings in (env.settings, get_settings()):
        monkeypatch.setattr(settings, "tiktok_proxy", "socks5h://127.0.0.1:1080")
    assert env.client.get("/api/me").json()["tiktok"] is True
    found = env.client.post("/api/research", json=body)
    assert found.status_code == 200 and found.json()["sites"] == ["instagram", "tiktok"]
    # Songs are looked for on YouTube too; TikTok as ticked, its tunnel up or not.
    assert asked[-1] == ("instagram", "tiktok", "shorts")
    start(env.client, sources=(video,))
    assert env.calls[-1]["source"] == video
    assert env.client.post("/api/feeds", json=feed).status_code == 200
    assert listed == ["https://www.tiktok.com/@khaby.lame"]


def test_only_the_primary_account_sets_the_tiktok_backup_and_nobody_reads_it(env, monkeypatch):
    from agentic_editor import accounts, tiktok

    kept = []

    def save(username, password, settings):
        if password == "wrong":
            raise ValueError("NordVPN turned this username and password away")
        kept.append((username, password))

    monkeypatch.setattr(tiktok, "save_backup", save)
    monkeypatch.setattr(tiktok, "reach", lambda through: None)
    login = {"username": "service-name", "password": "service-word"}
    url = "/api/system/tiktok-backup"
    refused = env.client.put(url, json=login | {"password": "wrong"})
    assert refused.status_code == 422 and "turned this username" in refused.json()["detail"]
    saved = env.client.put(url, json=login)
    assert saved.status_code == 200 and kept == [("service-name", "service-word")]
    assert "service-" not in saved.text
    assert env.client.delete(url).json()["backup"] is None
    monkeypatch.setattr(accounts, "is_primary", lambda db, me: False)
    assert env.client.put(url, json=login).status_code == 403
    assert env.client.delete(url).status_code == 403
    env.client.post("/api/logout")
    assert env.client.put(url, json=login).status_code == 401
    assert len(kept) == 1


def test_a_kept_tiktok_picture_is_served_to_signed_in_people_only(env, tmp_path, monkeypatch):
    monkeypatch.setattr(env.settings, "cache_dir", tmp_path / "cache")
    thumbs = env.settings.cache_dir / "thumbs"
    thumbs.mkdir(parents=True, exist_ok=True)
    (thumbs / "tt-7234567890123456789.jpg").write_bytes(b"\xff\xd8 a picture")
    (env.settings.cache_dir / "secret.txt").write_text("no")
    got = env.client.get("/api/thumbs/tt-7234567890123456789.jpg")
    assert got.status_code == 200 and got.content == b"\xff\xd8 a picture"
    for name in ("tt-1.jpg", "..%2Fsecret.txt", "secret.txt", "tt-7234567890123456789.png"):
        assert env.client.get(f"/api/thumbs/{name}").status_code == 404
    env.client.post("/api/logout")
    assert env.client.get("/api/thumbs/tt-7234567890123456789.jpg").status_code == 401


def test_whole_youtube_songs_are_searched_only_for_the_accounts_that_have_them(env, monkeypatch):
    import json as json_

    from agentic_editor.db import Setting

    fake_research(monkeypatch, env)
    asked = []
    find = jobs.research.search

    def search(queries, find_, pause=None, progress=None, sites=("instagram",), songs=None):
        asked.append(sites)
        return find(queries, find_, pause, progress, sites, lambda q, c: [])

    monkeypatch.setattr(jobs.research, "search", search)
    me = env.client.get("/api/me").json()
    with env.sessions() as session:
        session.merge(Setting(key="feature:youtube_songs", value=json_.dumps([me["user"]])))
        session.commit()
    assert "youtube_songs" in env.client.get("/api/me").json()["features"]
    body = {"description": "Arijit Singh", "skip_questions": True, "sites": ["songs", "instagram"]}
    found = env.client.post("/api/research", json=body).json()
    assert found["sites"] == ["songs", "instagram"] and asked[-1] == ("songs", "instagram")
    _, riya = employee(env, presets=[])
    assert "youtube_songs" not in riya.get("/api/me").json()["features"]
    refused = riya.post("/api/research", json=body)
    assert refused.status_code == 403 and "songs" in refused.json()["detail"]
    files = {"file": ("songs.pdf", b"%PDF-1.4", "application/pdf")}
    assert riya.post("/api/research/pdf", files=files, data={"sites": "songs"}).status_code == 403
    body["sites"] = ["instagram"]
    assert riya.post("/api/research", json=body).status_code == 200


def test_an_account_can_be_researched_for_every_morning(env, monkeypatch, all_instagram):
    from datetime import datetime

    fake_research(monkeypatch, env)
    body = {"handle": "voiceshq", "presets": ["voicehq-9x16"]}
    account = env.client.post("/api/research/accounts", json=body).json()
    assert account["daily_hour"] is None
    url = f"/api/research/accounts/{account['id']}/daily"
    assert env.client.put(url, json={"hour": 24}).status_code == 422
    assert env.client.put(url, json={"hour": 7}).json()["daily_hour"] == 7

    def morning(day, hour):
        return jobs.start_daily(env.sessions, datetime(2026, 10, day, hour, 30))

    assert morning(30, 6) == []  # not yet
    (first,) = morning(30, 9)  # the server was off at 7: it starts once it is back
    assert morning(30, 10) == []  # once a day
    found = env.client.get(f"/api/research/{first}").json()
    assert found["daily"] and found["status"] == "done" and found["handle"] == "voiceshq"
    assert found["sites"] == ["instagram", "shorts", "songs"]  # songs only when it's music
    assert len(morning(31, 7)) == 1  # the next morning
    assert env.client.get("/api/research/accounts").json()[0]["daily_on"] == "2026-10-31"

    assert env.client.put(url, json={"hour": None}).json()["daily_hour"] is None
    assert jobs.start_daily(env.sessions, datetime(2026, 11, 1, 12)) == []  # off
    _, riya = employee(env)
    assert riya.put(url, json={"hour": 7}).status_code == 404


def test_an_account_takes_reels_from_its_source_pages(env, monkeypatch):
    fake_research(monkeypatch, env)
    body = {"handle": "voiceshq", "presets": ["voicehq-9x16"]}
    account = env.client.post("/api/research/accounts", json=body).json()
    assert account["sources"] == []
    url = f"/api/research/accounts/{account['id']}/sources"
    given = [
        "@BestVocals",
        "https://www.youtube.com/@ChiaraTomao/shorts",
        "https://www.instagram.com/bestvocals/",  # the same page again
    ]
    saved = env.client.put(url, json={"sources": given}).json()
    assert saved["sources"] == ["instagram:bestvocals", "youtube:@ChiaraTomao"]
    bad = env.client.put(url, json={"sources": ["https://www.youtube.com/watch?v=x"]})
    assert bad.status_code == 422 and "watch?v=x" in bad.json()["detail"]
    assert env.client.put(url, json={"sources": ["@a"] * 11}).status_code == 422
    with env.sessions() as db:
        found = Research(description="", owner_id=None, account_id=account["id"])
        db.add(found)
        db.commit()
        context = jobs.research_context(
            found.id, env.sessions, env.settings, None, None, None, None
        )
    assert context.sources == ["instagram:bestvocals", "youtube:@ChiaraTomao"]


def test_the_trend_radar_reads_the_persons_recent_researches(env, monkeypatch, all_instagram):
    from datetime import UTC, datetime, timedelta

    fake_research(monkeypatch, env)
    assert env.client.get("/api/research/trends").json() == {"reels": [], "songs": []}
    started = env.client.post(
        "/api/research", json={"description": "Bryan Adams live", "skip_questions": True}
    ).json()
    with env.sessions() as db:
        found = db.get(Research, started["id"])
        for n, item in enumerate(found.items):
            item.posted_at = datetime.now(UTC) - timedelta(days=n + 1)
            item.per_day = 100.0 * (n + 1)
            item.song = "Heaven - Bryan Adams"
        db.commit()
    trends = env.client.get("/api/research/trends").json()
    assert [r["code"] for r in trends["reels"]] == ["ADAMS2", "ADAMS1", "OWN001"]
    assert trends["songs"] == [
        {"song": "Heaven - Bryan Adams", "reels": 3, "accounts": 3, "per_day": 600.0}
    ]
    _, riya = employee(env)
    assert riya.get("/api/research/trends").json() == {"reels": [], "songs": []}  # not hers


def test_an_accounts_page_performance_is_followed_from_learn_to_learn(env, monkeypatch):
    fake_research(monkeypatch, env)
    body = {"handle": "voiceshq", "presets": ["voicehq-9x16"]}
    account = env.client.post("/api/research/accounts", json=body).json()
    url = f"/api/research/accounts/{account['id']}/performance"
    first = env.client.get(url).json()
    assert first["reels"][0]["code"] == "OWN001" and first["reels"][0]["likes"] == 5_000
    assert first["average"] == 5_000 and first["previous_at"] is None
    assert first["reels"][0]["gained"] is None

    monkeypatch.setitem(REELS, "OWN001", ("voiceshq", "Bryan Adams vocals only", 5_600))
    env.client.post(f"/api/research/accounts/{account['id']}/learn")
    later = env.client.get(url).json()
    reel = later["reels"][0]
    assert (reel["likes"], reel["gained"]) == (5_600, 600)
    assert reel["url"] == "https://www.instagram.com/reel/OWN001/"
    assert (later["average"], later["previous_average"]) == (5_600, 5_000)

    monkeypatch.setattr(jobs, "SNAPSHOTS", 2)
    env.client.post(f"/api/research/accounts/{account['id']}/learn")
    with env.sessions() as db:
        from agentic_editor.db import AccountSnapshot

        assert db.query(AccountSnapshot).count() == 2  # the oldest went
    _, riya = employee(env)
    assert riya.get(url).status_code == 404


def test_a_pdf_of_songs_becomes_a_research_of_the_songs_chosen(env, monkeypatch):
    from tests.test_research import pdf

    fake_research(monkeypatch, env)
    monkeypatch.setattr(
        jobs,
        "read_pdf_list",
        lambda research_id: jobs.run_pdf_reading(
            research_id, env.sessions, env.settings, ResearchRouter()
        ),
    )

    def send(name, data, **form):
        files = {"file": (name, data, "application/pdf")}
        return env.client.post("/api/research/pdf", files=files, data=form)

    songs = pdf(["Bryan Adams - Heaven", "Sopra: Il capolavoro del 1985", "Sotto: Seguici"])
    started = send("Canzoni.pdf", songs)
    assert started.status_code == 200, started.text
    assert started.json()["mode"] == "pdf" and started.json()["description"] == "PDF: Canzoni.pdf"
    # Not a numbered list: the model reads it, then it waits for the songs to be chosen.
    choosing = env.client.get(f"/api/research/{started.json()['id']}").json()
    assert choosing["status"] == "choosing", choosing["error"]
    assert [e["song"] for e in choosing["listing"]] == ["Heaven", "Nothing"]
    url = f"/api/research/{choosing['id']}/choose"
    assert env.client.post(url, json={"keep": []}).status_code == 422
    assert env.client.post(url, json={"keep": [7]}).status_code == 422
    chosen = env.client.post(url, json={"keep": [0, 1]})
    assert chosen.status_code == 200, chosen.text
    found = env.client.get(f"/api/research/{choosing['id']}").json()
    assert found["status"] == "done", found["error"]
    assert found["listing"] == []  # shown only while choosing
    assert [e["song"] for e in found["entries"]] == ["Heaven", "Nothing"]
    assert found["entries"][0]["top"] == "Il capolavoro\ndel 1985"
    assert found["sites"] == ["instagram", "shorts"]
    heaven = [i["code"] for i in found["items"] if i["entry"] == 0]
    assert set(heaven) == {"OWN001", "ADAMS1", "ADAMS2"}  # the cat video doesn't fit
    assert found["message"].startswith("found reels for")
    assert env.client.post(url, json={"keep": [0]}).status_code == 409  # started already

    assert send("songs.txt", b"Bryan Adams").status_code == 400
    assert send("scan.pdf", pdf([])).status_code == 422  # a picture, no text
    assert send("songs.pdf", songs, sites="tiktok").status_code == 422
    shorts = send("songs.pdf", songs, sites="shorts").json()
    assert shorts["sites"] == ["shorts"]


def test_a_research_the_engines_turned_away_fails_with_why(env, monkeypatch):
    fake_research(monkeypatch, env, broken=True)
    started = env.client.post(
        "/api/research", json={"description": "Bryan Adams live", "skip_questions": True}
    ).json()
    failed = env.client.get(f"/api/research/{started['id']}").json()
    assert failed["status"] == "failed" and "didn't answer" in failed["error"]


def test_an_employee_sees_only_their_own_researches(env, monkeypatch):
    fake_research(monkeypatch, env)
    mine = env.client.post("/api/research", json={"description": "Queen Live Aid"}).json()
    _, riya = employee(env)
    theirs = riya.post("/api/research", json={"description": "Bryan Adams live"}).json()
    assert [r["id"] for r in riya.get("/api/research").json()] == [theirs["id"]]
    assert riya.get(f"/api/research/{mine['id']}").status_code == 404
    assert riya.delete(f"/api/research/{mine['id']}").status_code == 404
    # The admin sees both, with whose each is.
    listed = {r["id"]: r["owner"] for r in env.client.get("/api/research").json()}
    assert listed[theirs["id"]] == "riya"


def per_job_outputs(env):
    """Videos written as the pipeline writes them: media/outputs/<video>/<job id>/."""

    def run(source, presets, settings, backends, notes, progress, run_id=None):
        folder = settings.media_dir / "outputs" / "abc0123456789abcdef0" / run_id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{presets[0].name}.mp4"
        path.write_bytes(b"fake video")
        edl = EDL(clips=[Clip(start=1, end=21)], title="A title")
        return pipeline.Result("Sample song", [pipeline.Output(presets[0].name, path, edl, "m")])

    env.run = run


def test_deleting_a_job_deletes_its_videos(env):
    per_job_outputs(env)
    (job,) = start(env.client)
    folder = env.settings.media_dir / "outputs" / "abc0123456789abcdef0" / job["id"]
    assert (folder / "square-1x1.mp4").exists()
    assert env.client.delete(f"/api/jobs/{job['id']}").status_code == 200
    assert not folder.exists()


def test_deleting_a_failed_job_deletes_what_it_left(env):
    def broken(source, presets, settings, backends, notes, progress, run_id=None):
        folder = settings.media_dir / "outputs" / "abc0123456789abcdef0" / run_id
        folder.mkdir(parents=True)
        (folder / "half.mp4").write_bytes(b"half a video")
        raise RuntimeError("the encoder crashed")

    env.run = broken
    (job,) = start(env.client)
    assert env.client.get(f"/api/jobs/{job['id']}").json()["status"] == "failed"
    folder = env.settings.media_dir / "outputs" / "abc0123456789abcdef0" / job["id"]
    assert folder.exists()
    assert env.client.delete(f"/api/jobs/{job['id']}").status_code == 200
    assert not folder.exists()


def test_clear_all_deletes_the_finished_jobs_one_sees(env):
    per_job_outputs(env)
    _, riya = employee(env)
    mine = start(env.client, sources=("https://x.test/a", "https://x.test/b"))
    start(riya)
    cleared = riya.post("/api/jobs/clear").json()
    assert cleared["deleted"] == 1  # only her own
    assert {j["id"] for j in env.client.get("/api/jobs").json()} == {j["id"] for j in mine}
    assert env.client.post("/api/jobs/clear").json()["deleted"] == 2  # the admin's: everyone's
    assert env.client.get("/api/jobs").json() == []
    outputs = env.settings.media_dir / "outputs"
    assert not outputs.exists() or not any(outputs.iterdir())


def test_only_the_admin_sets_how_long_videos_are_kept(env):
    _, riya = employee(env)
    assert env.client.get("/api/system/storage").json() == {"keep_days": 4}
    assert env.client.put("/api/system/storage", json={"keep_days": 7}).json() == {"keep_days": 7}
    assert env.client.get("/api/system/storage").json() == {"keep_days": 7}
    assert env.client.put("/api/system/storage", json={"keep_days": -1}).status_code == 422
    assert riya.put("/api/system/storage", json={"keep_days": 0}).status_code == 403
    assert riya.get("/api/system/storage").status_code == 403


def test_the_admin_renames_presets_for_everyone_who_has_them(env):
    account, riya = employee(env)
    url = f"/api/presets/vocal-music-it-9x16?owner={account['id']}"
    hers = env.client.get(f"/api/presets?owner={account['id']}").json()
    tuned = next(p for p in hers if p["name"] == "vocal-music-it-9x16") | {"max_duration": 99}
    assert env.client.put(url, json=tuned).status_code == 200
    # A preset only she has.
    only = tuned | {"name": "hers-only-9x16", "label": "Hers"}
    assert riya.put("/api/presets/hers-only-9x16", json=only).status_code == 200

    names = {e["name"]: e for e in env.client.get("/api/presets/names").json()}
    assert sorted(names["vocal-music-it-9x16"]["who"]) == sorted(["admin", "riya"])
    assert names["hers-only-9x16"]["who"] == ["riya"]

    renamed = env.client.put(
        "/api/presets/names",
        json={"labels": {"vocal-music-it-9x16": "  Voci italiane  ", "hers-only-9x16": "Riya's"}},
    )
    assert renamed.status_code == 200
    mine = {p["name"]: p for p in env.client.get("/api/presets").json()}
    theirs = {p["name"]: p for p in riya.get("/api/presets").json()}
    assert mine["vocal-music-it-9x16"]["label"] == "Voci italiane"
    assert theirs["vocal-music-it-9x16"]["label"] == "Voci italiane"
    assert theirs["vocal-music-it-9x16"]["max_duration"] == 99  # her own settings stay
    assert theirs["hers-only-9x16"]["label"] == "Riya's"
    bad = env.client.put("/api/presets/names", json={"labels": {"hers-only-9x16": " "}})
    assert bad.status_code == 422


def test_renaming_ones_own_preset_in_the_editor_reaches_the_employees(env):
    account, riya = employee(env)
    mine = {p["name"]: p for p in env.client.get("/api/presets").json()}
    edited = mine["square-1x1"] | {"label": "Square, renamed"}
    assert env.client.put("/api/presets/square-1x1", json=edited).status_code == 200
    theirs = {p["name"]: p for p in riya.get("/api/presets").json()}
    assert theirs["square-1x1"]["label"] == "Square, renamed"
    # Renaming an employee's copy is theirs alone; so is an employee's own rename.
    hers = theirs["square-1x1"] | {"label": "Only hers"}
    assert (
        env.client.put(f"/api/presets/square-1x1?owner={account['id']}", json=hers).status_code
        == 200
    )
    assert riya.put("/api/presets/square-1x1", json=hers | {"label": "Her own"}).status_code == 200
    mine = {p["name"]: p for p in env.client.get("/api/presets").json()}
    assert mine["square-1x1"]["label"] == "Square, renamed"


def test_only_the_admin_renames_for_everyone(env):
    _, riya = employee(env)
    assert riya.get("/api/presets/names").status_code == 403
    assert riya.put("/api/presets/names", json={"labels": {"square-1x1": "x"}}).status_code == 403


def test_the_preset_editor_shows_a_still_of_the_preset_unsaved_changes_and_all(env):
    preset = {p["name"]: p for p in env.client.get("/api/presets").json()}["vocal-music-it-9x16"]
    for shape in ("16:9", "9:16"):
        shown = env.client.post(f"/api/presets/preview?shape={shape}", json=preset)
        assert shown.status_code == 200 and shown.headers["content-type"] == "image/jpeg"
        assert Image.open(io.BytesIO(shown.content)).size == (1080, 1920)
    square = preset | {"resolution": "1080x1080", "aspect_ratio": "1:1"}
    square = env.client.post("/api/presets/preview", json=square)
    assert Image.open(io.BytesIO(square.content)).size == (1080, 1080)
    assert env.client.post("/api/presets/preview?shape=3:2", json=preset).status_code == 422
    broken = preset | {"text_blocks": [{"text": "no size"}]}
    assert env.client.post("/api/presets/preview", json=broken).status_code == 422
    _, riya = employee(env, presets=[])
    assert riya.post("/api/presets/preview", json=preset).status_code == 200
    assert TestClient(env.client.app).post("/api/presets/preview", json=preset).status_code == 401


def png_bytes(size=(200, 80), colour=(220, 30, 30, 255)) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", size, colour).save(out, "PNG")
    return out.getvalue()


def test_a_logo_is_uploaded_for_a_preset_and_shows_in_the_preview(env):
    sent = env.client.post(
        "/api/assets", data={"kind": "image"}, files={"file": ("Our Logo!.png", png_bytes())}
    )
    assert sent.status_code == 200, sent.text
    path = sent.json()["path"]
    assert Path(path).name.endswith("-Our-Logo.png") and Path(path).is_file()
    again = env.client.post(
        "/api/assets", data={"kind": "image"}, files={"file": ("Our Logo!.png", png_bytes())}
    )
    assert again.json()["path"] == path  # stored once, by its content
    shown = env.client.get(f"/api/assets/{Path(path).name}")
    assert shown.status_code == 200 and shown.content == png_bytes()

    preset = {p["name"]: p for p in env.client.get("/api/presets").json()}["square-1x1"]
    logo = {"file": path, "position": "top-right", "opacity": 1.0, "width": 200, "margin": 40}
    still = env.client.post("/api/presets/preview", json=preset | {"logo": logo})
    pixel = Image.open(io.BytesIO(still.content)).convert("RGB").getpixel((1080 - 40 - 100, 80))
    assert pixel[0] > 180 and pixel[1] < 80  # the red logo, in its corner


def test_preset_files_are_checked_before_they_are_kept(env):
    def send(kind, name, content):
        return env.client.post("/api/assets", data={"kind": kind}, files={"file": (name, content)})

    assert send("image", "logo.gif", png_bytes()).status_code == 400
    assert send("image", "logo.png", b"not a picture").status_code == 400
    assert send("lut", "look.cube", b"TITLE nothing").status_code == 400
    lut = b"LUT_3D_SIZE 2\n" + b"0 0 0\n1 0 0\n0 1 0\n1 1 0\n0 0 1\n1 0 1\n0 1 1\n1 1 1\n"
    assert send("lut", "look.cube", lut).status_code == 200
    assert send("song", "a.mp3", b"x").status_code == 422
    leftovers = [p.name for p in (env.settings.media_dir / "assets").iterdir()]
    assert all(not name.startswith(".") for name in leftovers) and len(leftovers) == 1
    for name in ("../app.db", "x.png", "%2e%2e%2fapp.db"):
        assert env.client.get(f"/api/assets/{name}").status_code == 404
    assert TestClient(env.client.app).get("/api/assets/x.png").status_code == 401


def fake_buffer(monkeypatch):
    """Two Buffer accounts: key-one shows two Instagram pages, key-two one page and the
    second of key-one's (an account in both). What was posted, with which key, is kept."""
    from agentic_editor import buffer

    def page(cid, name, kind="business"):
        return buffer.Channel(cid, name, "instagram", None, False, kind)

    shown = {
        "key-one-1234": [page("c1", "Spanish page"), page("c2", "Italian page")],
        "key-two-5678": [page("c3", "English page"), page("c2", "Italian page")],
        "key-personal": [page("c9", "My own", "profile")],
    }

    def channels(key, client=None, count=None):
        if count is not None:
            count.n += 2
        if key not in shown:
            raise buffer.BufferError("Buffer refused the API key: it may be wrong or expired")
        return shown[key]

    sent = []

    def create(key, data, client=None, count=None):
        if count is not None:
            count.n += 1
        if data["channelId"] == "c9":
            raise buffer.BufferError(buffer.plain("Instagram personal profile channels require x"))
        sent.append((key, data))
        status = "draft" if data.get("saveToDraft") else "scheduled"
        return buffer.Posted(f"post-{len(sent)}", status, buffer.when(data.get("dueAt")))

    monkeypatch.setattr(buffer, "channels", channels)
    monkeypatch.setattr(buffer, "create", create)
    return shown, sent


def output_of(client):
    job = start(client)[0]["id"]
    return client.get(f"/api/jobs/{job}").json()["outputs"][0]["id"]


def test_keys_are_added_named_and_kept_apart(env, monkeypatch):
    shown, _ = fake_buffer(monkeypatch)
    admin = env.client
    assert admin.get("/api/buffer").json()["keys"] == []
    wrong = admin.post("/api/buffer/keys", json={"label": "x", "key": "wrong-key-1"})
    assert wrong.status_code == 422 and "refused" in wrong.json()["detail"]
    named = {"label": " Spanish  pages ", "key": "key-one-1234"}
    state = admin.post("/api/buffer/keys", json=named)
    (key,) = state.json()["keys"]
    assert key["label"] == "Spanish pages" and key["tail"] == "1234"
    assert "key-one" not in state.text  # the key itself never goes back to the browser
    assert [c["name"] for c in key["channels"]] == ["Spanish page", "Italian page"]
    assert key["used_today"] == 2
    again = admin.post("/api/buffer/keys", json={"label": "y", "key": "key-one-1234"})
    assert again.status_code == 422 and "Spanish pages" in again.json()["detail"]
    state = admin.post("/api/buffer/keys", json={"key": "key-two-5678"}).json()
    assert [k["label"] for k in state["keys"]] == ["Spanish pages", "Buffer 2"]
    two = state["keys"][1]["id"]
    renamed = admin.patch(f"/api/buffer/keys/{two}", json={"label": "English"}).json()
    assert renamed["keys"][1]["label"] == "English"
    # A channel gone from Buffer goes from the key when it is refreshed.
    shown["key-two-5678"] = shown["key-two-5678"][:1]
    refreshed = admin.post(f"/api/buffer/keys/{two}/refresh").json()["keys"][1]
    assert [c["id"] for c in refreshed["channels"]] == ["c3"] and refreshed["used_today"] == 4

    # Another person sees none of them and can't touch them.
    _, riya = employee(env, presets=["square-1x1"])
    assert riya.get("/api/buffer").json()["keys"] == []
    assert riya.delete(f"/api/buffer/keys/{two}").status_code == 404
    assert riya.patch(f"/api/buffer/keys/{two}", json={"label": "z"}).status_code == 404
    # The same Buffer key may be someone else's too: theirs is kept apart.
    assert riya.post("/api/buffer/keys", json={"key": "key-one-1234"}).status_code == 200
    assert admin.delete(f"/api/buffer/keys/{two}").json()["keys"][0]["label"] == "Spanish pages"
    assert len(riya.get("/api/buffer").json()["keys"]) == 1


def test_a_preset_posts_to_its_own_channels(env, monkeypatch):
    _, sent = fake_buffer(monkeypatch)
    admin = env.client
    admin.post("/api/buffer/keys", json={"label": "One", "key": "key-one-1234"})
    admin.post("/api/buffer/keys", json={"label": "Two", "key": "key-two-5678"})
    unknown = admin.put("/api/buffer/presets/square-1x1", json={"channels": ["c7"]})
    assert unknown.status_code == 422
    assert admin.put("/api/buffer/presets/nope", json={"channels": ["c1"]}).status_code == 404
    state = admin.put("/api/buffer/presets/square-1x1", json={"channels": ["c3", "c1"]}).json()
    linked = {p["name"]: p["channels"] for p in state["presets"]}
    assert linked["square-1x1"] == ["c3", "c1"]

    output = output_of(admin)
    dialog = admin.get(f"/api/outputs/{output}/buffer").json()
    assert dialog["preset"] == "square-1x1" and dialog["linked"] == ["c3", "c1"]
    assert dialog["owner"] is None and len(dialog["keys"]) == 2

    env.settings.public_url = "https://editor.example.com"
    body = {"channels": ["c3", "c1"], "text": "Caption", "mode": "addToQueue"}
    posted = admin.post(f"/api/outputs/{output}/buffer", json=body).json()
    assert [r["ok"] for r in posted["results"]] == [True, True]
    # Each channel goes out with the key that shows it.
    used = [(k, d["channelId"]) for k, d in sent]
    assert used == [("key-two-5678", "c3"), ("key-one-1234", "c1")]

    # Posting elsewhere once, remembered, changes the preset's channels.
    body = {"channels": ["c2"], "text": "x", "mode": "addToQueue", "remember": True}
    assert admin.post(f"/api/outputs/{output}/buffer", json=body).json()["results"][0]["ok"]
    assert admin.get(f"/api/outputs/{output}/buffer").json()["linked"] == ["c2"]
    # An empty list unlinks; deleting the preset drops its link.
    state = admin.put("/api/buffer/presets/square-1x1", json={"channels": []}).json()
    assert {p["name"]: p["channels"] for p in state["presets"]}["square-1x1"] == []
    admin.put("/api/buffer/presets/square-1x1", json={"channels": ["c1"]})
    assert admin.delete("/api/presets/square-1x1").status_code == 200
    with env.sessions() as session:
        from agentic_editor.db import PresetBuffer

        assert session.scalars(select(PresetBuffer)).all() == []


def test_members_post_their_own_reels_with_their_own_keys(env, monkeypatch):
    _, sent = fake_buffer(monkeypatch)
    env.settings.public_url = "https://editor.example.com"
    admin = env.client
    admin.post("/api/buffer/keys", json={"key": "key-two-5678"})
    admins_reel = output_of(admin)
    member, riya = employee(env, presets=["square-1x1"])
    body = {"channels": ["c1"], "text": "x", "mode": "addToQueue"}
    assert riya.post(f"/api/outputs/{admins_reel}/buffer", json=body).status_code == 404
    assert riya.get(f"/api/outputs/{admins_reel}/buffer").status_code == 404
    reel = output_of(riya)
    assert riya.post(f"/api/outputs/{reel}/buffer", json=body).status_code == 409
    riya.post("/api/buffer/keys", json={"label": "Riya's", "key": "key-one-1234"})
    riya.put("/api/buffer/presets/square-1x1", json={"channels": ["c1"]})
    # The admin's own preset of that name stays unlinked.
    admin_presets = {p["name"]: p for p in admin.get("/api/buffer").json()["presets"]}
    assert admin_presets["square-1x1"]["channels"] == []
    # A channel only the admin's key shows can't be used by her.
    other = {"channels": ["c3"], "text": "x", "mode": "addToQueue"}
    assert riya.post(f"/api/outputs/{reel}/buffer", json=other).status_code == 422
    assert riya.post(f"/api/outputs/{reel}/buffer", json=body).json()["results"][0]["ok"]
    # The admin opening her reel sees her keys and preset, and posts with them.
    dialog = admin.get(f"/api/outputs/{reel}/buffer").json()
    assert dialog["owner"] == "riya" and dialog["linked"] == ["c1"]
    assert [k["label"] for k in dialog["keys"]] == ["Riya's"]
    remembered = body | {"channels": ["c2"], "remember": True}
    assert admin.post(f"/api/outputs/{reel}/buffer", json=remembered).json()["results"][0]["ok"]
    assert riya.get(f"/api/outputs/{reel}/buffer").json()["linked"] == ["c1"]  # hers to change
    assert [k for k, _ in sent] == ["key-one-1234", "key-one-1234"]
    # Removing her takes her keys and links, not to whoever keeps her work.
    assert admin.delete(f"/api/admin/users/{member['id']}").status_code == 200
    assert [k["label"] for k in admin.get("/api/buffer").json()["keys"]] == ["Buffer 1"]
    with env.sessions() as session:
        from agentic_editor.db import BufferKey, PresetBuffer

        assert len(session.scalars(select(BufferKey)).all()) == 1
        assert session.scalars(select(PresetBuffer)).all() == []


def test_buffer_says_plainly_what_went_wrong(env, monkeypatch):
    fake_buffer(monkeypatch)
    admin = env.client
    state = admin.post("/api/buffer/keys", json={"key": "key-personal"}).json()
    assert state["keys"][0]["channels"][0]["personal"] is True
    output = output_of(admin)
    body = {"channels": ["c9"], "text": "x", "mode": "addToQueue"}
    env.settings.public_url = ""  # a PUBLIC_URL in a local .env would give an https link
    plain = admin.post(f"/api/outputs/{output}/buffer", json=body)
    assert plain.status_code == 422 and "https" in plain.json()["detail"]  # the test client is http
    env.settings.public_url = "https://editor.example.com"
    (result,) = admin.post(f"/api/outputs/{output}/buffer", json=body).json()["results"]
    assert not result["ok"] and "Creator or Business" in result["error"]
    timed = {"channels": ["c9"], "text": "x", "mode": "customScheduled"}
    assert admin.post(f"/api/outputs/{output}/buffer", json=timed).status_code == 422


def test_the_one_buffer_key_of_before_becomes_a_named_key(env, monkeypatch):
    fake_buffer(monkeypatch)
    from agentic_editor.db import Setting

    me = env.client.get("/api/me").json()
    with env.sessions() as session:
        session.add(Setting(key=f"buffer_key:{me['id']}", value="key-one-1234"))
        session.commit()
    (key,) = env.client.get("/api/buffer").json()["keys"]
    assert key["label"] == "My Buffer" and len(key["channels"]) == 2
    assert len(env.client.get("/api/buffer").json()["keys"]) == 1
    with env.sessions() as session:
        assert session.get(Setting, f"buffer_key:{me['id']}") is None


def test_a_reels_public_link_needs_no_login(env, monkeypatch):
    fake_buffer(monkeypatch)
    env.client.post("/api/buffer/keys", json={"key": "key-one-1234"})
    env.settings.public_url = "https://editor.example.com"
    output = output_of(env.client)
    body = {"channels": ["c1"], "text": "x", "mode": "addToQueue"}
    link = env.client.post(f"/api/outputs/{output}/buffer", json=body).json()["link"]
    fetched = TestClient(env.client.app).get(link.removeprefix("https://editor.example.com"))
    assert fetched.status_code == 200 and fetched.headers["content-type"] == "video/mp4"
    assert TestClient(env.client.app).get("/api/pub/../app.db").status_code == 404


def test_only_admins_see_the_system_page(env, monkeypatch):
    monkeypatch.setattr(api, "get_backends", lambda: Backends("cpu", "cpu", "x264", "h264"))
    _, riya = employee(env, presets=[])
    assert riya.get("/api/system").status_code == 403
    assert env.client.get("/api/system").status_code == 200


def test_videos_carry_the_name_their_owner_gave_the_preset(env):
    _, riya = employee(env, presets=["square-1x1"])
    mine = {p["name"]: p for p in riya.get("/api/presets").json()}
    riya.put("/api/presets/square-1x1", json=mine["square-1x1"] | {"label": "Iconic Spanish"})
    (job,) = start(riya, presets=["square-1x1"])
    shown = riya.get(f"/api/jobs/{job['id']}").json()["outputs"][0]
    assert (shown["preset"], shown["preset_label"]) == ("square-1x1", "Iconic Spanish")
    # The admin, whose own square-1x1 has another name, sees the employee's name for it.
    admins = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]
    assert admins["preset_label"] == "Iconic Spanish"
    listed = {j["id"]: j for j in env.client.get("/api/jobs").json()}
    assert listed[job["id"]]["outputs"][0]["preset_label"] == "Iconic Spanish"


def test_a_preset_about_the_video_writes_from_watching_it_not_from_a_song(env, monkeypatch):
    from agentic_editor import caption

    fake_captions(monkeypatch, env)
    preset = env.client.get("/api/presets").json()
    square = next(p for p in preset if p["name"] == "square-1x1")
    square["post_caption"] |= {"enabled": True, "about": "video", "style": "about the flyover"}
    assert env.client.put("/api/presets/square-1x1", json=square).status_code == 200
    asked = {}

    def from_video(router, settings, source_ref, edl, path, description, headline, wanted):
        asked.update(source=source_ref, about=wanted.about, style=wanted.style)
        return caption.Written("Dos Apache sobre la playa 🚁", [], [])

    def no_song(*args):
        raise AssertionError("a video caption never looks for a song")

    monkeypatch.setattr(jobs, "caption_from_video", from_video)
    monkeypatch.setattr(caption, "identify", no_song)
    (job,) = start(env.client, presets=("square-1x1",))
    output = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]
    assert output["caption"] == "Dos Apache sobre la playa 🚁"
    assert asked == {"source": "https://x.test/v", "about": "video", "style": "about the flyover"}


def test_a_numbered_pdf_list_is_chosen_from_by_hand_or_in_words(env, monkeypatch):
    import json

    from agentic_editor import research
    from tests.test_research import pdf

    fake_research(monkeypatch, env)
    lines = []
    for decade in ("1960-1969", "1970-1979"):
        lines += [decade, "Top songs"]
        for n in range(1, 6):
            lines += [f"{n}. Song {decade[:4]} {n} ({decade[:3]}{n}) - Singer {n}",
                      f"The line about song {n} of the {decade[:4]}s."]  # fmt: skip
    files = {"file": ("Best.pdf", pdf(lines), "application/pdf")}
    started = env.client.post("/api/research/pdf", files=files).json()
    # A numbered list is read at once, every song, with its section, number and year.
    assert started["status"] == "choosing" and len(started["listing"]) == 10
    first = started["listing"][0]
    assert (first["section"], first["number"], first["song"], first["year"]) == (
        "1960-1969",
        1,
        "Song 1960 1",
        "1961",
    )
    url = f"/api/research/{started['id']}"

    asked = {}

    def choose(llm, words, listing, presets, kind="songs"):
        asked.update(words=words, songs=len(listing), presets=presets, kind=kind)
        return {"keep": [3, 4, 8, 9], "swap": False, "line": "top",
                "presets": {"1960-1969": "square-1x1"}, "understood": "4-5 of each"}  # fmt: skip

    monkeypatch.setattr(research, "pdf_choose", choose)
    # No real models, nor the machine's backends, behind the planner asked.
    from agentic_editor import api as api_module

    monkeypatch.setattr(api_module, "get_backends", lambda: None)
    monkeypatch.setattr(api_module, "ModelRouter", lambda *args: ResearchRouter())
    read = env.client.post(f"{url}/choose-by-words", json={"words": "sirf 4 aur 5"}).json()
    assert read["keep"] == [3, 4, 8, 9] and asked["words"] == "sirf 4 aur 5"
    assert asked["songs"] == 10 and "square-1x1" in asked["presets"]
    assert asked["kind"] == "songs"  # guessed from the PDF's words; the person can change it
    assert env.client.get(url).json()["status"] == "choosing"  # nothing started by reading

    bad = {**read, "presets": {"1960-1969": "nope"}}
    assert env.client.post(f"{url}/choose", json=bad).status_code == 422
    chosen = env.client.post(f"{url}/choose", json={**read, "per_research": 2, "kind": "songs"})
    assert chosen.status_code == 200, chosen.text
    made = [r for r in env.client.get("/api/research").json() if r["mode"] == "pdf"]
    assert sorted(r["description"] for r in made) == [
        "PDF: Best.pdf · 1960-1969 4-5",
        "PDF: Best.pdf · 1970-1979 4-5",
    ]  # two songs a research
    sixties = env.client.get(f"{url}").json()
    assert [(e["song"], e["year"], e["preset"]) for e in sixties["entries"]] == [
        ("Song 1960 4", "1964", "square-1x1"),
        ("Song 1960 5", "1965", "square-1x1"),
    ]
    assert sixties["entries"][0]["top"] == "The line about song 4 of the 1960s."
    assert sixties["kind"] == "songs" and sixties["entries"][0]["kind"] == "songs"
    assert {i["preset"] for i in sixties["items"]} <= {"square-1x1"}
    assert json.dumps(sixties["entries"])  # plain data for the page


def test_a_trial_reel_goes_to_buffer_as_a_tagged_draft_for_accounts_trying_it(env, monkeypatch):
    import json as json_

    from agentic_editor import buffer
    from agentic_editor.db import Setting

    _, sent = fake_buffer(monkeypatch)
    tagged = []

    def trial_tag(key, channel, client=None, count=None):
        tagged.append((key, channel.id))
        return "tag-trial"

    monkeypatch.setattr(buffer, "trial_tag", trial_tag)
    env.settings.public_url = "https://editor.example.com"
    admin = env.client
    me = admin.get("/api/me").json()
    admin.post("/api/buffer/keys", json={"key": "key-one-1234"})
    output = output_of(admin)
    body = {"channels": ["c1"], "text": "Caption", "mode": "addToQueue", "trial": True}
    # Only for the accounts trying it (siddhant, until the setting names others).
    assert ("trial_reel" in me["features"]) == (me["user"] == "siddhant")
    with env.sessions() as session:
        session.merge(Setting(key="feature:trial_reel", value=json_.dumps(["someone-else"])))
        session.commit()
    assert "trial_reel" not in admin.get("/api/me").json()["features"]
    assert admin.post(f"/api/outputs/{output}/buffer", json=body).status_code == 403
    assert sent == []
    with env.sessions() as session:
        session.merge(Setting(key="feature:trial_reel", value=json_.dumps([me["user"]])))
        session.commit()
    assert "trial_reel" in admin.get("/api/me").json()["features"]
    (result,) = admin.post(f"/api/outputs/{output}/buffer", json=body).json()["results"]
    assert result["ok"] and result["draft"] and result["tagged"]
    (_, data), = sent  # fmt: skip
    assert data["saveToDraft"] is True and data["tagIds"] == ["tag-trial"]
    assert data["metadata"]["instagram"]["type"] == "reel"
    assert tagged == [("key-one-1234", "c1")]
    # Not ticked: a plain post, as before.
    plain = body | {"trial": False}
    assert admin.post(f"/api/outputs/{output}/buffer", json=plain).json()["results"][0]["ok"]
    assert "saveToDraft" not in sent[-1][1] and "tagIds" not in sent[-1][1]

    # The tag can't be made: still a draft, said so.
    def no_tag(key, channel, client=None, count=None):
        raise buffer.BufferError("tag limit reached")

    monkeypatch.setattr(buffer, "trial_tag", no_tag)
    (result,) = admin.post(f"/api/outputs/{output}/buffer", json=body).json()["results"]
    assert result["ok"] and result["draft"] and not result["tagged"]
    assert "tag limit reached" in result["note"] and sent[-1][1]["saveToDraft"] is True


def test_the_fun_board_counts_reels_kept_after_their_job_is_gone(env, monkeypatch):
    import json as json_

    from agentic_editor.db import ReelLog, Setting

    admin = env.client
    name = admin.get("/api/me").json()["user"]
    with env.sessions() as session:
        session.merge(Setting(key="feature:fun", value=json_.dumps(["someone-else"])))
        session.commit()
    assert admin.get("/api/fun").status_code == 403
    with env.sessions() as session:
        session.merge(Setting(key="feature:fun", value=json_.dumps([name])))
        session.commit()
    job = start(admin)[0]["id"]  # made after the log was kept: logged by the job
    got = admin.get("/api/fun").json()
    assert got["me"]["total"] == 1 and got["me"]["today"] == 1
    assert got["leaderboard"]["today"] == [{"user": name, "reels": 1}]
    assert {b["id"] for b in got["badges"] if b["won_at"]} >= {"first_reel"}
    # The job cleaned away: its reel still counts.
    assert admin.delete(f"/api/jobs/{job}").status_code == 200
    assert admin.get("/api/fun").json()["me"]["total"] == 1
    # Reels from before the log: added once, at their job's time.
    with env.sessions() as session:
        session.query(ReelLog).delete()
        session.commit()
    start(admin)
    with env.sessions() as session:
        session.query(ReelLog).delete()
        session.commit()
    assert admin.get("/api/fun").json()["me"]["total"] == 1
    assert admin.get("/api/fun").json()["me"]["total"] == 1


def test_wrapped_is_for_accounts_trying_the_fun_feature(env):
    import json as json_

    from agentic_editor.db import Setting

    admin = env.client
    name = admin.get("/api/me").json()["user"]
    with env.sessions() as session:
        session.merge(Setting(key="feature:fun", value=json_.dumps([name])))
        session.commit()
    start(admin)
    got = admin.get("/api/fun/wrapped").json()
    assert got["reels"] == 1 and got["team_place"] == 1
    assert admin.get("/api/fun").json()["quest"]["text"].startswith("Make")
    assert admin.get("/api/fun/wrapped?month=2026-13").status_code == 422
    with env.sessions() as session:
        session.merge(Setting(key="feature:fun", value=json_.dumps([])))
        session.commit()
    assert admin.get("/api/fun/wrapped").status_code == 403


def test_a_running_job_says_roughly_how_long_it_has(env, monkeypatch):
    from agentic_editor import eta

    admin = env.client
    job = start(admin)[0]["id"]
    assert admin.get(f"/api/jobs/{job}").json()["eta_seconds"] is None  # done: nothing
    monkeypatch.setattr(eta, "estimates", lambda session, workers, now=None: {job: 95})
    with env.sessions() as session:
        from agentic_editor.db import Job

        session.get(Job, job).status = "running"
        session.commit()
    assert admin.get(f"/api/jobs/{job}").json()["eta_seconds"] == 95
    listed = {j["id"]: j for j in admin.get("/api/jobs").json()}
    assert listed[job]["eta_seconds"] == 95


def test_the_accounts_tab_is_for_the_people_trying_it(env, monkeypatch):
    import json as json_

    from agentic_editor.db import NicheAccount, NicheSearch, Setting

    ran = []
    monkeypatch.setattr(jobs, "find_accounts", lambda search_id: ran.append(search_id))
    admin = env.client
    name = admin.get("/api/me").json()["user"]
    with env.sessions() as session:
        session.merge(Setting(key="feature:niche_finder", value=json_.dumps([name])))
        session.commit()
    assert "niche_finder" in admin.get("/api/me").json()["features"]
    body = {"niche": "vocal coaches in Spain", "min_followers": 10000, "language": "Spanish"}
    started = admin.post("/api/niche", json=body).json()
    assert ran == [started["id"]] and started["status"] == "queued"
    assert (
        started["filters"]["min_followers"] == 10000 and started["filters"]["language"] == "Spanish"
    )
    assert started["filters"]["kind"] == "pages"  # what most want, unless asked otherwise
    people = admin.post("/api/niche", json=body | {"kind": "people"}).json()
    assert people["filters"]["kind"] == "people"
    assert admin.post("/api/niche", json=body | {"kind": "brands"}).status_code == 422
    bad = admin.post(
        "/api/niche", json={"niche": "x y z", "min_followers": 5000, "max_followers": 10}
    )
    assert bad.status_code == 422
    me_id = admin.get("/api/me").json()["id"]
    with env.sessions() as session:
        session.add(NicheAccount(search_id=started["id"], owner_id=me_id, handle="vocalmaria",
                                 followers=45100, fit=9, why="a vocal coach",
                                 kind="person"))  # fmt: skip
        session.get(NicheSearch, started["id"]).status = "done"
        session.delete(session.get(NicheSearch, people["id"]))
        session.commit()
    got = admin.get(f"/api/niche/{started['id']}").json()
    (acc,) = got["accounts"]
    assert (
        acc["message_url"] == "https://www.instagram.com/m/vocalmaria" and acc["followers"] == 45100
    )
    assert acc["kind"] == "person"
    voted = admin.post(
        f"/api/niche/accounts/{acc['id']}/vote", json={"vote": -1, "reason": "brand"}
    )
    assert voted.json()["vote"] == -1
    assert acc["dm_opens"] == 0 and acc["times_shown"] == 1 and acc["dm_opened_at"] is None
    # Opening a message counts, for the person and for the team.
    assert admin.post(f"/api/niche/accounts/{acc['id']}/dm").json()["dm_opens"] == 1
    opened = admin.post(f"/api/niche/accounts/{acc['id']}/dm").json()
    assert opened["dm_opens"] == 2 and opened["my_dm_opens"] == 2 and opened["dm_opened_at"]
    with env.sessions() as session:
        session.add(NicheAccount(owner_id="someone", handle="vocalmaria", dm_opens=3))
        session.commit()
    (acc,) = admin.get(f"/api/niche/{started['id']}").json()["accounts"]
    assert acc["dm_opens"] == 5 and acc["my_dm_opens"] == 2
    assert admin.post("/api/niche/accounts/99999/dm").status_code == 404
    assert [s["count"] for s in admin.get("/api/niche").json()] == [1]
    # Deleting the search keeps the account known (its votes and messages).
    assert admin.delete(f"/api/niche/{started['id']}").status_code == 200
    with env.sessions() as session:
        kept = session.query(NicheAccount).filter_by(owner_id=me_id).one()
        assert kept.handle == "vocalmaria" and kept.search_id is None
    # Someone else: not theirs, and not on for them.
    _, riya = employee(env, presets=["square-1x1"])
    assert riya.get("/api/niche").status_code == 403
    with env.sessions() as session:
        session.merge(Setting(key="feature:niche_finder", value=json_.dumps([name, "riya"])))
        session.commit()
    assert riya.get("/api/niche").json() == []
    assert riya.post(f"/api/niche/accounts/{acc['id']}/dm").status_code == 404


def test_niche_schedules_are_made_changed_and_removed(env):
    import json as json_

    from agentic_editor.db import Setting

    admin = env.client
    name = admin.get("/api/me").json()["user"]
    with env.sessions() as session:
        session.merge(Setting(key="feature:niche_finder", value=json_.dumps([name])))
        session.commit()
    body = {"niche": "vocal coaches", "min_followers": 10000, "hour": 7, "days": [4, 0, 0]}
    made = admin.post("/api/niche/schedules", json=body).json()
    assert made["days"] == [0, 4] and made["hour"] == 7 and made["active"]
    assert made["filters"]["min_followers"] == 10000 and made["filters"]["kind"] == "pages"
    assert admin.post("/api/niche/schedules", json=body | {"days": [7]}).status_code == 422
    assert admin.post("/api/niche/schedules", json=body | {"hour": 24}).status_code == 422
    paused = admin.patch(f"/api/niche/schedules/{made['id']}", json={"active": False}).json()
    assert paused["active"] is False
    assert [s["id"] for s in admin.get("/api/niche/schedules").json()] == [made["id"]]
    assert admin.delete(f"/api/niche/schedules/{made['id']}").status_code == 200
    assert admin.get("/api/niche/schedules").json() == []
    assert admin.get("/api/niche").json() == []  # the searches list isn't mistaken for it


def test_a_job_can_keep_the_whole_video(env):
    seen = []
    run = env.run

    def recording(source, presets, *args, **kwargs):
        seen.append([p.trim for p in presets])
        return run(source, presets, *args, **kwargs)

    env.run = recording
    asked = {"sources": ["https://x.test/v"], "presets": ["square-1x1"], "trim": False}
    kept = env.client.post("/api/jobs", json=asked).json()[0]
    assert kept["trim"] is False and start(env.client)[0]["trim"] is True
    again = env.client.post(f"/api/jobs/{kept['id']}/regenerate", json={"preset": "square-1x1"})
    assert again.json()["trim"] is False
    assert seen == [[False], [True], [False]]


def test_a_failed_job_can_be_tried_again(env):
    run, tries = env.run, []

    def flaky(source, presets, *args, **kwargs):
        tries.append(source)
        if len(tries) == 1:
            raise ConnectionError("the download timed out")
        return run(source, presets, *args, **kwargs)

    env.run = flaky
    failed = start(env.client)[0]
    assert env.client.get(f"/api/jobs/{failed['id']}").json()["status"] == "failed"
    retried = env.client.post(f"/api/jobs/{failed['id']}/retry")
    assert retried.status_code == 200, retried.text
    job = env.client.get(f"/api/jobs/{failed['id']}").json()
    assert job["status"] == "done" and job["error"] is None and len(job["outputs"]) == 1
    assert tries == ["https://x.test/v"] * 2
    with env.sessions() as db:
        stages = [e.message for e in db.scalars(select(Event).where(Event.job_id == failed["id"]))]
    assert "tried again" in stages
    # Only a failed job goes back in the queue.
    assert env.client.post(f"/api/jobs/{failed['id']}/retry").status_code == 409
    assert env.client.post("/api/jobs/nope/retry").status_code == 404


def test_posts_sent_to_buffer_are_followed_and_a_failed_one_sent_again(env, monkeypatch):
    from agentic_editor import buffer
    from agentic_editor.db import BufferPost

    _, sent = fake_buffer(monkeypatch)
    deleted = []
    monkeypatch.setattr(
        buffer, "delete_post", lambda key, post_id, client=None, count=None: deleted.append(post_id)
    )
    env.settings.public_url = "https://editor.example.com"
    admin = env.client
    admin.post("/api/buffer/keys", json={"key": "key-one-1234"})
    output = output_of(admin)
    due = "2026-11-18T01:00:00Z"
    body = {"channels": ["c1"], "text": "Caption", "mode": "customScheduled", "due_at": due,
            "first_comment": "first!"}  # fmt: skip
    posted = admin.post(f"/api/outputs/{output}/buffer", json=body).json()
    assert posted["results"][0]["ok"] and posted["hosted"] is False
    assert posted["link"].startswith("https://editor.example.com/api/pub/")
    (post,) = admin.get("/api/buffer/posts").json()["posts"]
    assert post["status"] == "scheduled" and post["output_id"] == output
    assert post["channel"] == "Spanish page" and post["due_at"].startswith("2026-11-18T01:00")
    job = admin.get("/api/jobs").json()[0]
    assert [p["id"] for p in job["outputs"][0]["posts"]] == [post["id"]]
    assert admin.get("/api/me").json()["buffer_failed"] == 0

    # Instagram couldn't take it: it shows first, counted for the header.
    with env.sessions() as session:
        row = session.get(BufferPost, post["id"])
        row.status, row.error = "error", "issue with the media"
        session.commit()
    assert admin.get("/api/me").json()["buffer_failed"] == 1
    _, riya = employee(env, presets=["square-1x1"])
    assert riya.get("/api/buffer/posts").json()["posts"] == []
    assert riya.post(f"/api/buffer/posts/{post['id']}/retry", json={}).status_code == 404
    assert riya.delete(f"/api/buffer/posts/{post['id']}").status_code == 404

    again = admin.post(f"/api/buffer/posts/{post['id']}/retry", json={})
    assert again.status_code == 200, again.text
    assert again.json()["retry_of"] == post["id"] and deleted == ["post-1"]
    key, data = sent[-1]
    assert key == "key-one-1234" and data["mode"] == "shareNow" and data["text"] == "Caption"
    assert data["assets"] == [{"video": {"url": posted["link"]}}]  # the same file
    assert data["metadata"]["instagram"]["firstComment"] == "first!"
    shown = admin.get("/api/buffer/posts").json()["posts"]
    assert [p["id"] for p in shown] == [again.json()["id"]]  # the new one stands for both
    assert admin.post(f"/api/buffer/posts/{post['id']}/retry", json={}).status_code == 422

    # A failed post can be removed from Buffer instead.
    with env.sessions() as session:
        row = session.get(BufferPost, again.json()["id"])
        row.status = "error"
        session.commit()
    assert admin.delete(f"/api/buffer/posts/{again.json()['id']}").status_code == 200
    assert deleted[-1] == again.json()["post_id"]
    assert admin.get("/api/me").json()["buffer_failed"] == 0

    assert admin.get("/api/buffer/posts").json()["auto_retry"] is True
    assert admin.put("/api/buffer/auto-retry", json={"on": False}).json() == {"auto_retry": False}
    assert admin.get("/api/buffer/posts").json()["auto_retry"] is False


def test_a_download_of_a_posted_video_is_noted_on_its_post(env, monkeypatch):
    from agentic_editor.db import BufferPost

    fake_buffer(monkeypatch)
    env.settings.public_url = "https://editor.example.com"
    admin = env.client
    admin.post("/api/buffer/keys", json={"key": "key-one-1234"})
    output = output_of(admin)
    body = {"channels": ["c1"], "text": "x", "mode": "addToQueue"}
    link = admin.post(f"/api/outputs/{output}/buffer", json=body).json()["link"]
    path = link.split("editor.example.com")[1]
    got = TestClient(admin.app).get(path)  # anyone with the link, no login
    assert got.status_code == 200 and got.content == b"fake video"
    assert "immutable" in got.headers["cache-control"]
    with env.sessions() as session:
        (row,) = session.scalars(select(BufferPost)).all()
        (fetch,) = row.fetches
    assert fetch["whole"] and fetch["bytes"] == fetch["of"] == len(b"fake video")
    assert fetch["by"] == "testclient"


def r2_body(**more):
    return {"account_id": "0123456789abcdef0123456789abcdef", "access_key_id": "AKID12345678",
            "secret_access_key": "secret-key-9876", "bucket": "aiedit-reels",
            "public_url": "https://media.example.com/"} | more  # fmt: skip


def test_r2_is_set_up_by_an_admin_after_a_check(env, monkeypatch):
    from agentic_editor import hosting

    checked = []
    monkeypatch.setattr(hosting, "check", lambda config: checked.append(config))
    admin = env.client
    assert admin.get("/api/admin/hosting").json()["configured"] is False
    _, riya = employee(env, presets=["square-1x1"])
    assert riya.get("/api/admin/hosting").status_code == 403
    assert riya.put("/api/admin/hosting", json=r2_body()).status_code == 403
    assert admin.put("/api/admin/hosting", json=r2_body(account_id="not hex!")).status_code == 422

    def refuse(config):
        raise hosting.HostingError("the public address answered 404")

    monkeypatch.setattr(hosting, "check", refuse)
    failed = admin.put("/api/admin/hosting", json=r2_body())
    assert failed.status_code == 422 and "not saved" in failed.json()["detail"]
    assert admin.get("/api/admin/hosting").json()["configured"] is False

    monkeypatch.setattr(hosting, "check", lambda config: checked.append(config))
    state = admin.put("/api/admin/hosting", json=r2_body())
    assert state.status_code == 200, state.text
    shown = state.json()
    assert shown["configured"] and shown["enabled"] and shown["bucket"] == "aiedit-reels"
    assert shown["public_url"] == "https://media.example.com" and shown["secret_tail"] == "9876"
    assert "secret-key" not in state.text  # the secret never goes back to the browser
    # Saved again without the secret: the one saved before stays.
    admin.put("/api/admin/hosting", json=r2_body(secret_access_key="", bucket="other-bucket"))
    assert checked[-1].secret_access_key == "secret-key-9876"
    assert checked[-1].bucket == "other-bucket"
    assert admin.post("/api/admin/hosting/off").json()["enabled"] is False
    assert admin.post("/api/admin/hosting/on").json()["enabled"] is True


def test_with_r2_buffer_gets_the_buckets_link_and_falls_back_to_ours(env, monkeypatch):
    import time as time_

    from agentic_editor import hosting
    from agentic_editor.db import BufferPost, HostedFile

    _, sent = fake_buffer(monkeypatch)
    monkeypatch.setattr(hosting, "check", lambda config: None)
    put = []

    def upload(config, path, key):
        time_.sleep(0.1)
        put.append(key)

    monkeypatch.setattr(hosting, "upload", upload)
    env.settings.public_url = "https://editor.example.com"
    admin = env.client
    admin.put("/api/admin/hosting", json=r2_body())
    admin.post("/api/buffer/keys", json={"key": "key-one-1234"})
    output = output_of(admin)
    # Opening the dialog starts the upload; the post waits for it, and it happens once.
    assert admin.get(f"/api/outputs/{output}/buffer").status_code == 200
    body = {"channels": ["c1", "c2"], "text": "x", "mode": "addToQueue"}
    posted = admin.post(f"/api/outputs/{output}/buffer", json=body).json()
    assert posted["hosted"] and posted["link"].startswith("https://media.example.com/reels/")
    assert (
        len(put) == 1 and [d["assets"][0]["video"]["url"] for _, d in sent] == [posted["link"]] * 2
    )
    with env.sessions() as session:
        rows = session.scalars(select(BufferPost)).all()
        assert {r.hosted for r in rows} == {put[0]} and len(rows) == 2
        assert session.get(HostedFile, put[0]).size == len(b"fake video")

    # The upload fails: our own link, said so.
    def broken(config, path, key):
        raise hosting.HostingError("the token may not write to this bucket")

    monkeypatch.setattr(hosting, "upload", broken)
    second = output_of(admin)
    posted = admin.post(f"/api/outputs/{second}/buffer", json=body | {"channels": ["c1"]}).json()
    assert not posted["hosted"] and "/api/pub/" in posted["link"]
    assert "may not write" in posted["results"][0]["note"]
    # Turned off: our own link, nothing tried.
    admin.post("/api/admin/hosting/off")
    third = output_of(admin)
    posted = admin.post(f"/api/outputs/{third}/buffer", json=body | {"channels": ["c1"]}).json()
    assert not posted["hosted"] and "note" not in posted["results"][0]


def test_an_admins_private_presets_are_seen_by_them_and_the_primary_account_only(env, monkeypatch):
    monkeypatch.setattr(api, "FAILED_LOGIN_DELAY", 0)
    boss = env.client
    clients = {}
    for name in ("prajjwal", "arham"):
        ask = {"username": name, "password": f"{name}-pass-1", "role": "admin"}
        made = boss.post("/api/admin/users", json=ask | {"my_password": PASSWORD})
        assert made.status_code == 200, made.text
        clients[name] = TestClient(boss.app)
        login = {"username": name, "password": f"{name}-pass-1"}
        assert clients[name].post("/api/login", json=login).status_code == 200
    prajjwal, arham = clients["prajjwal"], clients["arham"]
    people = {a["username"]: a for a in boss.get("/api/admin/users").json()}
    url = f"/api/admin/users/{people['prajjwal']['id']}/private-presets"
    # Every one, the preset out of the lists too (presets.hidden): the copies are counted.
    shared = sorted(p["name"] for p in boss.get("/api/presets?hidden=true").json())

    # Only the primary account turns it on; the shared presets come along as copies.
    assert arham.put(url, json={"on": True}).status_code == 403
    turned = boss.put(url, json={"on": True}).json()
    assert turned == {"private_presets": True, "presets_by": None, "presets": len(shared)}
    me = boss.get("/api/me").json()
    mine = f"/api/admin/users/{me['id']}/private-presets"
    assert boss.put(mine, json={"on": True}).status_code == 422  # the primary's stay shared
    assert boss.get("/api/admin/users").json()[-2]["private_presets"] is True

    # A preset prajjwal makes is his: arham and the shared folder don't have it.
    own = next(p for p in prajjwal.get("/api/presets").json() if p["name"] == shared[0])
    made = prajjwal.put("/api/presets/kick-clips", json=own | {"name": "kick-clips",
                                                               "label": "Kick clips"})  # fmt: skip
    assert made.status_code == 200, made.text
    assert "kick-clips" in [p["name"] for p in prajjwal.get("/api/presets").json()]
    assert "kick-clips" not in [p["name"] for p in arham.get("/api/presets").json()]
    assert "kick-clips" not in [p["name"] for p in boss.get("/api/presets").json()]
    whose = f"/api/presets?owner={people['prajjwal']['id']}"
    assert arham.get(whose).status_code == 403
    assert "kick-clips" in [p["name"] for p in boss.get(whose).json()]
    # His copies are his: a change to a shared preset doesn't reach him, nor his to it.
    assert len(prajjwal.get("/api/presets?hidden=true").json()) == len(shared) + 1

    # Back on the shared presets: his folder waits for when it is turned on again.
    assert boss.put(url, json={"on": False}).json()["private_presets"] is False
    assert "kick-clips" not in [p["name"] for p in prajjwal.get("/api/presets").json()]
    assert boss.put(url, json={"on": True}).json()["presets"] == len(shared) + 1


def test_an_employees_presets_can_be_one_admins_and_the_primarys_alone(env, monkeypatch):
    monkeypatch.setattr(api, "FAILED_LOGIN_DELAY", 0)
    boss = env.client
    clients = {}
    for name in ("prajjwal", "arham"):
        ask = {"username": name, "password": f"{name}-pass-1", "role": "admin"}
        assert (
            boss.post("/api/admin/users", json=ask | {"my_password": PASSWORD}).status_code == 200
        )
        clients[name] = TestClient(boss.app)
        login = {"username": name, "password": f"{name}-pass-1"}
        assert clients[name].post("/api/login", json=login).status_code == 200
    prajjwal, arham = clients["prajjwal"], clients["arham"]
    worker, _ = employee(env, "employee")
    people = {a["username"]: a for a in boss.get("/api/admin/users").json()}
    url = f"/api/admin/users/{worker['id']}/private-presets"
    assert boss.put(url, json={"on": True}).status_code == 422  # for which admin?
    assert arham.put(url, json={"on": True, "by": people["arham"]["id"]}).status_code == 403
    done = boss.put(url, json={"on": True, "by": people["prajjwal"]["id"]}).json()
    assert done["private_presets"] and done["presets_by"] == people["prajjwal"]["id"]

    whose = f"/api/presets?owner={worker['id']}"
    assert prajjwal.get(whose).status_code == 200 and boss.get(whose).status_code == 200
    assert arham.get(whose).status_code == 403
    assert arham.get(f"/api/admin/users/{worker['id']}/presets").status_code == 403
    name = boss.get("/api/presets").json()[0]["name"]
    sent = arham.post(f"/api/presets/{name}/share", json={"to": [worker["id"]]})
    assert sent.status_code == 403
    assert arham.post(f"/api/presets/{name}/share", json={}).json()["sent_to"] == []
    assert prajjwal.post(f"/api/presets/{name}/share", json={}).json()["sent_to"] == ["employee"]
    listed = {a["username"]: a for a in arham.get("/api/admin/users").json()}
    assert listed["employee"]["presets_by"] == people["prajjwal"]["id"]

    assert boss.put(url, json={"on": False}).json()["presets_by"] is None
    assert arham.get(whose).status_code == 200


def test_the_dm_queue_keeps_each_persons_message(env):
    import json as json_

    from agentic_editor import features
    from agentic_editor.db import Setting

    assert features.DEFAULTS["dm_queue"] == ("siddhant-content",)
    name = env.client.get("/api/me").json()["user"]
    assert env.client.get("/api/niche-message").status_code == 403  # no Accounts tab yet
    with env.sessions() as session:
        session.merge(Setting(key="feature:niche_finder", value=json_.dumps([name])))
        session.commit()
    first = env.client.get("/api/niche-message").json()
    assert first == {"message": "Are you interested in selling your page?"}
    mine = "Hi @{handle}, are you interested in selling {name}?"
    assert env.client.put("/api/niche-message", json={"message": f"  {mine} "}).json() == {
        "message": mine
    }
    assert env.client.get("/api/niche-message").json()["message"] == mine
    # Emptied, it goes back to the first message rather than sending nothing.
    reset = env.client.put("/api/niche-message", json={"message": " "}).json()
    assert reset["message"] == "Are you interested in selling your page?"


def test_only_the_primary_account_sees_everyones_renders(env, monkeypatch, tmp_path):
    monkeypatch.setattr(api, "FAILED_LOGIN_DELAY", 0)
    boss = env.client
    ask = {"username": "arham", "password": "arham-pass-1", "role": "admin"}
    assert boss.post("/api/admin/users", json=ask | {"my_password": PASSWORD}).status_code == 200
    arham = TestClient(boss.app)
    login = {"username": "arham", "password": "arham-pass-1"}
    assert arham.post("/api/login", json=login).status_code == 200
    _, riya = employee(env)

    bosses = start(boss)[0]["id"]
    arhams = start(arham, sources=("https://x.test/a",))[0]["id"]
    riyas = start(riya, sources=("https://x.test/r",))[0]["id"]

    # Another admin sees only their own renders, like an employee, with no names on them.
    assert [j["id"] for j in arham.get("/api/jobs").json()] == [arhams]
    assert arham.get("/api/jobs").json()[0]["owner"] is None
    for other in (bosses, riyas):
        assert arham.get(f"/api/jobs/{other}").status_code == 404
        assert arham.post(f"/api/jobs/{other}/retry").status_code == 404
        output = boss.get(f"/api/jobs/{other}").json()["outputs"][0]["id"]
        assert arham.get(f"/api/outputs/{output}/video").status_code == 404
    assert [j["id"] for j in riya.get("/api/jobs").json()] == [riyas]

    # The primary account sees everyone's, each with who made it.
    seen = {j["id"]: j["owner"] for j in boss.get("/api/jobs").json()}
    assert seen == {bosses: "admin", arhams: "arham", riyas: "riya"}
    output = boss.get(f"/api/jobs/{arhams}").json()["outputs"][0]["id"]
    assert boss.get(f"/api/outputs/{output}/video").status_code != 404

    # The piles too: each their own, the primary account everyone's.
    assert sum(boss.get("/api/piles").json().values()) == 3
    assert sum(arham.get("/api/piles").json().values()) == 1
    pile = next(p for p, n in arham.get("/api/piles").json().items() if n)
    assert [j["id"] for j in arham.get(f"/api/piles/{pile}").json()] == [arhams]

    # Folders on the piles and feeds, which make renders, follow the same rule.
    folder = riya.post("/api/pile-folders", json={"preset": "square-1x1", "name": "Riya's"})
    assert arham.get("/api/pile-folders").json() == []
    assert arham.delete(f"/api/pile-folders/{folder.json()['id']}").status_code == 404
    assert [f["name"] for f in boss.get("/api/pile-folders").json()] == ["Riya's"]
    feed = add_folder_feed(env, tmp_path)
    assert feed.status_code == 200, feed.text
    assert arham.get("/api/feeds").json() == []
    assert arham.delete(f"/api/feeds/{feed.json()['id']}").status_code == 404

    # An account given "all_work" sees everyone's too, with who made each...
    from agentic_editor.db import Setting

    with env.sessions() as db:
        db.add(Setting(key="feature:all_work", value=json.dumps(["arham"])))
        db.commit()
    seen = {j["id"]: j["owner"] for j in arham.get("/api/jobs").json()}
    assert seen == {bosses: "admin", arhams: "arham", riyas: "riya"}
    assert arham.get(f"/api/jobs/{riyas}").status_code == 200
    assert sum(arham.get("/api/piles").json().values()) == 3
    assert [f["name"] for f in arham.get("/api/pile-folders").json()] == ["Riya's"]
    assert [j["id"] for j in riya.get("/api/jobs").json()] == [riyas]

    # ...but clearing finished jobs clears only one's own, except for the primary account.
    assert arham.post("/api/jobs/clear").json()["deleted"] == 1
    assert {j["id"] for j in boss.get("/api/jobs").json()} >= {bosses, riyas}


def test_only_the_primary_account_sets_the_instagram_login_and_it_is_never_shown(env, monkeypatch):
    monkeypatch.setattr(api, "FAILED_LOGIN_DELAY", 0)
    boss = env.client
    ask = {"username": "arham", "password": "arham-pass-1", "role": "admin"}
    assert boss.post("/api/admin/users", json=ask | {"my_password": PASSWORD}).status_code == 200
    arham = TestClient(boss.app)
    login = {"username": "arham", "password": "arham-pass-1"}
    assert arham.post("/api/login", json=login).status_code == 200
    _, riya = employee(env)
    cookies = ".instagram.com\tTRUE\t/\tTRUE\t1795000000\tsessionid\t123%3Asecret\n"
    url = "/api/system/instagram-login"

    assert boss.get(url).json() == {
        "set": False, "since": None, "until": None, "signed_out": None
    }  # fmt: skip
    assert riya.get(url).status_code == 403
    assert arham.put(url, json={"cookies": cookies}).status_code == 403
    bad = boss.put(url, json={"cookies": ".google.com\tTRUE\t/\tTRUE\t0\tSID\tx" * 2})
    assert bad.status_code == 422 and "no Instagram sign-in" in bad.json()["detail"]
    saved = boss.put(url, json={"cookies": cookies})
    assert saved.status_code == 200 and saved.json()["set"]
    seen = arham.get(url)  # other admins see that it is set, never the cookies
    assert seen.json()["set"] and "secret" not in seen.text and "secret" not in saved.text
    assert (env.settings.media_dir / "instagram-cookies.txt").read_text().count("secret") == 1
    assert arham.delete(url).status_code == 403
    assert boss.delete(url).json()["set"] is False


def test_only_the_primary_account_sets_the_youtube_login_and_it_is_never_shown(env, monkeypatch):
    monkeypatch.setattr(api, "FAILED_LOGIN_DELAY", 0)
    boss = env.client
    ask = {"username": "arham", "password": "arham-pass-1", "role": "admin"}
    assert boss.post("/api/admin/users", json=ask | {"my_password": PASSWORD}).status_code == 200
    arham = TestClient(boss.app)
    login = {"username": "arham", "password": "arham-pass-1"}
    assert arham.post("/api/login", json=login).status_code == 200
    _, riya = employee(env)
    cookies = (
        ".youtube.com\tTRUE\t/\tTRUE\t1830000000\tLOGIN_INFO\tAFmm%3Asecret\n"
        ".youtube.com\tTRUE\t/\tTRUE\t1820000000\tSAPISID\tsecret2\n"
    )
    url = "/api/system/youtube-login"

    assert boss.get(url).json() == {
        "set": False, "since": None, "until": None, "signed_out": None, "resting_until": None,
        "tokens": {"set": False, "up": False, "version": None},
    }  # fmt: skip
    assert riya.get(url).status_code == 403
    refused = arham.put(url, json={"cookies": cookies})
    assert refused.status_code == 403 and "YouTube login" in refused.json()["detail"]
    instagram = ".instagram.com\tTRUE\t/\tTRUE\t1795000000\tsessionid\t123%3Asecret\n"
    bad = boss.put(url, json={"cookies": instagram})
    assert bad.status_code == 422 and "no YouTube sign-in" in bad.json()["detail"]
    saved = boss.put(url, json={"cookies": cookies})
    assert saved.status_code == 200 and saved.json()["set"]
    seen = arham.get(url)  # other admins see that it is set, never the cookies
    assert seen.json()["set"] and "secret" not in seen.text and "secret" not in saved.text
    assert (env.settings.media_dir / "youtube-cookies.txt").read_text().count("secret") == 2
    # The Instagram login is another one.
    assert boss.get("/api/system/instagram-login").json()["set"] is False
    assert arham.delete(url).status_code == 403
    assert boss.delete(url).json()["set"] is False


def test_a_download_only_preset_gets_its_post_caption_after_every_download(env, monkeypatch):
    from agentic_editor import caption

    fake_captions(monkeypatch, env)
    watched = []
    monkeypatch.setattr(
        jobs,
        "caption_from_video",
        lambda *args: watched.append(args) or caption.Written("A Kick clip 🎮", [], []),
    )
    square = {p["name"]: p for p in env.client.get("/api/presets").json()}["square-1x1"]
    body = {k: v for k, v in square.items() if k != "post_caption"}
    body |= {"name": "only-dl", "label": "Only download", "download_only": True}
    saved = env.client.put("/api/presets/only-dl", json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()["post_caption"]["enabled"] is True
    assert saved.json()["post_caption"]["about"] == "video"
    (job,) = start(env.client, presets=("only-dl",))
    output = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]
    assert output["caption_status"] == "done" and output["caption"] == "A Kick clip 🎮"
    assert watched  # written from what the video shows


def test_a_download_only_preset_can_post_the_original_description_word_for_word(env, monkeypatch):
    def never(*args, **kwargs):
        raise AssertionError("copying the description needs no model")

    monkeypatch.setattr(jobs, "write_caption", never)
    monkeypatch.setattr(jobs, "caption_from_video", never)
    posted = "GTA 6 leak 😳🔥\n\nFollow for more\n#gta6 #gaming"
    plain = env.run

    def with_description(source, presets, settings, *rest, **kwargs):
        result = plain(source, presets, settings, *rest, **kwargs)
        meta = {"title": "t", "url": source, "description": posted if "/v" in source else ""}
        (settings.media_dir / "source.json").write_text(json.dumps(meta))
        return result

    env.run = with_description
    square = {p["name"]: p for p in env.client.get("/api/presets").json()}["square-1x1"]
    body = {k: v for k, v in square.items() if k != "post_caption"}
    body |= {"name": "download-gta", "label": "download gta", "download_only": True,
             "post_caption": {"enabled": True, "about": "original"}}  # fmt: skip
    saved = env.client.put("/api/presets/download-gta", json=body)
    assert saved.status_code == 200, saved.text
    (job,) = start(env.client, presets=("download-gta",))
    output = env.client.get(f"/api/jobs/{job['id']}").json()["outputs"][0]
    # Ready with the video, not queued behind other videos for a turn.
    assert output["caption_status"] == "done" and output["caption"] == posted
    assert output["caption_sources"] == [{"title": "The post's own description",
                                          "url": "https://x.test/v"}]  # fmt: skip
    # A post without a description says so instead of making one up.
    (bare,) = start(env.client, sources=("https://x.test/nothing",), presets=("download-gta",))
    output = env.client.get(f"/api/jobs/{bare['id']}").json()["outputs"][0]
    assert output["caption_status"] == "failed" and output["caption"] in (None, "")
    assert output["caption_notes"] == ["the original post has no description to copy"]
    # Asked for again from the card, it copies again.
    monkeypatch.setattr(
        jobs,
        "write_caption",
        lambda output_id: jobs.run_caption(output_id, env.sessions, env.settings, CaptionRouter()),
    )
    (env.settings.media_dir / "source.json").write_text(json.dumps({"description": "now there"}))
    assert env.client.post(f"/api/outputs/{output['id']}/caption").status_code == 200
    output = env.client.get(f"/api/jobs/{bare['id']}").json()["outputs"][0]
    assert output["caption_status"] == "done" and output["caption"] == "now there"


def test_a_reel_goes_to_instagram_as_a_link_anyone_can_open(env, monkeypatch, caplog):
    from agentic_editor import instagram
    from agentic_editor.db import InstagramChannel, User

    job_id = start(env.client)[0]["id"]
    output = env.client.get(f"/api/jobs/{job_id}").json()["outputs"][0]
    with env.sessions() as db:
        me = db.query(User).filter_by(role="admin").first()
        db.add(InstagramChannel(id="1784", owner_id=me.id, username="vocals", access_token="t"))
        db.commit()
    sent = []

    def post_reel(channel, video_url, caption, share_to_feed):
        sent.append(video_url)
        return "post-1"

    monkeypatch.setattr(instagram, "post_reel", post_reel)
    body = {"channel_id": "1784", "caption": "Hi", "share_to_feed": True}
    answer = env.client.post(f"/api/outputs/{output['id']}/instagram", json=body)
    assert answer.json() == {"post_id": "post-1", "channel": "vocals"}
    path = sent[0].split("://", 1)[1].split("/", 1)[1]
    assert re.fullmatch(r"api/pub/[\w-]{32}\.mp4", path)
    env.client.post("/api/logout")
    fetched = env.client.get("/" + path)  # what Instagram's servers do, without a login
    assert fetched.status_code == 200 and fetched.content == b"fake video"
    login(env.client)

    def refused(channel, video_url, caption, share_to_feed):
        raise instagram.InstagramError("Instagram rejected the video: ERROR")

    monkeypatch.setattr(instagram, "post_reel", refused)
    answer = env.client.post(f"/api/outputs/{output['id']}/instagram", json=body)
    assert answer.status_code == 502 and "rejected" in answer.json()["detail"]
    assert "posting output" in caplog.text and "rejected" in caplog.text


def test_a_folder_shared_with_a_client_opens_without_a_login(env, tmp_path):
    client = env.client
    ids = []
    with env.sessions() as db:
        for i in range(4):
            job = Job(source=f"https://x.test/{i}", presets=["square-1x1"], status="done",
                      title=f"Stream {i}")  # fmt: skip
            db.add(job)
            db.flush()
            video = tmp_path / f"clip{i}.mp4"
            video.write_bytes(b"0123456789" * 100)
            thumb = tmp_path / f"clip{i}.jpg"
            Image.new("RGB", (1080, 1920), "red").save(thumb)
            output = Output(job_id=job.id, preset="square-1x1", path=str(video), duration=20.5,
                            planner="fake-model", edl={}, thumbnail=str(thumb), title=f"Clip {i}",
                            caption=f"caption {i}" if i == 1 else "secret draft",
                            caption_status="done" if i == 1 else "writing")  # fmt: skip
            db.add(output)
            db.flush()
            ids.append(output.id)
        db.commit()
    made = client.post("/api/pile-folders", json={"preset": "square-1x1", "name": "For Capp"})
    folder = made.json()
    assert folder["share"] is None
    inner = client.post(
        "/api/pile-folders",
        json={"preset": "square-1x1", "parent_id": folder["id"], "name": "Week 2"},
    )
    for output_id, where in ((ids[0], folder["id"]), (ids[1], inner.json()["id"]),
                             (ids[3], folder["id"])):  # fmt: skip
        client.post(f"/api/outputs/{output_id}/folder", json={"folder_id": where})
    client.post(f"/api/outputs/{ids[3]}/verdict", json={"verdict": "dismissed"})

    shared = client.post(f"/api/pile-folders/{folder['id']}/share").json()
    token = shared["share"]
    assert token and len(token) == 24
    assert client.post(f"/api/pile-folders/{folder['id']}/share").json()["share"] == token
    listed = {f["id"]: f["share"] for f in client.get("/api/pile-folders").json()}
    assert listed[folder["id"]] == token and listed[inner.json()["id"]] is None

    anon = TestClient(client.app)  # no login
    assert anon.get("/api/piles/ready").status_code == 401
    seen = anon.get(f"/api/shared/{token}").json()
    assert seen["name"] == "For Capp"
    # The folder's and its inner folder's videos, newest first; not the dismissed one, nor
    # the one in no folder; a caption only once written.
    assert [c["id"] for c in seen["clips"]] == [ids[1], ids[0]]
    assert [c["caption"] for c in seen["clips"]] == ["caption 1", ""]
    assert seen["clips"][0]["title"] == "Clip 1" and seen["clips"][0]["duration"] == 20.5
    whole = anon.get(f"/api/shared/{token}/{ids[0]}/video")
    assert whole.status_code == 200 and whole.content == b"0123456789" * 100
    part = anon.get(f"/api/shared/{token}/{ids[0]}/video", headers={"Range": "bytes=0-9"})
    assert part.status_code == 206 and part.content == b"0123456789"
    saved = anon.get(f"/api/shared/{token}/{ids[0]}/video?download=1")
    assert "attachment" in saved.headers["content-disposition"]
    thumb = anon.get(f"/api/shared/{token}/{ids[1]}/thumbnail?width=480")
    assert thumb.status_code == 200 and Image.open(io.BytesIO(thumb.content)).width == 480
    assert anon.get(f"/api/shared/{token}/{ids[2]}/video").status_code == 404  # not in it
    assert anon.get(f"/api/shared/{token}/{ids[3]}/video").status_code == 404  # dismissed
    assert anon.get("/api/shared/not-a-token-at-all-xxxxx").status_code == 404
    assert anon.get("/api/shared/x").status_code == 404

    # Someone who can't see the folder can't share it or take its link away.
    _, riya = employee(env)
    assert riya.post(f"/api/pile-folders/{folder['id']}/share").status_code == 404
    assert riya.delete(f"/api/pile-folders/{folder['id']}/share").status_code == 404

    off = client.delete(f"/api/pile-folders/{folder['id']}/share")
    assert off.json()["share"] is None
    assert anon.get(f"/api/shared/{token}").status_code == 404
    # Shared again it gets a new link; deleting the folder takes it away.
    again = client.post(f"/api/pile-folders/{folder['id']}/share").json()["share"]
    assert again != token and anon.get(f"/api/shared/{again}").status_code == 200
    assert client.delete(f"/api/pile-folders/{folder['id']}").status_code == 200
    assert anon.get(f"/api/shared/{again}").status_code == 404


def test_a_job_waiting_for_youtube_says_until_when_and_may_be_deleted(env, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from agentic_editor import download

    until = datetime.now(UTC) + timedelta(minutes=20)
    monkeypatch.setattr(jobs.process, "schedule", lambda args, delay: None, raising=False)

    def turned_away(source, presets, settings, backends, notes, progress, run_id=None):
        raise download.YouTubeBusy("YouTube asked to confirm it isn't a bot", until)

    env.run = turned_away
    (job,) = start(env.client)
    seen = env.client.get(f"/api/jobs/{job['id']}").json()
    assert seen["status"] == "queued" and seen["stage"] == jobs.WAITING
    assert abs(datetime.fromisoformat(seen["waiting_until"]).timestamp() - until.timestamp()) < 1
    # A job simply queued can't go (a worker may take it any moment); one waiting can.
    with env.sessions() as db:
        db.add(Job(id="queued1", source="https://x.test/q", presets=["square-1x1"]))
        db.commit()
    assert env.client.delete("/api/jobs/queued1").status_code == 409
    assert env.client.delete(f"/api/jobs/{job['id']}").status_code == 200
    assert env.client.get(f"/api/jobs/{job['id']}").status_code == 404
    with env.sessions() as db:
        assert db.get(Job, "queued1") is not None
    # YouTube's rest shows on the System page.
    download._bot_check()
    assert env.client.get("/api/system/youtube-login").json()["resting_until"] is not None


def test_story_posts_are_made_downloaded_and_deleted(env, monkeypatch):
    made = []
    monkeypatch.setattr(jobs, "make_story", made.append)
    monkeypatch.setattr(features, "enabled", lambda *args: True)
    body = {
        "page": "clasicosantesdel2000",
        "singer": "Mina",
        "idea": "her first song",
        "lang": "es",
    }
    post = env.client.post("/api/posts", json=body).json()
    assert made == [post["id"]] and post["status"] == "queued"
    assert env.client.get(f"/api/posts/{post['id']}/zip").status_code == 404
    folder = jobs.story_folder(env.settings, post["id"])
    folder.mkdir(parents=True)
    (folder / "00.jpg").write_bytes(b"jpg")
    assert env.client.get(f"/api/posts/{post['id']}/slides/0").content == b"jpg"
    assert env.client.get(f"/api/posts/{post['id']}/zip").content[:2] == b"PK"
    assert env.client.delete(f"/api/posts/{post['id']}").status_code == 200
    assert not folder.exists()
    assert env.client.get("/api/posts").json()["posts"] == []


def test_the_api_takes_a_page_alone_and_singers_as_before(env, monkeypatch):
    made = []
    monkeypatch.setattr(jobs, "make_story", made.append)
    monkeypatch.setattr(features, "enabled", lambda *args: True)
    client = env.client
    first = client.get("/api/posts").json()
    assert first["page"] is None and first["langs"]["vozsinautotune"] == "es"
    assert first["langs"]["artistisenzaautotune"] == "it"
    # The page alone: its language is its look's.
    post = client.post("/api/posts/ideas", json={"page": "VozSinAutotune"}).json()
    assert post["kind"] == "ideas" and made == [post["id"]]
    assert post["asked"] == {"singers": [], "lang": "es", "page": "vozsinautotune"}
    assert client.get("/api/posts").json()["page"] == "vozsinautotune"
    # A language chosen by hand wins; a page without a look of its own is Italian.
    chosen = client.post("/api/posts/ideas", json={"page": "vozsinautotune", "lang": "en"})
    assert chosen.json()["asked"]["lang"] == "en"
    assert client.post("/api/posts/ideas", json={"page": "newpage"}).json()["asked"]["lang"] == "it"
    # Singers typed by hand: what was stored before.
    typed = client.post("/api/posts/ideas", json={"singers": [" Mina ", ""], "lang": "it"}).json()
    assert typed["asked"] == {"singers": ["Mina"], "lang": "it"}
    assert client.post("/api/posts/ideas", json={"singers": ["Mina"]}).json()["asked"] == {
        "singers": ["Mina"],
        "lang": "it",
    }
    # Neither, too many singers, or a page's name that is a path: refused.
    assert client.post("/api/posts/ideas", json={"singers": [" "]}).status_code == 422
    assert client.post("/api/posts/ideas", json={}).status_code == 422
    assert client.post("/api/posts/ideas", json={"singers": ["a"] * 6}).status_code == 422
    assert client.post("/api/posts/ideas", json={"page": "../default"}).status_code == 422
    # Making a post remembers its page too.
    body = {"page": "clasicosantesdel2000", "singer": "Mina", "idea": "her first song"}
    client.post("/api/posts", json=body)
    assert client.get("/api/posts").json()["page"] == "clasicosantesdel2000"


def test_story_posts_need_the_feature(env, monkeypatch):
    monkeypatch.setattr(features, "enabled", lambda *args: False)
    assert env.client.get("/api/posts").status_code == 403


@pytest.mark.parametrize(
    "link", ["https://www.instagram.com/mathvibe20?knvt=abc", "https://instagram.com/a.b_c/reels/"]
)
def test_an_instagram_page_link_is_refused_plainly(env, link):
    answer = env.client.post("/api/styles", json={"source": link})
    assert answer.status_code == 422 and "not of one video" in answer.json()["detail"]


def test_reel_links_are_not_taken_for_pages():
    for link in (
        "https://www.instagram.com/reel/DcMJnymTY-K/?x=1",
        "https://www.instagram.com/reels/DcMJnymTY-K/",
        "https://www.instagram.com/p/DcMJnymTY-K",
        "https://www.instagram.com/somepage/reel/DcMJnymTY-K/",
        "https://youtu.be/abc",
    ):
        assert not api.INSTAGRAM_PAGE.match(link), link


def test_regenerating_one_part_asks_for_that_part_only(env):
    first = start(env.client, presets=("story-parts-16x9",))[0]
    env.client.post(
        f"/api/jobs/{first['id']}/regenerate",
        json={"preset": "story-parts-16x9", "part": 3},
    )
    assert env.calls[-1]["notes"] == "part: 3"
