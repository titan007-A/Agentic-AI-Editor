"""Where a long video is cut into consecutive parts (presets.Parts), and each part's words.

The parts together are the whole video. There are as many as bring them nearest the length
asked for, so none is a short leftover, and each ends where the speaker does: after a
sentence, at a pause, on a scene change when one is there."""

import math
from dataclasses import dataclass
from itertools import pairwise

from agentic_editor.presets import Parts
from agentic_editor.transcript import SENTENCE_END, Word

# Instagram takes no reel longer than this.
LONGEST = 900.0
ENDS = SENTENCE_END + "…।॥。？！"
CLOSING = "\"'”’)]»"
SENTENCE_PAUSE = 0.25  # seconds of quiet that make a sentence's end a clear one
PAUSE = 0.35  # a break worth cutting at where no sentence ends
SILENT = 3.0  # seconds without a word: nothing is being said there


@dataclass(frozen=True)
class Boundary:
    """Where one part ends and the next starts, and why there."""

    time: float
    why: str
    clean: bool = True  # False: no end of a sentence or pause was near


@dataclass(frozen=True)
class _Place:
    time: float
    pause: float
    sentence: bool
    scene: bool
    black: bool = False


def count(duration: float, length: float) -> int:
    """How many parts: the number whose parts come nearest `length` seconds each."""
    return max(1, int(duration / length + 0.5), math.ceil(duration / LONGEST))


def reach(length: float) -> tuple[float, float]:
    """How far from the even split a cut is looked for, first and when nothing is there."""
    return min(60.0, 0.2 * length), min(105.0, 0.35 * length)


def windows(duration: float, length: float) -> list[tuple[float, float]]:
    """The stretches round the even split where scene changes are worth looking for."""
    n, near = count(duration, length), reach(length)[0]
    return [
        (max(0.0, k * duration / n - near), min(duration, k * duration / n + near))
        for k in range(1, n)
    ]


def ends_sentence(word: Word) -> bool:
    return word.text.rstrip().rstrip(CLOSING)[-1:] in ENDS


def _places(
    duration: float,
    words: list[Word],
    quiet: list[tuple[float, float]],
    scenes: list[float],
    blacks: list[float],
) -> list[_Place]:
    """Every place between two words, with what makes it a good one to cut at."""
    start = Word(text=".", start=0.0, end=0.0)
    end = Word(text="", start=duration, end=duration)
    found = []
    ordered = [start, *words, end]
    for before, after in pairwise(ordered):
        left, right = before.end, max(before.end, after.start)
        sentence = ends_sentence(before)
        # A fade through black in the break is the scene's end: cut in it, or the next part
        # opens on the last of this scene fading away.
        if dark := [b for b in blacks if left - 0.15 <= b <= right + 0.15]:
            found.append(_Place(dark[0], max(right - left, PAUSE), sentence, True, True))
            continue
        if right - left >= SILENT:
            # Nothing is said here: the scene changes in it, else the middle of it.
            inside = [s for s in scenes if left + 0.5 <= s <= right - 0.5]
            for s in inside or [(left + right) / 2]:
                found.append(_Place(s, right - left, True, bool(inside)))
            continue
        # Whisper stretches a word up to the next one, so the break heard is looked for
        # from the middle of the word before to just after the next one starts.
        low = (before.start + before.end) / 2
        high = right + 0.15
        heard = [
            (max(a, low), min(b, high))
            for a, b in quiet
            if min(b, high) - max(a, low) > 0 and b >= left - 0.4
        ]
        best = max(heard, key=lambda q: q[1] - q[0], default=None)
        pause = right - left
        time = (left + right) / 2
        if best is not None and best[1] - best[0] >= pause:
            pause, time = best[1] - best[0], (best[0] + best[1]) / 2
        lo = best[0] if best else left
        hi = best[1] if best else right
        scene = next((s for s in scenes if lo - 0.15 <= s <= hi + 0.15), None)
        found.append(_Place(time if scene is None else scene, pause, sentence, scene is not None))
    return found


def _why(place: _Place) -> str:
    parts = ["after a sentence" if place.sentence else "at a break in the talking"]
    if place.pause >= SENTENCE_PAUSE:
        parts.append(f"{place.pause:.1f}s pause")
    if place.black:
        parts.append("fade through black")
    elif place.scene:
        parts.append("scene change")
    return ", ".join(parts)


def _pick(places: list[_Place], target: float, length: float) -> Boundary | None:
    near, far = reach(length)
    tiers = (
        (near, lambda p: p.sentence and p.pause >= SENTENCE_PAUSE),
        (near, lambda p: p.sentence),
        (far, lambda p: p.sentence),
        (far, lambda p: p.pause >= PAUSE),
        (far, lambda p: True),
    )
    for i, (within, good) in enumerate(tiers):
        options = [p for p in places if abs(p.time - target) <= within and good(p)]
        if options:
            best = max(
                options,
                key=lambda p: (
                    2 * min(p.pause, 1.5) + p.scene + p.black - 1.5 * abs(p.time - target) / near
                ),
            )
            if i == len(tiers) - 1:
                return Boundary(best.time, "between two words: no pause near", clean=False)
            return Boundary(best.time, _why(best), clean=best.sentence)
    return None


def boundaries(
    duration: float,
    length: float,
    words: list[Word],
    quiet: list[tuple[float, float]] = (),
    scenes: list[float] = (),
    blacks: list[float] = (),
) -> list[Boundary]:
    """The cuts between the parts, in order: one fewer than there are parts."""
    n = count(duration, length)
    words = sorted((w for w in words if w.start < duration), key=lambda w: w.start)
    places = _places(duration, words, list(quiet), sorted(scenes), sorted(blacks))
    cuts: list[Boundary] = []
    start = 0.0
    for k in range(1, n):
        # What is left, shared evenly: a long part doesn't leave the last one short.
        target = start + (duration - start) / (n - k + 1)
        cut = _pick(places, target, length)
        if cut is None:  # one word longer than the whole window
            cut = Boundary(target, "no break near", clean=False)
        cuts.append(cut)
        start = cut.time
    return cuts


def filled(words: str, number: int, total: int) -> str:
    return words.replace("{part}", str(number)).replace("{parts}", str(total))


def label(spec: Parts, number: int, total: int) -> str:
    """The words on part `number` of `total`."""
    last = number == total and total > 1 and spec.last_label.strip()
    return filled(spec.last_label if last else spec.label, number, total)


def caption(spec: Parts, number: int, total: int) -> str:
    """The part's post caption."""
    return filled(spec.caption, number, total).strip()
