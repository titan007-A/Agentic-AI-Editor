"""The Parts tab: a long video cut into parts without choosing a preset (api /api/parts)."""

import json
import shutil

import pytest

from agentic_editor import api, jobs, pipeline, presets
from agentic_editor.backends import Backends
from agentic_editor.db import Job, Output, Setting, make_sessionmaker
from agentic_editor.edl import EDL, Clip
from agentic_editor.presets import PARTS_TAB, load_preset, load_presets, parts_tab
from agentic_editor.settings import ROOT, Settings
from tests import test_api
from tests.test_api import employee, fake_buffer

env = test_api.env  # the signed-in admin and a pipeline that is faked

LINK = "https://x.test/long"


@pytest.fixture
def made(env):
    """The presets each job was run with, as the pipeline got them; every job comes out
    as two parts."""
    seen = []

    def run(source, presets, settings, backends, notes, progress, run_id=None):
        seen.append({"source": source, "presets": presets, "notes": notes})
        progress("parts", "2")
        outputs = []
        for n in (1, 2):
            path = settings.media_dir / f"{run_id}-{n}.mp4"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fake video")
            edl = EDL(clips=[Clip(start=(n - 1) * 120, end=n * 120)], part=n, parts=2)
            outputs.append(
                pipeline.Output(presets[0].name, path, edl, "parts", caption=f"Part {n}")
            )
        return pipeline.Result("A long story", outputs)

    env.run = run
    return seen


def start(client, **choices):
    response = client.post("/api/parts", json={"sources": [LINK], **choices})
    assert response.status_code == 200, response.text
    return client.get(f"/api/jobs/{response.json()[0]['id']}").json()


def test_the_tab_makes_the_job_the_preset_made(env, made):
    job = start(env.client)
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
    job = start(env.client, **chosen)
    spec = made[0]["presets"][0].parts
    assert spec.enabled and {k: getattr(spec, k) for k in chosen} == chosen == job["parts"]
    shipped = load_preset(ROOT / "presets" / f"{PARTS_TAB}.yaml")
    assert (spec.font, spec.size, spec.caption) == (
        shipped.parts.font,
        shipped.parts.size,
        shipped.parts.caption,
    )
    assert made[0]["presets"][0].size == (1920, 1080)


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
        db.add(Job(id="old1", source=LINK, presets=[PARTS_TAB]))
        db.commit()
    # As an older database has it: no `parts` column until the server adds it.
    with sqlite3.connect(tmp_path / "app.db") as raw:
        raw.execute("ALTER TABLE jobs DROP COLUMN parts")
    Session = make_sessionmaker(tmp_path / "app.db")
    folder = tmp_path / "presets"
    folder.mkdir()
    shutil.copy(ROOT / "presets" / f"{PARTS_TAB}.yaml", folder)
    settings = Settings(presets_dir=folder, media_dir=tmp_path / "media", cache_dir=tmp_path)
    monkeypatch.setattr(jobs, "get_backends", lambda: Backends("cpu", "cpu", "x264", "h264"))
    monkeypatch.setattr(jobs, "write_caption", lambda output_id: pytest.fail("queued"))
    got = []

    def run(source, presets, settings, backends, notes, progress, run_id):
        got.extend(presets)
        edl = EDL(clips=[Clip(start=0, end=100)], part=1, parts=1)
        made = pipeline.Output(PARTS_TAB, tmp_path / "1.mp4", edl, "parts", caption="Part 1")
        return pipeline.Result("A story", [made])

    jobs.run_job("old1", Session, settings, run)
    with Session() as db:
        job = db.get(Job, "old1")
        assert job.parts is None and job.status == "done", job.error
        assert got == [load_preset(folder / f"{PARTS_TAB}.yaml")]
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
    monkeypatch.setattr(api, "parts_base", lambda: mine)
    assert env.client.delete(f"/api/presets/{PARTS_TAB}").status_code == 409
    assert mine.exists() and parts_tab().parts.enabled
