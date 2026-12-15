import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from agentic_editor import slots, tiktok
from agentic_editor.settings import ROOT, get_settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Source:
    path: Path
    title: str
    uploader: str = ""
    url: str = ""
    description: str = ""


@contextmanager
def _with_cookies(options: dict, path: Path) -> Iterator[dict]:
    """`options` with a copy of the cookies file at `path`: yt-dlp writes its cookies back
    when done, and lookups run at once would write one file together."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "cookies.txt"
        shutil.copyfile(path, copy)
        yield {**options, "cookiefile": str(copy)}


# YouTube hides its video addresses behind a JavaScript puzzle. yt-dlp solves it with the
# EJS scripts (the yt-dlp[default] extra) in whichever of these is installed; yt-dlp turns
# on only deno by itself, and without a runtime some formats are missing and others answer
# "HTTP Error 403".
JS_RUNTIMES = ("deno", "node", "bun")

# A video, a channel or playlist page, or a search (yt-dlp's "ytsearch20:...").
YOUTUBE_LINK = re.compile(
    r"^(?:ytsearch\w*:|https?://(?:[\w-]+\.)?(?:youtube\.com|youtube-nocookie\.com|youtu\.be)/)",
    re.I,
)


def is_youtube(url: str) -> bool:
    return bool(YOUTUBE_LINK.match(url.strip()))


# --- YouTube: one careful visitor ---------------------------------------------------------

# A computer that asks YouTube for many videos close together is told to "confirm you're not
# a bot" and gets nothing for a while: on 2026-12-01 a research looked up about a hundred
# videos four at a time (some 700 requests in two minutes) and every YouTube download failed
# for an hour after. So this server's YouTube calls start one at a time, YOUTUBE_GAP apart,
# and once YouTube asks, none is sent until its rest is over (asking again while it waits
# only makes the wait longer); one rest after another grows (YOUTUBE_RESTS).
YOUTUBE_GAP = 2.0  # s between the starts of two YouTube calls
YOUTUBE_RESTS = (20 * 60, 40 * 60, 60 * 60)  # s without YouTube after the 1st, 2nd, 3rd+ check
# What YouTube says when it wants this machine signed in before it gives a video.
BOT_CHECK = "confirm you’re not a bot"

_youtube_lock = threading.Lock()
# last start (monotonic), rest end (epoch), the guest way that worked last
_youtube = {"last": 0.0, "until": 0.0, "checks": 0, "way": None}


class YouTubeBusy(RuntimeError):
    """YouTube asked this computer to "confirm you're not a bot": nothing from YouTube until
    `until` (see YOUTUBE_RESTS). A job waits for it and tries again (jobs.wait_for_youtube)."""

    def __init__(self, message: str, until: datetime):
        super().__init__(message)
        self.until = until


def youtube_rest() -> datetime | None:
    """Until when YouTube is left alone after it asked this computer to wait; None when it
    may be asked."""
    until = _youtube["until"]
    return datetime.fromtimestamp(until, UTC) if until > time.time() else None


def reset_youtube() -> None:
    """Forget the turns, the rest and the way that worked last (tests)."""
    with _youtube_lock:
        _youtube.update(last=0.0, until=0.0, checks=0, way=None)


def _busy(until: datetime) -> YouTubeBusy:
    state = login_state(YOUTUBE)
    if not state["set"]:
        why = (
            "and no YouTube login is set up for downloads (the primary account can add one on "
            "the System page)"
        )
    elif state["signed_out"]:
        why = (
            "and YouTube signed out the YouTube login on the System page "
            f"({state['signed_out'].astimezone():%d %b %H:%M}): a fresh login there gets "
            "downloads going sooner"
        )
    else:
        why = "even signed in with the YouTube login on the System page"
    return YouTubeBusy(
        f'YouTube asked this computer to "confirm you\'re not a bot" {why}. It wants this '
        f"computer to wait, so YouTube is left alone until {until.astimezone():%H:%M}.",
        until,
    )


def _youtube_turn() -> None:
    """Wait for this call's turn (YOUTUBE_GAP after the last one started); YouTubeBusy while
    YouTube is resting."""
    with _youtube_lock:
        if (rest := youtube_rest()) is not None:
            raise _busy(rest)
        wait = _youtube["last"] + YOUTUBE_GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _youtube["last"] = time.monotonic()


def _bot_check() -> datetime:
    """YouTube asked to confirm this isn't a bot: rest, longer each time in a row. Calls that
    were already on their way when the rest began don't make it longer."""
    with _youtube_lock:
        if _youtube["until"] <= time.time():
            rest = YOUTUBE_RESTS[min(_youtube["checks"], len(YOUTUBE_RESTS) - 1)]
            _youtube["checks"] += 1
            _youtube["until"] = time.time() + rest
            log.warning(
                "YouTube asked this computer to confirm it isn't a bot: no YouTube calls for "
                "%d minutes",
                rest // 60,
            )
        return datetime.fromtimestamp(_youtube["until"], UTC)


def _youtube_answered() -> None:
    with _youtube_lock:
        _youtube["checks"] = 0


# The ways to ask YouTube, tried in turn when it turns one away. It judges addresses and
# players apart: on 2026-12-08 the Mac was told to prove it isn't a bot over IPv6 while the
# same video came without a login over IPv4. The login goes out last and only when the
# others are refused: used for everything, YouTube signed it out within hours.
GUEST_WAYS = {
    "ipv4": {"source_address": "0.0.0.0"},
    "system": {},
    "embedded": {"source_address": "0.0.0.0", "player_client": ["web_embedded"]},
}
LOGIN_WAY = "login"
# Refusals another way may get past; any other error is about the video itself.
NEEDS_SIGN_IN = re.compile(r"confirm you.re not a bot|confirm your age|Private video")


class _Refused(Exception):
    """This way was turned away and there is another to try."""


def _ways() -> list[str]:
    """The ways worth trying now, the one that worked last first (never the login)."""
    path = login_path(YOUTUBE, get_settings())
    ways = sorted(GUEST_WAYS, key=lambda way: way != _youtube["way"])
    if path.is_file() and _signed_out_at(path) is None:
        ways.append(LOGIN_WAY)
    return ways


def ask[T](options: dict, url: str, work: Callable[[dict], T]) -> T:
    """`work` done with yt-dlp's options for `url` (signed_in); for YouTube, one way after
    another (_ways) until one isn't turned away."""
    if not is_youtube(url):
        with signed_in(options, url) as given:
            return work(given)
    ways = _ways()
    for number, way in enumerate(ways, 1):
        try:
            with signed_in(options, url, way, last=number == len(ways)) as given:
                result = work(given)
        except _Refused as exc:
            log.info("YouTube turned away the %s way: %s", way, exc)
            continue
        if way != LOGIN_WAY:
            _youtube["way"] = way
        return result
    raise AssertionError("the last way raises its own error")


def _by_way(options: dict, way: str) -> dict:
    wanted = dict(GUEST_WAYS.get(way, {}))
    if players := wanted.pop("player_client", None):
        args = {site: dict(given) for site, given in (options.get("extractor_args") or {}).items()}
        args.setdefault("youtube", {})["player_client"] = players
        wanted["extractor_args"] = args
    return {**options, **wanted}


@contextmanager
def signed_in(options: dict, url: str, way: str = LOGIN_WAY, last: bool = True) -> Iterator[dict]:
    """yt-dlp's `options` for a call about `url`: the JavaScript runtimes (JS_RUNTIMES), and
    for YouTube (a video, page or search) the YouTube login, when there is one YouTube hasn't
    signed out, as a copy whose changes come back to it (see _signed_copy). YouTube calls
    take turns (_youtube_turn); one YouTube answers with its bot check raises YouTubeBusy
    and rests YouTube. A guest `way` (GUEST_WAYS) goes without the login; unless it is the
    `last` to try, being turned away raises _Refused and YouTube isn't rested yet."""
    options = {"js_runtimes": {name: {} for name in JS_RUNTIMES}, **options}
    if not is_youtube(url):
        yield options
        return
    _youtube_turn()
    settings = get_settings()
    if server := settings.pot_provider_url.strip():
        options = _with_tokens(options, server)
    path = login_path(YOUTUBE, settings)
    options = _by_way(options, way)
    try:
        if way != LOGIN_WAY:
            yield options
        elif not path.is_file():
            if settings.cookies_file is not None:
                log.warning("the cookies file %s isn't there; YouTube may ask to sign in", path)
            yield options
        elif _signed_out_at(path) is not None:
            yield options  # a login YouTube signed out would only be turned away
        else:
            with _signed_copy(options, path) as signed:
                yield signed
    except Exception as exc:
        if not last and NEEDS_SIGN_IN.search(str(exc)):
            raise _Refused(str(exc)[:200]) from exc
        if BOT_CHECK in str(exc).replace("'", "’"):
            raise _busy(_bot_check()) from exc
        raise
    _youtube_answered()


# YouTube's own apps send proof-of-origin ("PO") tokens from Google's BotGuard with their
# requests, and yt-dlp's wiki suggests them where YouTube asks a computer to sign in. yt-dlp
# takes them from the bgutil server (Settings.pot_provider_url) through its plugin
# (bgutil-ytdlp-pot-provider): asked for on every call ("always"), not only by the clients
# that can't do without one. With the server down, yt-dlp warns and goes on without them.
def _with_tokens(options: dict, server: str) -> dict:
    args = {site: dict(given) for site, given in (options.get("extractor_args") or {}).items()}
    args.setdefault("youtube", {}).setdefault("fetch_pot", ["always"])
    args.setdefault("youtubepot-bgutilhttp", {}).setdefault("base_url", [server.rstrip("/")])
    return {**options, "extractor_args": args}


def token_server(settings=None) -> dict:
    """The PO token server (see _with_tokens): whether one is set, whether it answers, and
    its version."""
    import httpx

    server = (settings or get_settings()).pot_provider_url.strip().rstrip("/")
    if not server:
        return {"set": False, "up": False, "version": None}
    try:
        reply = httpx.get(f"{server}/ping", timeout=2).json()
    except (httpx.HTTPError, ValueError):
        return {"set": True, "up": False, "version": None}
    return {"set": True, "up": True, "version": (reply or {}).get("version")}


# Changes to the YouTube login (see _signed_copy) are made one at a time.
_login_lock = threading.Lock()


@contextmanager
def _signed_copy(options: dict, path: Path) -> Iterator[dict]:
    """`options` with a copy of the YouTube login at `path` (yt-dlp writes its cookies back
    when done, and calls run at once would write one file together). YouTube answers every
    request with fresh security cookies (SIDCC and the like) and yt-dlp puts them in the
    copy; they are kept in the login afterwards, as a browser keeps them, instead of the
    pasted ones going out again with every call."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "cookies.txt"
        with _login_lock:
            sent = path.read_text(encoding="utf-8")
        copy.write_text(sent, encoding="utf-8")
        try:
            yield {**options, "cookiefile": str(copy)}
        finally:
            try:
                _keep_changes(path, sent, copy)
            except (OSError, ValueError):
                log.exception("couldn't keep YouTube's new cookies")


def _rows(text: str) -> dict[tuple[str, str, str], list[str]]:
    """A cookies file's YouTube cookies by (domain, path, name)."""
    return {(r[0], r[2], r[5]): r for r in _netscape(text) if _of(YOUTUBE.domain, r)}


def _signed(rows) -> bool:
    """yt-dlp's test of a YouTube login: LOGIN_INFO and one of the SAPISIDs set."""
    set_ = {r[5] for r in rows if r[6]}
    return all(set_ & set(group) for group in YOUTUBE.needs)


def _login_info(rows: dict) -> str:
    return next((r[6] for (_, _, name), r in rows.items() if name == "LOGIN_INFO"), "")


def _keep_changes(path: Path, sent: str, copy: Path) -> None:
    """Put what YouTube changed in the copy of the login (sent as `sent`) into the login at
    `path`: cookies set anew, changed or cleared. A login YouTube signed out (LOGIN_INFO
    cleared) is left as it was and marked signed out (see login_state). A login pasted again
    while the call ran isn't touched."""
    before, now = _rows(sent), _rows(copy.read_text(encoding="utf-8"))
    if not now:
        return  # yt-dlp wrote nothing back
    with _login_lock:
        if not path.is_file():
            return
        current = _rows(path.read_text(encoding="utf-8"))
        if _login_info(current) != _login_info(before):
            return  # pasted again meanwhile
        if not _signed(now.values()):
            _signed_out(path).write_text(datetime.now(UTC).isoformat(), encoding="utf-8")
            log.warning("YouTube signed out the YouTube login on the System page")
            return
        changed = {key: row for key, row in now.items() if before.get(key) != row}
        gone = [key for key in before if key not in now]
        if not changed and not gone:
            return
        current.update(changed)
        for key in gone:
            current.pop(key, None)
        pasted = path.stat().st_mtime
        _write_login(path, current.values())
        os.utime(path, (pasted, pasted))  # "since" stays the day it was pasted


# A post's description is kept whole up to the most Instagram allows in a caption, so a
# preset that posts it again (PostCaption.about "original") has all of it.
CAPTION_LIMIT = 2200

# --- Instagram reels shown only to people signed in ---------------------------------------

# What Instagram (through yt-dlp) says of a reel it shows only to people signed in: one
# marked sensitive or not for everyone ("can't be seen by certain audiences"), or a check
# that wants a login.
LOGIN_WALL = re.compile(
    r"isn't available to everyone|can't be seen by certain audiences|empty media response|"
    r"login required|log in to|rate-limit reached|requested content is not available|"
    r"--cookies",
    re.I,
)
INSTAGRAM_LOGIN = (
    "Instagram shows this reel only to people signed in (it is marked sensitive, or not for "
    "everyone), and no Instagram login is set up for downloads yet. The primary account can "
    "add one on the System page; then tap Retry."
)
INSTAGRAM_EXPIRED = (
    "Instagram turned this reel away even with the Instagram login on the System page: the "
    "login has most likely expired or been signed out. Add fresh cookies there, then tap "
    "Retry."
)
INSTAGRAM_GATED = (
    "Instagram won't show this reel even to the Instagram login on the System page: it says "
    '"{said}". That is the account\'s settings: in it, set Sensitive content to More and '
    "make sure its birthday makes it 25 or older, then tap Retry. If Instagram still says so, "
    "it doesn't show this reel in this country."
)
# Instagram now and then answers a signed-in request with a server error ("HTTP Error 560")
# that is gone a little later: asked once more after this pause (s).
INSTAGRAM_BUSY = re.compile(r"HTTP Error 5\d\d")
INSTAGRAM_PAUSE = 20.0
# The code in a reel's or post's link: instagram.com/reel/<code>/, /p/<code>/, /tv/<code>/
SHORTCODE = re.compile(r"instagram\.com/(?:[\w.]+/)?(?:reels?|p|tv)/([\w-]+)")
SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
INSTAGRAM_APP_ID = "936619743392459"  # the website's own, which its API asks for


def instagram_gate(url: str, cookies: Path) -> str | None:
    """What Instagram tells the signed-in account when it won't show it a reel ("This
    content may be inappropriate. It's unavailable for certain audiences..."), from the API
    yt-dlp asks (yt-dlp only says "HTTP Error 400"); None when it says nothing of the kind."""
    import http.cookiejar

    import httpx

    found = SHORTCODE.search(url)
    if not found:
        return None
    pk = 0
    for letter in found.group(1):
        if letter not in SHORTCODE_ALPHABET:
            return None
        pk = pk * 64 + SHORTCODE_ALPHABET.index(letter)
    jar = http.cookiejar.MozillaCookieJar(str(cookies))
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
        signed = {c.name: c.value for c in jar if "instagram.com" in c.domain}
        reply = httpx.get(
            f"https://i.instagram.com/api/v1/media/{pk}/info/",
            cookies=signed, timeout=15,
            headers={"X-IG-App-ID": INSTAGRAM_APP_ID, "X-CSRFToken": signed.get("csrftoken", ""),
                     "User-Agent": BROWSER, "Accept": "*/*"},
        ).json()  # fmt: skip
    except (OSError, ValueError, httpx.HTTPError, http.cookiejar.LoadError):
        return None
    if not isinstance(reply, dict) or not reply.get("gating_type"):
        return None
    said = " ".join(str(reply.get(k) or "").strip() for k in ("title", "description"))
    return said.strip() or None


# A browser's name, for the one request made to Instagram's API without yt-dlp.
BROWSER = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36"
)


def _instagram(url: str) -> bool:
    host = re.sub(r"^https?://", "", url.lower()).split("/", 1)[0]
    return host == "instagram.com" or host.endswith(".instagram.com")


def _netscape(text: str) -> list[list[str]]:
    """The cookies in a cookies.txt (Netscape format: domain, subdomains, path, secure,
    expiry, name, value, by tabs), or in the JSON list some exporters write instead."""
    text = text.strip()
    rows: list[list[str]] = []
    if text.startswith("["):
        try:
            items = json.loads(text)
        except ValueError as exc:
            raise ValueError("that isn't a cookies file (broken JSON)") from exc
        for c in items if isinstance(items, list) else []:
            if not isinstance(c, dict) or not c.get("name"):
                continue
            domain = str(c.get("domain") or "")
            rows.append([
                domain, "TRUE" if domain.startswith(".") else "FALSE", str(c.get("path") or "/"),
                "TRUE" if c.get("secure") else "FALSE",
                str(int(float(c.get("expirationDate") or c.get("expires") or 0))),
                str(c["name"]), str(c.get("value") or ""),
            ])  # fmt: skip
        return rows
    for line in text.splitlines():
        line = line.strip().removeprefix("#HttpOnly_")
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) == 7:
            rows.append(fields)
    return rows


@dataclass(frozen=True)
class Login:
    """A site downloads sign in to with the cookies of a browser signed in there, pasted on
    the System page by the primary account (or a file the settings name)."""

    site: str
    domain: str  # only this domain's cookies (and its subdomains') are kept
    file: str  # the file in the media folder...
    setting: str  # ...unless this setting names another
    # Signed in: a cookie of each group is set.
    needs: tuple[tuple[str, ...], ...]


INSTAGRAM = Login(
    "Instagram", "instagram.com", "instagram-cookies.txt", "instagram_cookies_file",
    needs=(("sessionid",),),
)  # fmt: skip
# yt-dlp counts YouTube signed in with LOGIN_INFO and one of the SAPISIDs (cleared, LOGIN_INFO
# is how a signed-out or rotated-away login shows).
YOUTUBE = Login(
    "YouTube", "youtube.com", "youtube-cookies.txt", "cookies_file",
    needs=(("LOGIN_INFO",), ("SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID")),
)  # fmt: skip


def login_path(login: Login, settings=None) -> Path:
    """Where `login`'s cookies are: the file its setting names, else the one the System page
    saves in the media folder. `settings`: the server's (get_settings())."""
    settings = settings or get_settings()
    chosen = getattr(settings, login.setting)
    if chosen is None:
        return settings.media_dir / login.file
    return chosen.expanduser() if chosen.expanduser().is_absolute() else ROOT / chosen


def _of(domain: str, row: list[str]) -> bool:
    host = row[0].lstrip(".").lower()
    return host == domain or host.endswith("." + domain)


def save_login(login: Login, text: str, settings=None) -> dict:
    """Keep the cookies of a browser signed in to `login`'s site (pasted cookies.txt or
    JSON): only that site's, readable by this user alone. Raises ValueError when they hold
    no sign-in there."""
    rows = [r for r in _netscape(text) if _of(login.domain, r)]
    set_ = {r[5] for r in rows if r[6]}
    missing = [group for group in login.needs if not set_ & set(group)]
    if missing:
        names = " and ".join(" or ".join(group) for group in missing)
        raise ValueError(
            f"no {login.site} sign-in in those cookies (no {names} for {login.domain}): "
            f"export them from {login.domain} while signed in"
        )
    path = login_path(login, settings)
    with _login_lock:
        _write_login(path, rows)
        _signed_out(path).unlink(missing_ok=True)
    log.info("%s cookies saved for downloads (%d cookies)", login.site, len(rows))
    return login_state(login, settings)


def _write_login(path: Path, rows) -> None:
    """Cookies written as a cookies.txt only this user can read, whole or not at all."""
    lines = ["# Netscape HTTP Cookie File", *("\t".join(r) for r in rows)]
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    partial.unlink(missing_ok=True)
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write("\n".join(lines) + "\n")
    partial.replace(path)


def _signed_out(path: Path) -> Path:
    """Marks a login the site signed out, with when."""
    return path.with_name(path.name + ".signed-out")


def _signed_out_at(path: Path) -> datetime | None:
    try:
        return datetime.fromisoformat(_signed_out(path).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def forget_login(login: Login, settings=None) -> dict:
    path = login_path(login, settings)
    path.unlink(missing_ok=True)
    _signed_out(path).unlink(missing_ok=True)
    return login_state(login, settings)


def login_state(login: Login, settings=None) -> dict:
    """Whether `login`'s cookies are set, since when, until when the sign-in lasts (the
    first of its sign-in cookies to expire) and when the site signed it out, if it did;
    never the cookies themselves."""
    path = login_path(login, settings)
    if not path.is_file():
        return {"set": False, "since": None, "until": None, "signed_out": None}
    since = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    names = {name for group in login.needs for name in group}
    ends = []
    try:
        for row in _netscape(path.read_text(encoding="utf-8")):
            if row[5] in names and row[6] and row[4].isdigit() and int(row[4]) > 0:
                ends.append(int(row[4]))
    except OSError:
        pass
    until = datetime.fromtimestamp(min(ends), UTC) if ends else None
    return {"set": True, "since": since, "until": until, "signed_out": _signed_out_at(path)}


def _extract(url: str, options: dict, download: bool, signed: bool = False) -> tuple[dict, bool]:
    """yt-dlp's info for `url` (downloading it when asked), and whether it took the
    Instagram sign-in. An Instagram reel shown only to people signed in is asked for again
    with the Instagram cookies, when there are any; `signed` goes to them at once. A TikTok
    link goes through the TikTok gateway (see tiktok.py)."""
    from yt_dlp import YoutubeDL

    if tiktok.is_link(url):

        def carry(given: dict) -> dict:
            with YoutubeDL(given) as ydl:
                return ydl.extract_info(tiktok.link(url), download=download)

        return tiktok.carried(url, options, carry), False
    cookies = login_path(INSTAGRAM) if _instagram(url) else None
    if not signed:
        try:

            def extract(given: dict) -> dict:
                with YoutubeDL(given) as ydl:
                    return ydl.extract_info(url, download=download)

            return ask(options, url, extract), False
        except Exception as exc:
            if cookies is None or not LOGIN_WALL.search(str(exc)):
                raise
            if not cookies.is_file():
                raise RuntimeError(INSTAGRAM_LOGIN) from exc
            log.info("Instagram shows %s only to people signed in: asking signed in", url)
    try:
        try:
            with _with_cookies(options, cookies) as asked, YoutubeDL(asked) as ydl:
                return ydl.extract_info(url, download=download), True
        except Exception as exc:
            if not INSTAGRAM_BUSY.search(str(exc)):
                raise
            log.info("Instagram was busy with %s (%s): asking again shortly", url, exc)
            time.sleep(INSTAGRAM_PAUSE)
            with _with_cookies(options, cookies) as asked, YoutubeDL(asked) as ydl:
                return ydl.extract_info(url, download=download), True
    except Exception as exc:
        # Signed in, a reel Instagram still won't show comes back as "HTTP Error 400";
        # Instagram's own words say why (the account's settings or age).
        if said := instagram_gate(url, cookies):
            raise RuntimeError(INSTAGRAM_GATED.format(said=said)) from exc
        if LOGIN_WALL.search(str(exc)):
            raise RuntimeError(INSTAGRAM_EXPIRED) from exc
        raise


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-")[:80] or "video"


# The best version up to 4K (3840 on the long side, either way up): official music videos
# come in 8K, many times the size and the decoding, for reels made 1080 wide. A video only
# offered larger still comes at its best; one whose size the site doesn't say passes.
FORMAT = "bv*[width<=?3840][height<=?3840]+ba/b[width<=?3840][height<=?3840]/bv*+ba/b"


def _ytdlp_options(dest: Path) -> dict:
    settings = get_settings()
    options = {
        "format": FORMAT,
        "merge_output_format": "mkv",
        "outtmpl": str(dest / "source.%(ext)s"),
        "noplaylist": True,
        # A post with a few videos (X) is a playlist: its first video is the source.
        "playlist_items": "1",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
    }
    if settings.ffmpeg_bin != "ffmpeg":
        options["ffmpeg_location"] = str(Path(settings.ffmpeg_bin).parent)
    return options


def _saved(dest: Path) -> Source | None:
    meta_file = dest / "source.json"
    if not meta_file.exists():
        return None
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    meta["path"] = Path(meta["path"])
    return Source(**meta) if meta["path"].exists() else None


def _link_file(url: str, sources_dir: Path) -> Path:
    """Where the folder a link was downloaded to is noted."""
    return sources_dir / "links" / f"{hashlib.sha256(url.encode()).hexdigest()[:20]}.txt"


def fetch(url: str, sources_dir: Path) -> Source:
    """Download a video at the best available quality. A video that was already
    downloaded is not fetched again, and a link used before isn't looked up on the site
    again, so it still works once the site is unreachable or the video is gone."""
    link = _link_file(url, sources_dir)
    if link.exists():
        source = _saved(sources_dir / link.read_text(encoding="utf-8").strip())
        if source is not None:
            log.info("already downloaded: %s", source.title)
            return source

    options = {"quiet": True, "no_warnings": True, "noplaylist": True}
    info, signed = _extract(url, options, download=False)
    key = _slug(f"{info.get('extractor_key', 'web')}-{info.get('id') or url}")
    dest = sources_dir / key
    dest.mkdir(parents=True, exist_ok=True)
    # Two jobs given the same video would download it into the same files at once.
    with slots.video(dest).turn("download"):
        source = _saved(dest)
        if source is not None:
            log.info("already downloaded: %s", source.title)
        else:
            info, _ = _extract(url, _ytdlp_options(dest), download=True, signed=signed)
            path = next(p for p in dest.iterdir() if p.stem == "source" and p.suffix != ".json")
            source = Source(
                path=path,
                title=info.get("title") or key,
                uploader=info.get("uploader") or "",
                url=url,
                description=(info.get("description") or "")[:CAPTION_LIMIT],
            )
            meta = json.dumps({**asdict(source), "path": str(path)})
            (dest / "source.json").write_text(meta, encoding="utf-8")
    link.parent.mkdir(parents=True, exist_ok=True)
    partial = link.with_suffix(f".{threading.get_ident()}.part")
    partial.write_text(key, encoding="utf-8")
    partial.replace(link)
    return source


def local(path: Path) -> Source:
    """A file on this machine, titled by its name; an upload by the name it was sent with,
    kept beside it, since the stored one is made safe for a path."""
    if not path.exists():
        raise FileNotFoundError(path)
    sent = path.parent / ".name"
    title = Path(sent.read_text(encoding="utf-8")).stem if sent.is_file() else path.stem
    return Source(path=path.resolve(), title=title or path.stem)


def update_ytdlp() -> str:
    """Upgrade yt-dlp inside the running environment and return the installed version.

    Sites change often enough that the locked version goes stale between releases."""
    # With [default], the EJS scripts YouTube needs (see JS_RUNTIMES) move with it.
    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "pip", "install", "--python", sys.executable, "--upgrade", "yt-dlp[default]"]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp[default]"]
    subprocess.run(cmd, check=True, capture_output=True)
    result = subprocess.run(
        [sys.executable, "-c", "import yt_dlp.version; print(yt_dlp.version.__version__)"],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()
