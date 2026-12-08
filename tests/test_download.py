import itertools
import re
import threading
import time
from pathlib import Path
from typing import ClassVar

import pytest
import yt_dlp

from agentic_editor import download


class FakeSite:
    """Stands in for yt-dlp: one video, which takes a moment to download."""

    def __init__(self):
        self.downloads = 0
        self.at_once = 0
        self.most_at_once = 0
        self.lock = threading.Lock()
        site = self

        class YoutubeDL:
            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def extract_info(self, url, download=False):
                if download:
                    with site.lock:
                        site.downloads += 1
                        site.at_once += 1
                        site.most_at_once = max(site.most_at_once, site.at_once)
                    time.sleep(0.2)
                    with open(self.options["outtmpl"].replace("%(ext)s", "mkv"), "w") as f:
                        f.write("video")
                    with site.lock:
                        site.at_once -= 1
                return {"extractor_key": "Youtube", "id": "abc", "title": "A song"}

        self.YoutubeDL = YoutubeDL


@pytest.fixture
def site(monkeypatch):
    fake = FakeSite()
    monkeypatch.setattr(yt_dlp, "YoutubeDL", fake.YoutubeDL)
    return fake


def test_two_jobs_for_one_link_download_it_once(tmp_path, site):
    found = []
    threads = [
        threading.Thread(target=lambda: found.append(download.fetch("https://x.test/v", tmp_path)))
        for _ in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert site.downloads == 1 and site.most_at_once == 1
    assert [s.path for s in found] == [tmp_path / "Youtube-abc" / "source.mkv"] * 2


def test_a_link_downloaded_before_needs_no_site(tmp_path, site, monkeypatch):
    first = download.fetch("https://x.test/v", tmp_path)

    def offline(options):
        raise OSError("no network")

    monkeypatch.setattr(yt_dlp, "YoutubeDL", offline)
    assert download.fetch("https://x.test/v", tmp_path) == first


VIDEO = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


def test_youtube_links_and_searches_are_told_from_other_sites():
    for url in (
        VIDEO,
        "https://youtu.be/jNQXAC9IVRw",
        "https://m.youtube.com/shorts/abc",
        "https://www.youtube.com/@channel/shorts",
        "ytsearch20:a song",
        "ytsearch:x",
    ):
        assert download.is_youtube(url), url
    for url in (
        "https://www.instagram.com/reel/x/",
        "https://x.com/a/status/1",
        "https://notyoutube.com/watch?v=1",
        "https://kick.com/a/clips/b",
        "a song",
    ):
        assert not download.is_youtube(url), url  # fmt: skip


def test_yt_dlp_signs_in_with_a_copy_of_the_cookies_file(tmp_path, monkeypatch):
    from agentic_editor.settings import get_settings

    cookies = tmp_path / "youtube-cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    monkeypatch.setattr(get_settings(), "cookies_file", cookies)
    with download.signed_in({"quiet": True}, VIDEO) as options:
        copy = Path(options["cookiefile"])
        assert copy != cookies and copy.read_text() == cookies.read_text()
        assert options["quiet"]
    assert not copy.exists()  # yt-dlp wrote to its own copy, gone once done
    # Only YouTube gets the YouTube login.
    with download.signed_in({"quiet": True}, "https://www.instagram.com/reel/x/") as options:
        assert "cookiefile" not in options

    monkeypatch.setattr(get_settings(), "cookies_file", tmp_path / "gone.txt")
    with download.signed_in({"quiet": True}, VIDEO) as options:
        assert "cookiefile" not in options and options["quiet"]  # missing: as without one
    monkeypatch.setattr(get_settings(), "cookies_file", None)
    monkeypatch.setattr(get_settings(), "media_dir", tmp_path / "media")
    with download.signed_in({"quiet": True}, VIDEO) as options:
        assert "cookiefile" not in options and options["quiet"]


def test_yt_dlp_may_solve_youtube_s_puzzle_in_any_installed_runtime(tmp_path, monkeypatch):
    from agentic_editor.settings import get_settings

    monkeypatch.setattr(get_settings(), "cookies_file", None)
    monkeypatch.setattr(get_settings(), "media_dir", tmp_path / "media")
    # yt-dlp turns on only deno by itself; node is what a Mac set up by setup-macos.sh has.
    for url in (VIDEO, "ytsearch5:a song", "https://x.com/a/status/1"):
        with download.signed_in({"quiet": True}, url) as options:
            assert set(options["js_runtimes"]) >= {"deno", "node"}
    with download.signed_in({"js_runtimes": {"bun": {}}}, VIDEO) as options:
        assert options["js_runtimes"] == {"bun": {}}  # the caller's own choice stays


YOUTUBE_COOKIES = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t1830000000\tLOGIN_INFO\tAFmmF2sw%3Asecret\n"
    ".youtube.com\tTRUE\t/\tTRUE\t1820000000\t__Secure-3PAPISID\tabc/def\n"
    "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1820000000\t__Secure-3PSID\tg.a000\n"
    ".youtube.com\tTRUE\t/\tTRUE\t0\tYSC\tq\n"
    ".google.com\tTRUE\t/\tTRUE\t1820000000\tSID\tnot-youtube\n"
    ".notyoutube.com\tTRUE\t/\tTRUE\t1820000000\tLOGIN_INFO\tnot-youtube\n"
)


def test_a_youtube_login_pasted_on_the_system_page_signs_yt_dlp_in(tmp_path, monkeypatch):
    from agentic_editor.settings import get_settings

    monkeypatch.setattr(get_settings(), "cookies_file", None)
    monkeypatch.setattr(get_settings(), "media_dir", tmp_path / "media")
    state = download.save_login(download.YOUTUBE, YOUTUBE_COOKIES)
    # Until the first sign-in cookie to expire (__Secure-3PAPISID, before LOGIN_INFO).
    assert state["set"] and state["until"].timestamp() == 1820000000
    kept = tmp_path / "media" / "youtube-cookies.txt"
    assert kept.stat().st_mode & 0o777 == 0o600
    assert "LOGIN_INFO" in kept.read_text() and "__Secure-3PSID" in kept.read_text()
    assert "not-youtube" not in kept.read_text()  # only YouTube's are kept
    with download.signed_in({"quiet": True}, VIDEO) as options:
        assert "LOGIN_INFO" in Path(options["cookiefile"]).read_text()
    assert download.forget_login(download.YOUTUBE)["set"] is False
    with download.signed_in({"quiet": True}, VIDEO) as options:
        assert "cookiefile" not in options


def test_youtube_cookies_without_a_sign_in_are_refused(tmp_path, monkeypatch):
    from agentic_editor.settings import get_settings

    monkeypatch.setattr(get_settings(), "cookies_file", None)
    monkeypatch.setattr(get_settings(), "media_dir", tmp_path / "media")
    signed_out = YOUTUBE_COOKIES.replace("LOGIN_INFO\tAFmmF2sw%3Asecret", "LOGIN_INFO\t")
    with pytest.raises(ValueError, match=r"no YouTube sign-in .*no LOGIN_INFO for youtube"):
        download.save_login(download.YOUTUBE, signed_out)
    with pytest.raises(ValueError, match="no SAPISID or __Secure-3PAPISID or __Secure-1PAPISID"):
        download.save_login(download.YOUTUBE, YOUTUBE_COOKIES.replace("3PAPISID", "3PX"))
    assert not (tmp_path / "media" / "youtube-cookies.txt").exists()
    exported = (  # a JSON export works too
        '[{"domain": ".youtube.com", "name": "LOGIN_INFO", "value": "x", "path": "/", '
        '"secure": true, "expirationDate": 1830000000.5}, {"domain": ".youtube.com", '
        '"name": "SAPISID", "value": "y", "path": "/", "secure": true, "expirationDate": 0}]'
    )
    state = download.save_login(download.YOUTUBE, exported)
    assert state["set"] and state["until"].timestamp() == 1830000000


def test_a_youtube_cookies_file_the_settings_name_is_where_the_login_goes(tmp_path, monkeypatch):
    from agentic_editor.settings import get_settings

    monkeypatch.setattr(get_settings(), "cookies_file", tmp_path / "mine.txt")
    download.save_login(download.YOUTUBE, YOUTUBE_COOKIES)
    assert "LOGIN_INFO" in (tmp_path / "mine.txt").read_text()


BOT = (
    "ERROR: [youtube] qzAm4LKWkBU: Sign in to confirm you’re not a bot. Use "
    "--cookies-from-browser or --cookies for the authentication."
)


class Blocked:
    """yt-dlp while YouTube wants this computer to sign in."""

    calls = 0

    def __init__(self, options):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def extract_info(self, url, download=False):
        Blocked.calls += 1
        raise yt_dlp.utils.DownloadError(BOT)


@pytest.fixture
def youtube_login(tmp_path, monkeypatch):
    from agentic_editor.settings import get_settings

    monkeypatch.setattr(get_settings(), "cookies_file", None)
    monkeypatch.setattr(get_settings(), "media_dir", tmp_path / "media")
    return tmp_path / "media" / "youtube-cookies.txt"


def _rest_over():
    """As if YouTube's rest had ended (the clock moved on), the checks in a row kept."""
    download._youtube["until"] = 0.0


def test_youtube_asking_to_sign_in_rests_youtube_and_says_why(tmp_path, youtube_login, monkeypatch):
    Blocked.calls = 0
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Blocked)
    url = "https://www.youtube.com/shorts/qzAm4LKWkBU"
    before = time.time()
    with pytest.raises(
        download.YouTubeBusy, match=r"no YouTube login is set up .*System page"
    ) as e:
        download.fetch(url, tmp_path / "sources")
    rest = e.value.until.timestamp() - before
    assert download.YOUTUBE_RESTS[0] - 5 < rest < download.YOUTUBE_RESTS[0] + 5
    assert download.youtube_rest() == e.value.until
    # While it rests, YouTube isn't asked at all; other sites are.
    with pytest.raises(download.YouTubeBusy):
        download.fetch(url, tmp_path / "sources")
    with pytest.raises(download.YouTubeBusy), download.signed_in({}, "ytsearch5:a song"):
        pass
    assert Blocked.calls == len(download.GUEST_WAYS)  # each once, then none
    with download.signed_in({}, "https://www.instagram.com/reel/x/") as options:
        assert options["js_runtimes"]

    # Asked again after the rest, signed in: it says so, and rests longer.
    download.save_login(download.YOUTUBE, YOUTUBE_COOKIES)
    _rest_over()
    before = time.time()
    with pytest.raises(download.YouTubeBusy, match="even signed in with the YouTube login") as e:
        download.fetch(url, tmp_path / "sources")
    assert e.value.until.timestamp() - before > download.YOUTUBE_RESTS[1] - 5
    assert Blocked.calls == 2 * len(download.GUEST_WAYS) + 1  # and the login


def test_a_youtube_answer_ends_the_rests_in_a_row(youtube_login):
    def check():
        with pytest.raises(download.YouTubeBusy) as e, download.signed_in({}, VIDEO):
            raise yt_dlp.utils.DownloadError(BOT)
        return e.value.until.timestamp() - time.time()

    assert check() < download.YOUTUBE_RESTS[0] + 5
    _rest_over()
    assert check() > download.YOUTUBE_RESTS[1] - 5
    _rest_over()
    assert check() > download.YOUTUBE_RESTS[2] - 5
    _rest_over()
    assert check() > download.YOUTUBE_RESTS[2] - 5  # the longest stays the longest
    _rest_over()
    with download.signed_in({}, VIDEO):
        pass  # answered
    assert check() < download.YOUTUBE_RESTS[0] + 5


def test_calls_already_on_their_way_dont_make_the_rest_longer(youtube_login):
    """A research looks up four videos at once: all four come back with the bot check."""
    first = download._bot_check()
    assert download._bot_check() == first
    assert download._youtube["checks"] == 1


def test_youtube_calls_take_turns_and_other_sites_dont_wait(youtube_login, monkeypatch):
    monkeypatch.setattr(download, "YOUTUBE_GAP", 0.3)
    starts = []

    def call(url):
        with download.signed_in({}, url):
            starts.append((url, time.monotonic()))

    threads = [threading.Thread(target=call, args=(f"{VIDEO}{i}",)) for i in range(4)]
    began = time.monotonic()
    for t in threads:
        t.start()
    call("https://www.instagram.com/reel/x/")  # not held up by the YouTube calls
    for t in threads:
        t.join()
    youtube = sorted(at for url, at in starts if "youtube" in url)
    assert all(b - a >= 0.29 for a, b in itertools.pairwise(youtube))
    instagram = next(at for url, at in starts if "instagram" in url)
    assert instagram - began < 0.2


class Rotating:
    """yt-dlp signed in: YouTube answers with fresh security cookies (SIDCC), clears one
    and sets one, and yt-dlp writes its cookies back into the file it was given."""

    def __init__(self, options):
        self.cookies = Path(options["cookiefile"])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        text = self.cookies.read_text()
        text = text.replace("SIDCC\told", "SIDCC\tnew").replace(
            ".youtube.com\tTRUE\t/\tTRUE\t0\tYSC\tq\n", ""
        )
        self.cookies.write_text(text + ".youtube.com\tTRUE\t/\tTRUE\t1830000000\tPREF\tf6\n")

    def extract_info(self, url, download=False):
        return {"extractor_key": "Youtube", "id": "jNQXAC9IVRw", "title": "Me at the zoo"}


ROTATING = YOUTUBE_COOKIES + ".youtube.com\tTRUE\t/\tTRUE\t1830000000\tSIDCC\told\n"


def test_youtube_s_fresh_cookies_are_kept_in_the_login(youtube_login, monkeypatch):
    download.save_login(download.YOUTUBE, ROTATING)
    pasted = youtube_login.stat().st_mtime
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Rotating)
    with download.signed_in({}, VIDEO) as options, yt_dlp.YoutubeDL(options) as ydl:
        ydl.extract_info(VIDEO)
    kept = youtube_login.read_text()
    assert "SIDCC\tnew" in kept and "SIDCC\told" not in kept
    assert "PREF\tf6" in kept and "\tYSC\t" not in kept
    assert "LOGIN_INFO\tAFmmF2sw%3Asecret" in kept and "__Secure-3PSID\tg.a000" in kept
    assert youtube_login.stat().st_mode & 0o777 == 0o600
    state = download.login_state(download.YOUTUBE)
    assert abs(state["since"].timestamp() - pasted) < 0.001 and state["signed_out"] is None
    # The next call sends the fresh ones.
    with download.signed_in({}, VIDEO) as options:
        assert "SIDCC\tnew" in Path(options["cookiefile"]).read_text()


def test_a_login_youtube_signs_out_is_marked_and_no_longer_sent(youtube_login, monkeypatch):
    download.save_login(download.YOUTUBE, YOUTUBE_COOKIES)
    with download.signed_in({}, VIDEO) as options:
        copy = Path(options["cookiefile"])
        copy.write_text(copy.read_text().replace("LOGIN_INFO\tAFmmF2sw%3Asecret", "LOGIN_INFO\t"))
    assert "LOGIN_INFO\tAFmmF2sw%3Asecret" in youtube_login.read_text()  # left as pasted
    state = download.login_state(download.YOUTUBE)
    assert state["set"] and state["signed_out"] is not None
    with download.signed_in({}, VIDEO) as options:
        assert "cookiefile" not in options
    signed_out = pytest.raises(download.YouTubeBusy, match="YouTube signed out the YouTube login")
    with signed_out, download.signed_in({}, VIDEO):
        raise yt_dlp.utils.DownloadError(BOT)
    # A fresh login is sent again.
    assert download.save_login(download.YOUTUBE, YOUTUBE_COOKIES)["signed_out"] is None
    _rest_over()
    with download.signed_in({}, VIDEO) as options:
        assert "cookiefile" in options
    download.forget_login(download.YOUTUBE)
    assert not youtube_login.with_name("youtube-cookies.txt.signed-out").exists()


def test_a_login_pasted_while_a_call_runs_isnt_overwritten_by_it(youtube_login):
    download.save_login(download.YOUTUBE, ROTATING)
    fresh = ROTATING.replace("AFmmF2sw%3Asecret", "AFmmF2sw%3Afresh")
    with download.signed_in({}, VIDEO) as options:
        copy = Path(options["cookiefile"])
        download.save_login(download.YOUTUBE, fresh)
        copy.write_text(copy.read_text().replace("SIDCC\told", "SIDCC\tnew"))
    kept = youtube_login.read_text()
    assert "AFmmF2sw%3Afresh" in kept and "SIDCC\told" in kept


SENSITIVE = (
    "ERROR: [Instagram] Df2AEd5RJ3U: This content isn't available to everyone: It can't be "
    "seen by certain audiences."
)
COOKIES = (
    "# Netscape HTTP Cookie File\n"
    ".instagram.com\tTRUE\t/\tTRUE\t1795000000\tsessionid\t123%3Aabc\n"
    ".instagram.com\tTRUE\t/\tTRUE\t1795000000\tcsrftoken\txyz\n"
    ".google.com\tTRUE\t/\tTRUE\t1795000000\tSID\tnot-instagram\n"
)


class Restricted:
    """Instagram through yt-dlp: a reel shown only to people signed in; signed in, it comes."""

    asked: ClassVar[list[dict]] = []

    def __init__(self, options):
        self.options = options
        Restricted.asked.append(options)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def extract_info(self, url, download=False):
        cookies = self.options.get("cookiefile")
        if not cookies or not re.search(r"sessionid\t\S", Path(cookies).read_text()):
            raise yt_dlp.utils.DownloadError(SENSITIVE)
        if download:
            Path(self.options["outtmpl"].replace("%(ext)s", "mp4")).write_text("video")
        return {"extractor_key": "Instagram", "id": "Df2AEd5RJ3U", "title": "Video by kick"}


@pytest.fixture
def instagram(tmp_path, monkeypatch):
    from agentic_editor.settings import get_settings

    Restricted.asked = []
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Restricted)
    monkeypatch.setattr(get_settings(), "instagram_cookies_file", tmp_path / "ig-cookies.txt")
    return tmp_path / "ig-cookies.txt"


def test_a_reel_instagram_shows_only_signed_in_says_what_to_do(tmp_path, instagram):
    url = "https://www.instagram.com/reel/Df2AEd5RJ3U/?cnvx=abc"
    with pytest.raises(RuntimeError, match="no Instagram login is set up for downloads yet"):
        download.fetch(url, tmp_path / "sources")


def test_with_an_instagram_login_such_a_reel_downloads_signed_in(tmp_path, instagram):
    state = download.save_login(download.INSTAGRAM, COOKIES)
    assert state["set"] and state["until"].year == 2026
    kept = instagram.read_text()
    assert "sessionid" in kept and "google" not in kept  # only Instagram's are kept
    assert instagram.stat().st_mode & 0o777 == 0o600
    url = "https://www.instagram.com/reel/Df2AEd5RJ3U/"
    source = download.fetch(url, tmp_path / "sources")
    assert source.path.read_text() == "video"
    # Asked without the login first; signed in after, and straight away for the download.
    assert [("cookiefile" in o) for o in Restricted.asked] == [False, True, True]


def test_an_expired_instagram_login_says_so(tmp_path, instagram):
    download.save_login(download.INSTAGRAM, COOKIES)
    instagram.write_text(COOKIES.replace("sessionid\t123%3Aabc", "sessionid\t"))
    with pytest.raises(RuntimeError, match="login has most likely expired"):
        download.fetch("https://www.instagram.com/reel/Df2AEd5RJ3U/", tmp_path / "sources")


def test_other_sites_never_get_the_instagram_login(tmp_path, instagram):
    download.save_login(download.INSTAGRAM, COOKIES)
    with pytest.raises(yt_dlp.utils.DownloadError):
        download.fetch("https://kick.com/x/clips/clip_1", tmp_path / "sources")
    assert not any("cookiefile" in o for o in Restricted.asked)


def test_instagram_cookies_are_checked_before_they_are_kept(instagram):
    with pytest.raises(ValueError, match="no Instagram sign-in"):
        download.save_login(download.INSTAGRAM, ".google.com\tTRUE\t/\tTRUE\t0\tSID\tx\n" * 2)
    assert not instagram.exists()
    exported = (
        '[{"domain": ".instagram.com", "name": "sessionid", "value": "1%3Aq", "path": "/", '
        '"secure": true, "expirationDate": 1795000000.5}]'
    )
    assert download.save_login(download.INSTAGRAM, exported)["set"]  # a JSON export works too
    assert download.forget_login(download.INSTAGRAM) == {
        "set": False, "since": None, "until": None, "signed_out": None
    }  # fmt: skip


def test_a_reel_refused_to_the_login_too_says_instagrams_reason(tmp_path, instagram, monkeypatch):
    """Signed in, Instagram answers a reel it won't show that account with a 400 (all yt-dlp
    says); its own reason is asked for and passed on, with what to change."""

    class Gated(Restricted):
        def extract_info(self, url, download=False):
            if self.options.get("cookiefile"):
                raise yt_dlp.utils.DownloadError(
                    "ERROR: [Instagram] DdeOTl4M7tx: Video info extraction failed: HTTP Error "
                    "400: Bad Request (caused by <HTTPError 400: Bad Request>)"
                )
            return super().extract_info(url, download)

    download.save_login(download.INSTAGRAM, COOKIES)
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Gated)
    asked = []
    monkeypatch.setattr(
        download, "instagram_gate",
        lambda url, cookies: asked.append(url) or "People under 25 can't see this content",
    )  # fmt: skip
    with pytest.raises(RuntimeError) as failed:
        download.fetch("https://www.instagram.com/reel/DdeOTl4M7tx/", tmp_path / "sources")
    assert '"People under 25 can\'t see this content"' in str(failed.value)
    assert "Sensitive content to More" in str(failed.value) and asked


def test_instagrams_reason_is_read_from_its_api(tmp_path, monkeypatch):
    import httpx

    cookies = tmp_path / "c.txt"
    cookies.write_text(COOKIES)
    seen = {}

    class Reply:
        def json(self):
            return {"message": "geoblock_required", "gating_type": "unappealable",
                    "title": "This content may be inappropriate",
                    "description": "It's unavailable for certain audiences."}  # fmt: skip

    def get(url, cookies=None, headers=None, timeout=None):
        seen.update(url=url, cookies=cookies, headers=headers)
        return Reply()

    monkeypatch.setattr(httpx, "get", get)
    said = download.instagram_gate("https://www.instagram.com/reel/Df2AEd5RJ3U/?x=1", cookies)
    assert said == "This content may be inappropriate It's unavailable for certain audiences."
    assert seen["url"].endswith("/media/4032410823334075860/info/")  # the reel's own number
    assert seen["cookies"]["sessionid"] == "123%3Aabc" and "SID" not in seen["cookies"]
    assert download.instagram_gate("https://kick.com/x", cookies) is None


def test_a_busy_instagram_is_asked_once_more_after_a_pause(tmp_path, instagram, monkeypatch):
    """A retried job failed on "HTTP Error 560" and downloaded a minute later."""
    tries = []

    class Busy(Restricted):
        def extract_info(self, url, download=False):
            if self.options.get("cookiefile"):
                tries.append(download)
                if len(tries) == 1:
                    raise yt_dlp.utils.DownloadError(
                        "ERROR: [Instagram] DdeOTl4M7tx: Video info extraction failed: HTTP Error "
                        "560: - (caused by <HTTPError 560: ->)"
                    )
            return super().extract_info(url, download)

    download.save_login(download.INSTAGRAM, COOKIES)
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Busy)
    monkeypatch.setattr(download, "INSTAGRAM_PAUSE", 0)
    source = download.fetch("https://www.instagram.com/reel/DdeOTl4M7tx/", tmp_path / "sources")
    assert source.path.read_text() == "video" and tries == [False, False, True]


def test_youtube_calls_carry_po_tokens_when_a_token_server_is_set(youtube_login, monkeypatch):
    from agentic_editor.settings import get_settings

    monkeypatch.setattr(get_settings(), "pot_provider_url", "http://127.0.0.1:4416/")
    with download.signed_in({}, VIDEO) as options:
        assert options["extractor_args"] == {
            "youtube": {"fetch_pot": ["always"]},
            "youtubepot-bgutilhttp": {"base_url": ["http://127.0.0.1:4416"]},
        }
    given = {"extractor_args": {"youtube": {"player_client": ["tv"]}}}
    with download.signed_in(given, "ytsearch5:a song") as options:
        assert options["extractor_args"]["youtube"] == {
            "player_client": ["tv"],
            "fetch_pot": ["always"],
        }
    assert given == {"extractor_args": {"youtube": {"player_client": ["tv"]}}}  # left as it was
    with download.signed_in({}, "https://www.instagram.com/reel/x/") as options:
        assert "extractor_args" not in options
    monkeypatch.setattr(get_settings(), "pot_provider_url", "")
    with download.signed_in({}, VIDEO) as options:
        assert "extractor_args" not in options


def test_the_token_server_says_whether_it_answers(monkeypatch):
    import httpx

    from agentic_editor.settings import get_settings

    monkeypatch.setattr(get_settings(), "pot_provider_url", "")
    assert download.token_server() == {"set": False, "up": False, "version": None}
    monkeypatch.setattr(get_settings(), "pot_provider_url", "http://127.0.0.1:4416")
    asked = []

    def answers(url, timeout):
        asked.append(url)
        return httpx.Response(200, json={"version": "2.0.2"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", answers)
    assert download.token_server() == {"set": True, "up": True, "version": "2.0.2"}
    assert asked == ["http://127.0.0.1:4416/ping"]

    def refused(url, timeout):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "get", refused)
    assert download.token_server() == {"set": True, "up": False, "version": None}


def test_the_po_token_plugin_is_installed_for_yt_dlp():
    import importlib.metadata

    assert importlib.metadata.version("bgutil-ytdlp-pot-provider") == "2.0.2"


class OneWayOpen:
    """YouTube turning away every way but the ones named in `open`."""

    open: ClassVar[set] = set()
    asked: ClassVar[list] = []

    def __init__(self, options):
        self.options = options

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def way(self):
        if "cookiefile" in self.options:
            return "login"
        if self.options.get("extractor_args", {}).get("youtube", {}).get("player_client"):
            return "embedded"
        return "ipv4" if self.options.get("source_address") else "system"

    def extract_info(self, url, download=False):
        OneWayOpen.asked.append(self.way())
        if self.way() not in OneWayOpen.open:
            raise RuntimeError("Sign in to confirm you're not a bot")
        return {"id": "x"}


def _look(url=VIDEO):
    return download.ask({}, url, lambda o: OneWayOpen(o).extract_info(url))


def test_a_refused_way_gives_the_next_one_its_turn_and_the_login_goes_last(
    youtube_login, monkeypatch
):
    monkeypatch.setattr(download, "YOUTUBE_GAP", 0)
    download.save_login(download.YOUTUBE, YOUTUBE_COOKIES)
    OneWayOpen.open, OneWayOpen.asked = {"system"}, []
    assert _look() == {"id": "x"} and OneWayOpen.asked == ["ipv4", "system"]
    assert download.youtube_rest() is None
    # The way that worked is asked first next time; the login only when all guests fail.
    OneWayOpen.open, OneWayOpen.asked = {"login"}, []
    assert _look() == {"id": "x"}
    assert OneWayOpen.asked == ["system", "ipv4", "embedded", "login"]
    OneWayOpen.open, OneWayOpen.asked = set(), []
    with pytest.raises(download.YouTubeBusy):
        _look()
    assert len(OneWayOpen.asked) == 4 and download.youtube_rest() is not None


def test_an_error_about_the_video_itself_is_not_asked_another_way(youtube_login, monkeypatch):
    monkeypatch.setattr(download, "YOUTUBE_GAP", 0)
    asked = []

    def gone(options):
        asked.append(options)
        raise RuntimeError("Video unavailable")

    with pytest.raises(RuntimeError, match="unavailable"):
        download.ask({}, VIDEO, gone)
    assert len(asked) == 1 and download.youtube_rest() is None
