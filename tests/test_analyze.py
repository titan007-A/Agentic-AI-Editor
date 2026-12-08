from pathlib import Path

import numpy as np
import pytest

from agentic_editor import agent, analyze, ffmpeg
from agentic_editor.analysis import beats, scenes, separation, watermarks
from agentic_editor.analysis.beats import Beats
from agentic_editor.edl import EDL
from agentic_editor.presets import Preset
from agentic_editor.transcript import Transcript, Word

RATE = 22050
MUSIC = (0.3 * np.random.default_rng(0).standard_normal(RATE * 60)).astype(np.float32)


class Router:
    """Transcribes to `words`, separates into stems whose content `stems` decides."""

    def __init__(self, words=(), stems="empty", model="whisper-a", transcriber="cpu"):
        self.words = list(words)
        self.stems = stems
        self.settings = type(
            "S",
            (),
            {
                "separation_model": "m.ckpt",
                "whisper_model": model,
                "mlx_whisper_model": "mlx/" + model,
                "ffmpeg_bin": "ffmpeg",
            },
        )
        self.backends = type("B", (), {"transcriber": transcriber})
        self.transcribed = 0
        self.separated = 0

    def transcribe(self, audio, language=None):
        self.transcribed += 1
        return Transcript(words=self.words)

    def separate_vocals(self, audio, out_dir):
        self.separated += 1
        vocals, rest = out_dir / "a_(Vocals).wav", out_dir / "a_(Instrumental).wav"
        vocals.write_text(self.stems)
        rest.write_text("music")
        return separation.Stems(vocals, rest)


def keep_stems(source, stems, dest):
    dest.write_bytes(b"voice")
    return separation.VocalTrack(dest, instrument_free=False)


@pytest.fixture
def offline(monkeypatch):
    """analyze() without ffmpeg, scene detection or librosa: a 60 s source of music."""

    def read_audio(path, sample_rate=16000):
        if Path(path).name.startswith("a_(") and Path(path).read_text() == "empty":
            return np.full(sample_rate * 60, 1e-5, dtype=np.float32)
        return MUSIC if sample_rate == RATE else np.zeros(sample_rate * 60, dtype=np.float32)

    monkeypatch.setattr(
        ffmpeg, "probe", lambda p: ffmpeg.MediaInfo(60.0, 1920, 1080, 30, True, True)
    )
    monkeypatch.setattr(ffmpeg, "extract_audio", lambda src, dest, **kw: dest.write_bytes(b"x"))
    monkeypatch.setattr(ffmpeg, "read_audio", read_audio)
    monkeypatch.setattr(scenes, "detect_cuts", lambda video: [])
    monkeypatch.setattr(watermarks, "detect", lambda *args: [])
    monkeypatch.setattr(beats, "detect", lambda path: Beats())


def test_a_source_without_a_voice_keeps_the_full_mix_words(offline, tmp_path):
    router = Router(stems="empty")
    found = analyze.analyze(Path("source.mp4"), tmp_path, router, "original")
    assert found.transcript.words == [] and router.separated == 1
    # The rejected stems are remembered, so the next run doesn't separate again.
    analyze.analyze(Path("source.mp4"), tmp_path, router, "original")
    assert router.separated == 1


def test_a_vocal_preset_still_fails_when_there_is_no_voice(offline, tmp_path):
    with pytest.raises(separation.SeparationFailed):
        analyze.analyze(Path("source.mp4"), tmp_path, Router(stems="empty"), "vocals")


def test_a_rejection_made_by_earlier_checks_is_tried_again(offline, tmp_path):
    (tmp_path / "vocals.json").write_text('{"failed": "old checks", "model": "m.ckpt"}')
    router = Router(stems="empty")
    with pytest.raises(separation.SeparationFailed, match="quieter"):
        analyze.analyze(Path("source.mp4"), tmp_path, router, "vocals")
    assert router.separated == 1
    with pytest.raises(separation.SeparationFailed):
        analyze.analyze(Path("source.mp4"), tmp_path, router, "vocals")
    assert router.separated == 1


def test_changing_the_whisper_model_transcribes_again(offline, tmp_path):
    words = [Word(text=f"w{i}", start=i * 0.5, end=i * 0.5 + 0.4) for i in range(40)]
    first = Router(words)
    analyze.analyze(Path("source.mp4"), tmp_path, first, "original")
    analyze.analyze(Path("source.mp4"), tmp_path, first, "original")
    assert first.transcribed == 1
    other = Router(words, model="whisper-b")
    analyze.analyze(Path("source.mp4"), tmp_path, other, "original")
    assert other.transcribed == 1
    elsewhere = Router(words, transcriber="mlx")
    analyze.analyze(Path("source.mp4"), tmp_path, elsewhere, "original")
    assert elsewhere.transcribed == 1


class Judge:
    """The planning model asked whether the words are talk or a song."""

    def __init__(self, kind):
        self.kind = kind

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def chat_json(self, messages, schema, **kw):
        return {"kind": self.kind}


@pytest.fixture
def silence(monkeypatch):
    monkeypatch.setattr(ffmpeg, "run", lambda args, **kw: Path(args[-1]).write_bytes(b"0"))


def test_speech_keeps_the_voice_of_someone_talking(offline, silence, tmp_path, monkeypatch):
    monkeypatch.setattr(separation, "accept_stems", keep_stems)
    words = [Word(text=f"w{i}", start=i, end=i + 0.5) for i in range(10)]
    router = Router(stems="voice", words=words)
    router.planner = lambda: Judge("talking")
    found = analyze.analyze(Path("source.mp4"), tmp_path, router, "speech")
    assert found.audio_path.name == "vocals.wav" and len(found.transcript.words) == 10
    assert router.transcribed == 1


@pytest.mark.parametrize("kind", ["singing", "noise"])
def test_speech_silences_a_song(offline, silence, tmp_path, monkeypatch, kind):
    monkeypatch.setattr(separation, "accept_stems", keep_stems)
    words = [Word(text=f"w{i}", start=i, end=i + 0.5) for i in range(10)]
    router = Router(stems="voice", words=words)
    router.planner = lambda: Judge(kind)
    found = analyze.analyze(Path("source.mp4"), tmp_path, router, "speech")
    assert found.audio_path.name == "silent.wav" and found.transcript.words == []


def test_speech_is_silence_when_there_is_no_voice(offline, silence, tmp_path):
    found = analyze.analyze(Path("source.mp4"), tmp_path, Router(stems="empty"), "speech")
    assert found.audio_path.name == "silent.wav" and found.transcript.words == []


def test_speech_does_not_doubt_the_quiet_where_a_song_was():
    preset = Preset.model_validate(
        {
            "name": "p",
            "label": "P",
            "trim": False,
            "audio": {"source": "speech"},
            "min_duration": 5,
            "max_duration": 90,
        }
    )
    edl = EDL.model_validate({"clips": [{"start": 0, "end": 20}]})
    assert agent.confidence(edl, [], "heuristic", preset, [(3.0, 12.0)]) == (1.0, [])
