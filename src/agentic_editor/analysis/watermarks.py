"""Finds overlays burnt into a video: logos, channel names, usernames, including the kind
that jumps between corners partway through.

An overlay keeps the same sharp edges at the same pixels while the picture under it moves,
so the detector looks, window by window, for small patches of edges that stay put while
enough of the rest of the frame changes. The windows overlap, so a mark that jumps every few
seconds still fills some of them from end to end. Patches are then followed across windows, which
gives each overlay a box and the stretches of time it is on screen. Whether a patch is an
overlay or a still part of the scene (a sign on a wall, a framed photo) is for the vision
model to confirm; this module only finds candidates.
"""

import json
import logging
import subprocess
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np
from pydantic import BaseModel

log = logging.getLogger(__name__)

SAMPLE_FPS = 2.0
SAMPLE_WIDTH = 480
WINDOW_SECONDS = 4.0
WINDOW_STEP = 1.0  # seconds between window starts
# Once a mark's strokes are known, short windows tell when it is on screen, to within a
# fraction of a second of each jump.
PRESENCE_SECONDS = 1.5
# Bump when detection changes, so cached candidates from the old detector aren't reused.
VERSION = 7
# Bump when the overlay check changes: candidates stay, their verdicts are asked again.
CHECKS_VERSION = 2

EDGE_LEVEL = 28  # gray-level step that counts as an edge
PERSISTENT_SHARE = 0.9  # of a window's frames an edge has to be in
STATIC_STD = 10.0  # pixels under an overlay barely change
MOVING_STD = 18.0
MIN_MOTION = 0.03  # share of the frame that must move for a window to tell us anything
MAX_AREA = 0.08  # overlays are small; bigger static patches are scenery
MIN_EDGE_PIXELS = 25
# Overlays sit near an edge of the frame; still scenery behind a speaker fills the middle.
EDGE_BAND = 0.2
# Letters and logos have strokes over at least this many rows and columns (sample pixels).
MIN_STROKE_SPREAD = 3


class Part(BaseModel):
    """A stretch of time a mark that changes width (burnt-in lyrics, one line after
    another) has one width: its columns in source pixels and when."""

    x: int
    width: int
    spans: list[tuple[float, float]]


class Watermark(BaseModel):
    """A box in source pixels and the source-time spans it is visible. A mark whose
    lettering changes width over time also has parts, each blurred at its own width; the
    box covers them all."""

    x: int
    y: int
    width: int
    height: int
    spans: list[tuple[float, float]]
    windows: int
    confirmed: bool | None = None
    # Source time of the clearest sighting, where the vision model is shown the mark.
    seen_at: float | None = None

    parts: list[Part] = []

    def visible(self, start: float, end: float) -> list[tuple[float, float]]:
        """Visible spans clipped to [start, end)."""
        return [(max(a, start), min(b, end)) for a, b in self.spans if b > start and a < end]

    def pieces(self) -> list[tuple[int, int, list[tuple[float, float]]]]:
        """(x, width, spans) to blur: the parts, or the whole box when it has none."""
        if not self.parts:
            return [(self.x, self.width, self.spans)]
        return [(p.x, p.width, p.spans) for p in self.parts]


@dataclass
class _Track:
    box: tuple[int, int, int, int]  # x0, y0, x1, y1 in sample pixels
    windows: list[int] = field(default_factory=list)


def edge_mask(frame: np.ndarray) -> np.ndarray:
    f = frame.astype(np.int16)
    gx = np.zeros_like(f)
    gy = np.zeros_like(f)
    gx[:, 1:] = np.abs(f[:, 1:] - f[:, :-1])
    gy[1:, :] = np.abs(f[1:, :] - f[:-1, :])
    return np.maximum(gx, gy) > EDGE_LEVEL


Box = tuple[int, int, int, int]  # x0, y0, x1, y1 in sample pixels


def edge_share(frames: np.ndarray) -> np.ndarray:
    """For each pixel, the share of the window's frames in which it sits on an edge."""
    return np.mean([edge_mask(f) for f in frames], axis=0)


def scan_window(frames: np.ndarray, share: np.ndarray | None = None) -> list[Box]:
    """Boxes of edges that stay put through one window while the scene moves."""
    from scipy import ndimage

    std = frames.std(axis=0)
    if (std > MOVING_STD).mean() < MIN_MOTION:
        return []  # a still shot: everything persists, so nothing can be told apart
    share = edge_share(frames) if share is None else share
    mask = (share >= PERSISTENT_SHARE) & (std < STATIC_STD)
    height, width = mask.shape
    labels, _ = ndimage.label(ndimage.binary_dilation(mask, iterations=4))
    boxes = []
    for index, found in enumerate(ndimage.find_objects(labels), start=1):
        if found is None:
            continue
        ys, xs = found
        w, h = xs.stop - xs.start, ys.stop - ys.start
        if w * h > MAX_AREA * width * height or w > 0.9 * width or w < 6 or h < 4:
            continue
        if mask[found][labels[found] == index].sum() < MIN_EDGE_PIXELS:
            continue
        boxes.append((xs.start, ys.start, xs.stop, ys.stop))
    return boxes


def contrast(share: np.ndarray, reference: np.ndarray) -> float:
    """How much more the overlay's strokes are edges than the rest of its box."""
    if not reference.any():
        return 0.0
    off = share[~reference].mean() if (~reference).any() else 0.0
    return float(share[reference].mean() - off)


def spread(counts: np.ndarray) -> int:
    """How many rows (or columns) hold nine tenths of the stroke pixels."""
    total = counts.sum()
    if not total:
        return 0
    return int(np.searchsorted(np.cumsum(np.sort(counts)[::-1]) / total, 0.9) + 1)


def a_line(reference: np.ndarray) -> bool:
    """Whether the strokes are one straight line: the picture's edge against a black bar, or
    a border, stays put like an overlay, but runs along a row or two (or a column or two),
    while letters and logos have strokes both ways."""
    return (
        spread(reference.sum(axis=1)) < MIN_STROKE_SPREAD
        or spread(reference.sum(axis=0)) < MIN_STROKE_SPREAD
    )


def present(share: np.ndarray, reference: np.ndarray) -> bool:
    """Whether a box's edges in one window show the overlay's own pattern.

    Compares the pattern with the rest of the box rather than asking for still pixels: a
    semi-transparent mark changes value when the picture under it fades or cuts, but its
    strokes still stand out, while busy texture has edges everywhere and stands out nowhere.
    """
    if not reference.any():
        return False
    on = share[reference].mean()
    off = share[~reference].mean() if (~reference).any() else 0.0
    return on >= 0.6 and on - off >= 0.3


def _iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union else 0.0


def _overlap(a: Box, b: Box) -> float:
    """How much of the smaller box lies inside the other: a window often sees only some of
    an overlay's words, and those pieces have to join the track of the whole."""
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    smaller = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return ix * iy / smaller if smaller else 0.0


def _area(box: Box) -> int:
    return (box[2] - box[0]) * (box[3] - box[1])


def track(windows: Iterable[list[Box]], max_area: float = float("inf")) -> list[_Track]:
    tracks: list[_Track] = []
    for index, boxes in enumerate(windows):
        for box in boxes:
            best = max(tracks, key=lambda t: _overlap(t.box, box), default=None)
            union = best and (
                (max(best.box[2], box[2]) - min(best.box[0], box[0]))
                * (max(best.box[3], box[3]) - min(best.box[1], box[1]))
            )
            larger = best and max(_area(best.box), _area(box))
            # Pieces of one overlay join it; a patch of scenery that drifts would otherwise
            # keep growing the box until it covers half the picture.
            if (
                best is not None
                and _overlap(best.box, box) >= 0.5
                and union <= min(max_area, 2 * larger)
            ):
                b = best.box
                best.box = (
                    min(b[0], box[0]),
                    min(b[1], box[1]),
                    max(b[2], box[2]),
                    max(b[3], box[3]),
                )
                if best.windows[-1] != index:
                    best.windows.append(index)
            else:
                tracks.append(_Track(box, [index]))
    return tracks


def merge_touching(tracks: list[_Track], max_area: float, gap: int = 6) -> list[_Track]:
    """A logo and the handle beside it come out as two patches; treat them as one, as long
    as the pair still has the size of an overlay rather than a stretch of scenery."""
    merged: list[_Track] = []
    for t in sorted(tracks, key=lambda t: t.box):
        for m in merged:
            a, b = m.box, t.box
            # Words of one line sit a space apart, which is wider than `gap` for big text.
            rows = min(a[3], b[3]) - max(a[1], b[1])
            same_line = rows >= 0.5 * min(a[3] - a[1], b[3] - b[1])
            across = max(gap, round(0.8 * min(a[3] - a[1], b[3] - b[1]))) if same_line else gap
            near = (
                a[0] - across <= b[2]
                and b[0] - across <= a[2]
                and a[1] - gap <= b[3]
                and b[1] - gap <= a[3]
            )
            shared = set(m.windows) & set(t.windows)
            union = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))
            small = (union[2] - union[0]) * (union[3] - union[1]) <= max_area
            if near and small and len(shared) >= 0.5 * min(len(m.windows), len(t.windows)):
                m.box = union
                m.windows = sorted(set(m.windows) | set(t.windows))
                break
        else:
            merged.append(_Track(t.box, list(t.windows)))
    return merged


def near_edge(box: tuple[int, int, int, int], width: int, height: int) -> bool:
    x0, y0, x1, y1 = box
    return (
        x0 <= EDGE_BAND * width
        or x1 >= (1 - EDGE_BAND) * width
        or y0 <= EDGE_BAND * height
        or y1 >= (1 - EDGE_BAND) * height
    )


def spans(
    starts: list[float], window_seconds: float, duration: float, step: float | None = None
) -> list[tuple[float, float]]:
    """Merge the start times of windows into time spans, bridging a single missing window."""
    step = window_seconds if step is None else step
    merged: list[list[float]] = []
    for start in starts:
        # Bridged by where the last window's coverage ends, so overlapping windows with one
        # missed between them never leave a gap.
        if merged and start <= merged[-1][1] + window_seconds + 2 * step + 1e-6:
            merged[-1][1] = start
        else:
            merged.append([start, start])
    return [(round(a, 3), round(min(duration, b + window_seconds), 3)) for a, b in merged]


def windows_of(
    frames: Iterable[np.ndarray], per_window: int, every: int | None = None
) -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
    """Windows of `per_window` frames starting every `every` frames, as (first frame,
    frames, edge share). A video shorter than one window is one window."""
    every = per_window if every is None else every
    recent: deque[tuple[np.ndarray, np.ndarray]] = deque(maxlen=per_window)
    count = 0
    for frame in frames:
        recent.append((frame, edge_mask(frame)))
        count += 1
        first = count - len(recent)
        if len(recent) == per_window and first % every == 0:
            yield first, np.stack([f for f, _ in recent]), np.mean([m for _, m in recent], axis=0)
    if count < per_window and count >= 2:
        yield 0, np.stack([f for f, _ in recent]), np.mean([m for _, m in recent], axis=0)


REACH = 2.5  # times the box's width lettering may run to: further is scenery, not words
# Of the windows a mark was found in, the share its strokes must show in to count as its
# extent: scene edges that touched it in a few windows were joined to its box, while a
# second line of text shown a fifth of the time or more still is the mark.
EXTENT_SHARE = 0.2


def fitted(box: Box, seen: np.ndarray) -> Box:
    """The part of a track's box its strokes cover, `seen` being how often each pixel of the
    box was a stroke. A badge in a corner came out 2.7 times its width and half again its
    height from edges of the scene beside it, too big to be blurred."""
    strokes = seen >= EXTENT_SHARE
    if not strokes.any():
        return box
    rows, cols = np.flatnonzero(strokes.any(axis=1)), np.flatnonzero(strokes.any(axis=0))
    x0, y0 = box[0], box[1]
    return (x0 + int(cols[0]), y0 + int(rows[0]), x0 + int(cols[-1]) + 1, y0 + int(rows[-1]) + 1)


def lettering(strip: np.ndarray, x0: int, x1: int) -> tuple[int, int]:
    """Columns the lettering in a mark's rows covers in one window: from the box out, as
    far as columns with steady edges carry on with gaps no wider than the rows are tall
    (the space between two words)."""
    cols = (strip >= PERSISTENT_SHARE).sum(axis=0) >= 2
    gap = max(2, strip.shape[0])
    limit = round((x1 - x0) * (REACH - 1) / 2)
    left, right = x0, x1
    while left > max(0, x0 - limit):
        seen = np.flatnonzero(cols[max(0, left - gap) : left])
        if not len(seen):
            break
        left = max(0, left - gap) + int(seen[0])
    while right < min(len(cols), x1 + limit):
        seen = np.flatnonzero(cols[right : right + gap])
        if not len(seen):
            break
        right = right + int(seen[-1]) + 1
    return left, right


def widths(
    windows: list[int], reach: list[tuple[int, int]], tolerance: int
) -> list[tuple[list[int], tuple[int, int]]]:
    """Windows in a row whose lettering spans about the same columns, with the columns
    they cover together: one lyric line each."""
    groups: list[tuple[list[int], tuple[int, int]]] = []
    for k, (a, b) in zip(windows, reach, strict=True):
        if groups:
            members, (ga, gb) = groups[-1]
            if k - members[-1] <= 2 and abs(a - ga) <= tolerance and abs(b - gb) <= tolerance:
                groups[-1] = ([*members, k], (min(a, ga), max(b, gb)))
                continue
        groups.append(([k], (a, b)))
    return groups


def find(
    frames: Callable[[], Iterable[np.ndarray]],
    source_size: tuple[int, int],
    duration: float,
    sample_fps: float = SAMPLE_FPS,
    window_seconds: float = WINDOW_SECONDS,
    step: float = WINDOW_STEP,
) -> list[Watermark]:
    """Candidate overlays in grayscale frames sampled at sample_fps. `frames` is called
    twice: once to find the overlays, once to see in which windows each one shows."""
    per_window = max(2, round(sample_fps * window_seconds))
    every = max(1, round(sample_fps * step))
    starts: list[float] = []
    window_boxes: list[list[Box]] = []
    sample_height = sample_width = 0
    for first, stack, share in windows_of(frames(), per_window, every):
        sample_height, sample_width = stack.shape[1:]
        starts.append(first / sample_fps)
        window_boxes.append(scan_window(stack, share))
    if not sample_width:
        return []

    # A few seconds of stillness is often just a pause; real overlays outlast it. As many
    # overlapping windows as span two windows back to back.
    needed = round(window_seconds / step) + 1
    min_windows = needed if len(window_boxes) >= needed else 1
    frame_area = sample_width * sample_height
    # Pieces are joined first: a word that only some windows saw still belongs to its line.
    tracks = [
        t
        for t in merge_touching(track(window_boxes, MAX_AREA * frame_area), MAX_AREA * frame_area)
        if len(t.windows) >= min_windows and near_edge(t.box, sample_width, sample_height)
    ]
    if not tracks:
        return []

    # Detection needs motion, but once an overlay's strokes are known they can be
    # recognised in any window, including still ones and ones where the mark was faded.
    short = max(2, round(sample_fps * PRESENCE_SECONDS))
    short_starts: list[float] = []
    crops: list[list[np.ndarray]] = [[] for _ in tracks]
    for first, _, share in windows_of(frames(), short, 1):
        short_starts.append(first / sample_fps)
        for i, t in enumerate(tracks):
            x0, y0, x1, y1 = t.box
            crops[i].append(share[y0:y1])  # the whole rows: lettering can run past the box
    starts_at = np.array(short_starts)

    scale = source_size[0] / sample_width
    found = []
    for t, strips in zip(tracks, crops, strict=True):
        boxes = [strip[:, t.box[0] : t.box[2]] for strip in strips]
        # The strokes are what was an edge throughout the windows the mark was found in.
        inside = [
            k
            for w in t.windows
            for k in np.flatnonzero(
                (starts_at >= starts[w])
                & (starts_at + PRESENCE_SECONDS <= starts[w] + window_seconds)
            )
        ]
        if not inside:
            continue
        seen = np.mean([boxes[k] >= PERSISTENT_SHARE for k in inside], axis=0)
        reference = seen >= 0.5
        if a_line(reference):
            continue
        box = fitted(t.box, seen)
        windows = [k for k, share in enumerate(boxes) if present(share, reference)]
        if len(windows) * (1 / sample_fps) < min(window_seconds, duration / 2):
            continue  # its pattern doesn't really stand out: scenery, not an overlay
        clearest = max(windows, key=lambda k: contrast(boxes[k], reference))
        # Lettering wider than the box in some windows (a longer lyric line): each stretch
        # of one width becomes a part, blurred at that width.
        rows = slice(box[1] - t.box[1], box[3] - t.box[1])
        reach = [lettering(strips[k][rows], box[0], box[2]) for k in windows]
        groups = widths(windows, reach, max(6, round(0.04 * sample_width)))
        left = min(min(a for a, _ in reach), box[0])
        right = max(max(b for _, b in reach), box[2])
        x0, y0, x1, y1 = (round(v * scale) for v in (left, box[1], right, box[3]))
        # Padding follows the shorter side, the text height for a handle: padded by its
        # length, it takes in so much scene that the vision model no longer sees an overlay.
        # The box ends where the strokes do, so a quarter of it covers their anti-aliased
        # edges; more blurs a visible band of scene around the mark.
        pad = max(4, round(min(0.25 * min(x1 - x0, y1 - y0), 0.015 * source_size[0])))
        x0, y0 = max(0, x0 - pad), max(0, y0 - pad)
        x1, y1 = min(source_size[0], x1 + pad), min(source_size[1], y1 + pad)
        parts = []
        if len(groups) > 1 or (left, right) != (box[0], box[2]):
            for members, (a, b) in groups:
                px0 = max(0, round(a * scale) - pad)
                px1 = min(source_size[0], round(b * scale) + pad)
                parts.append(
                    Part(
                        x=px0 // 2 * 2,
                        width=(px1 - px0) // 2 * 2,
                        spans=spans(
                            [short_starts[k] for k in members], PRESENCE_SECONDS, duration,
                            1 / sample_fps,
                        ),
                    )
                )  # fmt: skip
        found.append(
            Watermark(
                x=x0 // 2 * 2,
                y=y0 // 2 * 2,
                width=(x1 - x0) // 2 * 2,
                height=(y1 - y0) // 2 * 2,
                parts=parts,
                spans=spans(
                    [short_starts[k] for k in windows], PRESENCE_SECONDS, duration, 1 / sample_fps
                ),
                windows=len(windows),
                seen_at=round(min(duration, short_starts[clearest] + PRESENCE_SECONDS / 2), 3),
            )
        )
    return found


# A mark at one width for this share of its time is one logo, its wider readings the
# still scene beside it (lettering() carries on along steady edges while the picture holds).
STEADY_SHARE = 0.5
# Or this many times as long as any other width: still shots read a logo wider at a new
# width each time, so its own width can win clearly while holding less than half.
STEADY_LEAD = 2.0
STEADY_COVER = 0.9  # of the logo's width that every wider reading holds


def steadied(mark: Watermark) -> Watermark:
    """A mark whose lettering keeps one width most of the time, or clearly longer than any
    other, as a logo's does, as one box at that width all the time it shows. A long video's
    still shots gave a corner logo 84 readings up to 2.5 times as wide, and their sum was
    too big to be blurred. Marks of changing width (lyrics, one line after another) are left
    as they are."""
    if len(mark.parts) < 2:
        return mark
    time: dict[tuple[int, int], float] = {}
    for p in mark.parts:
        time[p.x, p.width] = time.get((p.x, p.width), 0.0) + sum(b - a for a, b in p.spans)
    ranked = sorted(time.items(), key=lambda item: item[1], reverse=True)
    (x, width), most = ranked[0]
    shown = sum(b - a for a, b in mark.spans)
    if width <= 0 or (most < STEADY_SHARE * shown and most < STEADY_LEAD * ranked[1][1]):
        return mark
    held = (min(p.x + p.width, x + width) - max(p.x, x) for p in mark.parts)
    if any(h < STEADY_COVER * width for h in held):
        return mark
    return mark.model_copy(update={"x": x, "width": width, "parts": []})


def sample_frames(
    video: Path,
    ffmpeg_bin: str,
    fps: float = SAMPLE_FPS,
    width: int = SAMPLE_WIDTH,
    start: float = 0.0,
    seconds: float | None = None,
) -> Iterator[np.ndarray]:
    """Grayscale frames, streamed so a long video never sits in memory at once; from
    `start`, `seconds` of them when given."""
    stretch = ["-ss", f"{start:.3f}"] if start > 0 else []
    if seconds is not None:
        stretch += ["-t", f"{seconds:.3f}"]
    cmd = [
        ffmpeg_bin, "-hide_banner", "-nostdin", "-v", "error", *stretch, "-i", str(video),
        "-vf", f"fps={fps},scale={width}:-2:flags=area,format=gray",
        "-f", "rawvideo", "-",
    ]  # fmt: skip
    probe = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-v", "error", "-i", str(video), "-frames:v", "1",
         "-vf", f"scale={width}:-2:flags=area,format=gray", "-f", "rawvideo", "-"],
        capture_output=True, check=True,
    )  # fmt: skip
    height = len(probe.stdout) // width
    size = width * height
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        while chunk := process.stdout.read(size):
            if len(chunk) < size:
                break
            yield np.frombuffer(chunk, np.uint8).reshape(height, width)


def detect(
    video: Path,
    source_size: tuple[int, int],
    duration: float,
    ffmpeg_bin: str,
    start: float = 0.0,
) -> list[Watermark]:
    """Candidate overlays in the `duration` seconds of the video from `start`, their spans
    in the video's own time. Only those seconds are read: a part at the start of a long
    video once had the whole video read, twice."""
    found = find(
        lambda: sample_frames(video, ffmpeg_bin, start=start, seconds=duration),
        source_size,
        duration,
    )
    return [later(m, start) for m in found] if start > 0 else found


def later(mark: Watermark, by: float) -> Watermark:
    """`mark` with its times `by` seconds later: found in a stretch that starts there."""

    def moved(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
        return [(round(a + by, 3), round(b + by, 3)) for a, b in spans]

    return mark.model_copy(
        update={
            "spans": moved(mark.spans),
            "parts": [p.model_copy(update={"spans": moved(p.spans)}) for p in mark.parts],
            "seen_at": None if mark.seen_at is None else round(mark.seen_at + by, 3),
        }
    )


class _Reading(BaseModel):
    text: str


class _Verdict(BaseModel):
    overlay: bool


CLOSE_WIDTH = 384  # close-ups narrower than this are blown up to it


def _evidence(video: Path, mark: Watermark, ffmpeg_bin: str, dest: Path) -> tuple[list[Path], Box]:
    """The frame with the box drawn on it, a close-up of the box with some picture around
    it, and the box alone; and where the box sits in the close-up, in its pixels."""
    from PIL import Image, ImageDraw

    # The middle of a span can fall where a jumping mark is in its other place.
    start, end = max(mark.spans, key=lambda s: s[1] - s[0])
    at = mark.seen_at if mark.seen_at is not None else (start + end) / 2
    frame = dest / "frame.png"
    subprocess.run(
        [ffmpeg_bin, "-v", "error", "-y", "-ss", f"{at:.2f}", "-i", str(video),
         "-frames:v", "1", str(frame)],
        check=True,
    )  # fmt: skip
    image = Image.open(frame).convert("RGB")

    def blown_up(area: Box):
        crop = image.crop(area)
        scale = max(CLOSE_WIDTH, crop.width) / crop.width
        return crop.resize((round(crop.width * scale), round(crop.height * scale))), scale

    pad_x, pad_y = mark.width // 2, mark.height // 2
    left, top = max(0, mark.x - pad_x), max(0, mark.y - pad_y)
    close, scale = blown_up(
        (
            left,
            top,
            min(image.width, mark.x + mark.width + pad_x),
            min(image.height, mark.y + mark.height + pad_y),
        )
    )
    box = (
        round((mark.x - left) * scale),
        round((mark.y - top) * scale),
        round((mark.x + mark.width - left) * scale),
        round((mark.y + mark.height - top) * scale),
    )
    alone, _ = blown_up((mark.x, mark.y, mark.x + mark.width, mark.y + mark.height))
    marked = image.copy()
    line = max(3, image.width // 300)
    ImageDraw.Draw(marked).rectangle(
        (mark.x, mark.y, mark.x + mark.width, mark.y + mark.height), outline=(255, 0, 0), width=line
    )
    marked.thumbnail((1024, 1024))
    paths = [dest / "marked.jpg", dest / "close.jpg", dest / "box.jpg"]
    marked.save(paths[0], quality=88)
    close.save(paths[1], quality=92)
    alone.save(paths[2], quality=92)
    return paths, box


# Of a line of text's area: at least this much inside the box for the box to say it.
INSIDE = 0.5


def inside(line, box: Box) -> float:
    """Share of an OCR line's area (x0, y0, x1, y1) that lies inside `box`."""
    width = min(line.x1, box[2]) - max(line.x0, box[0])
    height = min(line.y1, box[3]) - max(line.y0, box[1])
    area = (line.x1 - line.x0) * (line.y1 - line.y0)
    return max(0, width) * max(0, height) / area if area > 0 else 0.0


# Read from the close-up alone: shown the whole frame, the model copies out a caption
# elsewhere in it and then calls a piece of furniture inside the box a watermark.
READ_PROMPT = (
    "This is a close-up of a small area of a video frame. Copy out every letter, word, "
    "@name or web address you can read in it, exactly as written. If there is no writing in "
    "it, answer with an empty text."
)
CONFIRM_PROMPT = (
    "The first image is a frame from a video with a red box drawn on it. The second is a "
    "close-up of the area inside the box, which reads: {text}. Was it added on top of the "
    "video afterwards, as a flat graphic: a watermark, a channel or app logo, an @username, "
    "a website address? Or is it part of the filmed scene itself? Text and logos printed "
    "on things that were filmed are part of the scene: a product or its box, a screen or "
    "monitor, a poster, a sign, clothes, an instrument, a microphone. Answer overlay=true "
    "only if you are sure it was added on top; when in doubt, answer false."
)


def readable(text: str) -> bool:
    return sum(c.isalnum() for c in text) >= 2


MOMENTS = 8  # times a mark is read at to tell subtitles from a name
ALIKE = 0.6  # two readings this close are the same words, a letter or two misread


def same_words(a: str, b: str) -> bool:
    a, b = ("".join(c for c in t.casefold() if c.isalnum()) for t in (a, b))
    short, long = sorted((a, b), key=len)
    if len(short) >= 4 and short in long:
        return True
    return SequenceMatcher(None, a, b, autojunk=False).ratio() >= ALIKE


def changing(texts: list[str]) -> bool:
    """Whether what a mark reads at different moments is subtitles: a name or a logo says
    the same thing most of the times it is read, subtitles something new each time."""
    if len(texts) < 3:
        return False
    return 2 * max(sum(same_words(a, b) for b in texts) for a in texts) <= len(texts)


def moments(mark: Watermark, count: int = MOMENTS) -> list[float]:
    """`count` times spread evenly over the time the mark shows."""
    shown = sum(b - a for a, b in mark.spans)
    times = []
    for i in range(count):
        left = (i + 0.5) * shown / count
        for a, b in mark.spans:
            if left <= b - a:
                times.append(round(a + left, 2))
                break
            left -= b - a
    return times


def said_over_time(
    video: Path, mark: Watermark, ffmpeg_bin: str, dest: Path, read: Callable[[Path], list]
) -> list[str]:
    """What the mark's rows read at several moments, where they can be read. A subtitle is
    often longer than the box, so a line counts when it only crosses it."""
    from PIL import Image

    texts = []
    for at in moments(mark):
        frame = dest / "moment.png"
        frame.unlink(missing_ok=True)
        subprocess.run(
            [ffmpeg_bin, "-v", "error", "-y", "-ss", f"{at:.2f}", "-i", str(video),
             "-frames:v", "1", str(frame)],
            check=True,
        )  # fmt: skip
        if not frame.exists():
            continue
        with Image.open(frame) as image:
            left = max(0, mark.x - mark.width // 2)
            top = max(0, mark.y - mark.height // 2)
            right = min(image.width, mark.x + mark.width + mark.width // 2)
            bottom = min(image.height, mark.y + mark.height + mark.height // 2)
            image.convert("RGB").crop((left, top, right, bottom)).save(frame)
        x0, y0 = mark.x - left, mark.y - top
        x1, y1 = x0 + mark.width, y0 + mark.height
        lines = [
            ln.text
            for ln in read(frame)
            if min(ln.x1, x1) > max(ln.x0, x0)
            and min(ln.y1, y1) - max(ln.y0, y0) >= INSIDE * (ln.y1 - ln.y0)
        ]
        if readable(" ".join(lines)):
            texts.append(" ".join(lines))
    return texts


def confirm(
    vision,
    video: Path,
    marks: list[Watermark],
    ffmpeg_bin: str,
    work_dir: Path,
    read: Callable[[Path], list] | None = None,
    keep_subtitles: bool = False,
):
    """Ask the vision model which candidates are overlays rather than parts of the scene.
    `read` (OCR: lines with boxes) reads the close-up first when given: it reads only real
    letters, where the vision model now and then reads a watermark into a trouser leg or an
    empty strip. The vision model reads the box alone only where `read` fails. With
    `keep_subtitles` the video's own subtitles, which were added on top too, are no mark."""
    from agentic_editor.llm import LLMError, parse

    confirmed = []
    for i, mark in enumerate(marks):
        dest = work_dir / f"watermark-{i}"
        dest.mkdir(parents=True, exist_ok=True)
        try:
            images, box = _evidence(video, mark, ffmpeg_bin, dest)
            text = None
            if read is not None:
                try:
                    lines = read(images[1])
                except Exception as exc:  # OCR missing or broken: the vision model reads
                    log.warning("OCR couldn't read watermark candidate %d: %s", i, exc)
                else:
                    # Only writing in the box counts. The close-up's margin can hold a
                    # lyric beside a singer's mic stand, and the stand was then blurred
                    # as a watermark for the lyric's sake, her face with it.
                    text = " ".join(ln.text for ln in lines if inside(ln, box) >= INSIDE)
                    beside = [ln.text for ln in lines if inside(ln, box) < INSIDE]
                    if beside:
                        log.info("watermark candidate %d: %r is beside its box", i, beside)
            if text is None:
                reply = vision.chat_json(
                    [{"role": "user", "content": READ_PROMPT}],
                    _Reading.model_json_schema(),
                    images=images[2:],
                    temperature=0.0,
                )
                text = parse(_Reading, reply).text
            text = text.strip()
            # Only a mark with something to read is blurred: a watermark names its owner,
            # and an empty strip or a piece of furniture has nothing to read.
            overlay = (
                readable(text)
                and parse(
                    _Verdict,
                    vision.chat_json(
                        [{"role": "user", "content": CONFIRM_PROMPT.format(text=json.dumps(text))}],
                        _Verdict.model_json_schema(),
                        images=images[:2],
                        temperature=0.0,
                    ),
                ).overlay
            )
            if overlay and keep_subtitles and read is not None:
                try:
                    said = said_over_time(video, mark, ffmpeg_bin, dest, read)
                except Exception as exc:
                    log.warning("couldn't reread watermark candidate %d: %s", i, exc)
                else:
                    if changing(said):
                        log.info("watermark candidate %d is subtitles: %r", i, said)
                        overlay = False
            log.info("watermark candidate %d reads %r: overlay %s", i, text, overlay)
        except LLMError:
            # No answer is no: a blur over part of the scene spoils the video more than a
            # watermark left in.
            overlay = False
        confirmed.append(mark.model_copy(update={"confirmed": overlay}))
    return confirmed
