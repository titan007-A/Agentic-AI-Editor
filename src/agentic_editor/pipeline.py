"""End-to-end run for one source video and a set of presets.

Stages run one model at a time: separation and whisper (child processes), then the
planning LLM for every preset, then rendering with the vision model reviewing results.
Each model is unloaded before the next stage starts."""

import functools
import itertools
import json
import logging
import random
import re
import secrets
import shutil
import subprocess
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx
from PIL import Image

from agentic_editor import (
    agent,
    caption,
    download,
    ffmpeg,
    framing,
    headline,
    hooks,
    names,
    parts,
    review,
    shazam,
    silence,
    slots,
    songfacts,
    songs,
    subtitles,
    trim,
)
from agentic_editor.agent import LANGUAGES
from agentic_editor.analysis import audio as audio_levels
from agentic_editor.analysis import facecam as camera_finder
from agentic_editor.analysis import faces, ocr, onscreen, scenes, subjects, watermarks
from agentic_editor.analysis.watermarks import Watermark
from agentic_editor.analyze import (
    Analysis,
    analyze,
    cached,
    file_hash,
    transcript_file,
    with_silences,
)
from agentic_editor.backends import Backends
from agentic_editor.clipper import hunt as kick_hunt
from agentic_editor.cuts import clean_edl
from agentic_editor.edl import EDL, Clip, Cue, Shot, Sung
from agentic_editor.heuristic import plan_by_energy
from agentic_editor.llm import LLMError, OllamaClient
from agentic_editor.planner import overlap, pick_emphasis, plan_variants, plan_whole
from agentic_editor.presets import Preset, Track
from agentic_editor.render import audio, compose
from agentic_editor.render import facecam as panels
from agentic_editor.render import parts as part_render
from agentic_editor.render.audio import measure_loudness
from agentic_editor.render.video import crop_size
from agentic_editor.router import ModelRouter
from agentic_editor.settings import Settings, get_settings
from agentic_editor.transcript import Transcript

log = logging.getLogger(__name__)

Progress = Callable[[str, str], None]
MAX_FIXES = 2
# Without the vision model to tell, only a box this share of the frame can be an overlay.
# A watermark (a handle, an app or channel logo) is small: no box bigger than this is ever
# blurred, whatever the vision model says, so a blur never covers a piece of the scene.
BLUR_AREA = 0.03  # of the frame
BLUR_HEIGHT = 0.10
BLUR_WIDTH = 0.5
# A channel's badge in a corner of the frame can be taller (Saphia Drama's: 15% of the
# height); still no bigger than BLUR_AREA. Parts allow it (part_marks).
CORNER_HEIGHT = 0.2
CORNER = 0.02  # of the frame's width or height from its edge, for a mark in a corner
UPLOAD_PREFIX = "upload:"


@dataclass
class Output:
    preset: str
    path: Path
    edl: EDL
    planner: str
    thumbnail: Path | None = None
    renders: int = 1
    issues: list[str] = field(default_factory=list)
    confidence: float = 1.0
    doubts: list[str] = field(default_factory=list)
    # (song, artist) for a preset that names them, so its post caption is about that song.
    song: tuple[str, str] | None = None
    # The post caption, for a preset that sets it itself (a part's "Part 2"): ready at once.
    caption: str = ""


@dataclass
class Result:
    title: str
    outputs: list[Output]
    # One line per preset or version that couldn't be made; the others still are.
    failures: list[str] = field(default_factory=list)


def is_url(value: str) -> bool:
    return value.startswith(("http://", "https://"))


def resolve_source(value: str, settings: Settings) -> download.Source:
    if is_url(value):
        return download.fetch(value, settings.media_dir / "sources")
    if value.startswith(UPLOAD_PREFIX):
        return download.local(settings.media_dir / "uploads" / value.removeprefix(UPLOAD_PREFIX))
    if value.startswith(kick_hunt.SOURCE):
        return kick_hunt.saved_source(value, settings)
    return download.local(Path(value).expanduser())


def plan(
    llm: OllamaClient,
    analysis: Analysis,
    preset: Preset,
    notes: str | None,
    start_at: str | None = None,
) -> list[tuple[EDL, str]]:
    """Plan each version with the LLM, falling back to the energy heuristic if it can't
    deliver; then trim each one to the preset and choose its opening inside what it keeps.
    A version that trims down onto one already made is left out. A preset that doesn't
    trim (the person chose to keep the whole video) gets one plan of all of it, and so does
    a video too short to cut (trim.too_short), unless it was asked to start at some line."""
    if not preset.trim or (start_at is None and trim.too_short(analysis, preset)):
        return [whole_plan(llm, analysis, preset, notes)]
    try:
        edls = plan_variants(llm, analysis, preset, notes, preset.hook.variants, start_at)
        planner = llm.model
    except (LLMError, httpx.HTTPError) as exc:
        log.warning("%s: LLM planning failed (%s), using the energy heuristic", preset.name, exc)
        edls, planner = [plan_by_energy(analysis, preset)], "heuristic"
    planned: list[tuple[EDL, str]] = []
    for edl in edls:
        edl = clean_edl(edl, analysis.transcript.words, analysis.silences)
        edl = trim.apply(edl, analysis, preset)
        edl = hooks.sharpen(llm, edl, analysis, preset, notes)
        span = (edl.clips[0].start, edl.clips[0].end)
        if any(overlap(span, (e.clips[0].start, e.clips[0].end)) > 0.5 for e, _ in planned):
            log.info("%s: a version trimmed down onto one already planned; left out", preset.name)
            continue
        if preset.zoom_punch_ins and planner != "heuristic":
            try:
                edl = edl.model_copy(update={"zooms": pick_emphasis(llm, edl, analysis)})
            except LLMError as exc:
                edl = edl.noted(f"no punch-in zooms ({exc})")
        planned.append((edl.model_copy(update={"variant": len(planned)}), planner))
    return planned


def whole_plan(
    llm: OllamaClient, analysis: Analysis, preset: Preset, notes: str | None
) -> tuple[EDL, str]:
    """All of the video, start to end, with the model's hook and title (none when it can't
    give them): not cut to the preset's length, its opening not moved."""
    clip = Clip(start=0.0, end=max(analysis.duration, 0.1), reason="the whole video, not trimmed")
    try:
        edl, planner = plan_whole(llm, analysis, preset, notes), llm.model
    except (LLMError, httpx.HTTPError) as exc:
        log.warning("%s: no hook or title for the whole video (%s)", preset.name, exc)
        edl, planner = EDL(clips=[clip], crop_mode=preset.framing.mode), "heuristic"
    edl = edl.model_copy(update={"clips": [clip]}).noted("kept the whole video: not trimmed")
    if preset.zoom_punch_ins and planner != "heuristic":
        try:
            edl = edl.model_copy(update={"zooms": pick_emphasis(llm, edl, analysis)})
        except LLMError as exc:
            edl = edl.noted(f"no punch-in zooms ({exc})")
    return edl, planner


def needs_faces(edl: EDL, preset: Preset, analysis: Analysis) -> bool:
    """Whether making this plan looks for faces: to frame it, or to keep captions off them."""
    if edl.crop_mode == "smart" or (preset.captions.enabled and preset.captions.avoid_faces):
        return True
    source = (analysis.width, analysis.height)
    return edl.crop_mode == "face" and crop_size(source, preset.size)[0] < source[0]


def face_commands(
    edl: EDL,
    preset: Preset,
    analysis: Analysis,
    video: Path,
    settings: Settings,
    work_dir: Path,
    detections: dict[tuple[float, float], list[faces.Sample]],
) -> dict[int, Path]:
    source = (analysis.width, analysis.height)
    crop_width = crop_size(source, preset.size)[0]
    if edl.crop_mode != "face" or crop_width >= source[0]:
        return {}
    commands = {}
    for i, clip in enumerate(edl.clips):
        key = (clip.start, clip.end)
        if key not in detections:
            detections[key] = faces.detect(video, clip.start, clip.end, settings.models_dir)
        path = faces.crop_path(detections[key], preset.framing.smoothing, source[0], crop_width)
        commands[i] = faces.write_commands(path, f"crop@c{i}", work_dir / f"crop-{i}.cmd")
    return commands


def subject_samples(
    vision: OllamaClient | None,
    video: Path,
    times: list[float],
    analysis: Analysis,
    settings: Settings,
    work_dir: Path,
) -> list[tuple[float, list[subjects.Subject]]]:
    """Subjects at each time, cached so a re-render doesn't ask again: heads, instruments
    and the rest from the vision model, on-screen text from OCR (the vision model's own text
    boxes only where OCR can't run here)."""
    if not times:
        return []
    found: dict[float, list[subjects.Subject]] = {t: [] for t in times}
    if vision is not None:
        cache = work_dir / f"subjects-{vision.model.replace(':', '_').replace('/', '_')}.json"
        known = json.loads(cache.read_text()) if cache.exists() else {}
        missing = [t for t in looked_at(times) if f"{t:.3f}" not in known]
        if missing:
            size = (analysis.width, analysis.height)
            asked = subjects.find(
                vision, video, missing, size, settings.ffmpeg_bin, work_dir / "views"
            )
            for t, items in zip(missing, asked, strict=True):
                if items is not None:  # a failed answer is asked again next time
                    known[f"{t:.3f}"] = [s.model_dump() for s in items]
            cache.write_text(json.dumps(known))
        found = {
            t: [subjects.Subject.model_validate(s) for s in known.get(f"{t:.3f}", [])]
            for t in times
        }
    texts = text_lines(video, times, analysis, settings, work_dir)
    if texts is not None:
        found = {t: [s for s in found[t] if s.kind != "text"] + texts[t] for t in times}
    return [(t, found[t]) for t in times]


def looked_at(times: list[float]) -> list[float]:
    """The times the vision model looks at: all of them up to MAX_LOOKS, else that many
    spread evenly over them. A video cut every second (a concert) had 56 shots, 14 calls
    of up to a minute each; the faces (face detector) and text (OCR) of the others are
    still found."""
    if len(times) <= MAX_LOOKS:
        return list(times)
    step = (len(times) - 1) / (MAX_LOOKS - 1)
    return [times[round(i * step)] for i in range(MAX_LOOKS)]


MAX_LOOKS = 24
OCR_VERSION = 2
TEXT_EVERY = 2.0  # seconds between OCR looks for the picture band's edge text


def text_lines(
    video: Path, times: list[float], analysis: Analysis, settings: Settings, work_dir: Path
) -> dict[float, list[subjects.Subject]] | None:
    """The text OCR reads at each time, as subjects in source pixels, cached; None where
    OCR can't run (not installed, its models can't be fetched)."""
    if not ocr.available():
        return None
    cache = work_dir / f"texts-ocr-v{OCR_VERSION}.json"
    known = json.loads(cache.read_text()) if cache.exists() else {}
    missing = [t for t in times if f"{t:.3f}" not in known]
    if missing:
        views = work_dir / "views-ocr"
        views.mkdir(parents=True, exist_ok=True)
        try:
            for t in missing:
                frame = subjects.grab(video, t, views / f"{t:.3f}.jpg", settings.ffmpeg_bin)
                with Image.open(frame) as picture:
                    scale = analysis.width / picture.width
                    lines = ocr.read(picture, settings.models_dir, whole_frame=True)
                known[f"{t:.3f}"] = [
                    subjects.Subject(
                        kind="text",
                        label=line.text[:80],
                        x0=round(line.x0 * scale),
                        y0=round(line.y0 * scale),
                        x1=round(line.x1 * scale),
                        y1=round(line.y1 * scale),
                        keep=True,
                    ).model_dump()
                    for line in lines
                ]
        except Exception as exc:  # OCR is an improvement, never a reason to fail a job
            log.warning("no OCR here (%s); the vision model's text boxes are used", exc)
            return None
        finally:
            cache.write_text(json.dumps(known))
    return {
        t: [subjects.Subject.model_validate(s) for s in known.get(f"{t:.3f}", [])] for t in times
    }


def translated(
    llm: OllamaClient, edl: EDL, analysis: Analysis, preset: Preset, notes: str | None
) -> EDL:
    """Captions in another language, made while the planning model is loaded."""
    style = preset.captions
    if not (style.enabled and style.mode == "translated"):
        return edl
    if not style.language:
        note = "translated captions asked for without a language; showing the speech"
        return edl.model_copy(update={"decisions": [*edl.decisions, note]})
    words = compose.timeline_words(edl, analysis)
    update: dict = {}
    failed = False
    try:
        if analysis.audio_source == "vocals":
            # Sung lines are translated line by line, so the song keeps its lines.
            lines = subtitles.lyric_cues(words, subtitles.TRANSLATE_WORDS)
            update["cues"] = subtitles.translate(llm, lines, style.language, notes)
        else:
            update["cues"] = subtitles.translate_speech(llm, words, style.language, notes)
        note = f"captions translated into {style.language} ({len(update['cues'])} lines)"
    except (LLMError, httpx.HTTPError) as exc:
        note, failed = f"translation failed ({exc}); showing the speech", True
    # The on-screen hook and title follow the captions into the same language.
    overlays = {k: v for k, v in (("hook", edl.hook), ("title", edl.title)) if v}
    if overlays:
        wrapped = [Cue(start=0, end=1, text=v) for v in overlays.values()]
        try:
            done = subtitles.translate(llm, wrapped, style.language, notes)
            update |= {k: c.text for k, c in zip(overlays, done, strict=True)}
        except (LLMError, httpx.HTTPError):
            note, failed = note + "; hook and title left untranslated", True
    return edl.model_copy(update=update).noted(note, doubt=failed)


def line_language(preset: Preset) -> str | None:
    """The language the one-liner is written in, by name: its own, else the captions' when
    they are translated, else None (the model's choice)."""
    language = preset.one_liner.language or (
        preset.captions.language if preset.captions.mode == "translated" else None
    )
    if not language or not language.strip():
        return None
    return LANGUAGES.get(language.strip().lower(), language.strip())


def written_text(
    vision: OllamaClient | None,
    edl: EDL,
    analysis: Analysis,
    preset: Preset,
    video: Path,
    settings: Settings,
    work_dir: Path,
    notes: str | None,
) -> EDL:
    """Captions and the one-line overlay the vision model writes from the picture."""
    want_cues = preset.captions.enabled and preset.captions.mode == "visual" and not edl.cues
    want_line = preset.one_liner.enabled and not edl.one_liner
    if not (want_cues or want_line):
        return edl
    if vision is None:
        return edl.noted("no vision model to write captions or the one-liner", doubt=True)
    clip = edl.clips[0]
    frames_dir = work_dir / "written"
    frames_dir.mkdir(parents=True, exist_ok=True)

    def times(count: int) -> list[float]:
        return [clip.start + clip.duration * (i + 0.5) / count for i in range(count)]

    def frames(count: int, name: str) -> list[Path]:
        return [
            subjects.grab(video, t, frames_dir / f"{name}-{i}.jpg", settings.ffmpeg_bin)
            for i, t in enumerate(times(count))
        ]

    # What is said gives the model the subject; frames alone only show a person talking.
    said = " ".join(w.text for w in analysis.transcript.between(clip.start, clip.end))
    context = " ".join(said.split()[:120])
    update: dict = {}
    decisions, doubts = list(edl.decisions), list(edl.doubts)
    if want_cues:
        count = min(8, max(1, round(clip.duration / subtitles.VISUAL_EVERY)))
        try:
            update["cues"] = subtitles.visual_cues(
                vision, frames(count, "caption"), clip.duration, context, notes
            )
            decisions.append(f"wrote {len(update['cues'])} caption(s) from the picture")
        except LLMError as exc:
            doubts.append(f"captions from the picture failed ({exc}); showing the speech")
            decisions.append(doubts[-1])
    if want_line:
        line = preset.one_liner
        try:
            language = line_language(preset)
            update["one_liner"] = subtitles.one_line(
                vision, frames(4, "line"), line.max_words, line.hint, context, notes, language,
                shown=shown_text(video, times(4), analysis, settings, work_dir),
            )  # fmt: skip
            decisions.append(f'one-liner: "{update["one_liner"]}"')
        except LLMError as exc:
            doubts.append(f"one-liner failed ({exc})")
            decisions.append(doubts[-1])
    return edl.model_copy(update={**update, "decisions": decisions, "doubts": doubts})


def shown_text(
    video: Path, times: list[float], analysis: Analysis, settings: Settings, work_dir: Path
) -> list[str]:
    """The text written on the video at these times, as OCR reads it: each look's lines top
    to bottom, as one text, once each. Empty where OCR can't run."""
    found = text_lines(video, times, analysis, settings, work_dir) or {}
    texts: list[str] = []
    for t in times:
        lines = sorted(found.get(t, []), key=lambda s: (s.y0, s.x0))
        text = " ".join(s.label for s in lines).strip()
        if text and text not in texts:
            texts.append(text)
    return texts


def without_text(items: list[subjects.Subject]) -> list[subjects.Subject]:
    """Must-keep items but text: for footage whose point is the action (keep_action), text
    burned into it is another page's caption or name, better cropped away than kept."""
    return [s for s in items if s.kind != "text"]


def drops_text(preset: Preset) -> bool:
    """Whether smart framing leaves text out of what must stay in view: footage whose
    point is the action, or a preset that crops a video's own text away."""
    return preset.framing.keep_action or preset.framing.only_with_text


# A video's own text, for only_with_text: a line of at least two words this wide (of the
# picture), seen at two looks or more (one, when there is only one), and not a watermark
# (those get blurred). A sign or a username in a corner is not the video's text.
OWN_TEXT_WIDTH = 0.15
OWN_TEXT_PAD = 0.01  # of the picture's height, around each line
OWN_TEXT_LEAST = 0.4  # the share of the picture's rows the crop must keep, or none is cut
# Text is cropped away only along the picture's top or bottom, within this share of its
# height: text across the middle (sung lyrics over a face) would take the subject with it.
OWN_TEXT_EDGE = 0.35


def own_text(
    times: list[float],
    found: dict[float, list[subjects.Subject]],
    size: tuple[int, int],
    marks: list[Watermark],
) -> list[tuple[int, int]]:
    """The rows of the frame that hold the video's own text, merged, from what was read at
    `times`; empty when it has none."""

    def counts(s: subjects.Subject) -> bool:
        words = s.label.split()
        if len(words) < 2 or sum(c.isalpha() for c in s.label) < 6:
            return False
        if s.x1 - s.x0 < OWN_TEXT_WIDTH * size[0]:
            return False
        middle = ((s.x0 + s.x1) / 2, (s.y0 + s.y1) / 2)
        return not any(
            m.x <= middle[0] <= m.x + m.width and m.y <= middle[1] <= m.y + m.height for m in marks
        )

    seen = [[s for s in found.get(t, []) if s.kind == "text" and counts(s)] for t in times]
    looks = sum(bool(lines) for lines in seen)
    if looks == 0 or (looks < 2 and len(times) > 1):
        return []
    pad = OWN_TEXT_PAD * size[1]
    rows = sorted((max(0, s.y0 - pad), min(size[1], s.y1 + pad)) for lines in seen for s in lines)
    merged: list[list[float]] = []
    for top, bottom in rows:
        if merged and top <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], bottom)
        else:
            merged.append([top, bottom])
    return [(round(a), round(b)) for a, b in merged]


def clear_band(
    content: tuple[int, int, int, int], rows: list[tuple[int, int]]
) -> tuple[int, int, int, int] | None:
    """The tallest stretch of the picture's rows without text, at its full width, or None
    when text crosses its middle or leaves too little of it (OWN_TEXT_EDGE, _LEAST)."""
    x, y, width, height = content
    edges, top = [], y
    for a, b in rows:
        if b <= y or a >= y + height:
            continue
        if b > y + OWN_TEXT_EDGE * height and a < y + (1 - OWN_TEXT_EDGE) * height:
            return None
        if a > top:
            edges.append((top, a))
        top = max(top, b)
    if top < y + height:
        edges.append((top, y + height))
    if not edges:
        return None
    a, b = max(edges, key=lambda e: e[1] - e[0])
    a, b = (a + 1) // 2 * 2, b // 2 * 2
    if b - a < OWN_TEXT_LEAST * height:
        return None
    return x, a, width, b - a


def crop_or_whole(
    edl: EDL,
    preset: Preset,
    analysis: Analysis,
    video: Path,
    settings: Settings,
    work_dir: Path,
    vision: OllamaClient | None,
) -> EDL:
    """For only_with_text: a video with text of its own keeps smart framing, inside the
    rows its text leaves; one without is shown whole (mode none)."""
    if edl.crop_mode != "smart" or not preset.framing.only_with_text:
        return edl
    clip = edl.clips[0]
    size = (analysis.width, analysis.height)
    times = framing.view_times(clip, analysis.scenes, every=TEXT_EVERY)
    found = text_lines(video, times, analysis, settings, work_dir)
    if found is None:
        if vision is None:
            return edl.noted("couldn't look for the video's own text (no OCR, no vision model)")
        found = dict(subject_samples(vision, video, times, analysis, settings, work_dir))
    rows = own_text(times, found, size, analysis.watermarks)
    if not rows:
        return edl.model_copy(
            update={
                "crop_mode": "none",
                "picture": None,
                "shots": [],
                "decisions": [*edl.decisions, "no text of its own on the video: shown whole"],
            }
        )
    content = edl.picture or compose.picture_area(video, clip.start, clip.end, size)
    seen = ", ".join(f"{a}-{b}" for a, b in rows)
    band = clear_band(content, rows)
    if band is None:
        note = (
            f"text on the video (rows {seen}) crosses the middle of the picture or covers too "
            "much of it to crop away; framed smartly on the whole picture"
        )
        return edl.model_copy(update={"picture": content, "decisions": [*edl.decisions, note]})
    note = (
        f"text on the video (rows {seen}): cropped away, framed smartly inside rows "
        f"{band[1]}-{band[1] + band[3]}"
    )
    return edl.model_copy(update={"picture": band, "decisions": [*edl.decisions, note]})


def recheck_framing(
    shots: list[Shot],
    sampled: list[float],
    seen: list[framing.View],
    face_samples: list[faces.Sample],
    content: tuple[int, int, int, int],
    width: int,
    preset: Preset,
    analysis: Analysis,
    video: Path,
    settings: Settings,
    work_dir: Path,
    vision: OllamaClient | None,
) -> tuple[list[Shot], list[str]]:
    """Look again at fresh moments in each cropped shot and widen any whose window would
    cut through something there. Geometry decides, from boxes: small vision models are
    unreliable at judging a crop directly, but good at saying where things are."""
    checks = [(k, t) for k, t in framing.check_times(shots, sampled) if shots[k].width < content[2]]
    if not checks:
        return shots, []
    times = [t for _, t in checks]
    found = dict(subject_samples(vision, video, times, analysis, settings, work_dir))
    needed: dict[int, framing.Span] = {}
    for k, t in checks:
        shot = shots[k]
        x = shot.x
        if shot.follow:
            path = framing.follow_path(
                shot, seen, face_samples, content, analysis.width, preset.framing.smoothing
            )
            x = min(path, key=lambda p: abs(p[0] - (t - shot.start)))[1]
        items = without_text(found[t]) if drops_text(preset) else found[t]
        spans = framing.keep_spans(items, face_samples, t, analysis.width)
        cut = framing.crossing(spans, x, shot.width)
        if cut:
            needed[k] = framing.union([*cut, *([needed[k]] if k in needed else [])])
    if not needed:
        return shots, [f"re-checked {len(checks)} moment(s); nothing at the edges"]
    updated = list(shots)
    for k, span in needed.items():
        updated[k] = framing.widen_to(updated[k], span, content, width)
    widened = ", ".join(f"{shots[k].start:.1f}-{shots[k].end:.1f}s" for k in sorted(needed))
    note = f"re-checked {len(checks)} moment(s); widened {widened} where an edge cut something"
    shared = not preset.framing.keep_action
    return framing.harmonize(updated, width, content, shared), [note]


def centred(edl: EDL, preset: Preset, analysis: Analysis, settings: Settings) -> tuple[Preset, EDL]:
    """The preset laid out so this video's picture, as band framing shows it (its tallest
    window, else the whole picture), sits in the middle of the frame (framing
    picture_center), the text that follows it going along. The band keeps its size, so
    the windows still fit it."""
    if not compose.text_sides(preset) and preset.framing.picture_rows is None:
        # Nothing above or below it: shown whole, the picture is in the middle already.
        return preset, edl
    _, _, width, height = edl.picture or (0, 0, analysis.width, analysis.height)
    tallest = max((s.height or height for s in edl.shots), default=height)
    face = compose.text_face(settings, compose.text_language(preset, analysis))
    target, dy = compose.centered(preset, (width, tallest), face)
    if not dy:
        return target, edl.noted("the video is already in the middle of the frame")
    way = "up" if dy < 0 else "down"
    return target, edl.noted(f"moved the video {abs(dy)} px {way} to the middle of the frame")


def band_framing(
    edl: EDL,
    preset: Preset,
    analysis: Analysis,
    video: Path,
    settings: Settings,
    work_dir: Path,
    detections: dict[tuple[float, float], list[faces.Sample]],
    vision: OllamaClient | None,
) -> EDL:
    """Cut a picture shown whole to fit the band between the preset's text (its text
    blocks, a whole-reel one-liner, or its picture_rows), at the frame's full width: top
    and bottom go, around the faces, and with them any text the picture brings along its
    edges. The preview lays it out the same way."""
    line = preset.one_liner
    whole_reel_line = line.enabled and line.duration is None
    if not preset.text_blocks and preset.framing.picture_rows is None and not whole_reel_line:
        return edl.model_copy(update={"shots": []})
    face = compose.text_face(settings, compose.text_language(preset, analysis))
    band = compose.picture_band(preset, face)
    if band is None:
        return edl.model_copy(update={"shots": []})
    clip = edl.clips[0]
    key = (clip.start, clip.end)
    size = (analysis.width, analysis.height)
    picture = (0, 0, *size)
    if preset.framing.crop_black_bars or preset.framing.auto_background:
        picture = compose.picture_area(video, clip.start, clip.end, size)
    if key not in detections:
        detections[key] = faces.detect(video, clip.start, clip.end, settings.models_dir)
    face_samples = [(clip.start + t, found) for t, found in detections[key]]
    # Once a shot is enough: the face detector follows the faces through it, and the window
    # only moves at a shot's start.
    times = framing.view_times(clip, analysis.scenes, every=None)
    samples = subject_samples(vision, video, times, analysis, settings, work_dir)
    marks = [(m.y, m.y + m.height) for m in analysis.watermarks]
    # Burnt-in lyrics come and go line by line, so one look a shot misses them: OCR (cheap,
    # off the GPU) looks every few seconds, and a line along an edge at any moment goes.
    every = framing.view_times(clip, analysis.scenes, every=TEXT_EVERY)
    if (texts := text_lines(video, every, analysis, settings, work_dir)) is not None:
        marks += [(s.y0, s.y1) for items in texts.values() for s in items]
    if not preset.watermarks.cut_text or compose.plain_page(video, clip.start, clip.end, size):
        # The video's own text stays in view: nothing is cut for it.
        samples = [(t, [s for s in items if s.kind != "text"]) for t, items in samples]
        marks = []
    rows = compose.band_rows(preset, band, picture[2])
    moving = compose.moving_part(video, clip.start, clip.end, size, picture)
    shots = framing.band_shots(
        clip, analysis.scenes, samples, face_samples, picture, rows, analysis.height, marks,
        moving,
    )  # fmt: skip
    cut = sorted({s.height for s in shots if s.height and s.height < picture[3]})
    note = (
        f"cut the picture's top and bottom to {', '.join(map(str, cut))} of its "
        f"{picture[3]} rows, at its full width, to fit between the text"
        if cut
        else "the whole picture fits between the text"
    )
    if moving is not None:
        note += (
            f"; framed on the moving part, rows {moving.top}-{moving.bottom}, not the still image"
        )
    decisions = [
        d
        for d in edl.decisions
        if not d.startswith(("cut the picture's", "the whole picture fits"))
    ]
    return edl.model_copy(
        update={"shots": shots, "picture": picture, "decisions": [*decisions, note]}
    )


def smart_framing(
    edl: EDL,
    preset: Preset,
    analysis: Analysis,
    video: Path,
    settings: Settings,
    work_dir: Path,
    detections: dict[tuple[float, float], list[faces.Sample]],
    vision: OllamaClient | None,
) -> tuple[EDL, dict[int, Path]]:
    """Frame each shot so nothing that matters is cut, and write the follow paths."""
    clip = edl.clips[0]
    key = (clip.start, clip.end)
    if key not in detections:
        detections[key] = faces.detect(video, clip.start, clip.end, settings.models_dir)
    face_samples = [(clip.start + t, found) for t, found in detections[key]]
    content = edl.picture or compose.picture_area(
        video, clip.start, clip.end, (analysis.width, analysis.height)
    )
    width = framing.crop_width(content, preset.size)
    times = framing.view_times(clip, analysis.scenes)
    samples = subject_samples(vision, video, times, analysis, settings, work_dir)
    if preset.framing.only_with_text:
        samples = [(t, without_text(items)) for t, items in samples]
    if preset.framing.keep_action:
        size = (analysis.width, analysis.height)
        actions = compose.action_subjects(video, clip.start, clip.end, analysis.scenes, size,
                                          content)  # fmt: skip
        samples = [
            (t, [*without_text(items), *(box for a, b, box in actions if a <= t < b)])
            for t, items in samples
        ]
    seen = framing.views(samples, face_samples, content, analysis.width)
    if not edl.shots:
        # Cropped top and bottom: a still image above or below the clip counts less.
        tall = width >= content[2] and framing.crop_height(content, preset.size) < content[3]
        size = (analysis.width, analysis.height)
        moving = compose.moving_part(video, clip.start, clip.end, size, content) if tall else None
        shots = framing.frame_shots(
            clip, analysis.scenes, samples, face_samples, content, analysis.width, preset.size,
            analysis.height, moving, shared=not preset.framing.keep_action,
        )  # fmt: skip
        shots, recheck = recheck_framing(
            shots, times, seen, face_samples, content, width, preset, analysis, video,
            settings, work_dir, vision,
        )  # fmt: skip
        decisions = [*edl.decisions, framing.summary(shots, width), *recheck]
        edl = edl.model_copy(update={"shots": shots, "picture": content, "decisions": decisions})
    commands = {}
    for k, shot in enumerate(edl.shots):
        if shot.follow:
            path = framing.follow_path(
                shot, seen, face_samples, content, analysis.width, preset.framing.smoothing
            )
            commands[k] = faces.write_commands(path, f"crop@s{k}", work_dir / f"shot-{k}.cmd")
    return edl, commands


def onscreen_text(
    edl: EDL,
    preset: Preset,
    analysis: Analysis,
    video: Path,
    settings: Settings,
    work_dir: Path,
    vision: OllamaClient | None,
    tracked: dict[tuple[float, float], list[tuple[float, list[onscreen.Box]]]],
) -> list[tuple[float, list[onscreen.Box]]]:
    """When the picture's own text (a name banner, a title) is on screen during the reel,
    so captions and banners can keep off it."""
    overlays = preset.captions.enabled or edl.one_liner or (preset.hook.overlay and edl.hook)
    if vision is None or not (overlays or preset.title_overlay.enabled):
        return []
    clip = edl.clips[0]
    key = (clip.start, clip.end)
    if key not in tracked:
        times = framing.view_times(clip, analysis.scenes)
        found = [
            (t, (s.x0, s.y0, s.x1, s.y1))
            # Only its text is wanted, which OCR reads when it can: no vision calls then.
            for t, items in subject_samples(
                None if ocr.available() else vision, video, times, analysis, settings, work_dir
            )
            for s in items
            if s.kind == "text"
        ]
        tracked[key] = []
        if found:
            stamps, frames = onscreen.grab(video, clip.start, clip.end, settings.ffmpeg_bin)
            tracked[key] = onscreen.track(stamps, frames, found, analysis.width)
    return tracked[key]


def moved(edl: EDL, old: Clip) -> EDL:
    """The plan after its clip moved from `old`: the shots and the picture area are worked
    out again for the new stretch, and the models' captions, timed on the reel, shift with
    its start and drop what fell outside."""
    clip = edl.clips[0]
    shift = clip.start - old.start

    def shifted(cue: Cue) -> Cue:
        words = [
            w.model_copy(update={"start": w.start - shift, "end": w.end - shift}) for w in cue.words
        ]
        return cue.model_copy(
            update={
                "start": round(max(0.0, cue.start - shift), 3),
                "end": round(min(clip.duration, cue.end - shift), 3),
                "words": [w for w in words if w.end > 0 and w.start < clip.duration],
            }
        )

    cues = [shifted(c) for c in edl.cues if c.end - shift > 0 and c.start - shift < clip.duration]
    return edl.model_copy(update={"shots": [], "picture": None, "cues": cues})


def fix(
    issues: list[review.Issue], edl: EDL, preset: Preset, analysis: Analysis, loudness_goal: float
) -> tuple[EDL, Preset, bool]:
    """Deterministic fixes for review issues. Returns the new plan and whether it changed."""
    changed = False
    for issue in issues:
        if issue.kind == "duration":
            trimmed = trim.apply(edl, analysis, preset)
            if trimmed.clips != edl.clips:
                edl, changed = moved(trimmed, edl.clips[0]), True
        elif issue.kind == "loudness" and issue.measured is not None:
            # Aim off-target by the error just measured, which covers what the final
            # encode shifts.
            corrected = preset.audio.loudness_lufs + loudness_goal - issue.measured
            audio = preset.audio.model_copy(update={"loudness_lufs": corrected})
            preset, changed = preset.model_copy(update={"audio": audio}), True
        elif issue.kind == "framing":
            if edl.crop_mode == "center":
                edl = edl.model_copy(update={"crop_mode": "face"})
            elif edl.crop_mode == "face" and preset.framing.smoothing > 0.5:
                framing = preset.framing.model_copy(update={"smoothing": 0.5})
                preset = preset.model_copy(update={"framing": framing})
            else:
                edl = edl.model_copy(update={"crop_mode": "none"})
            changed = True
    return edl, preset, changed


def remux_audio(edl: EDL, preset: Preset, analysis: Analysis, dest: Path, work_dir: Path) -> None:
    """Lay a new soundtrack under a reel already rendered, copying its picture as it is: a
    new loudness target needs no new encode of the video."""
    music = compose.asset_path(preset.music.file) if preset.music.file else None
    if preset.split.enabled:  # the same moment the picture changes panels
        _, track = compose.split_soundtrack(edl, preset, analysis, work_dir)
    else:
        track = audio.render_soundtrack(edl, preset, analysis.audio_path, music, work_dir)
    remuxed = dest.with_name(f".{dest.stem}.remux{dest.suffix}")
    ffmpeg.run([
        "-y", "-i", str(dest), "-i", str(track), "-map", "0:v", "-map", "1:a",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "256k", "-ar", str(audio.SAMPLE_RATE),
        "-movflags", "+faststart", str(remuxed),
    ])  # fmt: skip
    remuxed.replace(dest)


def facecam_cuts(
    edl: EDL, preset: Preset, analysis: Analysis, video: Path, settings: Settings
) -> EDL:
    """Streamer clips (presets.Facecam): the camera and the game cut into their panels,
    from the camera found in the picture or the box the preset sets. Without a camera box
    (a picture that is all camera, or none found) the EDL is left to follow the face across
    the whole frame, as the preset's framing says."""
    if not preset.facecam.enabled or edl.facecam is not None:
        return edl
    clip = edl.clips[0]
    source = (analysis.width, analysis.height)
    try:
        camera = camera_finder.in_stream(
            video, clip.start, clip.end, source, settings.models_dir, settings.ffmpeg_bin,
            kick_hunt.fellow_moments(video),
        )  # fmt: skip
    except Exception as exc:  # the face follow still makes a reel
        log.warning("facecam: looking for the camera failed: %s", exc)
        camera = None
    if preset.facecam.box is not None:
        left, top, wide, tall = preset.facecam.box
        box = (round(left * source[0]), round(top * source[1]), round(wide * source[0]),
               round(tall * source[1]))  # fmt: skip
        face = camera.face if camera and camera_finder.inside(camera.face, box) else None
        camera = camera_finder.Camera(face, box, 1.0)
    if camera is None:
        return edl.noted(
            "Facecam: no camera box found round a streamer's face (no camera in the "
            "picture, or a stream all camera with the face small), so the face is followed "
            "across the whole frame",
            doubt=True,
        )
    if camera.full:
        return edl.noted(
            "Facecam: the picture is all camera, so the streamer's face is followed across "
            "the whole frame"
        )
    cuts = panels.layout(camera, source, preset)
    x, y, w, h = camera.box
    whole = " (shown whole: its shape is far from the panel's)" if cuts.fit else ""
    return edl.model_copy(update={"facecam": cuts}).noted(
        f"Facecam: the camera is the {w}x{h} box at {x},{y} of the picture{whole}"
    )


def produce(
    edl: EDL,
    preset: Preset,
    analysis: Analysis,
    video: Path,
    dest: Path,
    work_dir: Path,
    settings: Settings,
    backends: Backends,
    vision: OllamaClient | None,
    progress: Progress,
    detections: dict[tuple[float, float], list[faces.Sample]] | None = None,
) -> tuple[EDL, int, list[review.Issue]]:
    """Render, review, fix and re-render up to MAX_FIXES times. `detections` are the faces
    already found, by clip."""
    work_dir.mkdir(parents=True, exist_ok=True)
    detections = {} if detections is None else detections
    tracked: dict[tuple[float, float], list[tuple[float, list[onscreen.Box]]]] = {}
    target = preset
    renders = 1
    remux = False
    edl = crop_or_whole(edl, preset, analysis, video, settings, work_dir, vision)
    edl = facecam_cuts(edl, preset, analysis, video, settings)
    centre = edl.crop_mode == "none" and preset.framing.picture_center and not edl.facecam
    while True:
        if not remux:
            if edl.facecam is not None:
                commands = {}  # the panels are cut as the facecam layout says
            elif edl.crop_mode == "smart":
                edl, commands = smart_framing(
                    edl, target, analysis, video, settings, work_dir, detections, vision
                )
            elif edl.crop_mode == "none":
                edl = band_framing(
                    edl, target, analysis, video, settings, work_dir, detections, vision
                )
                if centre:
                    # Once band framing has cut the picture to what is shown: that's centred.
                    target, edl = centred(edl, target, analysis, settings)
                    centre = False
                commands = {}
            else:
                commands = face_commands(
                    edl, target, analysis, video, settings, work_dir, detections
                )
            clip = edl.clips[0]
            key = (clip.start, clip.end)
            avoid = target.captions.enabled and target.captions.avoid_faces
            if avoid and edl.facecam is None and key not in detections:
                detections[key] = faces.detect(video, clip.start, clip.end, settings.models_dir)
            face_samples = [(clip.start + t, found) for t, found in detections.get(key, [])]
            texts = (
                []  # text over a game and a camera: the face is what to keep off
                if edl.facecam is not None
                else onscreen_text(
                    edl, target, analysis, video, settings, work_dir, vision, tracked
                )
            )
        with slots.encoding(vision, progress=progress):
            if remux:
                remux_audio(edl, target, analysis, dest, work_dir)
            else:
                compose.render(
                    edl, target, analysis, video, dest, work_dir, settings, backends, commands,
                    face_samples, texts,
                )  # fmt: skip
            # Measured while another job may have the GPU: these only need the CPU.
            info, loudness = ffmpeg.probe(dest), measure_loudness(dest)
        progress("review", f"checking {preset.name}")
        # Caption timing is checked against the spoken words, so only for captions of them.
        spoken = target.captions.enabled and target.captions.mode in ("speech", "lyrics")
        captions = work_dir / "captions.ass" if spoken else None
        issues = review.review(
            dest,
            edl,
            preset,
            analysis.duration,
            captions,
            compose.timeline_words(edl, analysis),
            vision,
            work_dir,
            info=info,
            loudness=loudness,
        )
        if not issues or renders > MAX_FIXES:
            return edl, renders, issues
        fixed, retargeted, changed = fix(issues, edl, target, analysis, preset.audio.loudness_lufs)
        if not changed:
            return edl, renders, issues
        # When only the loudness target moved, the picture already rendered stays as it is.
        remux = (
            fixed == edl
            and retargeted.model_copy(update={"audio": target.audio}) == target
            and not (target.intro or target.outro)
        )
        edl, target = fixed, retargeted
        renders += 1
        progress("render", f"re-rendering {preset.name}: {issues[0].detail}")


def run(
    source_ref: str,
    presets: list[Preset],
    settings: Settings,
    backends: Backends,
    notes: str | None = None,
    progress: Progress = lambda stage, message: log.info("%s: %s", stage, message),
    run_id: str | None = None,
) -> Result:
    """Each run's outputs go to a folder of their own, named by `run_id` (a new one when
    not given), so a later run of the same video and preset doesn't replace them."""
    refs = songs.links(source_ref)
    compared = next((p for p in presets if p.songs.enabled), None)
    if compared is not None:
        if len(presets) > 1:
            raise ValueError(f"{compared.label} makes one reel of several songs: run it by itself")
        return in_a_row(refs, compared, settings, backends, notes, progress,
                        run_id or secrets.token_hex(4))  # fmt: skip
    if len(refs) > 1:
        raise ValueError("a job of several videos needs a preset that plays songs one by one")
    progress("download", f"fetching {source_ref}")
    source = resolve_source(source_ref, settings)
    progress("title", source.title)
    work_dir = settings.cache_dir / file_hash(source.path)
    work_dir.mkdir(parents=True, exist_ok=True)
    run_id = run_id or secrets.token_hex(4)
    # Two jobs on one video would write the same cache files.
    with slots.video(work_dir).turn("edit it", progress):
        return edit(source, work_dir, presets, settings, backends, notes, progress, run_id)


def edit(
    source: download.Source,
    work_dir: Path,
    presets: list[Preset],
    settings: Settings,
    backends: Backends,
    notes: str | None,
    progress: Progress,
    run_id: str,
) -> Result:
    """Every preset's version of the video. A preset that only upscales (preset.upscale),
    only downloads (preset.download_only) or cuts it into parts (preset.parts) is made
    from the whole video by itself; the others are edited together (edit_presets), and one
    side failing doesn't lose what the other made."""
    alone = [p for p in presets if p.upscale.enabled or p.download_only or p.parts.enabled]
    if not alone:
        return edit_presets(source, work_dir, presets, settings, backends, notes, progress,
                            run_id)  # fmt: skip
    out_dir = settings.media_dir / "outputs" / work_dir.name / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Output] = []
    failures: list[str] = []
    errors: list[Exception] = []
    only_part, onward, rest_notes = parts_asked(notes)
    for preset in alone:
        try:
            if preset.parts.enabled:
                made = in_parts(source, work_dir, preset, out_dir, settings, backends,
                                rest_notes, only_part, progress, onward)  # fmt: skip
                outputs += made.outputs
                failures += made.failures
                errors += [RuntimeError(f) for f in made.failures]
            elif preset.download_only:
                outputs.append(original(source, preset, out_dir, progress, settings, backends))
            else:
                outputs.append(upscaled(source, preset, out_dir, settings, backends, progress))
        except Exception as exc:
            log.exception("%s failed", preset.name)
            failures.append(f"{preset.name}: {type(exc).__name__}: {exc}")
            errors.append(exc)
    rest = [p for p in presets if p not in alone]
    if any(p.parts.enabled for p in alone):
        notes = rest_notes
    if rest:
        try:
            edited = edit_presets(source, work_dir, rest, settings, backends, notes, progress,
                                  run_id)  # fmt: skip
            outputs += edited.outputs
            failures += edited.failures
        except Exception as exc:
            if not outputs:
                raise
            log.exception("editing failed")
            failures.append(f"{type(exc).__name__}: {exc}")
    else:
        meta = {"title": source.title, "url": source.url, "notes": notes,
                "uploader": source.uploader, "description": source.description}  # fmt: skip
        (out_dir / "source.json").write_text(json.dumps(meta))
    if not outputs:
        if len(errors) == 1:
            raise errors[0]
        raise RuntimeError("; ".join(failures)) from errors[-1]
    return Result(source.title, outputs, failures)


def _codecs(path: Path) -> tuple[str, str]:
    """The video's and the sound's codec names ("" for a stream it hasn't)."""
    out = subprocess.run(
        [get_settings().ffprobe_bin, "-v", "error", "-show_entries",
         "stream=codec_type,codec_name", "-of", "json", str(path)],
        capture_output=True, text=True, errors="replace",
    )  # fmt: skip
    streams = json.loads(out.stdout or "{}").get("streams", [])
    kind = {s.get("codec_type"): s.get("codec_name", "") for s in reversed(streams)}
    return kind.get("video", ""), kind.get("audio", "")


def original(
    source: download.Source,
    preset: Preset,
    out_dir: Path,
    progress: Progress,
    settings: Settings | None = None,
    backends: Backends | None = None,
) -> Output:
    """The video as it came, whole and unedited, as an MP4 any phone plays: its own
    streams when they are H.264 and AAC (copied, nothing lost), else the same picture and
    sound made into those at its own size and frame rate. With preset.retext, its caption
    box is written again in other words (retext.py), the picture encoded once more."""
    dest = out_dir / f"{preset.name}.mp4"
    progress("render", f"keeping the original for {preset.name}")
    video, audio = _codecs(source.path)
    copied = video == "h264" and audio in ("aac", "")
    if copied:
        codec = ["-c", "copy"]
    else:
        codec = ["-c:v", "libx264", "-preset", "medium", "-crf", "17", "-pix_fmt", "yuv420p",
                 "-c:a", "aac", "-b:a", "192k"]  # fmt: skip
    ffmpeg.run(["-y", "-i", str(source.path), "-map", "0:v:0", "-map", "0:a:0?", *codec,
                "-movflags", "+faststart", str(dest)])  # fmt: skip
    rewritten: list[str] = []
    if preset.retext.enabled and settings is not None and backends is not None:
        progress("render", f"writing the caption box again for {preset.name}")
        rewritten = retext_box(dest, preset, out_dir, settings, backends, progress)
    length = ffmpeg.probe(dest).duration
    thumbnail = out_dir / f"{preset.name}-thumb.jpg"
    try:
        ffmpeg.run(["-y", "-ss", f"{length / 3:.2f}", "-i", str(dest), "-frames:v", "1",
                    "-vf", "scale=720:-2", "-q:v", "3", str(thumbnail)])  # fmt: skip
    except ffmpeg.FFmpegError as exc:
        log.warning("no thumbnail for %s: %s", preset.name, exc)
        thumbnail = None
    how = (
        "the original's own streams, copied"
        if copied
        else f"the original ({video or '?'}/{audio or 'no sound'}) made into H.264/AAC"
    )
    edl = EDL(
        clips=[Clip(start=0.0, end=max(length, 0.1), reason="the whole video, as downloaded")],
        title=source.title,
        crop_mode="none",
        decisions=[f"only downloaded: {how}", *rewritten],
        # A caption box asked to be written again and not: a person should look.
        doubts=[r for r in rewritten if not r.startswith("caption box written again")],
    )
    (out_dir / f"{preset.name}.edl.json").write_text(edl.model_dump_json(indent=2))
    progress("done", f"{preset.name} -> {dest}")
    return Output(preset.name, dest, edl, "download", thumbnail)


def retext_box(
    video: Path, preset: Preset, out_dir: Path, settings: Settings, backends: Backends,
    progress: Progress,
) -> list[str]:  # fmt: skip
    """The downloaded video's caption box written again in place (retext.apply); what was
    done. A failure leaves the video as downloaded and says why."""
    from agentic_editor import retext
    from agentic_editor.backends import encoder_args

    work = out_dir / f"{preset.name}-retext"
    work.mkdir(parents=True, exist_ok=True)
    rewritten = work / "rewritten.mp4"
    try:
        with ModelRouter(settings, backends, progress).planner() as llm:
            said = retext.apply(
                video, rewritten, preset, settings, encoder_args(backends, preset.bitrate_mbps),
                llm, work,
            )  # fmt: skip
    except Exception as exc:  # the download still comes
        log.warning("%s: writing the caption box again failed: %s", preset.name, exc)
        return [f"caption box not written again: {exc}"]
    if rewritten.is_file():
        rewritten.replace(video)
    return said


def upscaled(
    source: download.Source,
    preset: Preset,
    out_dir: Path,
    settings: Settings,
    backends: Backends,
    progress: Progress,
) -> Output:
    """The whole video, bigger and sharper and otherwise as it was (see upscale/)."""
    from agentic_editor import upscale

    dest = out_dir / f"{preset.name}.mp4"
    wanted = preset.upscale
    progress("render", f"upscaling for {preset.name}")
    sizes = upscale.upscale(source.path, dest, settings.models_dir, backends, wanted.size,
                            wanted.faces, wanted.denoise, progress, wanted.codec)  # fmt: skip
    length = ffmpeg.probe(dest).duration
    thumbnail = out_dir / f"{preset.name}-thumb.jpg"
    try:
        ffmpeg.run(["-y", "-ss", f"{length / 3:.2f}", "-i", str(dest), "-frames:v", "1",
                    "-vf", "scale=720:-2", "-q:v", "3", str(thumbnail)])  # fmt: skip
    except ffmpeg.FFmpegError as exc:
        log.warning("no thumbnail for %s: %s", preset.name, exc)
        thumbnail = None
    (w, h), (ow, oh) = sizes.source, sizes.out
    faces = f", faces {wanted.faces:.0%}" if wanted.faces else ", faces left as they were"
    edl = EDL(
        clips=[Clip(start=0.0, end=max(length, 0.1), reason="the whole video, upscaled")],
        title=source.title,
        crop_mode="none",
        decisions=[
            f"upscaled {w}x{h} to {ow}x{oh}{faces}, denoise {wanted.denoise:.0%}, "
            + ("HEVC 10-bit" if wanted.codec == "hevc10" else "H.264")
        ],
    )
    (out_dir / f"{preset.name}.edl.json").write_text(edl.model_dump_json(indent=2))
    progress("done", f"{preset.name} -> {dest}")
    return Output(preset.name, dest, edl, "upscale", thumbnail)


PART_LINE = re.compile(r"^\s*part\s*:\s*(\d+)(\+?)\s*$", re.I | re.M)


def parts_asked(notes: str | None) -> tuple[int | None, bool, str | None]:
    """The part a "part: 3" line in the notes asks for (the last such line wins), whether
    every part after it is asked for too ("part: 2+": the rest of a video whose first part
    was made as a trial, jobs.TRIAL), and the notes without those lines."""
    if not notes:
        return None, False, notes
    found = PART_LINE.findall(notes)
    rest = PART_LINE.sub("", notes).strip() or None
    if not found:
        return None, False, rest
    number, onward = found[-1]
    return int(number), bool(onward), rest


def part_from_notes(notes: str | None) -> tuple[int | None, str | None]:
    """The one part the notes ask for, and the notes without the lines that say so."""
    number, _, rest = parts_asked(notes)
    return number, rest


def part_cuts(
    source: download.Source,
    work_dir: Path,
    preset: Preset,
    duration: float,
    has_audio: bool,
    settings: Settings,
    backends: Backends,
    progress: Progress,
) -> list[parts.Boundary]:
    """Where the video is cut into the preset's parts, kept with the video so a part made
    again later starts and ends where it did."""
    shortest, longest = preset.parts.shortest, preset.parts.longest
    if parts.count(duration, shortest, longest) == 1:
        return []

    def find() -> list[dict]:
        words, quiet = [], []
        if has_audio:
            wav = work_dir / "audio.wav"
            if not wav.exists():
                progress("analyze", "extracting audio")
                ffmpeg.extract_audio(source.path, wav)
            router = ModelRouter(settings, backends, progress)
            language = preset.audio.language

            def hear():
                progress("transcribe", "listening for where sentences end")
                return router.transcribe(wav, language).model_dump()

            transcript = cached(transcript_file(work_dir, "original", router, language), hear)
            words = Transcript.model_validate(transcript).words
            quiet = audio_levels.pauses(ffmpeg.read_audio(wav, 16000), 16000)
        progress("analyze", "looking for scene changes near the cuts")
        changes, blacks = [], []
        for start, end in parts.windows(duration, shortest, longest):
            changes += scenes.detect_cuts_between(source.path, start, end)
            blacks += scenes.black_between(source.path, start, end)
        cuts = parts.boundaries(duration, shortest, longest, words, quiet, changes, blacks)
        return [asdict(b) for b in cuts]

    found = cached(work_dir / f"parts-v2-{shortest}-{longest}.json", find)
    return [parts.Boundary(**b) for b in found]


# Words of an instruction that asks for what parts do by themselves (Parts.blur).
ASKS_BLUR = re.compile(
    r"\b(blur\w*|logos?|watermarks?|water marks?|channel names?|usernames?|handles?)\b", re.I
)
# Where a mark sits in the frame, in thirds: (row, column) -> words.
ROWS = ("top", "middle", "bottom")
COLUMNS = ("left", "middle", "right")


def where(mark: Watermark, frame: tuple[int, int]) -> str:
    """Where `mark` sits in a `frame`-sized picture: "top right", "bottom left", "in the
    middle"."""
    row = ROWS[min(2, int(3 * (mark.y + mark.height / 2) / frame[1]))]
    column = COLUMNS[min(2, int(3 * (mark.x + mark.width / 2) / frame[0]))]
    if row == column == "middle":
        return "in the middle"
    return column if row == "middle" else row if column == "middle" else f"{row} {column}"


def part_marks(
    source: download.Source,
    work_dir: Path,
    start: float,
    end: float,
    frame: tuple[int, int],
    settings: Settings,
    backends: Backends,
    progress: Progress,
) -> list[Watermark]:
    """Logos, channel names and usernames burnt into the video between `start` and `end`
    that the vision model is sure are ones (confirmed_watermarks), for the parts made from
    that stretch to blur (presets.Parts.blur). Found once a stretch, kept with the video:
    a part made again finds the same ones."""
    stretch = f"{start:.2f}-{end:.2f}"

    def search() -> list[dict]:
        progress("analyze", "looking for logos and channel names")
        found = watermarks.detect(source.path, frame, end - start, settings.ffmpeg_bin, start)
        return [m.model_dump() for m in found]

    name = f"parts-watermarks-v{watermarks.VERSION}-{stretch}.json"
    # A part's stretch is long: a logo is seen through many still shots (steadied).
    found = [
        watermarks.steadied(Watermark.model_validate(m)) for m in cached(work_dir / name, search)
    ]
    if not found:
        return []
    checks = work_dir / f"parts-watermarks-{stretch}"
    checks.mkdir(parents=True, exist_ok=True)
    with ModelRouter(settings, backends, progress).vision() as vision:
        reviewer = vision if _reachable(vision) else None
        return confirmed_watermarks(found, reviewer, source.path, settings, checks, progress,
                                    frame, CORNER_HEIGHT, keep_subtitles=True)  # fmt: skip


def in_parts(
    source: download.Source,
    work_dir: Path,
    preset: Preset,
    out_dir: Path,
    settings: Settings,
    backends: Backends,
    notes: str | None,
    only: int | None,
    progress: Progress,
    onward: bool = False,
) -> Result:
    """The whole video as consecutive parts (presets.Parts), or just part `only` of them,
    or with `onward` that part and every one after it. A part that can't be made doesn't
    lose the others. The cuts are planned for the whole video whichever parts are made,
    and kept in the run's folder: parts made in it later (the rest, after a trial of the
    first) start and end where these were planned to, also once the video's cache is gone."""
    progress("analyze", f"analyzing {source.title}")
    info = ffmpeg.probe(source.path)
    texts, notes = names.texts_from_notes(notes)
    preset = names.with_texts(preset, texts)
    ignored, asked_blur = [], False
    if notes and notes.strip():
        asked_blur = preset.parts.blur and bool(ASKS_BLUR.search(notes))
        ignored = [
            "logos and channel names are blurred in every part, asked or not; nothing else "
            "in the instructions is applied to parts"
            if asked_blur
            else "instructions aren't applied to parts; change the preset's settings instead"
        ]

    def planned() -> list[dict]:
        found = part_cuts(source, work_dir, preset, info.duration, info.has_audio, settings,
                          backends, progress)  # fmt: skip
        return [asdict(c) for c in found]

    kept = f"{preset.name}-cuts-{preset.parts.shortest}-{preset.parts.longest}.json"
    cuts = [parts.Boundary(**c) for c in cached(out_dir / kept, planned)]
    fps = info.fps or preset.fps
    # On the source's own frames, so no frame is shown in two parts or in neither.
    edges = [0.0, *(round(c.time * fps) / fps for c in cuts), info.duration]
    total = len(edges) - 1
    if only is not None and not 1 <= only <= total:
        raise ValueError(f"there is no part {only}: this video makes {total} part(s)")
    wanted = list(range(1, total + 1))
    if only:
        wanted = wanted[only - 1 :] if onward else [only]
    progress("parts", str(len(wanted)))
    frame = (info.width, info.height)
    marks = []
    if preset.parts.blur:
        try:
            marks = part_marks(source, work_dir, edges[wanted[0] - 1], edges[wanted[-1]], frame,
                               settings, backends, progress)  # fmt: skip
        except Exception as exc:  # a part with the logo left in beats no part at all
            log.warning("logos and channel names not looked for: %s", exc)
            marks = None
    channel = names.channel_of(source.url, source.uploader)
    picture = part_render.picture_rows(preset, (info.width, info.height))
    work = out_dir / f"{preset.name}-work"
    work.mkdir(parents=True, exist_ok=True)
    outputs: list[Output] = []
    failures: list[str] = []
    try:
        sound = None
        if info.has_audio:
            progress("render", "evening out the loudness")
            # Once for the whole video, so every part is as loud as the one before it.
            whole = ffmpeg.extract_audio(source.path, work / "whole.wav", audio.SAMPLE_RATE)
            sound = work / "sound.wav"
            audio.normalize_loudness(
                whole, sound, preset.audio.loudness_lufs, preset.audio.true_peak_db
            )
            whole.unlink()
        for number in wanted:
            name = f"{preset.name}-part-{number:02d}"
            start, end = edges[number - 1], edges[number]
            dest = out_dir / f"{name}.mp4"
            try:
                progress("render", f"rendering part {number} of {total}")
                layer, _ = part_render.overlay(
                    preset,
                    number,
                    total,
                    settings,
                    work / f"{name}.png",
                    channel,
                    rows=picture,
                )
                blurred = [m for m in marks or [] if m.visible(start, end)]
                with slots.encoding(progress=progress):
                    part_render.render(source.path, sound, layer, dest, preset, backends,
                                       start, end - start, fps, blurred)  # fmt: skip
                length = ffmpeg.probe(dest).duration
                if abs(length - (end - start)) > 1.0:
                    raise RuntimeError(f"it came out {length:.1f}s, not {end - start:.1f}s")
            except Exception as exc:
                log.exception("%s failed", name)
                dest.unlink(missing_ok=True)
                failures.append(f"{name}: {type(exc).__name__}: {exc}")
                continue
            thumbnail = out_dir / f"{name}-thumb.jpg"
            try:
                ffmpeg.run(["-y", "-ss", f"{length / 3:.2f}", "-i", str(dest), "-frames:v",
                            "1", "-vf", "scale=720:-2", "-q:v", "3", str(thumbnail)])  # fmt: skip
            except ffmpeg.FFmpegError as exc:
                log.warning("no thumbnail for %s: %s", name, exc)
                thumbnail = None
            ends = cuts[number - 1] if number < total else None
            why = f"ends {ends.why}" if ends else "ends with the video"
            hidden = [f"blurred the logo or name {where(m, frame)}" for m in blurred]
            doubts = [] if asked_blur else list(ignored)
            if marks is None:
                doubts.append("logos and channel names couldn't be looked for: none blurred")
            elif asked_blur and not blurred:
                doubts.append(f"asked to blur a logo or name, but none was found in part {number}")
            if ends is not None and not ends.clean:
                doubts.append(f"part {number} may end mid-sentence: {ends.why}")
            edl = EDL(
                clips=[Clip(start=start, end=end, reason=why)],
                title=f"{source.title} - {parts.label(preset.parts, number, total)}",
                crop_mode="none",
                part=number,
                parts=total,
                decisions=[f"part {number} of {total}, {why}", *hidden, *ignored],
                doubts=doubts,
            )
            (out_dir / f"{name}.edl.json").write_text(edl.model_dump_json(indent=2))
            made = Output(preset.name, dest, edl, "parts", thumbnail, doubts=doubts)
            made.confidence = 0.6 if doubts else 1.0
            made.caption = parts.caption(preset.parts, number, total)
            outputs.append(made)
            progress("done", f"{name} -> {dest}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return Result(source.title, outputs, failures)


def heard_or_told(
    source: download.Source, work_dir: Path, router: ModelRouter, progress: Progress
) -> names.Song | None:
    """The song as Shazam hears it, else as the post's caption says."""
    progress("analyze", "recognising the song from its sound")
    if found := shazam.song(source.path, work_dir):
        return found
    if not source.description.strip():
        return None
    progress("analyze", "reading the song from the post's caption")
    try:
        with router.planner() as llm:
            return caption.performed_in(llm, source.title, source.description)
    except (LLMError, httpx.HTTPError) as exc:
        log.warning("couldn't read the song from the caption: %s", exc)
        return None


def with_track(preset: Preset) -> tuple[Preset, Track | None]:
    """The preset with one of its songs (Music.tracks) as the background music of this
    reel, and which; one whose file is gone isn't picked while another is there."""
    tracks = preset.music.tracks
    if not tracks:
        return preset, None
    there = [t for t in tracks if compose.has_asset(t.file)]
    picked = random.choice(there or tracks)
    music = preset.music.model_copy(update={"file": picked.file, "tracks": []})
    return preset.model_copy(update={"music": music}), picked


def track_noted(edl: EDL, track: Track | None) -> EDL:
    if track is None:
        return edl
    edl = edl.noted(f"background music: {Path(track.file).stem}")
    return edl.model_copy(update={"credit": track.credit.strip()})


@dataclass
class Read:
    """An editor's instruction read into the presets (see understand), by preset name."""

    decisions: dict[str, tuple[list[str], list[str]]]
    planning: dict[str, str | None]
    start_at: str | None = None


def in_a_row(
    refs: list[str],
    preset: Preset,
    settings: Settings,
    backends: Backends,
    notes: str | None,
    progress: Progress,
    run_id: str,
) -> Result:
    """One reel of several songs, each from its own video, one after another
    (presets.Songs). Every song is edited by its own copy of the preset (songs.page); all
    of them or none, as a comparison with one missing isn't one."""
    spec = preset.songs
    if len(refs) != spec.count:
        raise ValueError(f"{preset.label} compares {spec.count} songs: give it {spec.count} links")
    sources, folders = [], []
    for i, ref in enumerate(refs, 1):
        progress("download", f"fetching song {i}: {ref}")
        sources.append(resolve_source(ref, settings))
        folders.append(settings.cache_dir / file_hash(sources[-1].path))
        folders[-1].mkdir(parents=True, exist_ok=True)
        if folders.index(folders[-1]) != i - 1:
            same = folders.index(folders[-1]) + 1
            raise ValueError(f"links {same} and {i} are the same video: each song needs its own")
    progress("parts", str(len(refs)))
    router = ModelRouter(settings, backends, progress)

    preset, track = with_track(preset)  # the same under every song
    texts, notes = names.texts_from_notes(notes)
    preset = names.with_texts(preset, texts)
    numbered = {f"song_{i}" for i in range(1, len(refs) + 1)}
    given, notes = names.from_notes(notes, numbered | {"artist"} | names.fields(preset))
    for name, (low, high) in preset.random_fields.items():  # the same on every song
        if name in names.fields(preset):
            given.setdefault(name, str(random.randint(low, high)))
    heard = []
    for i, (source, folder) in enumerate(zip(sources, folders, strict=True), 1):
        told = given.get(f"song_{i}") and given.get("artist")
        heard.append(None if told else heard_or_told(source, folder, router, progress))
    found, artist, doubts = songs.settle([s.title for s in sources], given, heard)
    title = ", ".join(song for song, _ in found)
    title = f"{artist}: {title}" if artist else title
    progress("title", title)
    (preset,), decisions, planning, start_at = understand(router, [preset], notes, progress)

    out_dir = settings.media_dir / "outputs" / folders[0].name / run_id
    work = out_dir / f"{preset.name}-work"
    work.mkdir(parents=True, exist_ok=True)
    face = compose.text_face(settings, None)
    facts: list[dict] = []
    pieces: list[Output] = []

    def told_of(number: int) -> Progress:
        def tell(stage: str, message: str) -> None:
            if stage == "song":
                facts.append(json.loads(message))
            elif stage != "title":
                progress(stage, f"song {number}: {message}")

        return tell

    try:
        for i, (source, folder, (song, singer)) in enumerate(
            zip(sources, folders, found, strict=True), 1
        ):
            one = songs.page(preset, found, artist, i, face)
            fields = {k: v for k, v in given.items() if k not in numbered}
            fields |= {"song": song, "artist": singer or artist}
            lines = "\n".join(f"{k}: {v}" for k, v in fields.items() if v)
            read = Read({one.name: decisions[preset.name]}, {one.name: planning[preset.name]},
                        start_at)  # fmt: skip
            with slots.video(folder).turn("edit it", told_of(i)):
                made = edit_presets(source, folder, [one], settings, backends, lines, told_of(i),
                                    run_id, work, read)  # fmt: skip
            if not made.outputs:
                raise RuntimeError(f"song {i} ({song}) couldn't be made")
            pieces += made.outputs
        progress("render", "putting the songs together")
        dest = out_dir / f"{preset.name}.mp4"
        with slots.encoding(progress=progress):
            lengths = songs.join([p.path for p in pieces], dest, work)
        ends = list(itertools.accumulate(lengths))
        length = ffmpeg.probe(dest).duration
        if abs(length - ends[-1]) > 0.5:
            raise RuntimeError(f"the songs came out {length:.1f}s together, not {ends[-1]:.1f}s")
        thumbnail = None
        if shown := next((p.thumbnail for p in pieces if p.thumbnail), None):
            thumbnail = out_dir / f"{preset.name}-thumb{shown.suffix}"
            shutil.copy(shown, thumbnail)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if facts:
        progress("song", json.dumps(facts))

    sung = [
        Sung(song=song, artist=singer, start=max(0.0, end - took), end=end, source=ref,
             source_start=piece.edl.clips[0].start)
        for (song, singer), end, took, ref, piece in zip(
            found, ends, lengths, refs, pieces, strict=True
        )
    ]  # fmt: skip
    noted, issues = [], []
    for i, (song, piece) in enumerate(zip(sung, pieces, strict=True), 1):
        clip = piece.edl.clips[0]
        noted.append(f"song {i}: {song.song}, {clip.start:.1f}-{clip.end:.1f}s of its video")
        noted += [f"song {i}: {line}" for line in piece.edl.decisions]
        issues += [f"song {i}: {line}" for line in piece.issues]
        doubts += [f"song {i}: {line}" for line in piece.doubts]
    edl = EDL(
        clips=[Clip(start=0, end=ends[-1], reason=f"{len(sung)} songs, one after another")],
        title=title, crop_mode="none", songs=sung, decisions=noted, doubts=doubts,
    )  # fmt: skip
    edl = track_noted(edl, track)
    (out_dir / f"{preset.name}.edl.json").write_text(edl.model_dump_json(indent=2))
    meta = {"title": title, "url": sources[0].url, "notes": notes,
            "uploader": sources[0].uploader, "description": ""}  # fmt: skip
    (out_dir / "source.json").write_text(json.dumps(meta))
    made = Output(preset.name, dest, edl, pieces[0].planner, thumbnail,
                  max(p.renders for p in pieces), issues, doubts=doubts)  # fmt: skip
    made.confidence = min([p.confidence for p in pieces] + ([0.6] if doubts else []))
    made.caption = songs.caption(spec, found, artist)
    progress("done", f"{preset.name} -> {dest}")
    return Result(title, [made])


def edit_presets(
    source: download.Source,
    work_dir: Path,
    presets: list[Preset],
    settings: Settings,
    backends: Backends,
    notes: str | None,
    progress: Progress,
    run_id: str,
    out_dir: Path | None = None,
    read: Read | None = None,
) -> Result:
    """`read` is the instruction already read into the presets (understand), when the
    caller did that; the notes then hold only lines that give a field ("song: ...")."""
    presets = list(presets)
    progress("analyze", f"analyzing {source.title}")
    out_dir = out_dir or settings.media_dir / "outputs" / work_dir.name / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    router = ModelRouter(settings, backends, progress)
    tracks: dict[str, Track | None] = {}
    for i, preset in enumerate(presets):
        presets[i], tracks[preset.name] = with_track(preset)
    texts, notes = names.texts_from_notes(notes)
    given_headline, notes = headline.from_notes(notes)
    given_headline = given_headline or names.headline_from_texts(presets, texts)
    presets = [names.with_texts(p, texts) for p in presets]
    # Text that moves with the picture, where the preset moves it (framing.text_follows_video).
    face = compose.text_face(settings, None)
    presets = [compose.moved_layout(p, face) for p in presets]
    # "song:", "artist:" and "year:" lines are always taken, so the instruction reader never
    # sees them; a preset that doesn't name the song still gets them for its reel's song.
    always = {"song", "artist", "channel", "year"}
    wanted = set().union(always, *(names.wanted(p) for p in presets))
    given, notes = names.from_notes(notes, wanted)
    # {channel}: a "channel:" line in the notes wins over the video's own.
    given.setdefault("channel", names.channel_of(source.url, source.uploader))
    if read is None:
        presets, *rest = understand(router, presets, notes, progress)
        read = Read(*rest)
    instructed = {p.name: read.decisions[p.name] for p in presets}
    notes_for = {p.name: read.planning[p.name] for p in presets}
    start_at = read.start_at
    failures: list[str] = []
    errors: list[Exception] = []

    def failed(what: str, exc: Exception) -> None:
        log.exception("%s failed", what)
        failures.append(f"{what}: {type(exc).__name__}: {exc}")
        errors.append(exc)

    # A preset that names the song and artist takes them from the notes or the video's
    # name, and so do its reel's title and post caption, rather than the planner's guess,
    # which can name the wrong artist; its own fields come from the notes or the name.
    # A preset with auto_name falls back to the sound, heard once for them all, and when
    # Shazam doesn't know it (a live cover on a TV show), to what the post's caption says.
    named, songs = [], {}

    @functools.cache
    def heard() -> names.Song | None:
        return heard_or_told(source, work_dir, router, progress)

    @functools.cache
    def came_out(song: str, artist: str) -> str | None:
        """The song's year for {year}: the post's caption says it, else MusicBrainz."""
        if found := names.year_in(f"{source.title}\n{source.description}", song):
            return found
        progress("analyze", f"looking up when {song} came out")
        return shazam.first_year(song, artist)

    for preset in presets:
        hear = heard if preset.auto_name else None
        try:
            if names.names_song(preset):
                songs[preset.name] = names.song_and_artist(source.title, given, hear)
            elif given.get("song") and given.get("artist"):
                songs[preset.name] = (given["song"], given["artist"])
            named.append(names.fill(preset, source.title, given, hear, came_out))
        except (names.UnnamedSong, names.MissingField) as exc:
            failed(preset.name, exc)
    presets = named
    known = next(iter(songs.values()), None)
    if known is None and given.get("song") and given.get("artist"):
        known = given["song"], given["artist"]
    if known:
        song_known(*known, source, work_dir, given.get("year"), settings, progress)
    if any(headline.wanted(p) for p in presets):
        presets = headlined(router, source, presets, given_headline, instructed, failed,
                            settings, progress)  # fmt: skip
    if not presets:
        raise RuntimeError("; ".join(failures)) from errors[-1]

    analyses: dict[str, Analysis] = {}
    for kind in dict.fromkeys(p.audio.source for p in presets):
        # The language a preset says is sung or said there; the first one's, if they differ.
        told = next((p.audio.language for p in presets
                     if p.audio.source == kind and p.audio.language), None)  # fmt: skip
        try:
            analyses[kind] = analyze(source.path, work_dir, router, kind, progress, told)
        except Exception as exc:
            # Vocals that can't be isolated sink the presets that need them, not the others.
            failed(", ".join(p.name for p in presets if p.audio.source == kind), exc)
    if not analyses:
        raise errors[0]  # the video itself can't be read: say why, not where it broke later
    presets = [p for p in presets if p.audio.source in analyses]
    # A headline written by watching the clip waits for what it says.
    if not given_headline and any(headline.wanted(p) and p.headline.research for p in presets):
        presets = headlined(router, source, presets, None, instructed, failed, settings,
                            progress, said=lambda p: said_in(analyses[p.audio.source]),
                            notes_for=notes_for)  # fmt: skip
        if not presets:
            raise RuntimeError("; ".join(failures)) from errors[-1]

    silenced: dict[tuple[str, float, float], Analysis] = {}

    def for_preset(preset: Preset) -> Analysis:
        """The analysis with silences as this preset counts them, each way found once."""
        key = (preset.audio.source, preset.silence.threshold_db, preset.silence.min_duration)
        if key not in silenced:
            silenced[key] = with_silences(analyses[key[0]], *key[1:])
        return silenced[key]

    # Silences are read from the audio before the planner takes the GPU.
    for preset in list(presets):
        try:
            for_preset(preset)
        except Exception as exc:
            failed(preset.name, exc)
            presets.remove(preset)

    plans = {}
    with router.planner() as llm:
        for preset in presets:
            progress("plan", f"planning {preset.name}")
            planning_notes = notes_for[preset.name]
            applied, missed = instructed[preset.name]
            try:
                plans[preset.name] = [
                    (
                        translated(
                            llm,
                            edl.model_copy(
                                update={
                                    "decisions": [*applied, *edl.decisions],
                                    "doubts": [*missed, *edl.doubts],
                                }
                            ),
                            for_preset(preset),
                            preset,
                            planning_notes,
                        ),
                        planner,
                    )
                    for edl, planner in plan(
                        llm, for_preset(preset), preset, planning_notes, start_at
                    )
                ]
            except Exception as exc:
                failed(preset.name, exc)

    for name, made in plans.items():
        plans[name] = [(track_noted(e, tracks.get(name)), p) for e, p in made]
    for name, (song, artist) in songs.items():
        title = f"{song} - {artist}"
        plans[name] = [(e.model_copy(update={"title": title}), p) for e, p in plans.get(name, [])]

    # Faces and the picture's black bars need only the CPU, so they are found before the
    # vision model takes the GPU. One that fails here is tried again by the render.
    detections: dict[tuple[float, float], list[faces.Sample]] = {}
    for preset in presets:
        analysis, prepared = for_preset(preset), []
        for edl, planner in plans.get(preset.name, []):
            clip = edl.clips[0]
            key = (clip.start, clip.end)
            try:
                if key not in detections and needs_faces(edl, preset, analysis):
                    detections[key] = faces.detect(
                        source.path, clip.start, clip.end, settings.models_dir
                    )
                if edl.crop_mode == "smart" and edl.picture is None:
                    size = (analysis.width, analysis.height)
                    picture = compose.picture_area(source.path, clip.start, clip.end, size)
                    edl = edl.model_copy(update={"picture": picture})
            except Exception as exc:
                log.warning("%s: faces or picture area left for the render: %s", preset.name, exc)
            prepared.append((edl, planner))
        plans[preset.name] = prepared

    outputs = []
    with router.vision() as vision:
        reviewer = vision if _reachable(vision) else None
        first = next(iter(analyses.values()))
        marks = confirmed_watermarks(
            first.watermarks, reviewer, source.path, settings, work_dir, progress,
            (first.width, first.height),
        )  # fmt: skip
        for preset, (edl, planner) in [(p, v) for p in presets for v in plans.get(p.name, [])]:
            analysis = for_preset(preset).model_copy(update={"watermarks": marks})
            name = preset.name + (f"-{'abcde'[edl.variant]}" if edl.variant else "")
            dest = out_dir / f"{name}.mp4"
            render_dir = work_dir / "render" / name
            try:
                edl = written_text(
                    reviewer,
                    edl,
                    analysis,
                    preset,
                    source.path,
                    settings,
                    render_dir,
                    notes_for[preset.name],
                )
                progress("render", f"rendering {name}")
                edl, renders, issues = produce(
                    edl,
                    preset,
                    analysis,
                    source.path,
                    dest,
                    render_dir,
                    settings,
                    backends,
                    reviewer,
                    progress,
                    detections,
                )
                thumbnail = None
                if reviewer is not None:
                    try:
                        thumbnail = review.pick_thumbnail(reviewer, dest, edl.duration, render_dir)
                    except LLMError as exc:
                        log.warning("no thumbnail for %s: %s", preset.name, exc)
                (out_dir / f"{name}.edl.json").write_text(edl.model_dump_json(indent=2))
                unresolved = [f"{i.kind}: {i.detail}" for i in issues]
                clip = edl.clips[0]
                quiet = silence.long_silences(clip.start, clip.end, analysis)
                score, doubts = agent.confidence(edl, unresolved, planner, preset, quiet)
                outputs.append(
                    Output(
                        preset.name,
                        dest,
                        edl,
                        planner,
                        thumbnail,
                        renders,
                        unresolved,
                        score,
                        doubts,
                        songs.get(preset.name),
                    )
                )
                progress("done", f"{name} -> {dest}")
            except Exception as exc:
                # One version that can't be made doesn't lose the ones already rendered.
                failed(name, exc)

    if errors and not outputs:
        if len(errors) == 1:
            raise errors[0]
        raise RuntimeError("; ".join(failures)) from errors[-1]
    meta = {"title": source.title, "url": source.url, "notes": notes,
            "uploader": source.uploader, "description": source.description}  # fmt: skip
    (out_dir / "source.json").write_text(json.dumps(meta))
    return Result(source.title, outputs, failures)


def song_known(
    song: str,
    artist: str,
    source: download.Source,
    work_dir: Path,
    given_year: str | None,
    settings: Settings,
    progress: Progress,
) -> None:
    """Tells the job its song, with its year and label (songfacts), as progress "song" (the
    facts as JSON): the job page warns from them. The edit never waits on a lookup that
    fails; it goes on without them."""
    year, year_from = None, ""
    if given_year and names.ANY_YEAR.fullmatch(given_year.strip()):
        year, year_from = given_year.strip(), "notes"
    elif found := names.year_in(f"{source.title}\n{source.description}", song):
        year, year_from = found, "the post"
    try:
        facts = songfacts.look_up(
            song,
            artist,
            description=source.description,
            uploader=source.uploader,
            heard=shazam.details(work_dir),
            year=year,
            year_from=year_from,
            cache_dir=settings.cache_dir,
        )
    except Exception as exc:
        log.warning("couldn't look up %s - %s's label and year: %s", song, artist, exc)
        return
    progress("song", json.dumps(facts.as_dict()))


def understand(
    router: ModelRouter, presets: list[Preset], notes: str | None, progress: Progress
) -> tuple[list[Preset], dict[str, tuple[list[str], list[str]]], dict[str, str | None], str | None]:
    """Read the editor's instruction into each preset: the presets to use, what was changed
    in each (and what couldn't be), the notes left for the planner, and where the
    instruction says to start."""
    decisions: dict[str, tuple[list[str], list[str]]] = {p.name: ([], []) for p in presets}
    planning: dict[str, str | None] = {p.name: notes for p in presets}
    if not notes or not notes.strip():
        return presets, decisions, planning, None
    progress("plan", "reading your instruction")
    try:
        with router.planner() as llm:
            wanted = agent.interpret(llm, notes)
    except (LLMError, httpx.HTTPError) as exc:
        note = f"couldn't read the instruction ({exc}); kept the preset"
        return presets, {p.name: ([note], [note]) for p in presets}, planning, None
    updated = []
    for preset in presets:
        changed, applied, failed = agent.apply(preset, wanted.requests, notes)
        decisions[preset.name] = (applied, failed)
        # The planner gets what the instruction said about the content; when the model
        # didn't separate that out, it gets the whole instruction rather than nothing.
        if wanted.content_notes.strip():
            planning[preset.name] = wanted.content_notes.strip()
        updated.append(changed)
    return updated, decisions, planning, agent.start_point(wanted.requests, notes)


def headlined(
    router: ModelRouter,
    source: download.Source,
    presets: list[Preset],
    given: str | None,
    decisions: dict[str, tuple[list[str], list[str]]],
    failed: Callable[[str, Exception], None],
    settings: Settings,
    progress: Progress,
    said: Callable[[Preset], str] | None = None,
    notes_for: dict[str, str | None] | None = None,
) -> list[Preset]:
    """The presets with {headline} filled in: the one the notes give, or one the planner
    writes for each preset from the video's title and description. A preset that writes it
    by watching the clip (Headline.research) waits for `said`, what the clip says: it is
    passed over until then, and only it is written once `said` is given."""
    face = compose.text_face(settings, None)
    done = []
    with ExitStack() as stack:
        llm = None
        for preset in presets:
            researched = preset.headline.research and not given
            if not headline.wanted(preset) or researched != (said is not None):
                done.append(preset)
                continue
            doubts: list[str] = []
            try:
                if given:
                    line, how = given, "from your notes"
                else:
                    if llm is None:
                        progress("plan", "writing the headline")
                        llm = stack.enter_context(router.planner())
                    if said is not None:
                        cache = settings.cache_dir / "captions"
                        line, doubts, spoken = headline.write_researched(
                            llm, source, preset, said(preset), cache
                        )
                        how = "written from the clip and Wikipedia"
                        if spoken and notes_for is not None:
                            keep = f'Keep the line "{spoken}" in the reel.'
                            notes_for[preset.name] = " ".join(
                                filter(None, [notes_for.get(preset.name), keep])
                            )
                    else:
                        line, how = headline.write(llm, source, preset), "written from the title"
            except (LLMError, httpx.HTTPError, headline.NoHeadline) as exc:
                failed(preset.name, exc)
                continue
            decisions[preset.name][0].append(f"headline {how}: {line}")
            decisions[preset.name][1].extend(doubts)
            done.append(headline.fill(preset, line, face))
    return done


def said_in(analysis: Analysis) -> str:
    return " ".join(w.text for w in analysis.transcript.words)


def confirmed_watermarks(
    candidates: list[Watermark],
    vision: OllamaClient | None,
    video: Path,
    settings: Settings,
    work_dir: Path,
    progress: Progress,
    frame: tuple[int, int],
    corner_height: float = BLUR_HEIGHT,
    keep_subtitles: bool = False,
) -> list[Watermark]:
    """Candidates the vision model agrees are overlays, and only those the size of one; one
    in a corner of the frame may be `corner_height` of it tall, and with `keep_subtitles`
    the video's own subtitles aren't among them. A blur over a piece of the
    scene spoils a video more than a watermark left in, so without the vision model nothing
    is blurred."""
    width, height = frame

    def tallest(m: Watermark) -> float:
        side = m.x <= CORNER * width or m.x + m.width >= (1 - CORNER) * width
        end = m.y <= CORNER * height or m.y + m.height >= (1 - CORNER) * height
        return max(BLUR_HEIGHT, corner_height) if side and end else BLUR_HEIGHT

    candidates = [
        m
        for m in candidates
        if m.width * m.height <= BLUR_AREA * width * height
        and m.height <= tallest(m) * height
        and m.width <= BLUR_WIDTH * width
    ]
    if not candidates:
        return []
    if vision is None:
        log.warning("no vision model; leaving %d possible watermark(s) unblurred", len(candidates))
        return []
    shown = max(end for m in candidates for _, end in m.spans)
    if compose.plain_page(video, 0.0, shown, frame):
        # What stays put there is what has been written, an answer say, not a mark.
        log.info("writing on a plain page; leaving its text unblurred")
        return []
    model = vision.model.replace(":", "_").replace("/", "_")
    reads = ocr.available()  # decided with OCR's reading or the vision model's: kept apart
    name = f"watermarks-v{watermarks.VERSION}-c{watermarks.CHECKS_VERSION}-{model}"
    name += ("-ocr" if reads else "") + ("-subtitles-kept" if keep_subtitles else "")
    cache = work_dir / f"{name}.json"
    if cache.exists():
        checked = [Watermark.model_validate(m) for m in json.loads(cache.read_text())]
    else:
        progress("analyze", f"checking {len(candidates)} possible watermark(s)")

        def read(close_up: Path) -> list[ocr.Line]:
            return ocr.read(close_up, settings.models_dir)

        checked = watermarks.confirm(
            vision, video, candidates, settings.ffmpeg_bin, work_dir / "watermark-checks",
            read if reads else None, keep_subtitles,
        )  # fmt: skip
        cache.write_text(json.dumps([m.model_dump() for m in checked]))
    kept = [m for m in checked if m.confirmed]
    log.info("%d of %d watermark candidate(s) confirmed", len(kept), len(checked))
    return kept


def _reachable(client: OllamaClient) -> bool:
    try:
        client.http.get(f"{client.base_url}/api/version", timeout=3)
    except httpx.HTTPError:
        log.warning("Ollama is not reachable, skipping vision review and thumbnails")
        return False
    return True
