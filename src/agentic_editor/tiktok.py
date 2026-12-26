"""TikTok, through the TikTok gateway.

TikTok is blocked from India: the networks answer its names with their own "restricted"
address, on the live Mac's as on the PC's. A second Mac on a VPN is the gateway. Nothing of
the editor runs there: the live Mac keeps an SSH tunnel to it over Tailscale
(scripts/macos-tiktok-gateway.sh), a SOCKS proxy on this machine that Settings.tiktok_proxy
names (socks5h://127.0.0.1:1080), and TikTok's links, and nothing else, are fetched through
it. socks5h, not socks5: the gateway looks TikTok's names up too, past India's answers.
Setting the gateway Mac up: scripts/setup-tiktok-gateway.sh, docs/tiktok-gateway.md.

That Mac was off for six days in December 2026 and TikTok with it, so there is a second way:
NordVPN's own SOCKS5 servers, with a login saved on the System page (save_backup). The
gateway Mac goes first; while it doesn't answer, the backup carries TikTok.

With no way at all a TikTok link is refused at once, saying why, rather than left to time
out; when every way is down the job waits and tries again (jobs.wait_for_tiktok)."""

import logging
import os
import re
import socket
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from agentic_editor.settings import get_settings

log = logging.getLogger(__name__)

DIRECT = "direct"  # Settings.tiktok_proxy for a server TikTok isn't blocked from
# TikTok's names a link may have: www, m, and vm/vt (short links), and tiktokv.com (the
# app's share links).
HOST = re.compile(r"(?:[\w-]+\.)*tiktokv?\.com")
# Asked to see whether TikTok answers: any answer counts, an error page too.
# A page of TikTok's rather than its robots.txt, which India gets as well.
CHECK = "https://www.tiktok.com/@tiktok"
# Where TikTok sends whoever asks from a country it is blocked in (India: /in/about).
BLOCKED = re.compile(r"tiktok\.com/[a-z]{2}(?:-[a-z]{2})?/about\b", re.IGNORECASE)
TIMEOUT = 15.0  # s, for the check through the gateway
# The backup: NordVPN's SOCKS5 servers, tried in this order with one login.
NORD = ("us.socks.nordhold.net", "nl.socks.nordhold.net", "se.socks.nordhold.net")
NORD_PORT = 1080
BACKUP_FILE = "tiktok-backup.txt"  # in the media folder: one proxy a line
REST = 10 * 60.0  # s a way that failed is left alone while another one answers
# A failure on the way to TikTok rather than TikTok's own answer (a 404, a private video).
NETWORK = re.compile(
    r"connection (?:refused|reset|aborted)|timed out|EOF occurred|remote end closed|socks|"
    r"proxy|network is unreachable|no route to host|name or service not known|"
    r"nodename nor servname|temporary failure in name resolution|handshake",
    re.IGNORECASE,
)
# Where a TikTok video's picture is kept for the Researcher's cards (see keep_picture): a
# browser in India can't load TikTok's own copy either.
PICTURE = re.compile(r"tt-\d{5,25}\.jpg")
PICTURE_WIDTH = 360

REFUSED = (
    "TikTok is blocked from here, so TikTok needs the TikTok gateway (a second Mac on a VPN), "
    "or a NordVPN login on the System page, and neither is set up on this server yet "
    "(docs/tiktok-gateway.md in the editor's code)."
)
NO_GATEWAY = (
    "TikTok is blocked from here: TikTok links download only through the TikTok gateway (a "
    "second Mac on a VPN) or a NordVPN login on the System page, and neither is set up on this "
    "server yet (docs/tiktok-gateway.md in the editor's code). Once one is, tap Retry."
)
TUNNEL_DOWN = (
    "TikTok links download through the TikTok gateway, and its tunnel is down just now "
    "({said}): the gateway Mac may be off, asleep or off Tailscale."
)
UNREACHABLE = (
    "TikTok didn't answer through the TikTok gateway ({said}). The tunnel to the gateway Mac "
    "is up, so its VPN is most likely off (or TikTok is down)."
)
VPN_OFF = (
    "The TikTok gateway's VPN is off: TikTok answered with its page for blocked countries. Turn "
    "the VPN on, on the gateway Mac, with a country outside India."
)
BLOCKED_SAID = "TikTok shows its page for blocked countries: the VPN is off"
BACKUP_DOWN = (
    "Neither the TikTok gateway nor its backup reaches TikTok just now (the backup, NordVPN: "
    "{said})."
)


class GatewayError(RuntimeError):
    pass


class GatewayDown(GatewayError):
    """TikTok can't be reached just now, though a way to it is set up: worth trying again."""


def is_link(url: str) -> bool:
    """Whether `url` is TikTok's (www.tiktok.com/@name/video/..., vm.tiktok.com/...)."""
    host = urllib.parse.urlsplit(url.strip()).hostname or ""
    return HOST.fullmatch(host.lower()) is not None


def _backup_path(settings=None) -> Path:
    return (settings or get_settings()).media_dir / BACKUP_FILE


def backups(settings=None) -> list[str]:
    """The backup's proxies, with its login in them; [] when none is saved."""
    try:
        return _backup_path(settings).read_text(encoding="utf-8").split()
    except OSError:
        return []


def ways(settings=None) -> list[str]:
    """Every way to TikTok that is set up, the gateway Mac first; DIRECT needs no other."""
    first = (settings or get_settings()).tiktok_proxy
    if first == DIRECT:
        return [DIRECT]
    return [*([first] if first else []), *backups(settings)]


_resting: dict[str, float] = {}  # a way that failed -> until when it is left alone (monotonic)


def proxy(settings=None) -> str:
    """The way TikTok goes now: the first one that answers (the first of all when none
    does), DIRECT, or "" when there is none."""
    found = ways(settings)
    if len(found) > 1:
        now = time.monotonic()
        for way in sorted(found, key=lambda way: _resting.get(way, 0.0) > now):
            if tunnel(way) is None:
                return way
    return found[0] if found else ""


def available(settings=None) -> bool:
    """Whether TikTok can be reached: through a gateway or its backup, or directly."""
    return bool(ways(settings))


def up(settings=None) -> bool:
    """Whether TikTok can be asked right now: a way is set and it answers."""
    through = proxy(settings)
    return bool(through) and (through == DIRECT or tunnel(through) is None)


def shown(through: str) -> str:
    """A proxy as people may see it: without the login in it."""
    return re.sub(r"//[^/@]*@", "//", through)


def link(url: str) -> str:
    """A TikTok link as yt-dlp knows it best: its video pages are www.tiktok.com's (one
    without "www." or on m.tiktok.com is otherwise read as some web page)."""
    url = url.strip()
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    found = re.fullmatch(r"/v/(\d+)(?:\.html)?/?", parts.path)
    if found and host in ("m.tiktok.com", "tiktok.com", "www.tiktok.com"):
        return f"https://www.tiktok.com/@_/video/{found.group(1)}"
    if host in ("tiktok.com", "m.tiktok.com"):
        return urllib.parse.urlunsplit(parts._replace(scheme="https", netloc="www.tiktok.com"))
    return url


def routed(url: str, options: dict, settings=None, through: str | None = None) -> dict:
    """yt-dlp's `options` for `url`: a TikTok link's go through the gateway; any other
    link's are left as they are. A TikTok link with no gateway raises at once."""
    if not is_link(url):
        return options
    through = proxy(settings) if through is None else through
    if not through:
        raise GatewayError(NO_GATEWAY)
    return options if through == DIRECT else {**options, "proxy": through}


# What a failure on the way says, in yt-dlp's long words ("Unable to download webpage:
# (<SocksHTTPSConnection(...) at 0x...>, 'Connection to www.tiktok.com timed out. ...').
PLAIN = re.compile(
    r"connection to [\w.-]+ timed out|connection (?:refused|reset by peer|aborted)|"
    r"EOF occurred in violation of protocol|remote end closed connection without response|"
    r"network is unreachable|no route to host|name or service not known|"
    r"nodename nor servname provided, or not known|temporary failure in name resolution|"
    r"timed out",
    re.IGNORECASE,
)


def _said(exc: Exception) -> str:
    text = shown(" ".join(str(exc).split()).removeprefix("ERROR: "))
    if found := PLAIN.search(text):
        return found.group(0)
    return text[:160] or type(exc).__name__


@contextmanager
def explained(url: str, settings=None, through: str | None = None) -> Iterator[None]:
    """yt-dlp's failures on the way to TikTok (`through`: the one it went), said as what is
    down: the tunnel, the VPN behind it, or the backup. TikTok's own answers (gone, private)
    are left as they are."""
    through = proxy(settings) if through is None and is_link(url) else through
    try:
        yield
    except GatewayError:
        raise
    except Exception as exc:
        blocked = BLOCKED.search(str(exc)) is not None
        if not is_link(url) or through in (None, "", DIRECT):
            raise
        if not blocked and not NETWORK.search(str(exc)):
            raise
        _resting[through] = time.monotonic() + REST
        down = tunnel(through)
        if through in backups(settings):
            said = BLOCKED_SAID if blocked else down or _said(exc)
            raise GatewayDown(BACKUP_DOWN.format(said=said)) from exc
        if blocked:
            raise GatewayDown(VPN_OFF) from exc
        if down:
            raise GatewayDown(TUNNEL_DOWN.format(said=down)) from exc
        raise GatewayDown(UNREACHABLE.format(said=_said(exc))) from exc


def carried[T](url: str, options: dict, work: Callable[[dict], T], settings=None) -> T:
    """`work` done with yt-dlp's `options` for the TikTok link `url`, through the way that
    answers; when that one fails on the way to TikTok, through the next."""
    tried = set()
    while True:
        through = proxy(settings)
        tried.add(through)
        given = routed(url, options, settings, through)
        try:
            with explained(url, settings, through):
                return work(given)
        except GatewayDown as exc:
            if proxy(settings) in tried:
                raise
            log.warning("TikTok through %s failed, trying the next way: %s", shown(through), exc)


def tunnel(through: str, timeout: float = 3.0) -> str | None:
    """None when the proxy `through` answers (a SOCKS5 one as SOCKS5 does, letting the login
    in it in), else why not."""
    parts = urllib.parse.urlsplit(through)
    where = f"{parts.hostname}:{parts.port}"
    try:
        with socket.create_connection((parts.hostname, parts.port), timeout) as conn:
            if parts.scheme.startswith("socks5"):
                conn.settimeout(timeout)
                way = b"\x02" if parts.username else b"\x00"  # a username and password, or none
                conn.sendall(b"\x05\x01" + way)
                if conn.recv(2) != b"\x05" + way:
                    return f"something answers at {where}, but not as the tunnel does"
                if parts.username:
                    name, word = (
                        urllib.parse.unquote(part or "").encode()
                        for part in (parts.username, parts.password)
                    )
                    conn.sendall(b"\x01" + bytes([len(name)]) + name + bytes([len(word)]) + word)
                    if conn.recv(2)[1:] != b"\x00":
                        return f"{where} turned the username or password away"
    except OSError as exc:
        return f"nothing answers at {where}: {exc.strerror or exc}"
    return None


def save_backup(username: str, password: str, settings=None, check=None) -> None:
    """Keep a NordVPN service login as the way to TikTok while the gateway Mac is off, once
    TikTok has answered through it. Raises ValueError, saying why, when it doesn't."""
    login = ":".join(urllib.parse.quote(part.strip(), safe="") for part in (username, password))
    found = [f"socks5h://{login}@{host}:{NORD_PORT}" for host in NORD]
    said = []
    for way in found:
        said.append(tunnel(way, timeout=8.0) or (check or reach)(way))
        if said[-1] is None:
            break
        if "turned the username" in said[-1]:
            raise ValueError(
                "NordVPN turned this username and password away. They are the service "
                "credentials (Nord Account > NordVPN > Set up NordVPN manually), not the email "
                "and password you sign in with."
            )
    else:
        raise ValueError(f"TikTok didn't answer through NordVPN ({said[0]}), so it isn't kept.")
    path = _backup_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(f".{threading.get_ident()}.part")
    with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
        out.write("\n".join(found) + "\n")
    partial.replace(path)
    _resting.clear()
    log.info("the TikTok backup (NordVPN) is saved")


def forget_backup(settings=None) -> None:
    _backup_path(settings).unlink(missing_ok=True)


def reach(through: str, url: str = CHECK, timeout: float = TIMEOUT) -> str | None:
    """None when TikTok answers `url` through `through` (DIRECT: without a proxy), as the
    downloads ask it (yt-dlp), with any status; else what went wrong."""
    from yt_dlp import YoutubeDL
    from yt_dlp.networking.exceptions import HTTPError

    options = {"quiet": True, "no_warnings": True, "socket_timeout": timeout}
    if through != DIRECT:
        options["proxy"] = through
    try:
        with YoutubeDL(options) as ydl, ydl.urlopen(url) as reply:
            reply.read(256)
            if BLOCKED.search(reply.url or ""):
                return BLOCKED_SAID
    except HTTPError:
        return None  # TikTok's own error page: it answered
    except Exception as exc:
        return _said(exc)
    return None


def _checked(through: str, probe, check) -> dict:
    found = {"tunnel": None, "tunnel_said": "", "tiktok": None, "tiktok_said": "",
             "seconds": None}  # fmt: skip
    if through != DIRECT:
        down = probe(through)
        found["tunnel"], found["tunnel_said"] = down is None, down or ""
        if down:
            found["tiktok"], found["tiktok_said"] = False, "not asked: the tunnel is down"
            return found
    began = time.monotonic()
    said = check(through)
    found["tiktok"], found["tiktok_said"] = said is None, said or ""
    found["seconds"] = round(time.monotonic() - began, 2)
    return found


def status(settings=None, probe=tunnel, check=reach) -> dict:
    """The gateway as the System page shows it: whether one is set, whether its tunnel is
    up, and whether TikTok answers through it (and how fast); `backup`: the same for the
    NordVPN login (its first server that answers), None when none is saved."""
    first, saved = (settings or get_settings()).tiktok_proxy, backups(settings)
    if first == DIRECT:
        saved = []
    asked = [*([first] if first else []), *saved]
    with ThreadPoolExecutor(max(1, len(asked))) as pool:
        told = list(pool.map(lambda way: _checked(way, probe, check), asked))
    none = {"tunnel": None, "tunnel_said": "", "tiktok": None, "tiktok_said": "", "seconds": None}
    backup = None
    if saved:
        answers = told[-len(saved) :]
        backup = next((one for one in answers if one["tiktok"]), answers[0])
    return {"set": bool(first), "proxy": shown(first), "direct": first == DIRECT,
            **(told[0] if first else none), "backup": backup}  # fmt: skip


def keep_picture(ydl, meta: dict, folder: Path) -> str:
    """A TikTok video's picture (`meta`'s, from yt-dlp `ydl`, which goes through the
    gateway), kept small in `folder` and given as the editor's own address
    (/api/thumbs/<name>); TikTok's own address when it can't be fetched."""
    from io import BytesIO

    from PIL import Image

    address, name = meta.get("thumbnail") or "", f"tt-{meta.get('id')}.jpg"
    if not address or not PICTURE.fullmatch(name):
        return address
    path = folder / name
    if not path.is_file():
        try:
            with ydl.urlopen(address) as reply:
                data = reply.read(5_000_000)
            with Image.open(BytesIO(data)) as picture:
                picture = picture.convert("RGB")
                picture.thumbnail((PICTURE_WIDTH, PICTURE_WIDTH * 2))
                folder.mkdir(parents=True, exist_ok=True)
                partial = path.with_suffix(".part")
                picture.save(partial, "JPEG", quality=82)
                partial.replace(path)
        except Exception as exc:
            log.info("couldn't keep the picture of TikTok video %s: %s", meta.get("id"), exc)
            return address
    return f"/api/thumbs/{name}"
