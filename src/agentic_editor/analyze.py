"""Turns a source video into the facts the planner works from. Expensive results are
cached in the source's work directory, so re-running a video skips straight to planning."""

import hashlib
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from agentic_editor import ffmpeg
from agentic_editor.analysis import audio, beats, scenes, separation, watermarks
from agentic_editor.analysis.beats import Beats
from agentic_editor.analysis.watermarks import Watermark
from agentic_editor.router import ModelRouter
from agentic_editor.transcript import Transcript

log = logging.getLogger(__name__)

AudioSource = Literal["original", "vocals", "speech"]
Progress = Callable[[str, str], None]
ENERGY_HOP = 0.5
SPARSE_WORDS = 20  # words a minute below which a full mix is worth hearing without the band


class Analysis(BaseModel):
    duration: float
    width: int
    height: int
    fps: float
    audio_source: AudioSource
    audio_path: Path
    # The whole sound, whichever audio_path is (a split preset plays both).
    mix_path: Path | None = None
    instrument_free: bool = False
    transcript: Transcript
    scenes: list[float]
    energy: list[float]
    energy_hop: float = ENERGY_HOP
    silences: list[tuple[float, float]] = []
    pauses: list[tuple[float, float]] = []
    watermarks: list[Watermark] = []
    beats: Beats = Beats()

    def energy_between(self, start: float, end: float) -> float:
        """Mean level in dB over [start, end)."""
        lo = int(start / self.energy_hop)
        hi = max(lo + 1, int(end / self.energy_hop))
        window = self.energy[lo:hi]
        return sum(window) / len(window) if window else -90.0


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()[:20]


def transcript_file(
    work_dir: Path, audio: str, router: ModelRouter, language: str | None = None
) -> Path:
    """Where the transcript of `audio` is kept. Another whisper model or backend hears it
    differently, so each keeps its own, and so does each language it was told to hear."""
    backend = router.backends.transcriber
    s = router.settings
    model = s.mlx_whisper_model if backend == "mlx" else s.whisper_model
    told = f"-{language}" if language else ""
    name = re.sub(r"[^\w.-]+", "_", f"{backend}-{model}{told}")
    return work_dir / f"transcript-{audio}-{name}.json"


def cached(path: Path, compute: Callable[[], object], dump=json.dumps, load=json.loads):
    if path.exists():
        return load(path.read_text(encoding="utf-8"))
    value = compute()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(dump(value), encoding="utf-8")
    tmp.replace(path)
    return value


def analyze(
    video: Path,
    work_dir: Path,
    router: ModelRouter,
    audio_source: AudioSource,
    progress: Progress = lambda stage, message: None,
    language: str | None = None,
) -> Analysis:
    """`language` is what is sung or said, when the preset says: whisper left to tell can
    take a Spanish song for an Italian one and write Italian words."""
    work_dir.mkdir(parents=True, exist_ok=True)
    info = ffmpeg.probe(video)
    if not info.has_audio:
        raise ValueError(f"{video.name} has no audio track")

    original = work_dir / "audio.wav"
    if not original.exists():
        progress("analyze", "extracting audio")
        ffmpeg.extract_audio(video, original)

    timeline_audio, instrument_free = original, False
    if audio_source == "vocals":
        timeline_audio, instrument_free = isolate_vocals(original, work_dir, router, progress)

    if audio_source == "speech":
        timeline_audio = speech_only(original, work_dir, router, progress, language)

    def run_transcription():
        progress("transcribe", "transcribing")
        return router.transcribe(timeline_audio, language).model_dump()

    # The talking is the isolated voice, already transcribed; silence has no words (and
    # whisper makes some up when asked).
    heard_from = "vocals" if audio_source == "speech" else audio_source
    if timeline_audio.name == SILENT:
        transcript = Transcript()
    else:
        transcript = Transcript.model_validate(
            cached(transcript_file(work_dir, heard_from, router, language), run_transcription)
        )
    sparse = len(transcript.words) < SPARSE_WORDS * info.duration / 60
    if audio_source == "original" and sparse:
        # Whisper hears little of singing over a full band; the isolated vocals give the
        # planner and the captions the words. The timing is the same, so they fit as is.
        try:
            vocals, _ = isolate_vocals(original, work_dir, router, progress)
        except separation.SeparationFailed as exc:
            # No voice to isolate (an instrumental, ambience): the full mix's words stand.
            log.info("no vocals to transcribe on their own: %s", exc)
        else:
            sung = Transcript.model_validate(
                cached(
                    transcript_file(work_dir, "vocals", router, language),
                    lambda: router.transcribe(vocals, language).model_dump(),
                )
            )
            if len(sung.words) > len(transcript.words):
                log.info(
                    "using the vocals' %d words; the full mix gave %d",
                    len(sung.words),
                    len(transcript.words),
                )
                transcript = sung

    def run_scene_detection():
        progress("analyze", "detecting scene changes")
        return scenes.detect_cuts(video)

    cuts = cached(work_dir / "scenes-v2.json", run_scene_detection)

    def run_watermark_search():
        progress("analyze", "looking for watermarks")
        found = watermarks.detect(
            video, (info.width, info.height), info.duration, router.settings.ffmpeg_bin
        )
        return [m.model_dump() for m in found]

    def run_beat_tracking():
        progress("analyze", "finding the beat")
        return beats.detect(original).model_dump()

    rhythm = Beats.model_validate(cached(work_dir / "beats.json", run_beat_tracking))

    marks = [
        Watermark.model_validate(m)
        for m in cached(work_dir / f"watermarks-v{watermarks.VERSION}.json", run_watermark_search)
    ]
    samples = ffmpeg.read_audio(timeline_audio, 16000)

    return Analysis(
        duration=info.duration,
        width=info.width,
        height=info.height,
        fps=info.fps,
        audio_source=audio_source,
        audio_path=timeline_audio,
        mix_path=original,
        instrument_free=instrument_free,
        transcript=transcript,
        scenes=cuts,
        energy=audio.energy_curve(samples, 16000, ENERGY_HOP),
        pauses=audio.pauses(samples, 16000),
        watermarks=marks,
        beats=rhythm,
    )


# Fewer words than this is no one explaining anything, only what whisper makes of noise.
SPEECH_MIN_WORDS = 4
SILENT = "silent.wav"

TALK_SCHEMA = {
    "type": "object",
    "properties": {"kind": {"type": "string", "enum": ["talking", "singing", "noise"]}},
    "required": ["kind"],
}
TALK_PROMPT = """\
A speech recogniser wrote down the voice in a short video. Decide if it is someone \
EXPLAINING or TELLING something, or something else.

- talking: clear sentences that make sense one after another, where a person explains, teaches, \
narrates a story or has a conversation
- singing: song or rap lyrics: poetic or rhyming lines, repeated phrases, "oh", "yeah", "baby", \
love, night, rhythm, dancing, hype shouts
- noise: broken words that don't make sense together

Background songs are far more common in these videos than someone talking. Answer talking only \
when the words clearly are a person explaining or telling something; a catchphrase said over and \
over is not talking.

Words:
{words}"""


def speech_only(
    original: Path, work_dir: Path, router: ModelRouter, progress: Progress, language: str | None
) -> Path:
    """The video's sound with only the talking left: the isolated voice when someone speaks,
    silence when what is left is a song or nothing."""
    try:
        voice, _ = isolate_vocals(original, work_dir, router, progress)
    except separation.NoVoice as exc:
        log.info("no voice in it, so no sound: %s", exc)
        return silent_like(original, work_dir)

    def heard():
        progress("transcribe", "listening for someone talking")
        return router.transcribe(voice, language).model_dump()

    words = Transcript.model_validate(
        cached(transcript_file(work_dir, "vocals", router, language), heard)
    ).words
    if len(words) < SPEECH_MIN_WORDS:
        log.info("%d word(s) heard, so no sound", len(words))
        return silent_like(original, work_dir)

    def judge():
        progress("analyze", "telling talking from singing")
        said = " ".join(w.text.strip() for w in words)[:3000]
        with router.planner() as llm:
            ask = [{"role": "user", "content": TALK_PROMPT.format(words=said)}]
            return llm.chat_json(ask, TALK_SCHEMA, temperature=0.0)["kind"]

    kind = cached(work_dir / "talk.json", judge)
    log.info("the voice in it is %s", kind)
    return voice if kind == "talking" else silent_like(original, work_dir)


def silent_like(original: Path, work_dir: Path) -> Path:
    """Silence exactly as long as `original`."""
    silent = work_dir / SILENT
    if not silent.exists():
        tmp = work_dir / "silent.tmp.wav"
        ffmpeg.run(["-y", "-i", str(original), "-af", "volume=0", "-c:a", "pcm_s16le", str(tmp)])
        tmp.replace(silent)
    return silent


def isolate_vocals(original: Path, work_dir: Path, router: ModelRouter, progress: Progress):
    vocals = work_dir / "vocals.wav"
    meta = work_dir / "vocals.json"
    model = router.settings.separation_model
    if meta.exists():
        stored = json.loads(meta.read_text())
        if stored.get("model") == model:
            # The same model and checks on the same audio reject its stems again; don't
            # spend minutes of GPU finding that out.
            if stored.get("failed") and stored.get("checks") == separation.CHECKS_VERSION:
                raise separation.NoVoice(stored["failed"])  # only the checks are stored
            if vocals.exists():
                return vocals, stored["instrument_free"]
        # Separated with another model: redo it, and the transcripts that were made from it.
        (work_dir / "talk.json").unlink(missing_ok=True)
        for made in work_dir.glob("transcript-vocals*.json"):
            made.unlink()

    progress("separate", "isolating vocals")
    stems_dir = work_dir / "stems"
    stems_dir.mkdir(exist_ok=True)
    stems = router.separate_vocals(original, stems_dir)
    try:
        track = separation.accept_stems(original, stems, vocals)
    except separation.SeparationFailed as exc:
        meta.write_text(
            json.dumps({"failed": str(exc), "model": model, "checks": separation.CHECKS_VERSION})
        )
        stems.vocals.unlink(missing_ok=True)
        stems.instrumental.unlink(missing_ok=True)
        raise
    meta.write_text(json.dumps({"instrument_free": track.instrument_free, "model": model}))
    return vocals, track.instrument_free


def with_silences(analysis: Analysis, threshold_db: float, min_duration: float) -> Analysis:
    found = audio.detect_silences(analysis.audio_path, threshold_db, min_duration)
    return analysis.model_copy(update={"silences": found})
