"""An animation's post caption: three short paragraphs about the reel, then its hashtags.

The owner asked for it on World map reels ("english mein three paragraphs about the video"),
then for every animation ("sabhi ke liye aise hi instagram par daalne wala appropriate
captions", 2026-12-01). It is written from the finished plan, after a draft or a change,
so it tells only what the reel shows: checked in code (a name or number the reel doesn't
have, not three paragraphs, no question for the comments, too long), sent back once, and
when it is still wrong, or the model gives nothing, put together from the plan here.

A reel made to a song carries its credit line, "(Song credit: <song>, <singer>)", written
here from the plan, never by the model. World map reels add their own checks
(mapwriter.describe).
"""

import json
import logging
import re
from collections.abc import Callable
from contextlib import contextmanager

from agentic_editor.animate.plan import Plan
from agentic_editor.llm import LLMError

log = logging.getLogger(__name__)

SCHEMA = {
    "type": "object",
    "properties": {
        "paragraphs": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 3},
        "hashtags": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 16},
    },
    "required": ["paragraphs", "hashtags"],
}
LIMIT = 2200  # Instagram's
# A caption is a few hundred tokens; a model stuck repeating itself stops here, not after
# minutes (gemma ran 8192 tokens on one, 2026-12-01).
TOKENS = 1200
TRIES = 2
MOST_TAGS = 15
# A request about the caption itself: a change passes the person's words on for it.
ABOUT_CAPTION = re.compile(r"\b(caption|description|hashtags?|paragraphs?)\b", re.I)
# The third paragraph asks something of the people watching.
ASKS = re.compile(r"\?|\bcomment|\btag\b", re.I)

# Kokoro's voices start with their language's letter: a reel spoken in Spanish gets a
# Spanish caption, every other one (and one with no voice) an English one.
VOICE_LANGUAGE = {
    "a": "English", "b": "English", "e": "Spanish", "f": "French", "h": "Hindi",
    "i": "Italian", "j": "Japanese", "p": "Portuguese", "z": "Chinese",
}  # fmt: skip

GUIDE = """You write the Instagram caption of an animated reel, in {language}: exactly three
short paragraphs, then hashtags.
- Paragraph 1 (1-2 sentences): what the reel is about, said so people want to watch it to the
  end.
- Paragraph 2 (2-3 sentences): what the reel shows or tells: its key moments or facts, taken
  from the reel below. Add no facts, names or numbers it doesn't have.
- Paragraph 3 (1-2 sentences): a question for people to answer in the comments, and an
  invitation to follow for more.
- Plain text: no hashtags in the paragraphs, at most one emoji in the whole caption.
- hashtags: 6-10 tags without spaces about the reel's topic, then #animation #reels.
"""
SONG_GUIDE = """You write the Instagram caption of an animated reel told to a song, in the
song's own language (English for an English song, Spanish for a Spanish song, Hinglish in
Latin letters for a Hindi song): exactly three short paragraphs, then hashtags.
- Paragraph 1 (1-2 sentences): the feeling of the reel's story, so people stop and watch.
- Paragraph 2 (2-3 sentences): what the story shows, its people and moments, taken from the
  reel below. Add nothing it doesn't have.
- Paragraph 3 (1-2 sentences): like "Sound on 🎧 | Tag someone who...", and a question for
  the comments.
- One or two emoji in the whole caption. Never say the singer made the reel, and don't write
  the song's credit (it is added after your paragraphs).
- hashtags: 6-10 tags without spaces about the story's theme and feeling. No names in them:
  the song's and the singer's tags are added from its credit.
"""
BASE_TAGS = ("#animation", "#reels")
SONG_TAGS = ("#animation", "#animatedreel", "#storytelling", "#reels")


@contextmanager
def capped(llm, most: int = TOKENS):
    """The model's answers capped at `most` tokens while inside, and not asked again with
    more room when cut off (OllamaClient.longer_reply, which a reel's plan wants): a caption
    that long is a model repeating itself."""
    saved = {
        name: getattr(llm, name) for name in ("max_reply", "longer_reply") if hasattr(llm, name)
    }
    if "max_reply" in saved:
        llm.max_reply = most
    if "longer_reply" in saved:
        llm.longer_reply = None
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(llm, name, value)


def paragraph(text) -> str:
    """One paragraph on one line, without hashtags."""
    return " ".join(re.sub(r"#\w+", " ", str(text)).split())


def tag_line(given, first: tuple[str, ...] = (), last: tuple[str, ...] = (),
             most: int = MOST_TAGS) -> str:  # fmt: skip
    """`first`, then the model's tags, then `last`, each once and without spaces. A model
    may send them all in one string ("#maps #countries ..."), or "#a#b"."""
    tags: list[str] = []
    for word in (w for g in [*first, *(given or []), *last] for w in re.split(r"[\s#,]+", str(g))):
        tag = "#" + re.sub(r"[^\w]", "", word.lower())
        # A tag runs on past 30 letters only when a model's own tokens leak into it.
        if 2 < len(tag) <= 31 and "toolcall" not in tag.replace("_", "") and tag not in tags:
            tags.append(tag)
    kept = [t for t in tags if t not in last][: max(0, most - len(last))]
    return " ".join([*kept, *(t for t in last if t in tags)])


def write(
    llm,
    guide: str,
    user: str,
    check: Callable[[list[str]], list[str]],
    finish: Callable[[list[str], object], str],
    fallback: Callable[[object], str],
) -> str:
    """The caption the model writes for `user` under `guide`: three paragraphs that
    `check` finds nothing wrong with (its words go back to the model once), put together
    by `finish(paragraphs, tags)`; `fallback(tags)` when there is none."""
    messages = [{"role": "system", "content": guide}, {"role": "user", "content": user}]
    tags = None
    for _ in range(TRIES):
        try:
            with capped(llm):
                reply = llm.chat_json(messages, SCHEMA, temperature=0.6)
        except LLMError as exc:
            log.warning("writing the post caption failed: %s", str(exc)[:200])
            break
        if not isinstance(reply, dict):
            break
        paragraphs = [p for p in map(paragraph, reply.get("paragraphs") or []) if p]
        tags = reply.get("hashtags") if isinstance(reply.get("hashtags"), list) else None
        if len(paragraphs) != 3:
            problems = ["Write exactly three paragraphs."]
        else:
            problems = check(paragraphs)
            if not ASKS.search(paragraphs[2]):
                problems.append("The third paragraph must ask people a question for the comments.")
            written = finish(paragraphs, tags)
            if not problems and len(written) <= LIMIT:
                return written
            if len(written) > LIMIT:
                problems.append(f"Keep it under {LIMIT} characters.")
        why = " ".join(problems)
        log.info("post caption sent back: %s", why)
        messages = [
            *messages,
            {"role": "assistant", "content": json.dumps(reply, ensure_ascii=False)},
            {"role": "user", "content": why + " Answer with the whole caption again."},
        ]
    return fallback(tags)


# ---- any animation but a World map reel --------------------------------------------------


def song_of(plan: Plan) -> tuple[str, str] | None:
    """The song a reel is made to, (title, singer): a Song story's or a Singer edit's."""
    for made in (plan.song, plan.singer):
        if made is not None and (made.title or "").strip():
            return made.title.strip(), (made.artist or "").strip()
    return None


CREDIT = re.compile(r"\(Song credit:(?:[^()\n]|\([^()\n]*\))*\)")


def _messy(title: str) -> bool:
    """A title that is a video's credits, not the song's name ("Namit M,Nitesh T| Ranbir K")."""
    return "|" in title or len(title) > 60 or title.count(",") >= 2


def credit(plan: Plan) -> str:
    """The song's credit line: the one the reel's writer put in its caption (it names the
    singers as people know them), else the song and singer as found, else what the person
    typed when the found title is a video's credits."""
    if found := CREDIT.search(plan.caption or ""):
        return found.group()
    song = song_of(plan)
    if song is None:
        return ""
    title, artist = song
    if _messy(title):
        typed = getattr(plan.song, "query", "") or title
        title = " ".join(re.sub(r"\s*[(\[][^)\]]*[)\]]", " ", typed).split()) or title
        artist = "" if _messy(artist) or artist in title else artist
    return f"(Song credit: {title}, {artist})" if artist else f"(Song credit: {title})"


def song_tags(plan: Plan) -> tuple[str, ...]:
    """The song's and singers' tags, from its credit line (a model once tagged Billy Joel's
    "Piano Man" #steveperry)."""
    line = credit(plan).removeprefix("(Song credit:").removesuffix(")")
    line = re.sub(r"\([^)]*\)", " ", line)  # "(Original Mix)"
    return tuple(
        "#" + re.sub(r"[^\w]", "", name.lower()) for name in re.split(r",|&|\bfeat\.?\b", line)
        if re.sub(r"[^\w]", "", name)
    )  # fmt: skip


def _shown(plan: Plan) -> list[str]:
    """What the reel says and shows, scene by scene, as the model is told it."""
    lines = []
    for scene in plan.scenes:
        v = scene.visual
        seen = [v.text, v.highlight, v.kicker, v.value, v.detail, v.by, v.answer]
        seen += [i.text for i in v.items]
        on_screen = " / ".join(t.strip() for t in seen if t and t.strip())
        said = scene.narration.strip()
        if said or on_screen:
            lines.append(f"- {said}" + (f" [on screen: {on_screen}]" if on_screen else ""))
    return lines


def _corpus(plan: Plan, idea: str) -> str:
    song = (*(song_of(plan) or ("", "")), credit(plan))
    cast = [str(getattr(c, "name", "")) for c in plan.cast or []]
    people = [str(getattr(p, "name", "")) for p in getattr(plan.song, "people", None) or []]
    # "Sound on 🎧 | Tag someone who...": the pages' own words around a song.
    form = "Sound Tag" if song_of(plan) else ""
    return " ".join([
        idea, plan.title, *song, *cast, *people, *_shown(plan),
        *(s.title for s in plan.sources), "Instagram", form,
    ])  # fmt: skip


def language_of(plan: Plan) -> str:
    return VOICE_LANGUAGE.get((plan.voice or "a")[:1].lower(), "English")


def made_caption(plan: Plan, idea: str = "", tags=None) -> str:
    """Three paragraphs put together from the plan (no model): its title, the first things
    it says, and a question. A reel to a song keeps what its writer wrote, when it wrote
    one."""
    if song_of(plan) is not None and plan.caption.strip():
        return plan.caption
    said = [s.narration.strip().rstrip(".") + "." for s in plan.scenes if s.narration.strip()]
    title = (plan.title or idea or "This reel").strip().rstrip(".")
    opening = f"{title}." if said else f"{title}: watch it to the end."
    middle = " ".join(said[:2]) or "Every scene is drawn and told in under a minute."
    ending = "What do you think? Tell us in the comments, and follow for more."
    base = SONG_TAGS if song_of(plan) else BASE_TAGS
    parts = [opening, middle, ending, credit(plan), tag_line(tags, last=base)]
    return "\n\n".join(p for p in parts if p)


def describe(llm, plan: Plan, idea: str = "", request: str = "", known=None) -> str:
    """The post caption for `plan` (see the module): three paragraphs about this reel, its
    song's credit when it has one, and its hashtags. `request`: what the person asked of
    the caption, if anything; `known`: the map's countries (World map reels)."""
    from agentic_editor import caption

    if plan.style == "map":
        from agentic_editor.animate import mapwriter

        return mapwriter.describe(llm, plan, idea, request, known)
    shown = _shown(plan)
    if not shown:
        return plan.caption
    song = song_of(plan)
    corpus = _corpus(plan, idea)
    about = f"Topic: {idea or plan.title}\nTitle: {plan.title}\n"
    if song:
        about += f"The song: {credit(plan).removeprefix('(Song credit: ').removesuffix(')')}\n"
    user = (
        about
        + "The reel, scene by scene (what the voice or song says, and what is on screen):\n"
        + "\n".join(shown)
        + (f"\n\nThe person asked: {request.strip()}" if request.strip() else "")
    )
    guide = SONG_GUIDE if song else GUIDE.format(language=language_of(plan))
    base = SONG_TAGS if song else BASE_TAGS

    def check(paragraphs: list[str]) -> list[str]:
        names = caption.unsupported_terms("\n\n".join(paragraphs), corpus)
        return ["Not in the reel, leave them out: " + ", ".join(names) + "."] if names else []

    first = song_tags(plan) if song else ()

    def finish(paragraphs: list[str], tags) -> str:
        parts = [*paragraphs, credit(plan), tag_line(tags, first=first, last=base)]
        return "\n\n".join(p for p in parts if p)

    return write(llm, guide, user, check, finish, lambda tags: made_caption(plan, idea, tags))
