"""Songs to compare, one after another in one reel (presets.Songs, songs.py)."""

import itertools
import json
import os
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from agentic_editor import cleanup, download, ffmpeg, jobs, pipeline, songs, strikes
from agentic_editor.backends import Backends
from agentic_editor.db import Job, make_sessionmaker
from agentic_editor.edl import EDL, Clip, Sung
from agentic_editor.names import UnnamedSong
from agentic_editor.presets import Preset, save_preset, takes_one
from agentic_editor.render import compose, preview
from agentic_editor.settings import get_settings

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
ADELE = [("Rolling in the Deep", "Adele"), ("Someone Like You", "Adele"), ("Hello", "Adele")]


def compared(**extra) -> Preset:
    data = {"name": "three", "label": "3 songs", "min_duration": 45, "max_duration": 66,
            "captions": {"enabled": False}, "songs": {"enabled": True}}  # fmt: skip
    return Preset.model_validate({**data, **extra})


def face():
    return compose.text_face(get_settings(), None)


def test_the_picture_goes_in_its_rows_and_the_sound_stays_the_videos_own():
    preset = compared(framing={"mode": "smart", "picture_y": 90}, post_caption={"enabled": True})
    assert preset.framing.mode == "none" and preset.framing.picture_rows == (440, 1200)
    assert not preset.framing.picture_center and preset.framing.picture_y == 0
    assert preset.audio.source == "original"
    assert not preset.post_caption.enabled  # it has its own: the songs listed
    off = Preset(name="p", label="p", min_duration=10, max_duration=60)
    assert off.framing.mode == "smart" and takes_one(off) and not takes_one(preset)


@pytest.mark.parametrize(
    "extra, said",
    [
        ({"split": {"enabled": True}}, "two panels"),
        ({"download_only": True}, "only download"),
        ({"upscale": {"enabled": True}}, "only upscale"),
        ({"parts": {"enabled": True}}, "songs one after another"),
        ({"facecam": {"enabled": True}}, "facecam"),
        ({"songs": {"enabled": True, "list_top": 1900}}, "runs off the frame"),
        ({"songs": {"enabled": True, "height": 1000}}, "over the picture"),
        ({"text_blocks": [{"text": "{headline}", "size": 60, "anchor": "top", "offset": 190}]},
         "headline"),
    ],
)  # fmt: skip
def test_what_it_cant_be_on_together_with_is_refused(extra, said):
    with pytest.raises(ValueError, match=said):
        compared(**extra)


def test_each_song_gets_its_share_and_the_list_with_its_name_lit():
    top = {"text": "{artist}: {song}", "size": 60, "anchor": "top", "offset": 190}
    preset = compared(
        text_blocks=[top], intro="a.mp4", outro="b.mp4", title_overlay={"enabled": True}
    )
    pages = [songs.page(preset, ADELE, "Adele", n, face()) for n in (1, 2, 3)]
    second = pages[1]
    assert (second.min_duration, second.max_duration) == (15, 22)
    assert not second.songs.enabled and second.name == "three-song-2"
    assert second.text_blocks[0].text == "Adele: Someone Like You"
    listed = second.text_blocks[1:]
    assert [b.text for b in listed] == [f"{i}. {s}" for i, (s, _) in enumerate(ADELE, 1)]
    spec = preset.songs
    assert [b.color for b in listed] == [spec.color, spec.playing_color, spec.color]
    assert len({b.size for b in listed}) == 1 and len({b.inset for b in listed}) == 1
    # The reel's intro and title come once, at its start, its outro at its end.
    assert [p.intro for p in pages] == ["a.mp4", None, None]
    assert [p.outro for p in pages] == [None, None, "b.mp4"]
    assert [p.title_overlay.enabled for p in pages] == [True, False, False]


def test_long_names_shrink_the_whole_list_together():
    found = [("Hello", "A"), ("I Would Do Anything for Love But I Won't Do That", "A")]
    preset = compared(songs={"enabled": True, "count": 2})
    listed = songs.page(preset, found, "A", 1, face()).text_blocks
    assert listed[0].size == listed[1].size < preset.songs.size


def test_names_come_from_the_notes_then_the_sound_then_the_title():
    titles = ["Video by a", "Adele - Someone Like You (Official Music Video)", "Hello - Adele"]
    heard = [("Rolling in the Deep", "Adele"), None, None]
    found, artist, doubts = songs.settle(titles, {"song_3": "Hello!"}, heard)
    assert [s for s, _ in found] == [
        "Rolling in the Deep", "Someone Like You (Official Music Video)", "Hello!",
    ]  # fmt: skip
    assert artist == "Adele" and doubts == []


def test_a_song_by_someone_else_is_a_doubt_and_a_guest_is_not():
    heard = [("Hips Don't Lie", "Shakira & Wyclef Jean"), ("Hello", "Adele"), ("Loca", "Shakira")]
    found, artist, doubts = songs.settle(["", "", ""], {}, heard)
    assert artist == "Shakira" and len(found) == 3
    assert len(doubts) == 1 and "song 2 (Hello) sounds like Adele, not Shakira" in doubts[0]


def test_a_song_nobody_can_name_asks_for_its_name():
    with pytest.raises(UnnamedSong, match=r"song number 2 .*'song 2: ...'"):
        songs.settle(["", "Video by b", ""], {}, [ADELE[0], None, ADELE[2]])


def test_braces_in_a_song_s_name_are_not_a_field():
    found, _, _ = songs.settle(["", ""], {}, [("{day} One", "A"), ("Two", "A")])
    assert found[0][0] == "(day) One"


def test_the_caption_lists_the_songs():
    spec = compared().songs
    assert songs.caption(spec, ADELE, "Adele") == (
        "Adele: which one is your favourite?\n\n1. Rolling in the Deep\n2. Someone Like You\n"
        "3. Hello\n\nWrite the number in the comments."
    )
    assert songs.caption(spec, ADELE, "").startswith("which one is your favourite?")


def clip(path, color: str, frequency: int, seconds: float):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y",
         "-f", "lavfi", "-i", f"color=c={color}:s=270x480:r=30:d={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=48000:duration={seconds}",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
        check=True,
    )  # fmt: skip
    return path


@needs_ffmpeg
def test_the_pieces_play_one_after_another_with_their_own_sound(tmp_path):
    pieces = [clip(tmp_path / "a.mp4", "red", 220, 2), clip(tmp_path / "b.mp4", "lime", 440, 3),
              clip(tmp_path / "c.mp4", "blue", 880, 2.5)]  # fmt: skip
    dest = tmp_path / "all.mp4"
    lengths = songs.join(pieces, dest, tmp_path)
    assert lengths == pytest.approx([2, 3, 2.5], abs=0.04)
    assert ffmpeg.probe(dest).duration == pytest.approx(7.5, abs=0.1)
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "frame=pts_time",
         "-of", "csv=p=0", str(dest)], capture_output=True, text=True, check=True,
    )  # fmt: skip
    times = [float(line.strip(",")) for line in out.stdout.split()]
    steps = [b - a for a, b in itertools.pairwise(times)]
    assert len(times) == 225 and max(steps) < 0.04  # no frame lost or held at a seam

    def at(t: float) -> tuple[tuple[int, ...], int]:
        pixel = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(dest), "-frames:v", "1", "-vf",
             "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True, check=True,
        ).stdout  # fmt: skip
        sound = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", str(t), "-t", "0.5", "-i", str(dest), "-ac", "1",
             "-f", "s16le", "-ar", "48000", "-"], capture_output=True, check=True,
        ).stdout  # fmt: skip
        wave = memoryview(sound).cast("h")
        crossings = sum(1 for a, b in itertools.pairwise(wave) if a < 0 <= b)
        return tuple(pixel), crossings * 2

    for t, channel, pitch in ((1, 0, 220), (3.5, 1, 440), (6, 2, 880)):
        pixel, heard = at(t)
        assert max(range(3), key=lambda i: pixel[i]) == channel
        assert heard == pytest.approx(pitch, rel=0.05)


@pytest.fixture
def row(monkeypatch, tmp_path):
    """pipeline.run over fake downloads: `made` collects what each song was edited with."""
    settings = SimpleNamespace(media_dir=tmp_path / "media", cache_dir=tmp_path / "cache",
                               fonts_dir=get_settings().fonts_dir, models_dir=tmp_path)  # fmt: skip
    made = []

    def resolve(ref, settings):
        path = tmp_path / f"{ref.rsplit('/', 1)[-1]}.mp4"
        path.write_bytes(ref.encode())
        return download.Source(path=path, title=f"Video {ref}", url=ref)

    def edit_presets(source, work_dir, presets, settings, backends, notes, progress, run_id,
                     out_dir, read):  # fmt: skip
        (preset,) = presets
        made.append((source.url, preset, notes, read))
        progress("title", "not the reel's")
        progress("song", json.dumps({"song": preset.name, "artist": "Adele"}))
        dest = out_dir / f"{preset.name}.mp4"
        dest.write_bytes(b"mp4")
        edl = EDL(clips=[Clip(start=30, end=50)], decisions=["starts on the chorus"])
        progress("done", "one")
        return pipeline.Result("x", [pipeline.Output(preset.name, dest, edl, "llm")])

    def join(pieces, dest, work):
        dest.write_bytes(b"all")
        return [20.0] * len(pieces)

    heard = {f"https://x/{i}": song for i, song in enumerate(ADELE, 1)}
    monkeypatch.setattr(pipeline, "resolve_source", resolve)
    monkeypatch.setattr(pipeline, "edit_presets", edit_presets)
    monkeypatch.setattr(pipeline, "ModelRouter", lambda *args: None)
    monkeypatch.setattr(pipeline, "heard_or_told", lambda source, *args: heard[source.url])
    monkeypatch.setattr(pipeline.songs, "join", join)
    monkeypatch.setattr(pipeline.ffmpeg, "probe", lambda path: SimpleNamespace(duration=60.0))
    told = []

    def run(refs, preset, notes=None):
        return pipeline.run("\n".join(refs), [preset], settings, None, notes,
                            lambda *message: told.append(message), "run1")  # fmt: skip

    return SimpleNamespace(run=run, made=made, told=told, media=settings.media_dir)


LINKS = [f"https://x/{i}" for i in (1, 2, 3)]


def test_three_links_make_one_reel(row):
    preset = compared(random_fields={"day": (1, 900)}, text_blocks=[
        {"text": "Day {day}", "size": 60, "anchor": "top", "offset": 190}])  # fmt: skip
    (made,) = row.run(LINKS, preset, "song 2: Someone").outputs
    assert [url for url, *_ in row.made] == LINKS
    assert made.edl.duration == 60 and made.preset == "three"
    assert [(s.song, s.start, s.end, s.source_start) for s in made.edl.songs] == [
        ("Rolling in the Deep", 0, 20, 30), ("Someone", 20, 40, 30), ("Hello", 40, 60, 30),
    ]  # fmt: skip
    assert made.edl.title == "Adele: Rolling in the Deep, Someone, Hello"
    assert "2. Someone" in made.caption
    # One random number for the reel, not one a song.
    days = {next(n for n in notes.splitlines() if n.startswith("day:"))
            for _, _, notes, _ in row.made}  # fmt: skip
    assert len(days) == 1
    # The reel and its notes are kept; the pieces are not.
    kept = sorted(p.name for p in made.path.parent.iterdir())
    assert kept == ["source.json", "three.edl.json", "three.mp4"]
    titles = [m for stage, m in row.told if stage == "title"]
    assert titles == [made.edl.title]
    (facts,) = [json.loads(m) for stage, m in row.told if stage == "song"]
    assert len(facts) == 3


def test_the_wrong_number_of_links_or_the_same_video_twice_is_refused(row):
    with pytest.raises(ValueError, match="give it 3 links"):
        row.run(LINKS[:2], compared())
    with pytest.raises(ValueError, match="links 1 and 3 are the same video"):
        row.run([LINKS[0], LINKS[1], LINKS[0]], compared())
    plain = Preset(name="p", label="p", min_duration=10, max_duration=60)
    with pytest.raises(ValueError, match="one by one"):
        row.run(LINKS, plain)


def test_a_song_that_cant_be_made_fails_the_reel_and_leaves_nothing_behind(row, monkeypatch):
    def broken(*args):
        raise RuntimeError("encoder crashed")

    monkeypatch.setattr(pipeline, "edit_presets", broken)
    with pytest.raises(RuntimeError, match="encoder crashed"):
        row.run(LINKS, compared())
    assert not list(row.media.rglob("*.mp4"))


def test_the_warning_is_about_the_song_to_know_about():
    facts = {"song": "Old", "artist": "A", "year": "1970", "group": "other", "others": [
        {"song": "Big", "artist": "A", "year": "1980", "group": "UMG"}]}  # fmt: skip
    assert strikes.notice(facts, [], 2026).song == "Big"


def test_every_link_of_a_job_counts_as_used_and_keeps_its_download(tmp_path):
    source = "https://www.instagram.com/reel/AAA111/\nhttps://www.instagram.com/reel/BBB222/"
    assert jobs.reel_codes([source]) == {"AAA111", "BBB222"}
    media = tmp_path / "media"
    sessions = make_sessionmaker(tmp_path / "app.db")
    old = time.time() - 30 * 86400
    links = [*songs.links(source), "https://www.instagram.com/reel/CCC333/"]
    for n, link in enumerate(links):
        folder = media / "sources" / f"video-{n}"
        folder.mkdir(parents=True)
        (folder / "video.mp4").write_bytes(b"mp4")
        kept = download._link_file(link, media / "sources")
        kept.parent.mkdir(exist_ok=True)
        kept.write_text(folder.name, encoding="utf-8")
        for path in (folder / "video.mp4", folder, kept):
            os.utime(path, (old, old))
    with sessions() as db:
        db.add(Job(id="three", source=source, presets=["three"], status="done"))
        db.commit()
    cleanup.sweep(sessions, SimpleNamespace(media_dir=media, cache_dir=tmp_path / "cache"))
    left = sorted(p.name for p in (media / "sources").glob("video-*"))
    assert left == ["video-0", "video-1"]


def test_the_preview_shows_the_first_song_playing():
    top = {"text": "Which one?", "size": 60, "anchor": "top", "offset": 190}
    image, notes = preview.render_checked(compared(text_blocks=[top]), get_settings(), "4:3")
    assert image[:2] == b"\xff\xd8" and notes == []
    low = {"text": "Follow", "size": 60, "anchor": "bottom", "offset": 640}
    _, notes = preview.render_checked(compared(text_blocks=[low]), get_settings(), "4:3")
    assert "Text 1 and song 1's name overlap." in notes


def test_the_job_keeps_every_song_and_its_caption_can_be_written_again(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "get_backends", lambda: Backends("cpu", "cpu", "x264", "h264"))
    preset = compared()
    folder = tmp_path / "presets"
    folder.mkdir()
    save_preset(preset, folder)
    sessions = make_sessionmaker(tmp_path / "app.db")
    settings = SimpleNamespace(presets_dir=folder, media_dir=tmp_path, cache_dir=tmp_path,
                               max_concurrent_jobs=1)  # fmt: skip
    with sessions() as db:
        db.add(Job(id="three", source="\n".join(LINKS), presets=["three"]))
        db.commit()

    def run(source, presets, settings, backends, notes, progress, run_id=None):
        assert songs.links(source) == LINKS
        progress("song", json.dumps([{"song": s, "artist": a} for s, a in ADELE]))
        path = tmp_path / "three.mp4"
        path.write_bytes(b"mp4")
        sung = [Sung(song=s, artist=a, start=i * 20, end=i * 20 + 20)
                for i, (s, a) in enumerate(ADELE)]  # fmt: skip
        edl = EDL(clips=[Clip(start=0, end=60)], songs=sung)
        made = pipeline.Output("three", path, edl, "llm", caption="as made")
        return pipeline.Result("Adele: three songs", [made])

    jobs.run_job("three", sessions, settings, run)
    with sessions() as db:
        job = db.get(Job, "three")
        assert job.status == "done", job.error
        assert job.song_facts["song"] == "Rolling in the Deep"
        assert [f["song"] for f in job.song_facts["others"]] == ["Someone Like You", "Hello"]
        (output,) = job.outputs
        assert (output.caption, output.caption_status) == ("as made", "done")
        number = output.id
    jobs.run_caption(number, sessions, settings, router=object())
    with sessions() as db:
        assert "2. Someone Like You" in db.get(Job, "three").outputs[0].caption
