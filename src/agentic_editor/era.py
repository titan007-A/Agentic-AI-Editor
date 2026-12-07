"""Research for a page of music older than a year (research.before_year).

Searching the web and judging what turns up gave such a page few songs, later ones and
streams. Here the songs come first: the model names songs like the page's, MusicBrainz
confirms each one's year, and only then is a video of that very song looked for on YouTube
and TikTok. A video that doesn't name the song and its singer is never taken."""

import logging
import re
import time
from collections import Counter
from collections.abc import Callable

from pydantic import BaseModel

from agentic_editor import research, tiktok
from agentic_editor.download import YouTubeBusy
from agentic_editor.llm import LLMError, parse

log = logging.getLogger(__name__)

ASKED = 60  # songs the model names each time it is asked
ROUNDS = 3  # times it is asked, while the list is short
RESULTS = 12  # videos looked at in a search for one song
TRIES = 2  # of them looked up, at most: YouTube turns away a computer that asks a lot
PER_ARTIST = 3
TIKTOK_EVERY = 3  # every third song is looked for on TikTok first
SHOWN_BEFORE = 80  # songs the model is told not to name again

JUNK = re.compile(
    r"\b(?:game ?play|gaming|gamer|fortnite|minecraft|roblox|free ?fire|valorant|gta|"
    r"walkthrough|let'?s ?play|live ?stream|twitch|stream(?:er|ing) highlights|podcast|"
    r"reaction|reacci[oó]n(?:ando)?|tutorial|how to play|vlog|prank|asmr|meme|parod(?:y|ia)|"
    r"instrumental|karaoke|sax(?:ophone|of[oó]n)?|piano version|type beat|ringtone|"
    r"cover|tributo?|imitador(?:a|es)?|la voz kids|remix|mix)\b",
    re.IGNORECASE,
)
REMASTER = re.compile(
    r"\bremaster(?:ed|izado)?\b\W*(?:19|20)\d\d|(?:19|20)\d\d\W*remaster\w*", re.I
)
NOT_THE_SONG = "not that song's video"
JUNK_VIDEO = "a stream, game, cover or the like"
LATER_TAKE = "a later performance"
NO_VIDEO = "no good video found"
UNCONFIRMED = "year not confirmed"


class Song(BaseModel):
    artist: str
    title: str


class Songs(BaseModel):
    music: bool
    songs: list[Song]


PROMPT = (
    "The Instagram page @{handle} posts only songs first released before {year}.\n\n"
    "What it posts: {summary}\n\nSongs it has posted:\n{posts}\n\n{focus}"
    "First `music`: true when this page posts songs, false for anything else. Then `songs`: "
    "{count} more songs it would post next, in the same languages and styles as those, by the "
    "same kind of singers and many others like them. Every one must be a real, well-known "
    "song with its exact title by the artist who made it famous, first released before "
    "{year} (leave out any you are unsure of), popular enough that the singer's or a record "
    "label's video of it is on YouTube. At most {per_artist} by one artist. Name none of "
    "these again:\n{avoid}"
)


def later_year(title: str, year: int) -> bool:
    """Whether a video's title dates it after the page's era ("En vivo 2015", "1959 vs. 2000"),
    a remaster's date aside."""
    said = re.findall(r"(?<!\d)(?:19|20)\d\d(?!\d)", REMASTER.sub(" ", title))
    return any(int(y) >= year for y in said)


def names(text: str, song: Song) -> bool:
    """Whether a video's words name the song's title and its artist."""
    told = f" {research.plain(text)} "
    title = research.title_key(song.title)
    if not title or f" {title} " not in told:
        return False
    squeezed = told.replace(" ", "")
    return any(
        a.replace(" ", "") in squeezed
        or any(f" {w} " in told for w in a.split() if len(w) >= 4 and w not in research.COMMON)
        for a in research.artist_keys(song.artist)
    )


def refused(reel: research.Reel, song: Song, year: int) -> str:
    """Why a looked-up video isn't the song to edit, "" when it is."""
    title = reel.title or reel.caption.split("\n", 1)[0]
    if reel.unfit:
        return reel.unfit
    if reel.junk or JUNK.search(title):
        return JUNK_VIDEO
    if later_year(title, year):
        return LATER_TAKE
    if not names(f"{reel.title}\n{reel.caption}\n{reel.account}", song):
        return NOT_THE_SONG
    if reel.long or reel.quality == "low":
        return "too long or low quality"
    reel.artist, reel.usable = song.artist, True
    reel.unfit = research.not_wanted(reel, True)
    research.judge_songs([reel])
    return reel.unfit


def youtube_videos(song: Song, songs: Callable) -> list[research.Reel]:
    """YouTube's videos of the song worth looking up: whole songs on the singer's or a
    label's channel first, then other official-looking ones, then Shorts."""
    query = f"{song.artist} {song.title}"
    found: list[tuple[int, research.Reel]] = []
    for entry in songs(query, RESULTS):
        link, title = entry.get("url") or "", entry.get("title") or ""
        words = f"{title}\n{entry.get('channel') or entry.get('uploader') or ''}"
        if (
            not names(words, song)
            or JUNK.search(title)
            or entry.get("live_status") in research.LIVE
        ):
            continue
        if "/shorts/" in link:
            if code := research.code_of(link):
                reel = research.Reel(code, research.reel_url(code), query, title=title[:200])
                found.append((2, reel))
        elif (reel := research._song(entry, query)) and not reel.unfit:
            found.append((0 if reel.channel_kind in ("own", "label") else 1, reel))
    return [reel for _, reel in sorted(found, key=lambda pair: pair[0])]


def tiktok_videos(song: Song, find: Callable) -> list[research.Reel]:
    query = f"{song.artist} {song.title}"
    reels = []
    for hit in find(f"{research.SITES[research.TIKTOK_SITE]} {query}", research.PER_QUERY):
        link = hit.get("href", "")
        code = research.code_of(link)
        words = f"{hit.get('title', '')}\n{hit.get('body', '')}"
        if not code or not code.startswith(research.TIKTOK) or not names(words, song):
            continue
        named = research.TIKTOK_VIDEO.match(link)
        url = research.tiktok_url(code, (named and named.group(1)) or "")
        reels.append(research.Reel(code, url, query, snippet=words[:500]))
    return reels


def ask(llm, context: research.Context, year: int, description: str, avoid: list[str]) -> Songs:
    focus = f"Their request for this time: {description.strip()}\n\n" if description.strip() else ""
    prompt = PROMPT.format(
        handle=context.handle,
        year=year,
        summary=context.summary or "(see the songs)",
        posts="\n".join(f"- {research._short(p, 90)}" for p in context.posted[:20]) or "(none)",
        focus=focus,
        count=ASKED,
        per_artist=PER_ARTIST,
        avoid="; ".join(avoid[-SHOWN_BEFORE:]) or "(none)",
    )
    if taste := research._taste(context):
        prompt += "\n\n" + taste
    messages = [{"role": "user", "content": prompt}]
    return parse(Songs, llm.chat_json(messages, Songs.model_json_schema()))


def run(
    description: str,
    year: int,
    planner: Callable,
    used: set[str],
    seen: set[str],
    progress: research.Progress,
    context: research.Context,
    released: Callable,
    find: Callable,
    info: Callable,
    songs: Callable,
    pause: float | None = None,
    count: int = research.SONGS_SHOWN,
) -> research.Result | None:
    """Up to `count` songs from before `year`, each once, with a video of each. None when
    the model says the page isn't about songs: it is researched like any other then."""
    pause = research.PAUSE if pause is None else pause
    known = research.Posted(context.avoid, context.posted)
    taken = used | seen | context.own
    left: Counter = Counter()
    picked: list[research.Reel] = []
    queries: list[str] = []
    named: set[str] = set()
    by_artist: Counter = Counter()
    avoid = [f"{s} - {a}" for s, a in context.avoid]
    down: set[str] = set()  # sites that stopped answering
    if not tiktok.up():
        down.add("tiktok")
    looked = 0

    def videos(song: Song, site: str) -> list[research.Reel]:
        if site in down:
            return []
        try:
            if site == "tiktok":
                return tiktok_videos(song, find)
            return youtube_videos(song, songs)
        except YouTubeBusy as exc:
            log.warning("YouTube asked to wait: %s", exc)
            down.add("youtube")
        except Exception as exc:
            log.warning("couldn't search %s for %s: %s", site, song.title, exc)
        return []

    def choose(song: Song, order: tuple[str, str]) -> research.Reel | None:
        nonlocal looked
        for site in order:
            for reel in [r for r in videos(song, site) if r.code not in taken][:TRIES]:
                research.look_up([reel], info, workers=1)
                time.sleep(pause)
                if not reel.looked_up or reel.handle in context.hidden | {context.handle}:
                    left["couldn't be looked up" if not reel.looked_up else "hidden account"] += 1
                    continue
                looked += 1
                if why := refused(reel, song, year):
                    log.info("left out %s (%s): %s", reel.url, why, reel.title or reel.caption[:80])
                    left[why] += 1
                    continue
                return reel
        return None

    for turn in range(ROUNDS):
        if len(picked) >= count or "youtube" in down:
            break
        progress("choosing songs like the page's", 0.02 + 0.3 * turn)
        try:
            with planner() as llm:
                answer = ask(llm, context, year, description, avoid)
        except LLMError as exc:
            log.warning("couldn't choose songs: %s", exc)
            continue
        if not answer.music and not picked:
            return None
        for song in answer.songs:
            if len(picked) >= count or "youtube" in down:
                break
            avoid.append(f"{song.title} - {song.artist}")
            title = research.title_key(song.title)
            artist = research.plain(song.artist)
            if not title or title in named:
                continue
            named.add(title)
            if known.has(song.title, song.artist):
                left["posted or shown before"] += 1
                continue
            if by_artist[artist] >= PER_ARTIST:
                left["same artist"] += 1
                continue
            stub = research.Reel("", "", "", song=song.title, artist=song.artist)
            came_out = released([stub]).get(id(stub))
            if came_out is None or came_out >= year:
                why = UNCONFIRMED if came_out is None else f"from {year} or later"
                log.info("left out %s - %s: %s", song.title, song.artist, why)
                left[why] += 1
                continue
            progress(
                f"finding {song.title} - {song.artist} ({len(picked) + 1} of {count})",
                0.05 + 0.9 * len(picked) / count,
            )
            queries.append(f"{song.artist} {song.title}")
            tiktok_first = len(queries) % TIKTOK_EVERY == 0
            order = ("tiktok", "youtube") if tiktok_first else ("youtube", "tiktok")
            reel = choose(song, order)
            time.sleep(pause)
            if reel is None:
                left[NO_VIDEO] += 1
                continue
            taken.add(reel.code)
            by_artist[artist] += 1
            reel.song, reel.relevance = f"{song.title} - {song.artist}", 0.9
            reel.why = f"Came out in {came_out}; a song like those @{context.handle} posts."
            reel.matches = f"before {year}"
            picked.append(reel)
    if not picked and "youtube" in down:
        raise RuntimeError("YouTube asked this computer to wait; try again later")
    research.suggest(picked, context)
    research.spread(picked)
    return research.Result(
        queries,
        research.rank(picked),
        brief=f"Songs from before {year} like those @{context.handle} posts",
        considered=looked,
        left_out=dict(left),
    )
