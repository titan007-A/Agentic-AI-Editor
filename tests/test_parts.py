import json
import shutil
import subprocess
from itertools import pairwise
from pathlib import Path

import pytest
from PIL import Image, ImageChops
from pydantic import ValidationError

from agentic_editor import download, jobs, parts, pipeline
from agentic_editor.analysis.watermarks import Watermark
from agentic_editor.backends import Backends
from agentic_editor.db import Job, Output, make_sessionmaker
from agentic_editor.edl import EDL, Clip
from agentic_editor.presets import Parts, Preset, load_preset
from agentic_editor.render import compose, preview
from agentic_editor.render import parts as part_render
from agentic_editor.render.video import picture_rect
from agentic_editor.settings import ROOT, Settings, get_settings
from agentic_editor.transcript import Word
from tests.conftest import words_from

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
# The wide preset parts were made with at first; still shipped for the jobs made with it.
SHIPPED = ROOT / "presets" / "story-parts-16x9.yaml"
VERTICAL = ROOT / "presets" / "story-parts-9x16.yaml"  # what the Parts tab makes now


@pytest.fixture(autouse=True)
def no_vision_model(monkeypatch):
    """Parts blur the logos and channel names a vision model is sure of: in a test none is
    there to be sure, so nothing is blurred, unless the test brings its own."""
    monkeypatch.setattr(pipeline, "_reachable", lambda client: False)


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


# Part 1 as a trial, then the rest (jobs.TRIAL): what the pipeline is asked for.


def test_a_part_line_can_ask_for_a_part_and_every_one_after_it():
    assert pipeline.parts_asked("part: 2+") == (2, True, None)
    assert pipeline.parts_asked("warm\npart: 1\nPart: 2+ ") == (2, True, "warm")
    assert pipeline.parts_asked("part: 2+\npart: 3") == (3, False, None)
    assert pipeline.parts_asked("parts 2+") == (None, False, "parts 2+")
    assert pipeline.parts_asked(None) == (None, False, None)
    assert pipeline.part_from_notes("part: 2+\nwarm") == (2, "warm")


@needs_ffmpeg
def test_the_trial_part_then_the_rest_are_the_parts_one_run_would_make(
    long_video, tmp_path, monkeypatch
):
    whole = make(long_video, tmp_path, run="whole")
    said = []
    (first,) = make(long_video, tmp_path, "part: 1", "job", said).outputs
    # Numbered and cut within the whole video, though only this part exists yet.
    assert (first.edl.part, first.edl.parts) == (1, 3) and ("parts", "1") in said
    assert first.edl.title == "A story - Part 1" and first.caption == "Part 1"
    folder = first.path.parent
    assert sorted(f.name for f in folder.glob("*.mp4")) == ["story-part-01.mp4"]
    made_at = first.path.stat().st_mtime_ns

    # The rest, later: the plan kept with the job is used, also once the video's cache
    # is gone, so nothing is heard or planned a second time.
    for cache in (tmp_path / "cache").glob("parts-v2-*.json"):
        cache.unlink()
    monkeypatch.setattr(pipeline, "part_cuts", lambda *a, **k: pytest.fail("planned again"))
    said = []
    rest = make(long_video, tmp_path, "part: 2+", "job", said).outputs
    assert [(o.edl.part, o.edl.parts) for o in rest] == [(2, 3), (3, 3)] and ("parts", "2") in said
    assert rest[-1].edl.title == "A story - Last Episode"
    assert [o.caption for o in rest] == ["Part 2", "Part 3"]
    # In the trial part's folder, which was not made again.
    assert {o.path.parent for o in rest} == {folder}
    assert first.path.stat().st_mtime_ns == made_at
    both = [first, *rest]
    assert [o.edl.clips[0] for o in both] == [o.edl.clips[0] for o in whole.outputs]
    assert sum(frames(o.path) for o in both) == frames(long_video.path) == 3000
    with pytest.raises(ValueError, match="no part 4"):
        make(long_video, tmp_path, "part: 4+", "job")


# Vertical parts: the whole picture in a 9:16 frame, nothing cropped or stretched.


def test_the_tab_makes_vertical_parts_and_the_wide_preset_still_loads():
    tall, wide = load_preset(VERTICAL), load_preset(SHIPPED)
    assert (tall.size, tall.aspect_ratio, tall.framing.mode) == ((1080, 1920), "9:16", "none")
    assert (wide.size, wide.aspect_ratio) == ((1920, 1080), "16:9")
    assert tall.parts.enabled and wide.parts.enabled
    assert (tall.parts.shortest, tall.parts.longest) == (wide.parts.shortest, wide.parts.longest)


OUTLINE = 4  # px the letters' outline and the rounding of their ink may add


def named(preset: Preset, **parts) -> Preset:
    return preset.model_copy(update={"parts": preset.parts.model_copy(update=parts)})


def inked(tmp_path, preset, picture, number=1, total=6):
    """The overlay's text as placed, and the rows and columns its ink covers."""
    layer, placed = part_render.overlay(
        preset, number, total, get_settings(), tmp_path / "layer.png", rows=picture
    )
    with Image.open(layer) as drawn:
        assert drawn.size == preset.size
        return placed, drawn.getbbox()


def test_the_label_goes_at_the_bottom_in_the_middle_unless_top_left_is_chosen():
    assert Parts().position == "bottom" and load_preset(VERTICAL).parts.position == "bottom"
    # The tab's earlier wide preset keeps the corner its parts were made with.
    assert load_preset(SHIPPED).parts.position == "top-left"


@pytest.mark.parametrize("source", [(1920, 1080), (1440, 1080), (1080, 1080), (1080, 1350)])
def test_the_label_sits_under_the_picture_and_the_page_name_above_it(tmp_path, source):
    preset = named(load_preset(VERTICAL), page_name="@mypage")
    top, bottom = part_render.picture_rows(preset, source)
    assert bottom - top == round(1080 * source[1] / source[0] / 2) * 2
    placed, (_, _, right, _) = inked(tmp_path, preset, (top, bottom))
    assert [p.lines for p in placed] == [["@mypage"], ["Part 1"]]
    assert right > 1020  # the page's name at the right
    name, label = (p.band for p in placed)
    # The page's name on the free rows right above the picture, clear of what Instagram
    # draws over a reel's top.
    assert name[0] >= compose.SAFE_TOP - OUTLINE and name[1] <= top - part_render.GAP + OUTLINE
    assert top - name[1] < 40
    # The label right under the picture, in the middle across, never on it (a video's own
    # subtitles sit at its bottom), and clear of Instagram's caption; where only that
    # caption has room under it, above the picture at the left after all.
    if bottom + 70 < 1920 - compose.SAFE_BOTTOM:
        assert bottom + part_render.GAP - OUTLINE <= label[0] < bottom + 40
        assert label[1] <= 1920 - compose.SAFE_BOTTOM
        assert abs(sum(placed[1].columns(1080)) / 2 - 540) <= 2
        # "Last Episode" is wider and reaches lower ("p"), still clear of Instagram's.
        _, (left, above, right, below) = inked(
            tmp_path, named(preset, page_name=""), (top, bottom), 6, 6
        )
        assert abs((left + right) / 2 - 540) <= 4 and above >= bottom
        assert below <= 1920 - compose.SAFE_BOTTOM
    else:
        assert source == (1080, 1350)
        assert compose.SAFE_TOP - OUTLINE <= label[0] < label[1] <= top - part_render.GAP + OUTLINE
        assert placed[1].columns(1080)[0] < 60


@pytest.mark.parametrize("source", [(1920, 1080), (1440, 1080), (1080, 1080), (1080, 1350)])
def test_a_label_top_left_sits_above_a_picture_that_leaves_room(tmp_path, source):
    preset = named(load_preset(VERTICAL), page_name="@mypage", position="top-left")
    top, bottom = part_render.picture_rows(preset, source)
    placed, (left, above, right, below) = inked(tmp_path, preset, (top, bottom))
    assert [p.lines for p in placed] == [["@mypage"], ["Part 1"]]
    # On the free rows right above the picture, not on it, and clear of what Instagram
    # draws over a reel's top; the label at the left, the page's name at the right.
    assert above >= compose.SAFE_TOP - OUTLINE and below <= top - part_render.GAP + OUTLINE
    assert top - below < 40 and left < 60 and right > 1020


@pytest.mark.parametrize("source", [(1080, 1920), (1080, 2340), (1080, 1700)])
def test_on_a_picture_that_fills_the_frame_they_go_on_it_where_they_can_be_read(tmp_path, source):
    preset = named(load_preset(VERTICAL), page_name="@mypage", position="top-left")
    rows = part_render.picture_rows(preset, source)
    # No room above that isn't under Instagram's own header: on the picture, below it.
    _, (left, above, right, below) = inked(tmp_path, preset, rows)
    assert compose.SAFE_TOP - OUTLINE <= above < below < compose.SAFE_TOP + 80
    assert left < 60 and right > 1020
    # The label at the bottom: above Instagram's caption, not under it.
    under = named(preset, position="bottom", page_name="")
    _, (_, above, _, below) = inked(tmp_path, under, rows)
    assert below <= 1920 - compose.SAFE_BOTTOM and above > 1920 - compose.SAFE_BOTTOM - 120


def test_the_wide_presets_label_stays_in_the_corner_it_was_in(tmp_path):
    preset = named(load_preset(SHIPPED), page_name="My Page")
    before, box = inked(tmp_path, preset, None)
    after, same = inked(tmp_path, preset, part_render.picture_rows(preset, (1920, 1080)))
    assert box == same and [p.top for p in before] == [p.top for p in after]
    assert box[0] < 60 and box[3] < 100 and box[2] > 1850


def test_the_vertical_preview_puts_the_label_where_a_render_does(tmp_path):
    preset = load_preset(VERTICAL)
    shown = named(preset, page_name="@mypage")
    settings = get_settings()
    for shape, source in (("16:9", (1920, 1080)), ("4:3", (1440, 1080)), ("9:16", (1080, 1920))):
        bare = named(preset, label="", last_label="")
        plain, _ = preview.render_checked(bare, settings, shape)
        drawn, notes = preview.render_checked(shown, settings, shape)
        assert notes == []
        (tmp_path / "a.jpg").write_bytes(plain)
        (tmp_path / "b.jpg").write_bytes(drawn)
        with Image.open(tmp_path / "a.jpg") as a, Image.open(tmp_path / "b.jpg") as b:
            assert a.size == (1080, 1920)
            changed = ImageChops.difference(a, b).point(lambda v: 255 if v > 60 else 0).getbbox()
        _, box = inked(tmp_path, shown, part_render.picture_rows(preset, source))
        assert all(abs(one - other) <= 6 for one, other in zip(changed, box, strict=True)), shape


MARK = 40  # px: the squares in the corners of the test picture
CORNERS = {  # where each square is, and the colour only it has
    "red": (0, 0),
    "lime": (1, 0),
    "blue": (0, 1),
    "yellow": (1, 1),
}


def marked_clip(path: Path, width: int, height: int) -> download.Source:
    """A short grey clip with a square of its own colour in each corner, and no sound."""
    boxes = ",".join(
        f"drawbox=x={'iw-' + str(MARK) if right else 0}:y={'ih-' + str(MARK) if low else 0}"
        f":w={MARK}:h={MARK}:color={colour}:t=fill"
        for colour, (right, low) in CORNERS.items()
    )
    subprocess.run(
        [get_settings().ffmpeg_bin, "-v", "error", "-y", "-f", "lavfi", "-i",
         f"color=c=0x808080:s={width}x{height}:r=15:d=1.2,{boxes}", "-c:v", "libx264",
         "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )  # fmt: skip
    return download.Source(path=path, title="Marked", url=None)


def box_of(image: Image.Image, colour: str) -> tuple[int, int, int, int]:
    """Where a corner's colour is in the frame."""
    r, g, b = image.split()
    high, low = (
        (lambda c: c.point(lambda v: 255 if v > 170 else 0)),
        (lambda c: c.point(lambda v: 255 if v < 90 else 0)),
    )
    wanted = {
        "red": (high(r), low(g), low(b)),
        "lime": (low(r), high(g), low(b)),
        "blue": (low(r), low(g), high(b)),
        "yellow": (high(r), high(g), low(b)),
    }[colour]
    mask = ImageChops.multiply(ImageChops.multiply(wanted[0], wanted[1]), wanted[2])
    return mask.getbbox()


@needs_ffmpeg
@pytest.mark.parametrize(("width", "height"), [(320, 180), (320, 240)])
def test_a_wide_video_comes_out_vertical_whole_and_unstretched(tmp_path, width, height):
    source = marked_clip(tmp_path / "marked.mp4", width, height)
    preset = named(load_preset(VERTICAL), page_name="@mypage")
    settings = Settings(media_dir=tmp_path / "media")
    (tmp_path / "cache").mkdir()
    result = pipeline.edit(
        source, tmp_path / "cache", [preset], settings, Backends("cpu", "cpu", "x264", "h264"),
        None, lambda *a: None, "run1",
    )  # fmt: skip
    (part,) = result.outputs
    assert not result.failures and (part.edl.part, part.edl.parts) == (1, 1)
    size = subprocess.run(
        [get_settings().ffprobe_bin, "-v", "error", "-select_streams", "v", "-show_entries",
         "stream=width,height", "-of", "csv=p=0", str(part.path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    assert size == "1080,1920"
    still = tmp_path / "still.png"
    subprocess.run(
        [get_settings().ffmpeg_bin, "-v", "error", "-y", "-ss", "0.5", "-i", str(part.path),
         "-frames:v", "1", str(still)],
        check=True,
    )  # fmt: skip
    with Image.open(still) as opened:
        frame = opened.convert("RGB")
    # Where the whole picture goes at its own shape: the frame's width, in the middle.
    tall = round(1080 * height / width)
    x0, y0, x1, y1 = picture_rect((width, height), (1080, 1920))
    assert (x0, x1) == (0, 1080) and abs((y1 - y0) - tall) <= 2 and abs(y0 - (1920 - tall) / 2) <= 1
    side = MARK * 1080 / width  # a corner square, scaled as the picture is
    near = 4
    for colour, (right, low) in CORNERS.items():
        found = box_of(frame, colour)
        assert found is not None, f"the {colour} corner was cut off"
        left, top, far, bottom = found
        # Each corner's square is whole, in its corner of the picture: nothing is cropped.
        assert abs(left - (x1 - side if right else x0)) <= near, colour
        assert abs(top - (y1 - side if low else y0)) <= near, colour
        # And still a square, of the size the one scale gives: nothing is stretched.
        assert abs((far - left) - side) <= near and abs((bottom - top) - side) <= near, colour
    # The rest of the frame is the background, but for the page's name above the picture
    # and the label centred right under it: nothing is written over the picture.
    grey = frame.convert("L")
    assert grey.crop((0, 0, 1080, compose.SAFE_TOP)).getextrema()[1] < 40
    words = grey.crop((0, compose.SAFE_TOP, 1080, y0 - 2)).point(lambda v: 255 if v > 200 else 0)
    assert words.getbbox() is not None  # "@mypage"
    under = grey.crop((0, y1 + 2, 1080, 1920)).point(lambda v: 255 if v > 200 else 0)
    left, top, right, bottom = under.getbbox()  # "Part 1"
    assert abs((left + right) / 2 - 540) <= 4 and top < 60
    assert y1 + 2 + bottom <= 1920 - compose.SAFE_BOTTOM
    inside = grey.crop((x0 + 4, y0 + 4, x1 - 4, y1 - 4)).point(lambda v: 255 if v > 245 else 0)
    assert inside.getbbox() is None  # no white lettering over the picture


# Logos and channel names: blurred in every part (owner, 2026-12-11).


def test_parts_blur_logos_by_default_though_the_rest_stays_off():
    preset = load_preset(VERTICAL)
    assert preset.parts.blur and not preset.watermarks.blur
    # A parts preset saved before has the blur:false turning parts on wrote: it blurs too.
    saved = Preset(
        name="p", label="p", min_duration=1, max_duration=2, parts={"enabled": True},
        watermarks={"blur": False, "strength": 18, "cut_text": True},
    )  # fmt: skip
    assert saved.parts.blur
    off = Preset(name="p", label="p", min_duration=1, max_duration=2,
                 parts={"enabled": True, "blur": False})  # fmt: skip
    assert not off.parts.blur


def test_where_a_mark_sits_in_words():
    def at(x, y):
        return pipeline.where(Watermark(x=x, y=y, width=100, height=40, spans=[], windows=1),
                              (1920, 1080))  # fmt: skip

    assert at(1780, 20) == "top right"
    assert at(20, 1000) == "bottom left"
    assert at(900, 20) == "top"
    assert at(20, 500) == "left"
    assert at(900, 500) == "in the middle"


@pytest.fixture
def logo_found(monkeypatch):
    """A logo top left from 40 s on, which the vision model confirms; the stretches looked
    at and the marks each part's render was given are kept."""
    looked, given = [], {}

    def detect(video, size, duration, ffmpeg_bin, start=0.0):
        looked.append((round(start, 1), round(start + duration, 1)))
        shown = [(max(start, 40.0), start + duration)]
        return [Watermark(x=8, y=6, width=60, height=20, spans=shown, windows=9)]

    def confirmed(
        found, vision, video, settings, work_dir, progress, frame, *tall, keep_subtitles=False
    ):
        assert vision is not None and work_dir.is_dir() and keep_subtitles
        return [m.model_copy(update={"confirmed": True}) for m in found]

    real = part_render.render

    def render(video, sound, layer, dest, preset, backends, start, seconds, fps, marks=None):
        given[dest.stem] = marks
        real(video, sound, layer, dest, preset, backends, start, seconds, fps, marks)

    monkeypatch.setattr(pipeline.watermarks, "detect", detect)
    monkeypatch.setattr(pipeline, "_reachable", lambda client: True)
    monkeypatch.setattr(pipeline, "confirmed_watermarks", confirmed)
    monkeypatch.setattr(part_render, "render", render)
    return looked, given


@needs_ffmpeg
def test_each_part_blurs_the_logos_shown_in_it(long_video, tmp_path, logo_found):
    looked, given = logo_found
    result = make(long_video, tmp_path)
    assert looked == [(0.0, 100.0)]  # the whole video, once, for every part
    assert not given["story-part-01"]  # the logo comes on in part 2
    assert [len(given[f"story-part-0{n}"]) for n in (2, 3)] == [1, 1]
    first, second, third = result.outputs
    assert "blurred the logo or name top left" in second.edl.decisions
    assert not any("blurred" in d for d in first.edl.decisions)
    assert all(o.confidence == 1.0 and not o.doubts for o in result.outputs)

    # A part made again looks at its own stretch, and only once.
    make(long_video, tmp_path, "part: 3", "run2")
    make(long_video, tmp_path, "part: 3", "run3")
    assert looked[1:] == [(round(third.edl.clips[0].start, 1), 100.0)]


@needs_ffmpeg
def test_asked_to_blur_a_logo_a_part_has_nothing_to_flag(long_video, tmp_path, logo_found):
    result = make(long_video, tmp_path, "logo blur kar do")
    first, second, _ = result.outputs
    assert not any("aren't applied" in d for o in result.outputs for d in o.doubts)
    assert second.confidence == 1.0 and not second.doubts
    # Part 1 has no logo to blur: said, as it was asked for.
    assert first.doubts == ["asked to blur a logo or name, but none was found in part 1"]
    assert any("nothing else in the instructions" in d for d in second.edl.decisions)
    other = make(long_video, tmp_path, "make it warmer", "run2")
    assert all("aren't applied" in o.doubts[0] for o in other.outputs)


@needs_ffmpeg
def test_a_part_is_made_when_logos_cant_be_looked_for(long_video, tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("ffmpeg went away")

    monkeypatch.setattr(pipeline.watermarks, "detect", broken)
    result = make(long_video, tmp_path)
    assert len(result.outputs) == 3 and not result.failures
    assert all("couldn't be looked for" in o.doubts[0] for o in result.outputs)


@needs_ffmpeg
def test_parts_with_the_blur_off_look_for_nothing(long_video, tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "part_marks", lambda *a: pytest.fail("looked for logos"))
    settings = Settings(media_dir=tmp_path / "media")
    (tmp_path / "cache").mkdir()
    off = small().model_copy(update={"parts": small().parts.model_copy(update={"blur": False})})
    result = pipeline.edit(
        long_video, tmp_path / "cache", [off], settings, Backends("cpu", "cpu", "x264", "h264"),
        "blur the logo", lambda *a: None, "run1",
    )  # fmt: skip
    assert all("aren't applied" in o.doubts[0] for o in result.outputs)


@needs_ffmpeg
def test_the_blur_covers_the_mark_only_while_it_shows(tmp_path):
    # A sharp checkerboard top left on grey, which a blur turns to an even grey.
    picture = Image.new("L", (320, 180), 128)
    for y in range(0, 48, 4):
        for x in range(0, 64, 4):
            picture.paste(255 if (x + y) // 4 % 2 else 0, (x, y, x + 4, y + 4))
    picture.convert("RGB").save(tmp_path / "board.png")
    video = tmp_path / "board.mp4"
    subprocess.run(
        [get_settings().ffmpeg_bin, "-v", "error", "-y", "-loop", "1", "-i",
         str(tmp_path / "board.png"), "-t", "4", "-r", "25", "-c:v", "libx264", "-preset",
         "ultrafast", "-crf", "10", "-pix_fmt", "yuv444p", str(video)],
        check=True,
    )  # fmt: skip
    preset = small()
    settings = Settings(media_dir=tmp_path / "media")
    layer, _ = part_render.overlay(preset, 1, 2, settings, tmp_path / "layer.png")
    mark = Watermark(x=0, y=0, width=64, height=48, spans=[(2.0, 3.0)], windows=3)
    dest = tmp_path / "part.mp4"
    part_render.render(video, None, layer, dest, preset, Backends("cpu", "cpu", "x264", "h264"),
                       1.0, 3.0, 25, [mark])  # fmt: skip

    def spread_at(seconds: float) -> float:
        still = tmp_path / f"at-{seconds}.png"
        subprocess.run(
            [get_settings().ffmpeg_bin, "-v", "error", "-y", "-ss", str(seconds), "-i",
             str(dest), "-frames:v", "1", str(still)],
            check=True,
        )  # fmt: skip
        with Image.open(still) as frame:
            # The board's corner, as the 640x360 frame shows it (twice the size).
            corner = frame.convert("L").crop((16, 16, 112, 80))
            low, high = corner.getextrema()
            return high - low

    # The part starts 1 s in: the mark shows from 1.0 to 2.0 s of it.
    assert spread_at(0.4) > 150 and spread_at(2.6) > 150
    assert spread_at(1.5) < 60
