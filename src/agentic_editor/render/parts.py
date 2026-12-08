"""Rendering one part of a long video (presets.Parts): the whole picture fitted in the
frame, one overlay laid over every frame, the sound as it was. The preset preview pastes
the very same overlay, so the words land on the same pixels in both."""

from pathlib import Path

from PIL import Image

from agentic_editor import ffmpeg
from agentic_editor import parts as plan
from agentic_editor.backends import Backends, encoder_args
from agentic_editor.presets import Preset, TextBlock
from agentic_editor.render import compose, mark, text
from agentic_editor.settings import Settings

# Instagram takes no reel over 300 MB; a part is kept a little under it.
MAX_BYTES = 285e6
AUDIO_KBPS = 192
FADE = 0.03  # seconds: no click where the sound starts and stops


def blocks(preset: Preset, number: int, total: int, channel: str = "") -> list[TextBlock]:
    """The text on a part's frames: the preset's own blocks, the page's name top right and
    the part's label top left, or at the bottom (parts.position)."""
    spec, width = preset.parts, preset.size[0]

    def fill(words: str) -> str:
        words = words.replace("{channel}", channel).replace("{CHANNEL}", channel.upper())
        return plan.filled(words, number, total)

    look = dict(
        font=spec.font, color=spec.color, outline=spec.outline,
        outline_color=spec.outline_color, min_size=8,
    )  # fmt: skip
    found = [b.filled(fill(b.text), fill) for b in preset.text_blocks]
    if name := spec.page_name.strip():
        top_right = TextBlock(
            text=name, size=spec.page_size, anchor="top", offset=spec.margin, align="right",
            inset=spec.margin, max_width=max(100, width - 2 * spec.margin), **look,
        )  # fmt: skip
        found.append(top_right)
    if words := plan.label(spec, number, total).strip():
        if spec.position == "bottom":
            where = dict(anchor="bottom", offset=spec.offset, max_width=max(100, width - 80))
        else:
            where = dict(anchor="top", offset=spec.margin, align="left", inset=spec.margin,
                         max_width=max(100, width // 2 - spec.margin))  # fmt: skip
        found.append(TextBlock(text=words, size=spec.size, **where, **look))
    return [b for b in found if b.text.strip()]


def overlay(
    preset: Preset,
    number: int,
    total: int,
    settings: Settings,
    dest: Path,
    channel: str = "",
    missing: list[str] | None = None,
) -> tuple[Path, list[text.Placed]]:
    """The frame-sized transparent PNG of everything drawn over a part (text, pictures,
    logo, watermark), and its text as placed. A picture that can't be read is left out
    and said in `missing`; without `missing` it is an error."""
    face = compose.text_face(settings, None)
    frame = preset.size

    def asset(name: str, what: str) -> Path | None:
        try:
            path = compose.asset_path(name)
            with Image.open(path):
                return path
        except (OSError, ValueError):
            if missing is None:
                raise
            missing.append(f"{what}: the file isn't there or isn't a picture; upload it.")
            return None

    placed = [
        text.place(b, face(b.font, b.text), frame, None, None)
        for b in blocks(preset, number, total, channel)
    ]
    pictures = [
        (path, i.x, i.y, i.width, i.opacity)
        for n, i in enumerate(preset.images, 1)
        if (path := asset(i.file, f"Picture {n}"))
    ]
    text.draw(placed, frame, dest, None, pictures)
    with Image.open(dest) as drawn:
        layer = drawn.convert("RGBA")
    logo = preset.logo
    if logo.file and (path := asset(logo.file, "The logo")):
        with Image.open(path) as found:
            picture = found.convert("RGBA")
        tall = max(1, round(picture.height * logo.width / picture.width))
        picture = picture.resize((logo.width, tall), Image.Resampling.LANCZOS)
        picture.putalpha(picture.getchannel("A").point(lambda a: round(a * logo.opacity)))
        x = logo.margin if logo.position.endswith("left") else frame[0] - logo.width - logo.margin
        y = logo.margin if logo.position.startswith("top") else frame[1] - tall - logo.margin
        layer.alpha_composite(picture, (max(0, x), max(0, y)))
    own = preset.watermark
    if own.enabled:
        picture = asset(own.file, "The watermark picture") if own.file else None
        if own.text.strip() or picture:
            png, _ = mark.layer(own, frame, settings.fonts_dir, picture,
                                dest.with_name(f"{dest.stem}-mark.png"))  # fmt: skip
            with Image.open(png) as found:
                layer.alpha_composite(found.convert("RGBA"))
    layer.save(dest)
    return dest, placed


def video_args(backends: Backends, bitrate_mbps: float, seconds: float) -> list[str]:
    """The encoder's arguments, held to a bit rate that keeps the file under MAX_BYTES."""
    budget = MAX_BYTES * 8 / max(seconds, 1) / 1e6 - AUDIO_KBPS / 1000
    # The hardware encoders aim at the rate given; x264 caps its peaks at 1.5 times it.
    if backends.encoder not in ("videotoolbox", "nvenc"):
        budget /= 1.5
    args = encoder_args(backends, round(min(bitrate_mbps, budget), 2))
    if "libx264" in args:
        # A short reel's "slower" takes about twice a long part's length to encode; "medium"
        # is several times quicker and the whole picture only gets a small overlay.
        args[args.index("-preset") + 1] = "medium"
        args[args.index("-crf") + 1] = "18"
    return args


def render(
    video: Path,
    sound: Path | None,
    layer: Path,
    dest: Path,
    preset: Preset,
    backends: Backends,
    start: float,
    seconds: float,
    source_fps: float,
) -> None:
    width, height = preset.size
    fps = min(source_fps, preset.fps) if source_fps > 0 else preset.fps
    background = preset.framing.background.replace("#", "0x")
    # A hair early: a start on a frame (297.166667 s) written a hair late would drop it.
    cut = ["-ss", f"{max(0.0, start - 0.001):.6f}", "-t", f"{seconds:.6f}"]
    inputs = [*cut, "-i", str(video), "-i", str(layer)]
    graph = (
        f"[0:v]fps={fps:.5f},scale=trunc(iw*sar/2)*2:ih,setsar=1,"
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:"
        f"force_divisible_by=2:flags=lanczos,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color={background}[picture];"
        f"[picture][1:v]overlay=0:0,format=yuv420p[v]"
    )
    maps = ["-map", "[v]"]
    codec = []
    if sound is not None:
        inputs += [*cut, "-i", str(sound)]
        graph += (
            f";[2:a]afade=t=in:d={FADE},afade=t=out:st={max(0, seconds - FADE):.3f}:d={FADE}[a]"
        )
        maps += ["-map", "[a]"]
        codec = ["-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k"]
    ffmpeg.run(["-y", *inputs, "-filter_complex", graph, *maps,
                *video_args(backends, preset.bitrate_mbps, seconds), *codec,
                "-t", f"{seconds:.6f}", "-movflags", "+faststart", str(dest)])  # fmt: skip
