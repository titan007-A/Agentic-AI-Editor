from types import SimpleNamespace

import numpy as np
import pytest

from agentic_editor.analysis import watermarks
from agentic_editor.analysis.watermarks import Watermark, changing, confirm, find, moments, spans

FPS, HEIGHT, WIDTH = 2.0, 270, 480
rng = np.random.default_rng(1)
# Black and white stripes: hard edges that never move, like the strokes of a logo.
LOGO = np.tile(np.array([[0, 255]], np.uint8).repeat(3, axis=1), (14, 12))


def frames(seconds: float, logo_at=lambda t: None, moving=True):
    for i in range(int(seconds * FPS)):
        t = i / FPS
        if moving:
            frame = rng.integers(0, 256, (HEIGHT, WIDTH), dtype=np.uint8)
        else:
            frame = np.full((HEIGHT, WIDTH), 90, np.uint8)
            frame[100:180, 150:330] = 200
        if (corner := logo_at(t)) is not None:
            y, x = corner
            frame[y : y + LOGO.shape[0], x : x + LOGO.shape[1]] = LOGO
        yield frame


def test_finds_a_fixed_corner_logo_for_the_whole_video():
    found = find(lambda: frames(20, lambda t: (10, 20)), (1920, 1080), 20.0)
    assert len(found) == 1
    mark = found[0]
    assert mark.x <= 20 * 4 and mark.x + mark.width >= (20 + LOGO.shape[1]) * 4
    assert mark.y <= 10 * 4 and mark.y + mark.height >= (10 + LOGO.shape[0]) * 4
    assert mark.spans == [(0.0, 20.0)]


def test_follows_a_logo_that_jumps_corners():
    def jumping():
        return frames(24, lambda t: (10, 20) if t < 12 else (230, 380))

    found = sorted(find(jumping, (1920, 1080), 24.0), key=lambda m: m.y)
    assert len(found) == 2
    # Spans may run a little past the jump, never short of it: a blur held a moment too
    # long is better than a mark left showing.
    (a0, a1), (b0, b1) = found[0].spans[0], found[1].spans[0]
    assert len(found[0].spans) == len(found[1].spans) == 1
    assert a0 == 0.0 and 12.0 <= a1 <= 14.0
    assert 10.0 <= b0 <= 12.0 and b1 == 24.0


def test_follows_a_mark_that_jumps_every_five_seconds():
    # Off the 4 s window grid, so no fixed window ever saw one place for its whole length.
    def jumping():
        return frames(45, lambda t: (10, 20) if t % 10 < 5 else (120, 380))

    found = sorted(find(jumping, (1920, 1080), 45.0), key=lambda m: m.y)
    assert len(found) == 2
    top, side = found
    for start in (0, 10, 20, 30, 40):
        assert any(a <= start and start + 5 <= b for a, b in top.spans), (start, top.spans)
        assert not any(a <= start + 7 <= b for a, b in top.spans)
    for start in (5, 15, 25, 35):
        assert any(a <= start and start + 5 <= b for a, b in side.spans), (start, side.spans)
    # The vision model is shown a moment when the mark is really there.
    assert top.seen_at % 10 < 5 and side.seen_at % 10 >= 5


def test_a_still_shot_says_nothing():
    assert find(lambda: frames(12, lambda t: (10, 20), moving=False), (1920, 1080), 12.0) == []


def test_moving_picture_without_overlay_has_no_candidates():
    assert find(lambda: frames(12), (1920, 1080), 12.0) == []


def test_the_edge_of_the_picture_against_a_black_bar_is_not_an_overlay():
    # One sharp row that never moves, like where a letterboxed picture meets its bar, above
    # a smooth picture that does.
    def lined():
        for i in range(int(20 * FPS)):
            frame = np.tile(((np.arange(WIDTH) + 37 * i) % 256).astype(np.uint8), (HEIGHT, 1))
            frame[:30] = 0
            frame[30:33, 100:380] = 255
            yield frame

    assert find(lined, (1920, 1080), 20.0) == []


class Vision:
    """Reads `text` off the close-up and says `overlay` about the frame."""

    def __init__(self, text, overlay):
        self.text, self.overlay, self.asked = text, overlay, []

    def chat_json(self, messages, schema, images, **kwargs):
        self.asked.append(images)
        if "text" in schema["properties"]:
            return {"text": self.text}
        return {"overlay": self.overlay}


def test_only_a_mark_the_vision_model_can_read_is_an_overlay(tmp_path, monkeypatch):
    images = ["marked.jpg", "close.jpg", "box.jpg"]
    monkeypatch.setattr(watermarks, "_evidence", lambda *args: (images, (20, 10, 60, 30)))
    mark = Watermark(x=0, y=0, width=40, height=20, spans=[(0.0, 5.0)], windows=4)

    def verdict(vision):
        return confirm(vision, tmp_path / "v.mp4", [mark], "ffmpeg", tmp_path)[0].confirmed

    assert verdict(Vision("@audit.channel", True))
    assert not verdict(Vision("GENROUTER H3000", False))
    # Nothing to read in the box: not asked about the frame, where a caption outside the
    # box would be read instead. The box is read alone, without the close-up's margin.
    empty = Vision("", True)
    assert not verdict(empty) and empty.asked == [["box.jpg"]]
    seen = Vision("@audit.channel", True)
    assert verdict(seen) and seen.asked == [["box.jpg"], ["marked.jpg", "close.jpg"]]


def test_subtitles_change_and_a_name_does_not():
    assert changing(["and not one missing", "top of his class", "He shook on ten", "Yes sir"])
    assert changing(["Joe is your driver's", "driver's license still good?", "No.", "Why?"])
    assert not changing(["SUBSCRIBE", "SUBSCRIBE TO MY CHANNEL", "SUBSCRlBE", "SUBSCRIBE"])
    # Misread or covered now and then, a name is still one name.
    assert not changing(["@kindrama", "@kindrarna", "@kindrama", "EXIT", "@kindrama"])
    assert not changing(["@kindrama", "and not one missing"])  # too little to tell


def test_moments_are_spread_over_the_time_a_mark_shows():
    mark = Watermark(x=0, y=0, width=9, height=9, spans=[(10.0, 20.0), (50.0, 60.0)], windows=4)
    assert moments(mark, 4) == [12.5, 17.5, 52.5, 57.5]


@pytest.mark.parametrize("keep", [True, False])
def test_subtitles_are_left_alone_where_they_are_to_be_kept(tmp_path, monkeypatch, keep):
    line = SimpleNamespace(x0=20, y0=10, x1=60, y1=30, text="and not one missing")
    monkeypatch.setattr(
        watermarks, "_evidence", lambda *args: (["m.jpg", "c.jpg", "b.jpg"], (20, 10, 60, 30))
    )
    said = {1: ["one two", "three four", "five six seven"], 2: ["@kindrama"] * 3}
    monkeypatch.setattr(watermarks, "said_over_time", lambda video, mark, *a: said[mark.windows])
    marks = [
        Watermark(x=0, y=0, width=40, height=20, spans=[(0.0, 5.0)], windows=n) for n in (1, 2)
    ]
    checked = confirm(
        Vision("", True), tmp_path / "v.mp4", marks, "ffmpeg", tmp_path, lambda p: [line], keep
    )
    assert [m.confirmed for m in checked] == [not keep, True]


def test_spans_bridge_a_single_missing_window():
    assert spans([0, 4, 12, 16, 32], 4.0, 40.0) == [(0.0, 20.0), (32.0, 36.0)]
    assert spans([0, 1, 2, 4, 5, 9], 4.0, 40.0, step=1.0) == [(0.0, 13.0)]
    assert spans([0, 0.5, 2.5, 6.0], 1.5, 40.0, step=0.5) == [(0.0, 4.0), (6.0, 7.5)]


def test_marks_found_in_a_stretch_carry_the_videos_own_times(monkeypatch):
    asked = []

    def sampled(video, ffmpeg_bin, start=0.0, seconds=None):
        asked.append((start, seconds))
        return frames(20, lambda t: (10, 20) if t >= 8 else None)

    monkeypatch.setattr(watermarks, "sample_frames", sampled)
    (mark,) = watermarks.detect("v.mp4", (1920, 1080), 20.0, "ffmpeg", start=300.0)
    # Read from the stretch alone, twice (find looks at the frames twice).
    assert asked == [(300.0, 20.0), (300.0, 20.0)]
    ((a, b),) = mark.spans
    assert 307.0 <= a <= 308.5 and b == 320.0
    assert 308.0 <= mark.seen_at <= 320.0
    # From the start too only those seconds: the first part of a 47-minute video had the
    # whole of it read, and its marks' times ran past the part's end.
    (first,) = watermarks.detect("v.mp4", (1920, 1080), 20.0, "ffmpeg")
    assert asked[-1] == (0.0, 20.0) and first.spans[0][1] == 20.0


def test_a_logo_read_wider_through_still_shots_is_blurred_at_its_own_width():
    from agentic_editor.analysis.watermarks import Part, steadied

    # Most of the time at its own width; now and then the still scene beside it read as
    # more of its lettering (a long video's corner logo had 84 such readings).
    logo = Watermark(
        x=928, y=0, width=350, height=134, spans=[(0.0, 300.0)], windows=598,
        parts=[
            Part(x=1136, width=142, spans=[(0.0, 120.0), (150.0, 220.0)]),
            Part(x=1016, width=262, spans=[(120.0, 150.0)]),
            Part(x=928, width=350, spans=[(220.0, 230.0)]),
            Part(x=1094, width=186, spans=[(230.0, 300.0)]),
        ],
    )  # fmt: skip
    one = steadied(logo)
    assert (one.x, one.width, one.parts, one.spans) == (1136, 142, [], [(0.0, 300.0)])
    # Burnt-in lyrics: a line of each width in turn, none for half the time.
    lyrics = Watermark(
        x=100, y=600, width=900, height=60, spans=[(0.0, 30.0)], windows=30,
        parts=[
            Part(x=300, width=500, spans=[(0.0, 10.0)]),
            Part(x=100, width=900, spans=[(10.0, 20.0)]),
            Part(x=200, width=700, spans=[(20.0, 30.0)]),
        ],
    )  # fmt: skip
    assert steadied(lyrics) == lyrics
    # One width most of the time, but a reading elsewhere that doesn't hold it: left alone.
    moved = logo.model_copy(
        update={"parts": [*logo.parts, Part(x=100, width=150, spans=[(0.0, 5.0)])]}
    )
    assert steadied(moved) == moved
    # Its own width for 45% of the time, each still shot's wider reading far less: still
    # the logo (a drama channel's badge, 70 s of 126 s, the next width 24 s).
    badge = Watermark(
        x=1524, y=0, width=396, height=184, spans=[(0.0, 100.0)], windows=200,
        parts=[
            Part(x=1736, width=184, spans=[(0.0, 45.0)]),
            Part(x=1700, width=220, spans=[(45.0, 65.0)]),
            Part(x=1668, width=252, spans=[(65.0, 85.0)]),
            Part(x=1524, width=396, spans=[(85.0, 100.0)]),
        ],
    )  # fmt: skip
    assert (steadied(badge).x, steadied(badge).width) == (1736, 184)
    # Lyrics with one line a little longer than the rest still change width: left alone.
    longer = lyrics.model_copy(
        update={"parts": [lyrics.parts[0].model_copy(update={"spans": [(0.0, 13.0)]}),
                          *lyrics.parts[1:]]}
    )  # fmt: skip
    assert steadied(longer) == longer
