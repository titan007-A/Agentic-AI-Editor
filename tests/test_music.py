"""Background music: one of a preset's songs for each reel (presets.Music.tracks)."""

import shutil
import subprocess

import pytest

from agentic_editor import jobs, pipeline
from agentic_editor.edl import EDL, Clip
from agentic_editor.presets import Preset
from agentic_editor.render import audio

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def maths(tmp_path, *names, **music) -> Preset:
    tracks = []
    for name in names:
        (tmp_path / f"{name}.m4a").write_bytes(b"song")
        tracks.append({"file": str(tmp_path / f"{name}.m4a"), "credit": f"Song: {name}"})
    return Preset.model_validate(
        {"name": "maths", "label": "Maths", "min_duration": 5, "max_duration": 60,
         "audio": {"source": "speech"}, "music": {"tracks": tracks, **music}}
    )  # fmt: skip


def test_each_reel_gets_one_of_the_songs_at_random(tmp_path):
    preset = maths(tmp_path, "a", "b", "c", file="old.mp3")
    files = set()
    for _ in range(60):
        made, track = pipeline.with_track(preset)
        assert made.music.file == track.file and made.music.tracks == []
        files.add(track.file)
    assert files == {t.file for t in preset.music.tracks}  # all of them, and never the old one
    assert len(preset.music.tracks) == 3  # the preset itself stays as it was


def test_a_song_whose_file_is_gone_is_passed_over(tmp_path):
    preset = maths(tmp_path, "a", "b")
    (tmp_path / "a.m4a").unlink()
    assert {pipeline.with_track(preset)[1].credit for _ in range(20)} == {"Song: b"}


def test_a_preset_without_songs_keeps_its_one_file():
    preset = Preset(name="p", label="p", min_duration=5, max_duration=60, music={"file": "x.mp3"})
    assert pipeline.with_track(preset) == (preset, None)


def test_the_songs_credit_goes_under_the_caption_once(tmp_path):
    _, track = pipeline.with_track(maths(tmp_path, "a"))
    edl = pipeline.track_noted(EDL(clips=[Clip(start=0, end=9)]), track).model_dump()
    assert "background music: a" in edl["decisions"]
    assert jobs.credited("A trick.", edl) == "A trick.\n\nSong: a"
    assert jobs.credited("A trick.\n\nSong: a", edl) == "A trick.\n\nSong: a"
    assert jobs.credited("", edl) == "Song: a"  # no caption written: still the credit
    assert jobs.credited("A trick.", {}) == "A trick."


def level(path, start: float, seconds: float) -> float:
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-ss", str(start), "-t", str(seconds), "-i", str(path),
         "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True, check=True,
    )  # fmt: skip
    line = next(x for x in out.stderr.splitlines() if "mean_volume" in x)
    return float(line.split("mean_volume:")[1].split("dB")[0])


@needs_ffmpeg
def test_the_music_plays_where_nobody_talks_and_leaves_softly(tmp_path):
    quiet, song = tmp_path / "quiet.wav", tmp_path / "song.wav"
    for source, path, seconds in (
        ("anullsrc=r=48000:cl=stereo", quiet, 20),
        ("sine=frequency=330:sample_rate=48000", song, 4),  # shorter than the reel: it loops
    ):
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", source, "-t", str(seconds),
             "-ac", "2", str(path)], check=True,
        )  # fmt: skip
    edl = EDL(clips=[Clip(start=2, end=14)])
    track = audio.render_soundtrack(edl, maths(tmp_path, "a"), quiet, song, tmp_path)
    assert level(track, 1, 2) == pytest.approx(level(track, 8, 2), abs=1)
    assert level(track, 8, 2) > -25
    assert level(track, 11.8, 0.2) < level(track, 8, 2) - 12
