import re
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

Color = Annotated[str, StringConstraints(pattern=r"^#[0-9A-Fa-f]{6}$")]


def _installed(name: str) -> str:
    from agentic_editor.settings import get_settings

    folder = get_settings().fonts_dir
    if folder.is_dir() and not any((folder / f"{name}{ext}").exists() for ext in (".ttf", ".otf")):
        raise ValueError(f"font '{name}' is not in the fonts folder")
    return name


FontName = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$"), AfterValidator(_installed)
]
Corner = Literal["top-left", "top-right", "bottom-left", "bottom-right"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CaptionStyle(Strict):
    enabled: bool = True
    # speech: what is said, word by word. lyrics: sung lines from the isolated vocals.
    # translated: what is said, in `language`. visual: written from what is on screen.
    mode: Literal["speech", "lyrics", "translated", "visual"] = "speech"
    language: str | None = Field(default=None, description="target language for translated")
    avoid_faces: bool = True  # also keeps them off text already in the picture
    export_srt: bool = True
    font: FontName = "Anton-Regular"
    size: int = Field(default=84, ge=12, le=300)
    color: Color = "#FFFFFF"
    highlight_color: Color = "#FFE000"
    outline_color: Color = "#000000"
    outline: float = Field(default=5, ge=0, le=20)
    position: Literal["top", "middle", "bottom"] = "bottom"
    margin: int = Field(default=520, ge=0, description="px from the frame edge for top/bottom")
    words_per_line: int = Field(default=3, ge=1, le=12)
    animation: Literal["highlight", "pop", "karaoke", "none"] = "highlight"
    uppercase: bool = True


class OneLiner(Strict):
    """A single line the vision model writes about the video, burned in."""

    enabled: bool = False
    font: FontName = "OpenSans-ExtraBold"
    size: int = Field(default=64, ge=12, le=300)
    color: Color = "#FFFFFF"
    box_color: Color | None = "#000000"
    position: Literal["top", "bottom"] = "top"
    offset: int = Field(default=260, ge=0, description="px from the anchored frame edge")
    duration: float | None = Field(default=None, gt=0, description="seconds; None for all")
    max_words: int = Field(default=10, ge=2, le=20)
    hint: str = Field(default="", description="what the line should be about or sound like")
    # Stays where it is put even over faces, rather than moving a little nearer its edge.
    fixed: bool = False
    # What it is written in: a name ("Spanish") or two letters ("es"); unset, the captions'
    # language when they are translated, else whatever the model writes.
    language: str | None = Field(default=None, max_length=40)
    # Its box: across the frame with this many px left at each side, however long the words
    # (a clips page's title card); unset, as wide as the words.
    box_margin: int | None = Field(default=None, ge=0, le=500)
    box_radius: int | None = Field(default=None, ge=0, le=300, description="px; unset, the room")
    # px between the words and the box's top and bottom (and sides when it is as wide as the
    # words); unset, about a third of the size.
    box_pad: int | None = Field(default=None, ge=0, le=300)
    line_spacing: float = Field(default=1.0, ge=0.6, le=3)


class WordColor(Strict):
    """A part of a text block drawn in its own colour: the words as selected in the editor
    (any case, across lines too) and which of their places in the text it is, counted from
    0; None colours every place they stand, as in a {headline} written for each reel."""

    words: str = Field(min_length=1, max_length=500)
    color: Color
    occurrence: int | None = Field(default=None, ge=0)


class TextBlock(Strict):
    """A fixed piece of text drawn on every frame, such as a series tagline."""

    text: str
    font: FontName = "OpenSans-ExtraBold"
    size: int = Field(ge=12, le=300)
    min_size: int = Field(default=28, ge=8)
    color: Color = "#FFFFFF"
    anchor: Literal["top", "bottom"]
    offset: int = Field(ge=0, description="px from the anchored frame edge to the text top")
    max_width: int = Field(default=1000, ge=100)
    line_spacing: float = Field(default=1.0, gt=0)
    max_shrink: float = Field(
        default=1.0, gt=0, le=1, description="smallest scale allowed when making room"
    )
    # Later entries win where two cover the same letters.
    word_colors: list[WordColor] = []
    # px of outline round the letters, for text over the video (0: none).
    outline: float = Field(default=0, ge=0, le=20)
    outline_color: Color = "#000000"
    # Across the frame: each line centred, or against the left or right edge, `inset` px in.
    align: Literal["center", "left", "right"] = "center"
    inset: int = Field(default=0, ge=0, le=2000, description="px in from the edge it is aligned to")

    def filled(self, text: str, fill: Callable[[str], str]) -> "TextBlock":
        """The block showing `text`, its words in braces filled by `fill`, with its coloured
        words filled the same way, so "Song {song_number}" stays coloured as "Song 3"."""
        colors = [w.model_copy(update={"words": fill(w.words)}) for w in self.word_colors]
        return self.model_copy(update={"text": text, "word_colors": colors})


class ImageBlock(Strict):
    """A picture drawn on every frame where the preset puts it, such as a page's avatar
    and name: a file in the assets (or any path), its top-left corner in frame pixels."""

    file: str = Field(min_length=1)
    x: int = Field(ge=-4000, le=4000)
    y: int = Field(ge=-4000, le=4000)
    width: int = Field(ge=8, le=4096, description="px; the height follows the picture")
    opacity: float = Field(default=1.0, ge=0, le=1)


class Headline(Strict):
    """How the planner writes {headline} in the text blocks for each video, when the
    notes don't give it ("headline: ...")."""

    hint: str = Field(default="", description="how to write it, with examples")
    max_chars: int = Field(default=90, ge=10, le=300)
    uppercase: bool = False
    # What it is about: the song the video is of (a page of singers: no song named, no
    # headline), or whatever the video shows (game clips, news), from its title,
    # description and what is said in it, never failing for want of a song.
    about: Literal["song", "video"] = "song"
    # Watch and look up: written once the clip is heard, from what it says and what
    # Wikipedia says about the film (series, speech) it is from, not the title alone; what
    # the sources don't back is flagged for a look before posting.
    research: bool = False
    language: str = Field(default="en", pattern=r"^[a-z]{2}$")


class PostCaption(Strict):
    """The post's caption, written after every render when enabled, or when asked for from
    the video's card: about the song (from Wikipedia and Wikidata), about what the video
    shows (from watching it, what is said in it, its post's description and Wikipedia), or
    the original post's own description word for word ("original": no model writes it)."""

    enabled: bool = False
    about: Literal["song", "video", "original"] = "song"
    language: str = Field(default="en", pattern=r"^[a-z]{2}$")
    style: str = Field(default="", description="how to write it; empty for the default")
    min_words: int = Field(default=150, ge=10, le=1000)
    max_words: int = Field(default=220, ge=10, le=1000)
    # A line put above a song's caption, then a blank line: {song}, {artist} and {year}
    # filled in ("🎵 {song} — {artist} - {year}"); a year that can't be found goes with what
    # stands before it. Empty: none. Not counted in min_words and max_words.
    first_line: str = Field(default="", max_length=200)

    @property
    def copies(self) -> bool:
        """Written after every render as the original post's description, word for word."""
        return self.enabled and self.about == "original"


# The post caption a download-only preset writes unless it says otherwise.
DOWNLOAD_CAPTION = PostCaption(enabled=True, about="video")


class TitleOverlay(Strict):
    enabled: bool = False
    font: FontName = "Anton-Regular"
    size: int = Field(default=72, ge=12, le=300)
    color: Color = "#FFFFFF"
    box_color: Color | None = "#000000"
    offset: int = Field(default=300, ge=0, description="px from the top of the frame")
    duration: float = Field(default=3.0, gt=0)


class Hook(Strict):
    enabled: bool = True
    overlay: bool = False
    # Choose where the reel starts for the strongest first seconds.
    optimize: bool = True
    # Versions per video, each from a different strong segment, for comparing hooks.
    variants: int = Field(default=1, ge=1, le=5)


class Logo(Strict):
    file: str | None = None
    position: Corner = "top-right"
    opacity: float = Field(default=0.85, ge=0, le=1)
    width: int = Field(default=160, ge=16)
    margin: int = Field(default=48, ge=0)


class OwnWatermark(Strict):
    """Your own mark on every video, such as the page's name ("@oldsongs") or its logo, or
    both (the picture above the words), where you put it. Set by hand: the style learner
    never writes it. x and y are shares of the room beside the mark: 0 is flush with the
    left (top) edge, 1 with the right (bottom), 0.5 the middle."""

    enabled: bool = False
    text: str = Field(default="", max_length=80)
    file: str | None = Field(default=None, description="a picture in the assets")
    font: FontName = "Montserrat-Bold"
    size: int = Field(default=42, ge=8, le=400)
    color: Color = "#FFFFFF"
    outline: float = Field(default=2.0, ge=0, le=20)
    outline_color: Color = "#000000"
    width: int = Field(default=180, ge=8, le=4096, description="the picture's, in px")
    opacity: float = Field(default=0.6, ge=0.05, le=1)
    x: float = Field(default=0.5, ge=0, le=1)
    y: float = Field(default=0.75, ge=0, le=1)


class Track(Strict):
    """A song for a preset's background music, and the credit its licence asks for, put
    under the post's caption of the reels it plays in."""

    file: str = Field(min_length=1)
    credit: str = Field(default="", max_length=500)


class Music(Strict):
    file: str | None = None
    # One of these instead of `file`, picked at random for each reel.
    tracks: list[Track] = Field(default=[], max_length=100)
    volume_db: float = Field(default=-20, ge=-60, le=0)
    ducking: bool = True


class Framing(Strict):
    mode: Literal["smart", "face", "center", "none"] = "smart"
    background: Color = "#000000"
    # A picture behind everything, filling the frame (a file in the assets), instead of
    # the colour: a page's starry sky, a paper texture.
    background_image: str | None = None
    # Take the background colour from the footage instead, toned to keep text readable.
    auto_background: bool = False
    crop_black_bars: bool = False
    picture_width: float = Field(
        default=1.0,
        ge=0.3,
        le=1.0,
        description="share of the frame width the whole picture "
        "takes when it isn't cropped (mode none)",
    )
    # Moves a picture shown whole (mode none) from where it goes, px right and down
    # (negative: left and up); it never leaves the frame, nor the rows between the text
    # above and below it, so the text stays where it is.
    picture_x: int = Field(default=0, ge=-4000, le=4000)
    picture_y: int = Field(default=0, ge=-4000, le=4000)
    # The text above and below the picture (its blocks, a whole-reel one-liner) moves up
    # and down with it; off, the text stays and what of the picture runs into it is cut.
    text_follows_video: bool = True
    # A picture shown whole (mode none) goes in the middle of the frame, top to bottom,
    # each video as it comes (a tall one and a wide one land differently); picture_y
    # doesn't apply then. The text that follows the video keeps its gap to it. On by
    # default (owner, 2026-11-12); a preset that moves its picture (picture_y) and says
    # nothing of this keeps its own place (see _own_place).
    picture_center: bool = True
    smoothing: float = Field(default=0.8, ge=0, le=0.99)
    # Smart framing keeps where the picture moves too, not only faces and the vision
    # model's must-keep items: for footage whose point is an action (a fall, a trick).
    keep_action: bool = False
    # Smart framing only for a video with text of its own on it (another page's title or
    # captions), and that text cropped away; a video without any is shown whole, as it
    # came (mode none). Only with mode smart.
    only_with_text: bool = False
    text_gap_above: int | None = 0
    text_gap_below: int | None = 130
    # Rows of the frame, top and bottom, a picture shown whole goes in, cut to fill them
    # at the frame's width, as it would between text blocks: the same picture with no text.
    picture_rows: tuple[int, int] | None = None
    # Rounded corners on a picture shown whole, filled with corner_color (the background
    # when unset).
    corner_radius: int = Field(default=0, ge=0, le=200)
    corner_color: Color | None = None

    @model_validator(mode="before")
    @classmethod
    def _own_place(cls, data):
        """A preset saved before centring was the default, with its picture moved up or
        down by hand, keeps that place rather than being centred over it."""
        if isinstance(data, dict) and "picture_center" not in data and data.get("picture_y"):
            data = {**data, "picture_center": False}
        return data


class Grade(Strict):
    """Colour for the picture: a light automatic correction, a look, a .cube LUT."""

    auto: bool = False
    look: Literal[
        "none", "natural", "warm", "cool", "teal-orange", "film", "moody", "vivid", "mono", "faded"
    ] = "none"
    lut: str | None = Field(default=None, description=".cube file in the assets folder")
    strength: float = Field(default=1.0, ge=0, le=1, description="how much of the look/LUT")


class Watermarks(Strict):
    """Logos, channel names and usernames burnt into the source get blurred out."""

    blur: bool = True
    strength: float = Field(
        default=18, ge=2, le=60, description="smallest blur radius, in source pixels"
    )
    # A picture fitted between the preset's text loses the rows its own text (burnt-in
    # lyrics, a logo) sits in along its top and bottom; off keeps that text in view.
    cut_text: bool = True


class Audio(Strict):
    # speech: only what someone says; a song, sung or not, is taken out, and a video
    # with nobody talking comes out silent.
    source: Literal["original", "vocals", "speech"] = "original"
    highpass_hz: int = Field(default=0, ge=0, le=2000)
    loudness_lufs: float = Field(default=-14.0, ge=-40, le=-5)
    # The limiter can't hold peaks above 0 dB or below -24 dB.
    true_peak_db: float = Field(default=-1.5, ge=-20, le=0)
    fade_in: float = Field(default=0.03, ge=0)
    fade_out: float = Field(default=0.25, ge=0)
    # What is sung or said, for the speech recognition (two letters, "es"); unset, it
    # tells by itself, and can take a Spanish song for an Italian one.
    language: str | None = Field(default=None, pattern=r"^[a-z]{2}$")


class BeatSync(Strict):
    """Musical timing: start and end on the beat, and an optional pulse on each bar."""

    snap_trims: bool = False
    pulse: bool = False
    pulse_scale: float = Field(default=1.04, ge=1.0, le=1.2)
    pulse_on: Literal["bar", "beat"] = "bar"


class Silence(Strict):
    """What counts as silence, used to trim a silent start or end; never to cut inside."""

    threshold_db: float = Field(default=-35.0, le=0)
    min_duration: float = Field(default=0.4, gt=0)


class Upscale(Strict):
    """A preset that only makes the video bigger and sharper (upscale/): no cut, text,
    framing, grade or sound change; the rest of the preset is left unused."""

    enabled: bool = False
    size: Literal["1080p", "1440p", "4k"] = "1080p"  # the output's short side
    # How much of GFPGAN's redrawn face is laid over the upscaled one; 0 leaves faces be.
    faces: float = Field(default=0.5, ge=0, le=1)
    # Real-ESRGAN's denoise strength: 0 keeps grain and texture, 1 smooths most.
    denoise: float = Field(default=0.5, ge=0, le=1)
    # hevc10: HEVC 10-bit at constant quality, the cleanest picture (no banding); h264:
    # 8-bit H.264, for players and sites that don't take HEVC.
    codec: Literal["hevc10", "h264"] = "hevc10"


class Split(Strict):
    """Instruments against vocals: the reel's one stretch in two panels of one size, one
    above the other, each cut to fill the frame's width. The first part plays in the top
    panel with the whole sound, the rest in the bottom panel with the vocals only; the
    panel not playing holds its frame (the bottom one the first of its part, the top one
    the last of its), so the two meet where the sound changes. Each panel has its label."""

    enabled: bool = False
    # Share of the reel heard with the instruments; moved to the nearest pause in the
    # singing, so no word is cut in two.
    switch: float = Field(default=0.35, ge=0.1, le=0.9)
    top: int = Field(default=440, ge=0, le=4000, description="px, where the top panel starts")
    height: int = Field(default=740, ge=100, le=4000, description="px, each panel's")
    first_label: str = Field(default="100% instruments", max_length=80)
    second_label: str = Field(default="0% instruments", max_length=80)
    font: FontName = "Rubik-Bold"
    size: int = Field(default=48, ge=8, le=300)
    color: Color = "#81FCE5"
    outline: float = Field(default=4, ge=0, le=20)
    outline_color: Color = "#000000"
    label_x: int = Field(default=106, ge=0, le=4000, description="px from the panel's left")
    label_y: int = Field(default=42, ge=0, le=4000, description="px from the panel's top")

    @property
    def rows(self) -> tuple[int, int]:
        """The top panel's rows; the bottom panel's follow straight on."""
        return self.top, self.top + self.height


class Songs(Strict):
    """Songs to compare, one after another in one reel (songs.py): a job takes `count`
    videos, one a song, and plays the best stretch of each with its own sound, the reel's
    length shared out between them. Every song's picture goes in the same rows, and the
    songs' names are listed under it, the one playing in its own colour."""

    enabled: bool = False
    count: int = Field(default=3, ge=2, le=5, description="how many songs, one link each")
    top: int = Field(default=440, ge=0, le=4000, description="px, where the picture starts")
    height: int = Field(default=760, ge=100, le=4000, description="px, the picture's")
    # A row of the list: {number}, {song} and {artist}.
    label: str = Field(default="{number}. {song}", max_length=80)
    font: FontName = "Rubik-Bold"
    size: int = Field(default=56, ge=12, le=300)
    color: Color = "#A9A4C9"
    playing_color: Color = "#81FCE5"
    list_top: int = Field(default=1280, ge=0, le=4000, description="px, the first row's top")
    spacing: int = Field(default=92, ge=20, le=600, description="px from one row to the next")
    # The post's caption: {artist}, and {songs} for the numbered list. Empty: none.
    caption: str = Field(
        default="{artist}: which one is your favourite?\n\n{songs}\n\n"
        "Write the number in the comments.",
        max_length=2000,
    )

    @property
    def rows(self) -> tuple[int, int]:
        """The picture's rows."""
        return self.top, self.top + self.height


class Facecam(Strict):
    """Streamer clips: the streamer's camera, found in the stream's picture (a box over the
    game, see analysis/facecam.py), in a panel at the top, and the game in the panel under
    it, both the frame's width. A clip whose picture is all camera (just chatting), or with
    no camera found, follows the streamer's face across the whole frame instead."""

    enabled: bool = False
    top: int = Field(default=0, ge=0, le=4000, description="px, where the camera panel starts")
    camera: int = Field(default=760, ge=100, le=4000, description="px, the camera panel's height")
    gap: int = Field(default=0, ge=0, le=1000, description="px between the panels")
    # px, the game panel's height; None: down to the frame's bottom.
    game: int | None = Field(default=None, ge=100, le=4000)
    # Where across the stream's picture the game panel looks: 0 left, 0.5 middle, 1 right.
    # It moves off the camera when the camera would show in it.
    focus: float = Field(default=0.5, ge=0, le=1)
    # The camera's place in the stream's picture, set by hand (left, top, width, height,
    # as shares of the picture); None: found in each clip.
    box: tuple[float, float, float, float] | None = None

    def rows(self, height: int) -> tuple[tuple[int, int], tuple[int, int]]:
        """The camera panel's rows and the game panel's, in a frame `height` px tall."""
        camera = (self.top, self.top + self.camera)
        start = camera[1] + self.gap
        return camera, (start, start + self.game if self.game else height)

    @field_validator("box")
    @classmethod
    def _box_inside(cls, value):
        if value is not None:
            left, top, width, height = value
            if not (0 <= left < 1 and 0 <= top < 1 and width >= 0.02 and height >= 0.02
                    and left + width <= 1.0001 and top + height <= 1.0001):  # fmt: skip
                raise ValueError(
                    "facecam.box: left, top, width, height must be shares of the picture"
                )
        return value


class Retext(Strict):
    """For a download-only preset (left unused by the others): the white caption box a clips
    page put over the middle of the reel, written again in other words (same meaning, names
    and facts) and drawn in a new box of the same look over it (retext.py). A reel without
    such a box comes as it was."""

    enabled: bool = False
    font: FontName = "Inter-SemiBold"  # clips pages' boxes are a semibold sans
    # How the new words should read, for the writer ("short and punchy", "in Spanish").
    hint: str = Field(default="", max_length=500)


class Parts(Strict):
    """One long video as consecutive parts, each its own reel, together all of it (parts.py):
    the whole picture, its own sound, the part's label and the page's name on every frame,
    and the label as its post caption. Nothing is trimmed, cropped or captioned."""

    enabled: bool = False
    # No part is shorter or longer than this many seconds, where the video's length allows
    # it; each ends at a pause between the two, never mid-sentence.
    shortest: int = Field(default=90, ge=10, le=600)
    longest: int = Field(default=150, ge=20, le=900)
    # {part} is the part's number, {parts} how many there are.
    label: str = Field(default="Part {part}", max_length=60)
    # The last part's label instead; empty: numbered like the rest.
    last_label: str = Field(default="Last Episode", max_length=60)
    caption: str = Field(default="Part {part}", max_length=2000, description="the post's")
    # Your page's name on every frame, on the right above the picture (over its top right
    # corner when the picture fills the frame); empty: none.
    page_name: str = Field(default="", max_length=60)
    font: FontName = "Inter-SemiBold"
    size: int = Field(default=40, ge=8, le=300, description="the label's")
    page_size: int = Field(default=30, ge=8, le=300)
    color: Color = "#FFFFFF"
    outline: float = Field(default=2, ge=0, le=20)
    outline_color: Color = "#000000"
    # Bottom: centred just under the picture (owner, 2026-12-10), not on it, where a video
    # carries its own subtitles; top left: above it. Either way beside the picture where
    # the frame has room, else on it (render/parts.py).
    position: Literal["top-left", "bottom"] = "bottom"
    offset: int = Field(default=52, ge=0, le=4000, description="px from the bottom to the label")
    margin: int = Field(default=28, ge=0, le=2000, description="px round the corner texts")
    # Logos, channel names and usernames burnt into the video are blurred in every part
    # (owner, 2026-12-11), each one the vision model is sure is one (watermarks.py); the
    # blur's strength is watermarks.strength. Its own switch, not watermarks.blur: parts
    # saved before this carry the blur:false that turning parts on wrote there.
    blur: bool = True

    @model_validator(mode="before")
    @classmethod
    def _length_is_now_a_range(cls, data: object) -> object:
        # Older files gave one length to aim at; parts strayed up to a third from it.
        if isinstance(data, dict) and "length" in data:
            data = dict(data)
            length = data.pop("length")
            if isinstance(length, int | float) and not isinstance(length, bool):
                data.setdefault("shortest", max(10, round(0.75 * length)))
                data.setdefault("longest", min(900, round(1.25 * length)))
        return data

    @model_validator(mode="after")
    def _range_in_order(self) -> "Parts":
        if self.shortest > self.longest:
            raise ValueError("the shortest part is longer than the longest")
        return self


class Preset(Strict):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    label: str
    platform: str = "instagram_reels"
    aspect_ratio: str = "9:16"
    resolution: str = "1080x1920"
    fps: int = Field(default=30, ge=12, le=60)
    min_duration: float = Field(gt=0)
    max_duration: float = Field(gt=0)
    # False keeps the whole video: it isn't cut to min/max_duration and its opening isn't
    # moved. Set for a job whose person chose not to trim it (Job.trim).
    trim: bool = True
    # Only download: the video as it came, whole and unedited (no cut, text, framing,
    # grade or sound change), as an MP4 any phone plays; the rest of the preset is unused.
    download_only: bool = False
    captions: CaptionStyle = CaptionStyle()
    hook: Hook = Hook()
    title_overlay: TitleOverlay = TitleOverlay()
    one_liner: OneLiner = OneLiner()
    text_blocks: list[TextBlock] = []
    # Words in braces in the text filled with a random whole number for each reel, low to
    # high both included: {"day": (1, 100)}. A line "day: 5" in the job's notes still wins.
    random_fields: dict[str, tuple[int, int]] = {}
    images: list[ImageBlock] = []
    # When neither the video's name nor the notes say the {song} and {artist}, recognise
    # them from its sound (shazam.py); still nothing, and the job asks for them. On unless
    # a preset turns it off: an Instagram reel's name ("Video by <account>") never says them.
    auto_name: bool = True
    headline: Headline = Headline()
    post_caption: PostCaption = PostCaption()
    logo: Logo = Logo()
    watermark: OwnWatermark = OwnWatermark()
    intro: str | None = None
    outro: str | None = None
    music: Music = Music()
    silence: Silence = Silence()
    beat_sync: BeatSync = BeatSync()
    zoom_punch_ins: bool = False
    framing: Framing = Framing()
    watermarks: Watermarks = Watermarks()
    grade: Grade = Grade()
    audio: Audio = Audio()
    bitrate_mbps: float = Field(default=12.0, gt=0, le=100)
    style_notes: str = ""
    upscale: Upscale = Upscale()
    split: Split = Split()
    songs: Songs = Songs()
    facecam: Facecam = Facecam()
    retext: Retext = Retext()
    parts: Parts = Parts()

    @model_validator(mode="before")
    @classmethod
    def _drop_retired_keys(cls, data: object) -> object:
        # Every edit is now one continuous stretch of the source, so the settings that
        # spliced several clips or cut pauses out are gone. Older files still load.
        if isinstance(data, dict):
            data = {k: v for k, v in data.items() if k != "clip_count"}
            silence = data.get("silence")
            if isinstance(silence, dict):
                data["silence"] = {k: v for k, v in silence.items() if k != "max_pause"}
            elif silence is None:
                data.pop("silence", None)  # a section left empty once max_pause went
            # A download-only preset writes the post's caption, about what the video shows,
            # unless it says otherwise: the video comes as it was, ready to post with one.
            if data.get("download_only") is True and "post_caption" not in data:
                data["post_caption"] = DOWNLOAD_CAPTION.model_dump()
            # Parts keep every second and every pixel: what would cut, cover or move the
            # video is off, and each part's caption is the preset's own (Parts.caption).
            parts = data.get("parts")
            if isinstance(parts, dict) and parts.get("enabled") is True:
                for key, off in (
                    ("captions", {"enabled": False}),
                    (
                        "hook",
                        {"enabled": False, "overlay": False, "optimize": False, "variants": 1},
                    ),
                    ("watermarks", {"blur": False}),
                    ("title_overlay", {"enabled": False}),
                    ("one_liner", {"enabled": False}),
                    ("post_caption", {"enabled": False}),
                ):
                    section = data.get(key) if isinstance(data.get(key), dict) else {}
                    data[key] = {**section, **off}
                data["zoom_punch_ins"] = False
            # Two panels need the picture shown whole in the top one's rows, and the vocals
            # separated from the whole sound.
            split = data.get("split")
            if isinstance(split, dict) and split.get("enabled") is True:
                top = split.get("top", Split().top)
                height = split.get("height", Split().height)
                framing = data.get("framing") if isinstance(data.get("framing"), dict) else {}
                data["framing"] = {
                    **framing, "mode": "none", "picture_rows": [top, top + height],
                    "picture_center": False, "picture_x": 0, "picture_y": 0,
                }  # fmt: skip
                sound = data.get("audio") if isinstance(data.get("audio"), dict) else {}
                data["audio"] = {**sound, "source": "vocals"}
            # Every song's picture goes in the same rows, and the post's caption lists them.
            songs = data.get("songs")
            if isinstance(songs, dict) and songs.get("enabled") is True:
                top = songs.get("top", Songs().top)
                height = songs.get("height", Songs().height)
                framing = data.get("framing") if isinstance(data.get("framing"), dict) else {}
                data["framing"] = {
                    **framing, "mode": "none", "picture_rows": [top, top + height],
                    "picture_center": False, "picture_x": 0, "picture_y": 0,
                }  # fmt: skip
                for key, off in (("hook", {"variants": 1}), ("post_caption", {"enabled": False})):
                    section = data.get(key) if isinstance(data.get(key), dict) else {}
                    data[key] = {**section, **off}
            # Panels fill the frame; a clip without a camera box follows the streamer's
            # face across the whole frame (the text stays where the preset puts it).
            facecam = data.get("facecam")
            if isinstance(facecam, dict) and facecam.get("enabled") is True:
                framing = data.get("framing") if isinstance(data.get("framing"), dict) else {}
                data["framing"] = {
                    **framing, "mode": "face", "picture_center": False,
                    "picture_x": 0, "picture_y": 0, "picture_rows": None,
                }  # fmt: skip
        return data

    @field_validator("random_fields")
    @classmethod
    def _random_ranges(cls, value: dict[str, tuple[int, int]]) -> dict[str, tuple[int, int]]:
        for name, (low, high) in value.items():
            if not re.fullmatch(r"\w+", name) or name in {"song", "artist", "headline"}:
                raise ValueError(f"random_fields can't fill {{{name}}}")
            if not -1_000_000 <= low <= high <= 1_000_000:
                raise ValueError(f"random_fields {name}: the low number must not be above the high")
        return value

    @field_validator("resolution")
    @classmethod
    def _resolution_format(cls, value: str) -> str:
        if not re.fullmatch(r"[1-9]\d{1,3}x[1-9]\d{1,3}", value):
            raise ValueError("resolution must look like 1080x1920")
        if any(not 16 <= int(side) <= 4096 for side in value.split("x")):
            raise ValueError("resolution must be between 16 and 4096 px on each side")
        return value

    @field_validator("aspect_ratio")
    @classmethod
    def _aspect_format(cls, value: str) -> str:
        if not re.fullmatch(r"[1-9]\d*:[1-9]\d*", value):
            raise ValueError("aspect_ratio must look like 9:16")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> "Preset":
        if self.min_duration > self.max_duration:
            raise ValueError("min_duration is longer than max_duration")
        w, h = self.size
        if w % 2 or h % 2:
            raise ValueError("resolution must use even numbers")
        num, _, den = self.aspect_ratio.partition(":")
        if abs(w / h - float(num) / float(den)) > 0.01:
            raise ValueError(f"resolution {self.resolution} does not match {self.aspect_ratio}")
        if self.parts.enabled:
            for other, on in (
                ("only download", self.download_only),
                ("only upscale", self.upscale.enabled),
                ("two panels (split)", self.split.enabled),
                ("songs one after another", self.songs.enabled),
                ("the facecam layout", self.facecam.enabled),
            ):
                if on:
                    raise ValueError(f"cutting into parts can't be on together with {other}")
        if self.songs.enabled:
            for other, on in (
                ("only download", self.download_only),
                ("only upscale", self.upscale.enabled),
                ("two panels (split)", self.split.enabled),
                ("the facecam layout", self.facecam.enabled),
            ):
                if on:
                    raise ValueError(f"songs one after another can't be on together with {other}")
            if any("{headline}" in block.text for block in self.text_blocks):
                raise ValueError("songs one after another: write the text itself, not {headline}")
            last = self.songs.list_top + (self.songs.count - 1) * self.songs.spacing
            if self.songs.top + self.songs.height > h or last + self.songs.size > h:
                raise ValueError("songs: the picture or the list of names runs off the frame")
            if self.songs.label.strip() and self.songs.list_top < self.songs.rows[1]:
                raise ValueError(
                    f"songs: the list starts at {self.songs.list_top} px, over the picture, "
                    f"which ends at {self.songs.rows[1]} px"
                )
        if self.facecam.enabled:
            if self.split.enabled:
                raise ValueError("facecam and split can't both be on: each lays out the panels")
            _, game = self.facecam.rows(h)
            if game[1] > h or game[1] - game[0] < 100:
                raise ValueError(
                    f"facecam: the camera panel ({self.facecam.camera} px from row "
                    f"{self.facecam.top}) and the game panel run off the {h} px frame"
                )
        if self.split.enabled and self.split.top + 2 * self.split.height > h:
            raise ValueError(
                f"split: two panels {self.split.height} px tall from row {self.split.top} "
                f"run off the {h} px frame"
            )
        captions = self.captions
        drawn = captions.position != "middle" and not self.parts.enabled
        if drawn and captions.margin + captions.size > h:
            raise ValueError(f"captions.margin {captions.margin} puts the captions off the frame")
        for name, overlay in (("title_overlay", self.title_overlay), ("one_liner", self.one_liner)):
            if not self.parts.enabled and overlay.offset + overlay.size > h:
                raise ValueError(f"{name}.offset {overlay.offset} puts it off the frame")
        rows = self.framing.picture_rows
        if rows is not None and not (rows[0] >= 0 and rows[0] + h // 4 <= rows[1] <= h):
            raise ValueError(
                f"framing.picture_rows {list(rows)} must be top, bottom inside the frame, "
                f"at least {h // 4} px apart"
            )
        for block in self.text_blocks:
            if block.offset > h or (block.anchor == "top" and block.offset + block.size > h):
                raise ValueError(f"text block offset {block.offset} puts it off the frame")
        return self

    @property
    def size(self) -> tuple[int, int]:
        w, _, h = self.resolution.partition("x")
        return int(w), int(h)


def load_preset(path: Path) -> Preset:
    return Preset.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def load_presets(directory: Path) -> dict[str, Preset]:
    presets = {}
    for path in sorted(directory.glob("*.yaml")):
        preset = load_preset(path)
        if preset.name != path.stem:
            raise ValueError(f"{path.name}: name '{preset.name}' must match the file name")
        presets[preset.name] = preset
    return presets


def save_preset(preset: Preset, directory: Path) -> Path:
    path = directory / f"{preset.name}.yaml"
    data = preset.model_dump(mode="json", exclude_defaults=False)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path


# The Parts tab makes its jobs with this shipped preset, the tab's choices laid over its
# parts settings: the person there chooses no preset.
PARTS_TAB = "story-parts-9x16"
# The tab's preset before parts came out vertical (owner, 2026-12-09: every output 9:16).
# Still shipped: the tab's earlier jobs and people's copies of it are made with it, as wide
# as they were, so a part made again matches the parts beside it.
PARTS_TAB_BEFORE = ("story-parts-16x9",)
PARTS_TABS = (PARTS_TAB, *PARTS_TAB_BEFORE)
PARTS_TAB_LABEL = "Parts"
# What the tab lets a person choose; the rest (font, size, colours) is the shipped preset's.
PARTS_CHOICES = ("shortest", "longest", "label", "last_label", "position", "page_name")


def parts_base(name: str = PARTS_TAB) -> Path:
    from agentic_editor.settings import ROOT

    return ROOT / "presets" / f"{name}.yaml"


def parts_tab(choices: dict | None = None, name: str = PARTS_TAB) -> Preset:
    """The preset a job started on the Parts tab is made with (Job.parts holds its
    `choices`), checked as any preset's parts are. `name`: the tab's preset when the job
    was started, for a job from before it changed (PARTS_TAB_BEFORE)."""
    base = load_preset(parts_base(name))
    chosen = {k: v for k, v in (choices or {}).items() if k in PARTS_CHOICES}
    spec = Parts.model_validate({**base.parts.model_dump(), **chosen, "enabled": True})
    return base.model_copy(update={"label": PARTS_TAB_LABEL, "parts": spec})


def hidden(preset: Preset) -> bool:
    """Whether a preset is left out of the lists a person picks one from: one that cuts a
    video into parts, which the Parts tab is for. It still loads and runs by its name, so
    the jobs made with it and people's copies of it keep working."""
    return preset.parts.enabled


def takes_one(preset: Preset) -> bool:
    """Whether a preset makes a reel out of one video, cut to its length: what the feeds,
    the clipper and the researcher hand it."""
    return not (
        preset.download_only
        or preset.upscale.enabled
        or preset.parts.enabled
        or preset.songs.enabled
    )


def pickable(presets: dict[str, Preset]) -> dict[str, Preset]:
    return {name: preset for name, preset in presets.items() if not hidden(preset)}
