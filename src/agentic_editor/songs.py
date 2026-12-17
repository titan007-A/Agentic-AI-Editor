"""Songs to compare, one after another in one reel (presets.Songs): one video a song, all
by the same singer. Each song is edited like any reel, by its own copy of the preset (page),
which lists the songs' names with the one playing in its own colour, and the pieces are put
end to end (join). The sound is each video's own.

A job's source holds the videos' links, one a line (links)."""

import re
import subprocess
from pathlib import Path

from agentic_editor import ffmpeg
from agentic_editor.names import UnnamedSong, same_name, song_and_artist
from agentic_editor.presets import Preset, Songs, TextBlock
from agentic_editor.render import audio, text
from agentic_editor.settings import get_settings

Song = tuple[str, str]

FIELD = re.compile(r"\{(\w+)\}")
MIN_SIZE = 28  # px, the smallest the list's names get to fit
MARGIN = 60  # px kept free at each side of the list
# Singers named together: "Queen & David Bowie", "Shakira ft. Wyclef Jean".
TOGETHER = re.compile(
    r"\s*(?:,|&|\+|/|\band\b|\by\b|\bx\b|\bfeat\.?|\bft\.?|\bfeaturing\b)\s*", re.I
)


def links(source: str) -> list[str]:
    """The videos a job is made from: one, or a line each."""
    return [line.strip() for line in source.splitlines() if line.strip()]


def together(sources: list[str]) -> str:
    return "\n".join(sources)


def singers(artist: str) -> list[str]:
    names = (same_name(a) for a in TOGETHER.split(artist))
    return [re.sub(r"^the ", "", n) for n in names if len(n) >= 2]


def share_singer(a: str, b: str) -> bool:
    return any(x in y or y in x for x in singers(a) for y in singers(b))


def from_title(title: str, artist: str | None) -> Song | None:
    """The song a video's name says, "Song - Artist" or, as most channels write it,
    "Artist - Song": told apart by `artist`, the singer the other songs have."""
    try:
        song, singer = song_and_artist(title)
    except UnnamedSong:
        return None
    if artist and share_singer(song, artist) and not share_singer(singer, artist):
        song, singer = singer, song
    return song, singer


def settle(
    titles: list[str], given: dict[str, str], heard: list[Song | None]
) -> tuple[list[Song], str, list[str]]:
    """Each song's name and singer, the singer they share, and what to check: from the notes
    (`given`: song_1, song_2 and artist), else as Shazam heard it, else the video's name."""
    known = given.get("artist") or next((h[1] for h in heard if h), None)
    found: list[Song] = []
    for i, title in enumerate(titles):
        told = given.get(f"song_{i + 1}", "").strip()
        song = heard[i] or from_title(title, known)
        if told:
            song = told, (song[1] if song else known or "")
        if song is None or not song[0].strip():
            raise UnnamedSong(
                f"couldn't tell which song number {i + 1} is ('{title}'): write its name next "
                f"to its link, or add a line 'song {i + 1}: ...' to the notes"
            )
        # Braces in a song's own name would read as a field of the preset's text.
        found.append((song[0].replace("{", "(").replace("}", ")"), song[1]))
    artist = given.get("artist") or shared([a for _, a in found])
    doubts = [
        f"song {i} ({song}) sounds like {singer}, not {artist}: check its link"
        for i, (song, singer) in enumerate(found, 1)
        if singer and artist and not share_singer(singer, artist)
    ]
    return found, artist, doubts


def shared(artists: list[str]) -> str:
    """The singer most of the songs have, under the shortest name they go by."""
    named = [a for a in artists if a]
    if not named:
        return ""
    return max(named, key=lambda a: (sum(share_singer(a, b) for b in named), -len(a)))


def _fill(words: str, values: dict[str, str]) -> str:
    return FIELD.sub(lambda m: values.get(m.group(1), m.group(0)), words)


def rows(spec: Songs, found: list[Song]) -> list[str]:
    """The list's rows as drawn."""
    return [
        _fill(spec.label, {"number": str(i), "song": song, "artist": artist})
        for i, (song, artist) in enumerate(found, 1)
    ]


def caption(spec: Songs, found: list[Song], artist: str) -> str:
    listed = "\n".join(f"{i}. {song}" for i, (song, _) in enumerate(found, 1))
    words = spec.caption if artist else re.sub(r"\{artist\}\s*[:,-]?\s*", "", spec.caption)
    return _fill(words, {"artist": artist, "songs": listed}).strip()


def page(preset: Preset, found: list[Song], artist: str, number: int, face) -> Preset:
    """The preset that makes song `number` of the reel, an ordinary one: its share of the
    length, {song} and {artist} (the singer they share) filled in its text, and the list of
    names as text blocks, all of one size. The intro, the title and the hook's words are the
    reel's, so only its first song has them, and the outro its last. `face` finds a font
    that can draw the words (compose.text_face)."""
    spec = preset.songs
    width, height = preset.size
    names = rows(spec, found) if spec.label.strip() else []
    room = width - 2 * MARGIN
    faces = [face(spec.font, n) for n in names]
    sizes = [
        text.fit_width([n], f, spec.size, MIN_SIZE, room) for n, f in zip(names, faces, strict=True)
    ]
    size = min(sizes, default=spec.size)
    # The numbers under one another, the list as a whole in the middle of the frame.
    widest = max((f.length(n, size) for n, f in zip(names, faces, strict=True)), default=0)
    inset = max(0, round((width - widest) / 2))
    listed = [
        TextBlock(
            text=name, font=spec.font, size=size, min_size=min(size, MIN_SIZE), max_width=room,
            color=spec.playing_color if i == number else spec.color,
            anchor="bottom", offset=height - spec.list_top - (i - 1) * spec.spacing,
            align="left", inset=inset,
        )
        for i, name in enumerate(names, 1)
    ]  # fmt: skip
    values = {"song": found[number - 1][0], "artist": artist}
    own = [b.filled(_fill(b.text, values), lambda w: _fill(w, values)) for b in preset.text_blocks]
    first, last = number == 1, number == len(found)
    framing, gap = preset.framing, preset.framing.text_gap_below
    if listed and gap is not None:  # the list's own place, not pushed down by the gap
        gap = min(gap, spec.list_top - spec.rows[1])
    return preset.model_copy(
        update={
            "name": f"{preset.name}-song-{number}",
            "min_duration": preset.min_duration / len(found),
            "max_duration": preset.max_duration / len(found),
            "trim": True,
            "text_blocks": [*own, *listed],
            "framing": framing.model_copy(update={"text_gap_below": gap}),
            "songs": spec.model_copy(update={"enabled": False}),
            "intro": preset.intro if first else None,
            "outro": preset.outro if last else None,
            "title_overlay": preset.title_overlay.model_copy(
                update={"enabled": first and preset.title_overlay.enabled}
            ),
            "hook": preset.hook.model_copy(update={"overlay": first and preset.hook.overlay}),
        }
    )


def picture_length(video: Path) -> float:
    """Seconds its picture lasts; its sound can run a few milliseconds past it."""
    out = subprocess.run(
        [get_settings().ffprobe_bin, "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=duration", "-of", "csv=p=0", str(video)],
        capture_output=True, text=True, errors="replace",
    )  # fmt: skip
    try:
        return float(out.stdout.strip().strip(","))
    except ValueError:
        return ffmpeg.probe(video).duration


def join(pieces: list[Path], dest: Path, work_dir: Path) -> list[float]:
    """The pieces end to end as `dest`, and how long each is. They come from one encoder
    with one preset's settings, so the picture is kept as it is; the sound is laid again in
    one go, each piece's exactly as long as its picture: no click or drift where they meet."""
    lengths = [picture_length(p) for p in pieces]
    listing = work_dir / "pieces.txt"
    listing.write_text(
        "".join(
            f"file '{p.resolve()}'\nduration {length:.6f}\n"
            for p, length in zip(pieces, lengths, strict=True)
        ),
        encoding="utf-8",
    )
    inputs, chains, labels = [], [], []
    for i, (piece, length) in enumerate(zip(pieces, lengths, strict=True)):
        inputs += ["-i", str(piece)]
        chains.append(
            f"[{i + 1}:a]aformat=sample_rates={audio.SAMPLE_RATE}:channel_layouts=stereo,"
            f"apad,atrim=end={length:.6f},asetpts=PTS-STARTPTS[a{i}]"
        )
        labels.append(f"[a{i}]")
    chains.append(f"{''.join(labels)}concat=n={len(pieces)}:v=0:a=1[sound]")
    ffmpeg.run(["-y", "-f", "concat", "-safe", "0", "-i", str(listing), *inputs,
                "-filter_complex", ";".join(chains), "-map", "0:v", "-map", "[sound]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "256k", "-ar", str(audio.SAMPLE_RATE),
                "-movflags", "+faststart", str(dest)])  # fmt: skip
    return lengths
