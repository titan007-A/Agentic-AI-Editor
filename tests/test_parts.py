import json
import shutil
import subprocess
from itertools import pairwise
from pathlib import Path

import pytest
from PIL import Image, ImageChops
from pydantic import ValidationError

from agentic_editor import download, jobs, parts, pipeline
from agentic_editor.backends import Backends
from agentic_editor.db import Job, Output, make_sessionmaker
from agentic_editor.edl import EDL, Clip
from agentic_editor.presets import Parts, Preset, load_preset
from agentic_editor.render import parts as part_render
from agentic_editor.render import preview
from agentic_editor.settings import ROOT, Settings, get_settings
from agentic_editor.transcript import Word
from tests.conftest import words_from

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
SHIPPED = ROOT / "presets" / "story-parts-16x9.yaml"


def talk(duration: float, step: float = 0.5) -> list[Word]:
    """Words one after another with no pause and no sentence ending."""
    return [
        Word(text="and", start=i * step, end=(i + 1) * step) for i in range(int(duration / step))
    ]


def ended(words: list[Word], at: float, pause: float = 0.0) -> None:
    """The word at `at` seconds ends a sentence, with `pause` seconds of quiet after it."""
    i = next(i for i, w in enumerate(words) if w.start <= at < w.end)
    words[i] = words[i].model_copy(update={"text": "done.", "end": words[i].end - pause})


@pytest.mark.parametrize(
    ("duration", "number"),
    [(40, 1), (150, 1), (181, 2), (240, 2), (301, 3), (1488.7, 12), (1680, 14), (3000, 25)],
)
def test_every_part_is_between_the_shortest_and_the_longest(duration, number):
    assert parts.count(duration, 90, 150) == number
    words = talk(duration)
    # Sentences end at places that would pull a cut out of the range if it were only aimed at.
    for at in range(20, int(duration) - 5, 67):
        ended(words, at + 0.2, pause=0.3)
    cuts = parts.boundaries(duration, 90, 150, words)
    edges = [0, *(c.time for c in cuts), duration]
    lengths = [b - a for a, b in pairwise(edges)]
    assert len(lengths) == number
    assert min(lengths) >= min(duration, 90) and max(lengths) <= 150


def test_a_length_no_number_of_parts_fits_misses_by_least():
    # 170 s: one part is 20 s too long, two are 5 s too short each.
    assert parts.count(170, 90, 150) == 2
    (cut,) = parts.boundaries(170, 90, 150, talk(170))
    assert cut.time == pytest.approx(85, abs=1)


def test_a_cut_keeps_enough_for_the_parts_after_it():
    words = talk(290)
    ended(words, 138.2, pause=0.5)  # a fine place, but it would leave 152 s for one part
    ended(words, 152.2, pause=0.5)  # and this one would make the first part 152 s
    (cut,) = parts.boundaries(290, 100, 150, words)
    assert 140 <= cut.time <= 150


def test_an_older_file_with_one_length_still_loads():
    old = Parts.model_validate({"enabled": True, "length": 300})
    assert (old.shortest, old.longest) == (225, 375)
    with pytest.raises(ValueError, match="shortest"):
        Parts(shortest=200, longest=100)


def test_no_part_is_longer_than_instagram_takes():
    assert parts.count(1300, 600, 900) == 2


def test_a_part_ends_after_a_sentence_never_in_the_middle_of_one():
    words = talk(600)
    ended(words, 262)  # the only sentence end anywhere near the middle
    (cut,) = parts.boundaries(600, 225, 375, words, quiet=[(300.0, 300.9)], scenes=[300.4])
    assert cut.time == pytest.approx(262.5, abs=0.3) and cut.clean
    assert cut.why.startswith("after a sentence")


def test_the_sentence_end_with_a_pause_and_a_scene_change_wins():
    words = talk(600)
    ended(words, 298)  # nearer, but the next line follows at once
    ended(words, 320, pause=0.4)
    (cut,) = parts.boundaries(600, 225, 375, words, scenes=[320.3])
    assert cut.time == 320.3 and "scene change" in cut.why and "pause" in cut.why


def test_a_pause_whisper_hid_inside_a_word_is_heard():
    words = talk(600)
    ended(words, 310)
    (cut,) = parts.boundaries(600, 225, 375, words, quiet=[(310.3, 310.55)])
    assert cut.time == pytest.approx(310.42, abs=0.05)


def test_without_punctuation_the_cut_goes_in_a_pause_and_says_so():
    words = talk(600)
    (cut,) = parts.boundaries(600, 225, 375, words, quiet=[(330.0, 330.6)])
    assert cut.time == pytest.approx(330.3, abs=0.3) and not cut.clean
    assert cut.why.startswith("at a break")
    (blind,) = parts.boundaries(600, 225, 375, words)
    assert not blind.clean and "no pause" in blind.why


def test_a_fade_through_black_in_the_break_is_where_the_part_ends():
    words = talk(600)
    ended(words, 300, pause=4.8)
    at = next(w.end for w in words if w.text == "done.")
    (cut,) = parts.boundaries(600, 225, 375, words, scenes=[at + 1.1], blacks=[at + 2.1])
    assert cut.time == at + 2.1 and "black" in cut.why


def test_a_video_without_words_is_cut_at_a_scene_change():
    (cut,) = parts.boundaries(600, 225, 375, [], scenes=[100, 291.0, 500])
    assert cut.time == 291.0


def test_hindi_and_quoted_sentence_ends_count():
    assert all(parts.ends_sentence(w) for w in words_from('है।@0-1 go."@1-2 क्या?@2-3'))
    assert not parts.ends_sentence(words_from("and,@0-1")[0])


def test_the_labels_and_captions():
    spec = Parts()
    assert [parts.label(spec, n, 3) for n in (1, 2, 3)] == ["Part 1", "Part 2", "Last Episode"]
    assert parts.label(spec, 1, 1) == "Part 1"
    assert parts.label(Parts(last_label=""), 3, 3) == "Part 3"
    assert parts.caption(Parts(caption="Part {part} of {parts}"), 2, 5) == "Part 2 of 5"


def test_the_shipped_preset_keeps_the_whole_video_and_names_no_page():
    preset = load_preset(SHIPPED)
    assert (
        preset.parts.enabled
        and (preset.parts.shortest, preset.parts.longest) == (90, 150)
        and preset.parts.page_name == ""
    )
    assert preset.size == (1920, 1080)
    assert not (preset.captions.enabled or preset.watermarks.blur or preset.hook.enabled)
    assert not preset.post_caption.enabled


def test_turning_parts_on_turns_off_what_would_cut_or_cover_the_video():
    preset = Preset(
        name="p", label="p", min_duration=15, max_duration=60, parts={"enabled": True},
        captions={"enabled": True}, hook={"variants": 3}, watermarks={"blur": True},
        one_liner={"enabled": True}, title_overlay={"enabled": True}, zoom_punch_ins=True,
        post_caption={"enabled": True},
    )  # fmt: skip
    assert preset.hook.variants == 1 and not preset.hook.enabled
    assert not any([preset.captions.enabled, preset.watermarks.blur, preset.one_liner.enabled,
                    preset.title_overlay.enabled, preset.zoom_punch_ins,
                    preset.post_caption.enabled])  # fmt: skip
    with pytest.raises(ValidationError, match="only download"):
        Preset(name="p", label="p", min_duration=1, max_duration=2, download_only=True,
               parts={"enabled": True})  # fmt: skip


def test_the_page_name_is_drawn_only_once_there_is_one():
    preset = load_preset(SHIPPED)
    assert [b.text for b in part_render.blocks(preset, 2, 4)] == ["Part 2"]
    named = preset.model_copy(
        update={"parts": preset.parts.model_copy(update={"page_name": "My Page"})}
    )
    assert [b.text for b in part_render.blocks(named, 4, 4)] == ["My Page", "Last Episode"]


def test_the_preview_shows_the_overlay_a_render_lays_over_the_video(tmp_path):
    preset = load_preset(SHIPPED)
    settings = get_settings()
    named = preset.model_copy(
        update={"parts": preset.parts.model_copy(update={"page_name": "My Page"})}
    )
    plain, _ = preview.render_checked(preset, settings)
    shown, notes = preview.render_checked(named, settings)
    assert notes == []
    (tmp_path / "a.jpg").write_bytes(plain)
    (tmp_path / "b.jpg").write_bytes(shown)
    with Image.open(tmp_path / "a.jpg") as a, Image.open(tmp_path / "b.jpg") as b:
        _, _, right, bottom = (
            ImageChops.difference(a, b).point(lambda v: 255 if v > 60 else 0).getbbox()
        )
    assert right > 1850 and bottom < 100  # only the top right corner changed
    layer, placed = part_render.overlay(named, 1, 6, settings, tmp_path / "layer.png")
    with Image.open(layer) as drawn:
        assert drawn.size == (1920, 1080)
        left, _, _, bottom = drawn.getbbox()
        assert left < 60 and bottom < 100  # the label top left, the page's name top right
    assert [p.lines for p in placed] == [["My Page"], ["Part 1"]]


def test_a_long_part_is_encoded_small_enough_for_instagram():
    for encoder in ("x264", "nvenc", "videotoolbox"):
        args = part_render.video_args(Backends("cpu", "cpu", encoder, "h264"), 25, 600)
        peak = float(args[args.index("-maxrate") + 1].rstrip("M"))
        average = peak if encoder == "x264" else peak / 1.5
        assert average * 1e6 * 600 / 8 <= part_render.MAX_BYTES


def test_a_part_line_in_the_notes_asks_for_that_part_only():
    assert pipeline.part_from_notes("part: 2\nwarm\nPart: 3") == (3, "warm")
    assert pipeline.part_from_notes("part two please") == (None, "part two please")
    assert pipeline.part_from_notes(None) == (None, None)


@pytest.fixture
def long_video(tmp_path, monkeypatch):
    """A 100 s video with a tone in it, parts of 30 s, and no models: the words are
    given."""
    path = tmp_path / "story.mp4"
    subprocess.run(
        [get_settings().ffmpeg_bin, "-v", "error", "-y", "-f", "lavfi", "-i",
         "testsrc2=size=320x180:rate=30:duration=100", "-f", "lavfi", "-i",
         "sine=frequency=440:duration=100", "-c:v", "libx264", "-preset", "ultrafast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
        check=True,
    )  # fmt: skip
    words = talk(100)
    ended(words, 31, pause=0.27)  # cuts that fall between milliseconds on a frame
    ended(words, 68, pause=0.21)

    def transcribe(self, audio, language=None, prompt=None):
        return pipeline.Transcript(language="en", words=words)

    monkeypatch.setattr(pipeline.ModelRouter, "transcribe", transcribe)
    return download.Source(path=path, title="A story", url=None)


def small() -> Preset:
    return Preset(
        name="story", label="Story", aspect_ratio="16:9", resolution="640x360", min_duration=1,
        max_duration=3600, bitrate_mbps=1, parts={"enabled": True, "length": 30, "size": 24},
    )  # fmt: skip


def make(source, tmp_path, notes=None, run="run1", said=None):
    settings = Settings(media_dir=tmp_path / "media")
    (tmp_path / "cache").mkdir(exist_ok=True)
    return pipeline.edit(
        source, tmp_path / "cache", [small()], settings, Backends("cpu", "cpu", "x264", "h264"),
        notes, (lambda *a: said.append(a)) if said is not None else (lambda *a: None), run,
    )  # fmt: skip


def seconds(path: Path) -> float:
    return float(
        subprocess.run(
            [get_settings().ffprobe_bin, "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True,
        ).stdout
    )  # fmt: skip


def frames(path: Path) -> int:
    return int(
        subprocess.run(
            [get_settings().ffprobe_bin, "-v", "error", "-select_streams", "v", "-count_packets",
             "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, check=True,
        ).stdout
    )  # fmt: skip


@needs_ffmpeg
def test_a_long_video_comes_out_as_consecutive_labelled_parts(long_video, tmp_path):
    said = []
    result = make(long_video, tmp_path, said=said)
    assert [o.path.name for o in result.outputs] == [
        "story-part-01.mp4", "story-part-02.mp4", "story-part-03.mp4",
    ]  # fmt: skip
    clips = [o.edl.clips[0] for o in result.outputs]
    assert clips[0].start == 0 and clips[-1].end == pytest.approx(100, abs=0.2)
    assert [a.end for a in clips[:-1]] == [b.start for b in clips[1:]]
    assert clips[0].end == pytest.approx(31.37, abs=0.1)
    # Every frame of the source is in exactly one part.
    assert sum(frames(o.path) for o in result.outputs) == frames(long_video.path) == 3000
    for out, clip in zip(result.outputs, clips, strict=True):
        assert seconds(out.path) == pytest.approx(clip.duration, abs=0.25)
        assert out.thumbnail.exists() and out.confidence == 1.0 and not out.doubts
    assert [o.caption for o in result.outputs] == ["Part 1", "Part 2", "Part 3"]
    assert [(o.edl.part, o.edl.parts) for o in result.outputs] == [(1, 3), (2, 3), (3, 3)]
    assert result.outputs[2].edl.title == "A story - Last Episode"
    assert ("parts", "3") in said
    folder = result.outputs[0].path.parent
    assert json.loads((folder / "source.json").read_text())["title"] == "A story"
    assert not list(folder.glob("*-work"))

    # One part again: the same stretch, nothing transcribed a second time.
    again = make(long_video, tmp_path, "part: 2", "run2")
    (only,) = again.outputs
    assert only.edl.part == 2 and only.edl.clips[0] == clips[1]
    with pytest.raises(ValueError, match="no part 9"):
        make(long_video, tmp_path, "part: 9", "run3")


@needs_ffmpeg
def test_a_part_that_fails_does_not_lose_the_others(long_video, tmp_path, monkeypatch):
    real = part_render.render

    def broken(video, sound, layer, dest, *args):
        if "part-02" in dest.name:
            raise RuntimeError("the encoder gave up")
        real(video, sound, layer, dest, *args)

    monkeypatch.setattr(part_render, "render", broken)
    result = make(long_video, tmp_path, "make it warmer")
    assert [o.edl.part for o in result.outputs] == [1, 3]
    (failure,) = result.failures
    assert failure.startswith("story-part-02: RuntimeError")
    assert "instructions aren't applied" in result.outputs[0].doubts[0]


def test_a_jobs_parts_have_their_captions_at_once_and_again_when_asked(tmp_path, monkeypatch):
    presets = tmp_path / "presets"
    presets.mkdir()
    shutil.copy(SHIPPED, presets)
    Session = make_sessionmaker(tmp_path / "app.db")
    with Session() as db:
        db.add(Job(id="j1", source="https://x.test/v", presets=["story-parts-16x9"]))
        db.commit()
    monkeypatch.setattr(jobs, "get_backends", lambda: Backends("cpu", "cpu", "x264", "h264"))
    monkeypatch.setattr(jobs, "write_caption", lambda output_id: pytest.fail("queued"))
    settings = Settings(presets_dir=presets, media_dir=tmp_path / "media", cache_dir=tmp_path)

    def run(source, presets, settings, backends, notes, progress, run_id):
        progress("parts", "2")
        made = []
        for n in (1, 2):
            edl = EDL(clips=[Clip(start=(n - 1) * 300, end=n * 300)], part=n, parts=2)
            path = tmp_path / f"{n}.mp4"
            made.append(
                pipeline.Output("story-parts-16x9", path, edl, "parts", caption=f"Part {n}")
            )
            progress("done", str(path))
        return pipeline.Result("A story", made)

    jobs.run_job("j1", Session, settings, run)
    with Session() as db:
        outputs = db.get(Job, "j1").outputs
        assert [(o.caption, o.caption_status) for o in outputs] == [
            ("Part 1", "done"), ("Part 2", "done"),
        ]  # fmt: skip
        second = outputs[1].id
        db.get(Output, second).caption = "edited"
        db.commit()
    jobs.run_caption(second, Session, settings, router=object())
    with Session() as db:
        assert db.get(Output, second).caption == "Part 2"
