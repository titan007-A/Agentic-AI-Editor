"""Research for a page of music older than a year (research.before_year).

Searching the web and judging what turns up gave such a page few songs, later ones and
streams. Here the songs come first: the model names singers like the page's, their songs and
release years come from Apple's music catalogue (the model's own titles were often made up),
MusicBrainz is asked whether any is later, and only then is a video of that very song looked
for on YouTube and TikTok. A video that doesn't name the song and its singer is never taken."""

import logging
import re
import threading
import time
from collections import Counter
from collections.abc import Callable

import httpx
from pydantic import BaseModel

from agentic_editor import research, shazam, tiktok
from agentic_editor.download import YouTubeBusy
from agentic_editor.llm import LLMError, parse

log = logging.getLogger(__name__)

ASKED = 40  # singers the model names each time it is asked
CATALOGUE = "https://itunes.apple.com/search"
CATALOGUE_PACE = 3.0  # s between asks: Apple turns away more than about 20 a minute
ROUNDS = 3  # times it is asked, while the list is short
RESULTS = 12  # videos looked at in a search for one song
TRIES = 2  # of them looked up, at most: YouTube turns away a computer that asks a lot
PER_ARTIST = 3
TIKTOK_EVERY = 3  # every third song is looked for on TikTok first
NOT_THE_STUDIO = re.compile(
    r"\b(?:live|en vivo|en directo|ao vivo|karaoke|remix|medley|popurr[ií]|instrumental|"
    r"versi[oó]n|version|sinf[oó]nic[oa]s?|symphonic|mix)\b",
    re.IGNORECASE,
)
# A later performance of an old song, by the video's title.
LATER = re.compile(
    r"\b(?:world tour|tour|gira|live from|live at|en vivo desde|sinf[oó]nic[oa]s?|symphonic|"
    r"aniversario|anniversary|"
    r"d[uú]eto|duet)\b",
    re.IGNORECASE,
)
_asked = [0.0]
_pace = threading.Lock()

JUNK = re.compile(
    r"\b(?:game ?play|gaming|gamer|fortnite|minecraft|roblox|free ?fire|valorant|gta|"
    r"walkthrough|let'?s ?play|live ?stream|twitch|stream(?:er|ing) highlights|podcast|"
    r"reaction|reacci[oó]n(?:ando)?|tutorial|how to play|vlog|prank|asmr|meme|parod(?:y|ia)|"
    r"instrumental|karaoke|sax(?:ophone|of[oó]n)?|piano version|type beat|ringtone|"
    r"dj|cover|tributo?|imitador(?:a|es)?|la voz kids|remix|mix)\b",
    re.IGNORECASE,
)
REMASTER = re.compile(
    r"\bremaster(?:ed|izado)?\b\W*(?:19|20)\d\d|(?:19|20)\d\d\W*remaster\w*", re.I
)
# A live recording of unknown date, a guest brought in, two songs run together: an old song's
# video like this is mostly a recent one.
LIVE_TAKE = re.compile(r"\b(?:live|en vivo|en directo|ao vivo|unplugged|concierto)\b", re.I)
GUEST = re.compile(r"\b(?:ft|feat|featuring)\b|[^\W\d_]\s*/\s*[^\W\d_]", re.I)
# Words on screen or a still picture instead of the singer: nothing to edit.
NO_FOOTAGE = re.compile(
    r"\b(?:letra|lyrics?|[aá]udio|visuali[sz]er|visualizador|animated|animad[oa])\b", re.I
)
NOT_THE_SONG = "not that song's video"
JUNK_VIDEO = "a stream, game, cover or the like"
LATER_TAKE = "a later performance"
NO_VIDEO = "no good video found"


class Song(BaseModel):
    artist: str
    title: str
    year: int = 0


class Singers(BaseModel):
    music: bool
    artists: list[str]


PROMPT = (
    "The Instagram page @{handle} posts only songs first released before {year}.\n\n"
    "What it posts: {summary}\n\nSongs it has posted:\n{posts}\n\n{focus}"
    "First `music`: true when this page posts songs, false for anything else. Then `artists`: "
    "{count} singers and bands whose well-known songs from before {year} it would post next, "
    "mostly in the language most of those songs are in and in the same styles: the ones "
    "above first, then many more like them. Real names only, as record stores write them, "
    "one in each entry. Name none of these again: {avoid}"
)


def itunes(artist: str) -> list[dict]:
    """The songs Apple's catalogue lists for an artist, the most played first."""
    asked = {"term": artist, "entity": "song", "limit": 100, "country": "US"}
    for params in ({**asked, "attribute": "artistTerm"}, asked):  # the first 404s at times
        with _pace:
            time.sleep(max(0.0, _asked[0] + CATALOGUE_PACE - time.monotonic()))
            _asked[0] = time.monotonic()
        try:
            reply = httpx.get(CATALOGUE, params=params, timeout=15)
            reply.raise_for_status()
            return reply.json().get("results", [])
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("the music catalogue didn't answer for %s: %s", artist, exc)
    return []


def songs_of(artist: str, year: int, catalogue: Callable) -> list[Song]:
    """The artist's songs from before `year`, as the catalogue orders them. A song is dated
    by its earliest listing: later ones are compilations and remasters."""
    wanted = set(research.artist_keys(artist))
    found: dict[str, Song] = {}
    for row in catalogue(artist):
        name, released = row.get("trackName") or "", (row.get("releaseDate") or "")[:4]
        if not released.isdigit() or wanted.isdisjoint(
            research.artist_keys(row.get("artistName") or "")[:1]
        ):
            continue
        title = shazam._without_notes(name).strip()
        key = research.title_key(title)
        if not key or NOT_THE_STUDIO.search(name):
            continue
        song = found.setdefault(key, Song(artist=artist, title=title, year=int(released)))
        song.year = min(song.year, int(released))
    return [song for song in found.values() if song.year < year]


def later_year(title: str, year: int) -> bool:
    """Whether a video's title dates it after the page's era ("En vivo 2015", "1959 vs. 2000"),
    a remaster's date aside."""
    said = re.findall(r"(?<!\d)(?:19|20)\d\d(?!\d)", REMASTER.sub(" ", title))
    return any(int(y) >= year for y in said)


def later_take(title: str, year: int) -> bool:
    """Whether a video's title says it is, or likely is, a performance from after the era. A
    live one is taken only when the title dates it before."""
    if later_year(title, year) or LATER.search(title) or GUEST.search(title):
        return True
    performers = re.split(r"\s[-–—]\s", title, maxsplit=1)
    if len(performers) == 2 and re.search(r",|\s&\s", performers[0]):
        return True
    return bool(LIVE_TAKE.search(title)) and not re.search(r"(?<!\d)19\d\d(?!\d)", title)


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


def anothers(reel: research.Reel, title: str, song: Song) -> bool:
    """Whether the singer is only mentioned: "Someone - Song (Spinetta)" on Someone's
    channel is a cover."""
    plain = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title)
    return not names(f"{song.title}\n{plain}\n{reel.account}", song)


def refused(reel: research.Reel, song: Song, year: int) -> str:
    """Why a looked-up video isn't the song to edit, "" when it is."""
    title = reel.title or reel.caption.split("\n", 1)[0]
    if reel.unfit:
        return reel.unfit
    if reel.junk or JUNK.search(title):
        return JUNK_VIDEO
    if NO_FOOTAGE.search(title):
        return research.NOT_PERFORMED
    if later_take(title, year):
        return LATER_TAKE
    if not names(f"{reel.title}\n{reel.caption}\n{reel.account}", song):
        return NOT_THE_SONG
    if anothers(reel, title, song):
        return JUNK_VIDEO
    if reel.long or reel.quality == "low":
        return "too long or low quality"
    reel.artist, reel.usable = song.artist, True
    reel.unfit = research.not_wanted(reel, True)
    research.judge_songs([reel])
    # A verified channel that merely names itself in the title is often a fan's or a DJ's.
    if reel.full and reel.channel_kind == "judged" and not research.OFFICIAL.search(title):
        return research.OFF_CHANNEL
    return reel.unfit


def youtube_videos(song: Song, songs: Callable) -> list[research.Reel]:
    """YouTube's videos of the song worth looking up: whole songs on the singer's or a
    label's channel first, then other official-looking ones, then Shorts."""
    query = f"{song.artist} {song.title}"
    found: list[tuple[tuple[bool, int], research.Reel]] = []

    def keep(tier: int, reel: research.Reel) -> None:
        # A title without the singer's name is mostly YouTube's still-picture track.
        found.append(((not names(reel.title, song), tier), reel))

    for entry in songs(query, RESULTS):
        link, title = entry.get("url") or "", entry.get("title") or ""
        words = f"{title}\n{entry.get('channel') or entry.get('uploader') or ''}"
        if (
            not names(words, song)
            or JUNK.search(title)
            or NO_FOOTAGE.search(title)
            or entry.get("live_status") in research.LIVE
        ):
            continue
        if "/shorts/" in link:
            if code := research.code_of(link):
                reel = research.Reel(code, research.reel_url(code), query, title=title[:200])
                keep(2, reel)
        elif (reel := research._song(entry, query)) and not reel.unfit:
            keep(0 if reel.channel_kind in ("own", "label") else 1, reel)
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


def ask(llm, context: research.Context, year: int, description: str, avoid: list[str]) -> Singers:
    focus = f"Their request for this time: {description.strip()}\n\n" if description.strip() else ""
    prompt = PROMPT.format(
        handle=context.handle,
        year=year,
        summary=context.summary or "(see the songs)",
        posts="\n".join(f"- {research._short(p, 90)}" for p in context.posted[:20]) or "(none)",
        focus=focus,
        count=ASKED,
        avoid=", ".join(avoid) or "(none)",
    )
    if taste := research._taste(context):
        prompt += "\n\n" + taste
    messages = [{"role": "user", "content": prompt}]
    return parse(Singers, llm.chat_json(messages, Singers.model_json_schema()))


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
    catalogue: Callable | None = None,
) -> research.Result | None:
    """Up to `count` songs from before `year`, each once, with a video of each. None when
    the model says the page isn't about songs, or when YouTube refuses before half are
    found: it is researched like any other then."""
    pause = research.PAUSE if pause is None else pause
    catalogue = catalogue or itunes
    known = research.Posted(context.avoid, context.posted)
    taken = used | seen | context.own
    left: Counter = Counter()
    picked: list[research.Reel] = []
    queries: list[str] = []
    named: set[str] = set()
    singers: list[str] = []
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

    def watched(url: str) -> dict:
        try:
            return info(url)
        except YouTubeBusy:
            down.add("youtube")  # look_up keeps this to itself
            raise

    def choose(song: Song, order: tuple[str, str]) -> research.Reel | None:
        nonlocal looked
        for site in order:
            for reel in [r for r in videos(song, site) if r.code not in taken][:TRIES]:
                research.look_up([reel], watched, workers=1)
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

    def full() -> bool:
        return len(picked) >= count or "youtube" in down

    def take(song: Song) -> None:
        stub = research.Reel("", "", "", song=song.title, artist=song.artist)
        checked = released([stub]).get(id(stub), song.year)
        if checked >= year:  # MusicBrainz knows it only from later: not sure enough
            log.info("left out %s - %s: from %s", song.title, song.artist, checked)
            left[f"from {year} or later"] += 1
            return
        came_out = min(song.year, checked)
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
            return
        taken.add(reel.code)
        reel.song, reel.relevance = f"{song.title} - {song.artist}", 0.9
        reel.year = str(came_out)
        reel.why = f"Came out in {came_out}; a song like those @{context.handle} posts."
        reel.matches = f"before {year}"
        picked.append(reel)

    for turn in range(ROUNDS):
        if full():
            break
        progress("choosing singers like the page's", 0.02 + 0.3 * turn)
        try:
            with planner() as llm:
                answer = ask(llm, context, year, description, singers)
        except LLMError as exc:
            log.warning("couldn't choose singers: %s", exc)
            continue
        if not answer.music and not picked:
            return None
        new = [a for a in dict.fromkeys(answer.artists) if research.plain(a) and a not in singers]
        singers += new
        theirs: dict[str, list[Song]] = {}
        # A song of each singer in turn, then a second of each, so none fills the list.
        for n in range(PER_ARTIST):
            for artist in new:
                if full():
                    break
                if artist not in theirs:
                    theirs[artist] = songs_of(artist, year, catalogue)
                while theirs[artist]:
                    song = theirs[artist].pop(0)
                    key = research.title_key(song.title)
                    if key in named:
                        left["same song"] += 1
                    elif known.has(song.title, song.artist):
                        left["posted or shown before"] += 1
                    else:
                        named.add(key)
                        take(song)
                        break
            log.info("%d songs after round %d of %d singers", len(picked), n + 1, len(new))
    # YouTube refusing this computer must not leave the page with next to nothing: the
    # usual searches have other sites, and they keep to the year too.
    if "youtube" in down and len(picked) < count // 2:
        log.warning("only %d songs before YouTube refused: searching as usual", len(picked))
        return None
    if not singers:  # the model named none: the usual searches may still find some
        return None
    research.suggest(picked, context)
    research.spread(picked)
    return research.Result(
        queries,
        research.rank(picked),
        brief=f"Songs from before {year} like those @{context.handle} posts",
        considered=looked,
        left_out=dict(left),
    )
