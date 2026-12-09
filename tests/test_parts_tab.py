"""The Parts tab: a long video cut into parts without choosing a preset (api /api/parts)."""

import json
import shutil

import pytest

from agentic_editor import api, autopilot, eta, jobs, pipeline, presets
from agentic_editor.backends import Backends
from agentic_editor.db import (
    Event,
    Job,
    Output,
    PileFolder,
    PresetBuffer,
    Setting,
    make_sessionmaker,
)
from agentic_editor.edl import EDL, Clip
from agentic_editor.presets import PARTS_TAB, load_preset, load_presets, parts_tab
from agentic_editor.settings import ROOT, Settings
from tests import test_api
from tests.test_api import employee, fake_buffer

env = test_api.env  # the signed-in admin and a pipeline that is faked

LINK = "https://x.test/long"
BEFORE = "story-parts-16x9"  # the tab's preset until its videos came out vertical


@pytest.fixture
def made(env):
    """The presets each job was run with, as the pipeline got them; every video is two
    parts (`env.total` of them), and a run makes the ones its notes ask for, as the
    pipeline does (pipeline.parts_asked)."""
    seen = []
    env.total = 2
    env.plain = env.run  # a video that isn't cut into parts

    def run(source, presets, settings, backends, notes, progress, run_id=None):
        seen.append({"source": source, "presets": presets, "notes": notes, "run": run_id})
        only, onward, _ = pipeline.parts_asked(notes)
        wanted = list(range(1, env.total + 1))
        if only:
            wanted = wanted[only - 1 :] if onward else [only]
        if not wanted:
            raise ValueError(f"there is no part {only}")
        progress("parts", str(len(wanted)))
        outputs = []
        for n in wanted:
            path = settings.media_dir / f"{run_id}-{n}.mp4"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fake video")
            edl = EDL(clips=[Clip(start=(n - 1) * 120, end=n * 120)], part=n, parts=env.total)
            outputs.append(
                pipeline.Output(presets[0].name, path, edl, "parts", caption=f"Part {n}")
            )
        return pipeline.Result("A long story", outputs)

    env.run = run
    return seen


def trial(client, **choices):
    """A video started on the tab: its first part is made, the others wait."""
    response = client.post("/api/parts", json={"sources": [LINK], **choices})
    assert response.status_code == 200, response.text
    return client.get(f"/api/jobs/{response.json()[0]['id']}").json()


def start(client, **choices):
    """A video started on the tab and then every part of it asked for (Produce more)."""
    job = trial(client, **choices)
    more = client.post(f"/api/parts/{job['id']}/more")
    assert more.status_code == 200, more.text
    return client.get(f"/api/jobs/{job['id']}").json()


def test_the_tab_makes_the_job_the_preset_made(env, made):
    job = trial(env.client)
    with_preset = env.client.post(
        "/api/jobs", json={"sources": [LINK + "2"], "presets": [PARTS_TAB]}
    ).json()[0]
    tab, old = (run["presets"] for run in made)
    shipped = load_preset(ROOT / "presets" / f"{PARTS_TAB}.yaml")
    # The same settings but for the name shown; the tab's defaults are the preset's.
    assert tab[0].model_dump(exclude={"label"}) == shipped.model_dump(exclude={"label"})
    assert old[0] == shipped
    assert (tab[0].parts.shortest, tab[0].parts.longest) == (90, 150)
    assert job["presets"] == with_preset["presets"] == [PARTS_TAB]
    assert job["parts"]["shortest"] == 90 and with_preset["parts"] is None


def test_what_is_chosen_on_the_tab_is_laid_over_the_shipped_preset(env, made):
    chosen = {
        "shortest": 60,
        "longest": 120,
        "label": "Episode {part}",
        "last_label": "",
        "position": "bottom",
        "page_name": "@thepage",
    }
    job = trial(env.client, **chosen)
    spec = made[0]["presets"][0].parts
    assert spec.enabled and {k: getattr(spec, k) for k in chosen} == chosen == job["parts"]
    shipped = load_preset(ROOT / "presets" / f"{PARTS_TAB}.yaml")
    assert (spec.font, spec.size, spec.caption) == (
        shipped.parts.font,
        shipped.parts.size,
        shipped.parts.caption,
    )
    assert made[0]["presets"][0].size == (1080, 1920)


@pytest.mark.parametrize(
    "choices",
    [
        {"shortest": 150, "longest": 90},
        {"shortest": 5},
        {"longest": 901},
        {"shortest": 601, "longest": 700},
        {"position": "middle"},
        {"label": "x" * 61},
    ],
)
def test_lengths_and_labels_are_checked_as_a_presets_are(env, made, choices):
    refused = env.client.post("/api/parts", json={"sources": [LINK], **choices})
    assert refused.status_code == 422, refused.text
    assert not made and env.client.get("/api/parts").json() == []


def test_the_shortest_longer_than_the_longest_says_so(env, made):
    refused = env.client.post("/api/parts", json={"sources": [LINK], "shortest": 200})
    assert "the shortest part is longer than the longest" in refused.text


def test_a_source_that_is_no_video_link_is_refused(env, made):
    assert env.client.post("/api/parts", json={"sources": ["not a link"]}).status_code == 422
    assert env.client.post("/api/parts", json={"sources": []}).status_code == 422
    assert not made


def test_without_the_feature_the_tab_is_refused(env, made):
    with env.sessions() as db:
        db.add(Setting(key="feature:parts_tab", value=json.dumps(["someone-else"])))
        db.commit()
    assert "parts_tab" not in env.client.get("/api/me").json()["features"]
    assert env.client.post("/api/parts", json={"sources": [LINK]}).status_code == 403
    assert env.client.get("/api/parts").status_code == 403
    assert not made


def test_everyone_has_the_tab_until_it_is_set_otherwise(env, made):
    assert "parts_tab" in env.client.get("/api/me").json()["features"]
    _, riya = employee(env, presets=[])
    assert "parts_tab" in riya.get("/api/me").json()["features"]
    # An employee with no presets at all makes parts.
    job = start(riya)
    assert job["status"] == "done" and len(job["outputs"]) == 2


def test_who_sees_everyones_work_sees_everyones_parts(env, made):
    _, riya = employee(env, presets=[])
    riyas = start(riya)["id"]
    _, sam = employee(env, name="sam", presets=[])
    assert sam.get("/api/parts").json() == []
    with env.sessions() as db:
        db.add(Setting(key="feature:all_work", value=json.dumps(["sam"])))
        db.commit()
    seen = sam.get("/api/parts").json()
    assert [(j["id"], j["owner"]) for j in seen] == [(riyas, "riya")]
    assert len(seen[0]["outputs"]) == 2
    # The primary account, as before; the one who made them, only their own.
    assert [j["id"] for j in env.client.get("/api/parts").json()] == [riyas]
    assert [j["id"] for j in riya.get("/api/parts").json()] == [riyas]


def test_the_job_is_in_the_usual_list_with_its_parts_as_outputs(env, made):
    job = start(env.client)
    listed = env.client.get("/api/jobs").json()
    assert [j["id"] for j in listed] == [job["id"]]
    shown = env.client.get(f"/api/jobs/{job['id']}").json()
    assert shown["status"] == "done" and shown["title"] == "A long story"
    assert [(o["edl"]["part"], o["duration"], o["caption"]) for o in shown["outputs"]] == [
        (1, 120.0, "Part 1"),
        (2, 120.0, "Part 2"),
    ]
    # Named as the tab is, not by the preset's file name.
    assert {o["preset_label"] for o in shown["outputs"]} == {"Parts"}
    assert env.client.delete(f"/api/jobs/{job['id']}").status_code == 200
    assert env.client.get("/api/parts").json() == []


def test_one_part_is_made_again_with_what_the_tab_chose(env, made):
    _, riya = employee(env, presets=[])
    job = start(riya, shortest=60, longest=100)
    again = riya.post(f"/api/jobs/{job['id']}/regenerate", json={"preset": PARTS_TAB, "part": 2})
    assert again.status_code == 200, again.text
    assert again.json()["parent_id"] == job["id"] and again.json()["parts"] == job["parts"]
    spec = made[-1]["presets"][0].parts
    assert (spec.shortest, spec.longest) == (60, 100) and made[-1]["notes"] == "part: 2"
    # A job made with a preset still needs one the person has.
    other = riya.post(f"/api/jobs/{job['id']}/regenerate", json={"preset": "square-1x1"})
    assert other.status_code == 422


def test_the_tab_lists_its_jobs_and_the_earlier_ones_made_with_the_preset(env, made):
    old = env.client.post(
        "/api/jobs", json={"sources": [LINK + "0"], "presets": [PARTS_TAB]}
    ).json()[0]
    usual = env.client.post(
        "/api/jobs", json={"sources": [LINK + "1"], "presets": ["square-1x1"]}
    ).json()[0]
    new = start(env.client)
    listed = [j["id"] for j in env.client.get("/api/parts").json()]
    assert listed == [new["id"], old["id"]] and usual["id"] not in listed
    # An employee sees only their own; the primary account, who sees everyone's renders,
    # theirs too.
    _, riya = employee(env, presets=[])
    theirs = start(riya)
    assert [j["id"] for j in riya.get("/api/parts").json()] == [theirs["id"]]
    assert theirs["id"] in [j["id"] for j in env.client.get("/api/parts").json()]
    assert theirs["id"] in [j["id"] for j in env.client.get("/api/jobs").json()]


def test_a_parts_preset_is_out_of_the_lists_but_still_loads_and_runs(env, made):
    names = [p["name"] for p in env.client.get("/api/presets").json()]
    assert PARTS_TAB not in names and "square-1x1" in names
    assert PARTS_TAB in load_presets(env.settings.presets_dir)
    # By its name it is still there: its YAML, a save, a job.
    assert env.client.get(f"/api/presets/{PARTS_TAB}/yaml").status_code == 200
    job = env.client.post("/api/jobs", json={"sources": [LINK], "presets": [PARTS_TAB]})
    assert job.status_code == 200 and made[-1]["presets"][0].name == PARTS_TAB
    # An admin's preset editor asks for the hidden ones too; an employee's never has them.
    shown = [p["name"] for p in env.client.get("/api/presets?hidden=true").json()]
    assert PARTS_TAB in shown
    account, riya = employee(env, presets=[])
    env.client.post(f"/api/presets/{PARTS_TAB}/share", json={"to": [account["id"]]})
    assert riya.get("/api/presets").json() == riya.get("/api/presets?hidden=true").json() == []
    theirs = env.client.get(f"/api/presets?owner={account['id']}&hidden=true").json()
    assert [p["name"] for p in theirs] == [PARTS_TAB]


def test_a_persons_copy_of_the_preset_stays_and_its_jobs_still_run(env, made):
    account, riya = employee(env, presets=[PARTS_TAB, "square-1x1"])
    folder = env.settings.presets_dir / "people" / account["id"]
    copy = load_preset(folder / f"{PARTS_TAB}.yaml")
    presets.save_preset(
        copy.model_copy(update={"parts": copy.parts.model_copy(update={"longest": 300})}), folder
    )
    old = riya.post("/api/jobs", json={"sources": [LINK], "presets": [PARTS_TAB]}).json()[0]
    assert made[-1]["presets"][0].parts.longest == 300
    # Made again, it is their copy's settings; the tab's job beside it uses the tab's.
    riya.post(f"/api/jobs/{old['id']}/regenerate", json={"preset": PARTS_TAB, "part": 1})
    assert made[-1]["presets"][0].parts.longest == 300
    start(riya)
    assert made[-1]["presets"][0].parts.longest == 150
    # Ticking their presets on the People page neither lists nor removes the copy.
    url = f"/api/admin/users/{account['id']}/presets"
    shown = env.client.get(url).json()
    assert PARTS_TAB not in [p["name"] for p in shown["presets"] + shown["own"]]
    env.client.put(url, json={"names": []})
    assert (folder / f"{PARTS_TAB}.yaml").exists() and not (folder / "square-1x1.yaml").exists()


def test_a_job_from_before_the_tab_still_loads_and_runs(tmp_path, monkeypatch):
    import sqlite3

    Session = make_sessionmaker(tmp_path / "app.db")
    with Session() as db:
        db.add(Job(id="old1", source=LINK, presets=[BEFORE]))
        db.commit()
    # As an older database has it: no `parts` or `parts_phase` column until the server
    # adds them.
    with sqlite3.connect(tmp_path / "app.db") as raw:
        raw.execute("ALTER TABLE jobs DROP COLUMN parts")
        raw.execute("ALTER TABLE jobs DROP COLUMN parts_phase")
    Session = make_sessionmaker(tmp_path / "app.db")
    folder = tmp_path / "presets"
    folder.mkdir()
    shutil.copy(ROOT / "presets" / f"{BEFORE}.yaml", folder)
    settings = Settings(presets_dir=folder, media_dir=tmp_path / "media", cache_dir=tmp_path)
    monkeypatch.setattr(jobs, "get_backends", lambda: Backends("cpu", "cpu", "x264", "h264"))
    monkeypatch.setattr(jobs, "write_caption", lambda output_id: pytest.fail("queued"))
    got = []

    def run(source, presets, settings, backends, notes, progress, run_id):
        got.extend(presets)
        assert notes is None  # every part at once, as before the trial
        edl = EDL(clips=[Clip(start=0, end=100)], part=1, parts=1)
        made = pipeline.Output(BEFORE, tmp_path / "1.mp4", edl, "parts", caption="Part 1")
        return pipeline.Result("A story", [made])

    jobs.run_job("old1", Session, settings, run)
    with Session() as db:
        job = db.get(Job, "old1")
        assert job.parts is None and job.parts_phase is None and job.status == "done", job.error
        assert got == [load_preset(folder / f"{BEFORE}.yaml")]
        assert got[0].size == (1920, 1080)
        output = job.outputs[0].id
    jobs.run_caption(output, Session, settings, router=object())
    with Session() as db:
        assert db.get(Output, output).caption == "Part 1"


def test_a_tab_jobs_caption_is_written_again_without_a_preset_of_that_name(env, made):
    _, riya = employee(env, presets=[])
    job = start(riya, label="Episode {part}")
    output = job["outputs"][1]["id"]
    with env.sessions() as db:
        db.get(Output, output).caption = "edited"
        db.commit()
    jobs.run_caption(output, env.sessions, env.settings, router=object())
    with env.sessions() as db:
        assert db.get(Output, output).caption == "Part 2"


def test_the_tabs_parts_post_to_buffer_with_channels_kept_for_them(env, made, monkeypatch):
    _, sent = fake_buffer(monkeypatch)
    _, riya = employee(env, presets=[])
    riya.post("/api/buffer/keys", json={"label": "One", "key": "key-one-1234"})
    # The tab has a row on the Buffer page though the person has no such preset.
    rows = {p["name"]: p["label"] for p in riya.get("/api/buffer").json()["presets"]}
    assert rows == {PARTS_TAB: "Parts"}
    linked = riya.put(f"/api/buffer/presets/{PARTS_TAB}", json={"channels": ["c1"]})
    assert linked.status_code == 200, linked.text
    output = start(riya)["outputs"][0]["id"]
    dialog = riya.get(f"/api/outputs/{output}/buffer").json()
    assert dialog["preset_label"] == "Parts" and dialog["linked"] == ["c1"]
    env.settings.public_url = "https://editor.example.com"
    body = {"channels": ["c2"], "text": "Part 1", "mode": "addToQueue", "remember": True}
    posted = riya.post(f"/api/outputs/{output}/buffer", json=body)
    assert posted.status_code == 200, posted.text
    assert [r["ok"] for r in posted.json()["results"]] == [True]
    assert [d["channelId"] for _, d in sent] == ["c2"]
    assert riya.get(f"/api/outputs/{output}/buffer").json()["linked"] == ["c2"]


def test_the_shipped_preset_the_tab_is_made_from_cant_be_deleted(env, monkeypatch):
    mine = env.settings.presets_dir / f"{PARTS_TAB}.yaml"
    monkeypatch.setattr(api, "parts_base", lambda name=PARTS_TAB: mine)
    assert env.client.delete(f"/api/presets/{PARTS_TAB}").status_code == 409
    assert mine.exists() and parts_tab().parts.enabled


# Part 1 first, as a trial; Produce more makes the others (owner, 2026-12-09).


def test_a_new_video_makes_only_part_one_and_says_how_many_wait(env, made):
    env.total = 5
    job = trial(env.client)
    assert (job["status"], job["stage"], job["progress"]) == ("done", "done", 1.0)
    assert (job["parts_phase"], job["parts_waiting"]) == ("trial", 4)
    # Numbered within the whole video, which was planned before any part was made.
    assert [(o["edl"]["part"], o["edl"]["parts"]) for o in job["outputs"]] == [(1, 5)]
    assert made[0]["notes"] == "part: 1" and job["notes"] is None
    with env.sessions() as db:
        said = db.query(Event).filter_by(job_id=job["id"], stage="finished").one().message
    assert said == "part 1 is ready as a trial; 4 more parts wait for Produce more"
    listed = env.client.get("/api/parts").json()
    assert [(j["id"], j["parts_waiting"]) for j in listed] == [(job["id"], 4)]
    assert env.client.get("/api/jobs").json()[0]["parts_waiting"] == 4


def test_produce_more_makes_the_rest_in_the_same_job_and_never_part_one_again(env, made):
    env.total = 4
    job = trial(env.client)
    first = job["outputs"][0]["id"]
    more = env.client.post(f"/api/parts/{job['id']}/more")
    assert more.status_code == 200, more.text
    after = env.client.get(f"/api/jobs/{job['id']}").json()
    assert (after["status"], after["parts_phase"], after["parts_waiting"]) == ("done", "rest", 0)
    assert [o["edl"]["part"] for o in after["outputs"]] == [1, 2, 3, 4]
    assert after["outputs"][0]["id"] == first  # the trial part is the one made then
    # One job for the whole video, run twice with one run id: one folder on disk.
    assert [(run["notes"], run["run"]) for run in made] == [
        ("part: 1", job["id"]),
        ("part: 2+", job["id"]),
    ]
    assert len(env.client.get("/api/jobs").json()) == 1
    # The same choices both times: nothing was planned again with other lengths.
    assert made[0]["presets"] == made[1]["presets"]
    assert [o["caption"] for o in after["outputs"]] == ["Part 1", "Part 2", "Part 3", "Part 4"]


def test_produce_more_pressed_twice_makes_the_rest_once(env, made, monkeypatch):
    job = trial(env.client)
    queued = []
    monkeypatch.setattr(jobs, "process", queued.append)  # the rest waits in the queue
    assert env.client.post(f"/api/parts/{job['id']}/more").status_code == 200
    waiting = env.client.get(f"/api/jobs/{job['id']}").json()
    assert (waiting["status"], waiting["stage"], waiting["parts_waiting"]) == (
        "queued",
        "queued",
        0,
    )
    again = env.client.post(f"/api/parts/{job['id']}/more")
    assert again.status_code == 409 and "already" in again.text
    assert queued == [job["id"]] and len(made) == 1
    jobs.run_job(job["id"], env.sessions, env.settings, env.run)
    assert env.client.post(f"/api/parts/{job['id']}/more").status_code == 409
    done = env.client.get(f"/api/jobs/{job['id']}").json()
    assert [o["edl"]["part"] for o in done["outputs"]] == [1, 2] and len(made) == 2


def test_a_video_of_one_part_is_simply_done(env, made):
    env.total = 1
    job = trial(env.client)
    assert (job["status"], job["parts_phase"], job["parts_waiting"]) == ("done", "trial", 0)
    assert len(job["outputs"]) == 1
    refused = env.client.post(f"/api/parts/{job['id']}/more")
    assert refused.status_code == 409 and "one part" in refused.text
    assert len(made) == 1


def test_jobs_from_before_the_trial_and_preset_jobs_have_nothing_waiting(env, made):
    with_preset = env.client.post(
        "/api/jobs", json={"sources": [LINK], "presets": [PARTS_TAB]}
    ).json()[0]
    assert made[-1]["notes"] is None  # every part at once
    with env.sessions() as db:  # a tab job as it was before the trial: all its parts made
        db.add(Job(id="before1", source=LINK, presets=[BEFORE], parts={"shortest": 60},
                   status="done", stage="done"))  # fmt: skip
        db.commit()
    for job_id in (with_preset["id"], "before1"):
        shown = env.client.get(f"/api/jobs/{job_id}").json()
        assert (shown["parts_phase"], shown["parts_waiting"]) == (None, 0)
        assert env.client.post(f"/api/parts/{job_id}/more").status_code == 409
    assert len(made) == 1


def test_only_who_may_see_a_job_can_produce_more_of_it(env, made):
    job = trial(env.client)
    _, riya = employee(env, presets=[])
    assert riya.post(f"/api/parts/{job['id']}/more").status_code == 404
    assert env.client.post("/api/parts/nosuchjob/more").status_code == 404
    with env.sessions() as db:
        db.add(Setting(key="feature:parts_tab", value=json.dumps(["someone-else"])))
        db.commit()
    assert env.client.post(f"/api/parts/{job['id']}/more").status_code == 403
    assert len(made) == 1


def test_one_part_made_again_is_only_that_part_trial_or_not(env, made):
    env.total = 3
    job = trial(env.client)
    again = env.client.post(
        f"/api/jobs/{job['id']}/regenerate", json={"preset": PARTS_TAB, "part": 1}
    ).json()
    assert made[-1]["notes"] == "part: 1"
    assert (again["parts_phase"], again["parts_waiting"]) == (None, 0)
    assert env.client.post(f"/api/parts/{again['id']}/more").status_code == 409
    # The video itself still has its other parts to make, and makes them.
    assert env.client.get(f"/api/jobs/{job['id']}").json()["parts_waiting"] == 2
    assert env.client.post(f"/api/parts/{job['id']}/more").status_code == 200
    # A part of the rest made again; and one made again from a part made again.
    third = env.client.post(
        f"/api/jobs/{job['id']}/regenerate", json={"preset": PARTS_TAB, "part": 3}
    ).json()
    assert made[-1]["notes"] == "part: 3" and third["parts_phase"] is None
    env.client.post(f"/api/jobs/{third['id']}/regenerate", json={"preset": PARTS_TAB, "part": 2})
    assert made[-1]["notes"] == "part: 3\npart: 2"
    assert pipeline.parts_asked(made[-1]["notes"])[:2] == (2, False)


def test_the_rest_that_fails_can_be_tried_again_and_keeps_the_trial_part(env, made):
    env.total = 3
    job = trial(env.client)
    working = env.run

    def broken(*args, **kwargs):
        raise RuntimeError("the encoder gave up")

    env.run = broken
    assert env.client.post(f"/api/parts/{job['id']}/more").status_code == 200
    failed = env.client.get(f"/api/jobs/{job['id']}").json()
    assert (failed["status"], failed["parts_phase"], failed["parts_waiting"]) == (
        "failed", "rest", 0,
    )  # fmt: skip
    assert [o["edl"]["part"] for o in failed["outputs"]] == [1]
    env.run = working
    assert env.client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    done = env.client.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "done" and made[-1]["notes"] == "part: 2+"
    assert [o["edl"]["part"] for o in done["outputs"]] == [1, 2, 3]


def test_a_trial_that_fails_is_tried_again_as_a_trial(env, made):
    working = env.run

    def broken(*args, **kwargs):
        raise RuntimeError("no such video")

    env.run = broken
    job = trial(env.client)
    assert (job["status"], job["parts_waiting"]) == ("failed", 0)
    assert env.client.post(f"/api/parts/{job['id']}/more").status_code == 409
    env.run = working
    env.client.post(f"/api/jobs/{job['id']}/retry")
    again = env.client.get(f"/api/jobs/{job['id']}").json()
    assert (again["status"], again["parts_waiting"]) == ("done", 1)
    assert made[-1]["notes"] == "part: 1"


def test_the_rest_does_not_use_up_another_of_the_days_videos(env, made):
    account, riya = employee(env, presets=[])
    with env.sessions() as db:
        db.get(api.Account, account["id"]).daily_videos = 1
        db.commit()
    job = trial(riya)
    assert riya.post("/api/parts", json={"sources": [LINK + "2"]}).status_code == 409
    assert riya.post(f"/api/parts/{job['id']}/more").status_code == 200
    assert len(riya.get(f"/api/jobs/{job['id']}").json()["outputs"]) == 2


def test_the_time_left_is_judged_by_trials_for_a_trial_and_by_the_rest_for_the_rest(tmp_path):
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    Session = make_sessionmaker(tmp_path / "app.db")

    def job(i, phase, status, took=0.0):
        start = now - timedelta(hours=1, minutes=i)
        return Job(id=f"j{i}", source="x", presets=[PARTS_TAB], parts_phase=phase, status=status,
                   stage=status, started_at=start if took else None,
                   updated_at=start + timedelta(seconds=took), created_at=start)  # fmt: skip

    with Session() as db:
        db.add_all([job(i, jobs.TRIAL, "done", 60) for i in range(1, 4)])
        db.add_all([job(10 + i, jobs.REST, "done", 900) for i in range(1, 4)])
        db.add_all([job(20 + i, None, "done", 700) for i in range(1, 4)])
        db.add(job(31, jobs.TRIAL, "queued"))
        db.add(job(32, jobs.REST, "queued"))
        db.add(job(33, None, "queued"))
        db.commit()
        got = eta.estimates(db, workers=3, now=now)
    assert (got["j33"], got["j32"], got["j31"]) == (700, 900, 60)


# Each video's parts in one folder (owner, 2026-12-09).


def folders_of(env, job_id):
    with env.sessions() as db:
        outputs = db.query(Output).filter_by(job_id=job_id).order_by(Output.id).all()
        found = [db.get(PileFolder, o.folder_id) if o.folder_id else None for o in outputs]
        return [(f.name, f.preset, f.parent_id, f.owner_id) if f else None for f in found]


def test_a_videos_parts_share_one_folder_named_after_the_video(env, made):
    env.total = 3
    account, riya = employee(env, presets=[])
    job = trial(riya)
    folder = ("A long story", PARTS_TAB, None, account["id"])
    assert folders_of(env, job["id"]) == [folder]
    riya.post(f"/api/parts/{job['id']}/more")
    assert folders_of(env, job["id"]) == [folder] * 3
    # A part made again is a job of its own, and its video lands in the same folder.
    again = riya.post(
        f"/api/jobs/{job['id']}/regenerate", json={"preset": PARTS_TAB, "part": 2}
    ).json()
    assert folders_of(env, again["id"]) == [folder]
    with env.sessions() as db:
        assert db.query(PileFolder).count() == 1
    # As the Autopilot page shows it: the Parts folder, the video's folder in it.
    made_folders = riya.get("/api/pile-folders").json()
    assert [(f["name"], f["preset"]) for f in made_folders] == [("A long story", PARTS_TAB)]
    pile = riya.get("/api/piles/ready").json()
    assert {j["outputs"][0]["folder_id"] for j in pile} == {made_folders[0]["id"]}
    assert {j["outputs"][0]["preset_label"] for j in pile} == {"Parts"}
    assert len(pile) == 4
    # Another video's parts are in a folder of its own; someone else's video of the same
    # name is in theirs.
    mine = trial(env.client)
    (theirs,) = folders_of(env, mine["id"])
    assert theirs[:3] == folder[:3] and theirs[3] != account["id"]
    with env.sessions() as db:
        assert db.query(PileFolder).count() == 2


def test_a_video_that_is_not_in_parts_goes_in_no_folder(env):
    job = env.client.post("/api/jobs", json={"sources": [LINK], "presets": ["square-1x1"]})
    assert folders_of(env, job.json()[0]["id"]) == [None]


def test_parts_made_before_folders_are_put_in_their_videos_folders_once(env, made):
    job = start(env.client)
    preset_job = env.client.post(
        "/api/jobs", json={"sources": [LINK + "2"], "presets": [BEFORE]}
    ).json()[0]
    env.run = env.plain
    usual = env.client.post(
        "/api/jobs", json={"sources": [LINK + "3"], "presets": ["square-1x1"]}
    ).json()[0]
    account, riya = employee(env, presets=[])
    riya.post("/api/buffer/keys", json={"label": "One", "key": "key-one-1234"})
    with env.sessions() as db:  # as a database from before has them
        for output in db.query(Output):
            output.folder_id = None
        db.query(PileFolder).delete()
        db.add(PresetBuffer(owner_id=account["id"], preset=BEFORE, channels=["c1"]))
        db.commit()
    jobs.settle_parts(env.sessions)
    assert [f[:2] for f in folders_of(env, job["id"])] == [("A long story", PARTS_TAB)] * 2
    assert [f[:2] for f in folders_of(env, preset_job["id"])] == [("A long story", BEFORE)] * 2
    assert folders_of(env, usual["id"]) == [None]
    # The channels kept for the tab's wide videos are kept for its vertical ones.
    with env.sessions() as db:
        kept = {link.preset: link.channels for link in db.query(PresetBuffer)}
        assert kept == {BEFORE: ["c1"], PARTS_TAB: ["c1"]}
        # A part taken out of its folder afterwards stays out: it runs only once.
        first = db.query(Output).filter_by(job_id=job["id"]).first()
        first.folder_id = None
        db.query(PresetBuffer).filter_by(preset=PARTS_TAB).delete()
        db.commit()
    jobs.settle_parts(env.sessions)
    assert folders_of(env, job["id"])[0] is None
    with env.sessions() as db:
        assert [link.preset for link in db.query(PresetBuffer)] == [BEFORE]


def test_a_feeds_folder_keeps_its_videos(env, made):
    job = trial(env.client)
    with env.sessions() as db:
        elsewhere = PileFolder(owner_id=None, preset=PARTS_TAB, name="Monday")
        db.add(elsewhere)
        db.flush()
        output = db.query(Output).filter_by(job_id=job["id"]).one()
        output.folder_id = elsewhere.id
        autopilot.file_parts(db, db.get(Job, job["id"]))
        assert output.folder_id == elsewhere.id


# The tab's earlier jobs, made wide with story-parts-16x9, keep working.


def test_a_part_of_an_earlier_wide_job_is_made_again_wide_with_what_was_chosen(env, made):
    _, riya = employee(env, presets=[])
    chosen = {"shortest": 60, "longest": 100, "label": "Ep {part}", "last_label": "",
              "position": "bottom", "page_name": "@page"}  # fmt: skip
    with env.sessions() as db:
        account = db.query(api.Account).filter_by(username="riya").one()
        db.add(Job(id="wide1", source=LINK, title="A long story", presets=[BEFORE], parts=chosen,
                   status="done", stage="done", owner_id=account.id))  # fmt: skip
        db.flush()
        edl = EDL(clips=[Clip(start=0, end=80)], part=1, parts=2).model_dump(mode="json")
        db.add(Output(job_id="wide1", preset=BEFORE, path="x.mp4", duration=80, planner="parts",
                      edl=edl))  # fmt: skip
        db.commit()
    listed = riya.get("/api/parts").json()
    assert [(j["id"], j["parts_waiting"]) for j in listed] == [("wide1", 0)]
    assert listed[0]["outputs"][0]["preset_label"] == "Parts"
    again = riya.post("/api/jobs/wide1/regenerate", json={"preset": BEFORE, "part": 2})
    assert again.status_code == 200, again.text
    used = made[-1]["presets"][0]
    assert (used.name, used.size, made[-1]["notes"]) == (BEFORE, (1920, 1080), "part: 2")
    assert {k: getattr(used.parts, k) for k in chosen} == chosen
    assert again.json()["parts"] == chosen and again.json()["parts_phase"] is None
    # Both shipped presets stay: neither can be deleted from under the tab's jobs.
    for name in (PARTS_TAB, BEFORE):
        assert load_preset(ROOT / "presets" / f"{name}.yaml").parts.enabled
    assert parts_tab().size == (1080, 1920) and parts_tab(name=BEFORE).size == (1920, 1080)


def test_neither_of_the_tabs_shipped_presets_can_be_deleted(env, monkeypatch):
    for name in (PARTS_TAB, BEFORE):
        mine = env.settings.presets_dir / f"{name}.yaml"
        monkeypatch.setattr(
            api, "parts_base", lambda n=PARTS_TAB: env.settings.presets_dir / f"{n}.yaml"
        )
        assert env.client.delete(f"/api/presets/{name}").status_code == 409
        assert mine.exists()
