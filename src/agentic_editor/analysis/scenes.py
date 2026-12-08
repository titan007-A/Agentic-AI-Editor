import re
from pathlib import Path

GREY = 6.0  # mean distance of a pixel from its own grey under which a picture is black and white
LAYOUT_FRAMES = 12  # frames the picture's colour is read from


def detect_cuts(video: Path, threshold: float = 27.0) -> list[float]:
    """Times in seconds where PySceneDetect finds a hard cut.

    Its score averages the change in hue, saturation and brightness. A black-and-white
    video has no hue or saturation to change, so a cut scores a third of what it should
    and none are found; brightness alone is judged for those."""
    from scenedetect import ContentDetector, detect

    detector = ContentDetector(threshold=threshold, luma_only=is_grey(video))
    scenes = detect(str(video), detector, show_progress=False)
    return [round(start.get_seconds(), 3) for start, _ in scenes[1:]]


def detect_cuts_between(video: Path, start: float, end: float) -> list[float]:
    """Hard cuts in one stretch of a long video, by ffmpeg's own scene score, which reads
    only that stretch (detect_cuts reads all of it) and works on black and white too."""
    from agentic_editor import ffmpeg

    seen = ffmpeg.run(["-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(video),
                       "-an", "-sn", "-vf", "scale=320:-2,select='gt(scene,0.3)',showinfo",
                       "-f", "null", "-"])  # fmt: skip
    return [round(start + float(t), 3) for t in re.findall(r"pts_time:([\d.]+)", seen.stderr)]


def black_between(video: Path, start: float, end: float) -> list[float]:
    """The middle of each moment the picture is black in one stretch: where one scene has
    faded out and the next not yet in."""
    from agentic_editor import ffmpeg

    seen = ffmpeg.run(["-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(video),
                       "-an", "-sn", "-vf", "scale=320:-2,blackdetect=d=0.05:pix_th=0.10",
                       "-f", "null", "-"])  # fmt: skip
    found = re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", seen.stderr)
    return [round(start + (float(a) + float(b)) / 2, 3) for a, b in found]


def is_grey(video: Path) -> bool:
    """Whether the picture is black and white. A repost's canvas is left out, or a colour
    picture on a large black one would count as grey."""
    from agentic_editor import ffmpeg
    from agentic_editor.analysis import layout
    from agentic_editor.settings import get_settings

    info = ffmpeg.probe(video)
    small = (108, max(2, round(108 * info.height / info.width / 2) * 2))
    frames = layout.sample(video, info.duration, LAYOUT_FRAMES, small, get_settings().ffmpeg_bin)
    if len(frames) == 0:
        return False
    x0, y0, x1, y1 = layout.picture_box(frames, layout.background(frames))
    rows = slice(round(y0 * small[1]), max(round(y1 * small[1]), 1))
    cols = slice(round(x0 * small[0]), max(round(x1 * small[0]), 1))
    return layout.saturation(frames[:, rows, cols]) < GREY
