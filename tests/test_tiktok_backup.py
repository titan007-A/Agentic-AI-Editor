"""TikTok's second way (a NordVPN login) and its jobs waiting while no way answers."""

import socket
import stat
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import yt_dlp

from agentic_editor import download, jobs, research, tiktok
from agentic_editor.backends import Backends
from agentic_editor.db import Event, Job, make_sessionmaker
from agentic_editor.settings import ROOT, Settings, get_settings

VIDEO = "https://www.tiktok.com/@khaby.lame/video/7234567890123456789"
NOW = datetime(2026, 12, 15, 16, 0, tzinfo=UTC)
USER, WORD = "sErv1ceUser", "p@ss:w/rd#1"


class LoginProxy:
    """A SOCKS5 server on this machine that asks for a login, as NordVPN's do, and answers
    every page itself."""

    def __init__(self, username=USER, password=WORD):
        self.login = (username.encode(), password.encode())
        self.asked = []
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.one, args=(conn,), daemon=True).start()

    def one(self, conn):
        with conn, conn.makefile("rb") as read:
            offered = read.read(read.read(2)[1])
            if 2 not in offered:
                conn.sendall(b"\x05\xff")
                return
            conn.sendall(b"\x05\x02")
            if not read.read(1):
                return
            name = read.read(read.read(1)[0])
            word = read.read(read.read(1)[0])
            if (name, word) != self.login:
                conn.sendall(b"\x01\x01")
                return
            conn.sendall(b"\x01\x00")
            head = read.read(4)
            if len(head) < 4:
                return  # only the login was tried
            assert head[3] == 3  # a name, looked up by the proxy (socks5h)
            self.asked.append(read.read(read.read(1)[0]).decode())
            read.read(2)
            conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            while read.readline().strip():
                pass
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")


def way(port, username="a", password="b"):
    return f"socks5h://{username}:{password}@127.0.0.1:{port}"


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def rested():
    tiktok._resting.clear()
    yield
    tiktok._resting.clear()


@pytest.fixture
def settings(tmp_path):
    return Settings(media_dir=tmp_path / "media", tiktok_proxy="")


@pytest.fixture
def nord(monkeypatch):
    """NordVPN's servers stood in for by one on this machine."""
    server = LoginProxy()
    monkeypatch.setattr(tiktok, "NORD", ("127.0.0.1",))
    monkeypatch.setattr(tiktok, "NORD_PORT", server.port)
    return server


def over_http(through):
    return tiktok.reach(through, "http://www.tiktok.com/robots.txt")


def test_a_login_is_kept_once_tiktok_answers_through_it(nord, settings):
    tiktok.save_backup(f" {USER} ", WORD, settings, check=over_http)
    assert nord.asked == ["www.tiktok.com"]
    path = settings.media_dir / tiktok.BACKUP_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert tiktok.available(settings) and tiktok.up(settings)
    assert over_http(tiktok.proxy(settings)) is None
    tiktok.forget_backup(settings)
    assert not path.exists() and not tiktok.available(settings)


def test_a_login_that_doesnt_work_isnt_kept(nord, settings):
    with pytest.raises(ValueError, match="service credentials"):
        tiktok.save_backup("me@example.com", "my own password", settings, check=over_http)
    with pytest.raises(ValueError, match="TikTok didn't answer through NordVPN \\(timed out\\)"):
        tiktok.save_backup(USER, WORD, settings, check=lambda way: "timed out")
    assert not settings.media_dir.exists()


def test_the_login_is_never_shown(nord, settings):
    tiktok.save_backup(USER, WORD, settings, check=over_http)
    told = tiktok.status(settings, check=over_http)
    assert told["backup"]["tiktok"] and told["set"] is False
    assert USER not in str(told) and "p%40ss" not in str(told)
    assert tiktok.shown(tiktok.proxy(settings)) == f"socks5h://127.0.0.1:{nord.port}"
    failed = Exception(f"proxy {tiktok.proxy(settings)} broke")
    assert USER not in tiktok._said(failed)


def backed_up(settings, *ports):
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    found = [way(port, USER, "p%40ss%3Aw%2Frd%231") for port in ports]
    (settings.media_dir / tiktok.BACKUP_FILE).write_text("\n".join(found))
    return found


def test_the_backup_carries_tiktok_only_while_the_gateway_mac_is_off(nord, settings):
    from tests.test_tiktok import SocksServer

    [backup] = backed_up(settings, nord.port)
    mac = SocksServer()
    settings.tiktok_proxy = f"socks5h://127.0.0.1:{mac.port}"
    assert tiktok.proxy(settings) == settings.tiktok_proxy
    settings.tiktok_proxy = f"socks5h://127.0.0.1:{closed_port()}"
    assert tiktok.proxy(settings) == backup
    settings.tiktok_proxy = "direct"
    assert tiktok.ways(settings) == ["direct"]


def test_a_way_that_fails_hands_the_video_to_the_next(nord, settings):
    """The tunnel answers but the VPN behind it is off: the same try goes on by the backup."""
    from tests.test_tiktok import SocksServer

    [backup] = backed_up(settings, nord.port)
    mac = settings.tiktok_proxy = f"socks5h://127.0.0.1:{SocksServer().port}"
    went = []

    def work(given):
        went.append(given["proxy"])
        if given["proxy"] == mac:
            raise yt_dlp.utils.DownloadError("Connection to www.tiktok.com timed out")
        return "the video"

    assert tiktok.carried(VIDEO, {"quiet": True}, work, settings) == "the video"
    assert went == [mac, backup]
    went.clear()
    tiktok.carried(VIDEO, {}, work, settings)  # and isn't waited for again for a while
    assert went == [backup]

    def gone(given):
        raise yt_dlp.utils.DownloadError("Video not available")

    with pytest.raises(yt_dlp.utils.DownloadError, match="not available"):
        tiktok.carried(VIDEO, {}, gone, settings)


def test_every_way_down_says_so_and_ends(settings):
    backed_up(settings, closed_port(), closed_port())
    settings.tiktok_proxy = f"socks5h://127.0.0.1:{closed_port()}"
    went = []

    def work(given):
        went.append(given["proxy"])
        raise yt_dlp.utils.DownloadError("[Errno 61] Connection refused")

    with pytest.raises(tiktok.GatewayDown):
        tiktok.carried(VIDEO, {}, work, settings)
    assert len(went) == 1  # none of them answers, so no other is worth a try
    assert not tiktok.up(settings)


@pytest.fixture
def queue(tmp_path, monkeypatch):
    Session = make_sessionmaker(tmp_path / "app.db")
    with Session() as db:
        db.add(Job(id="t1", source=VIDEO, presets=["square-1x1"],
                   created_at=datetime.now(UTC) - timedelta(minutes=1)))  # fmt: skip
        db.commit()
    later = []
    monkeypatch.setattr(jobs.process, "schedule", lambda args, delay: later.append((args, delay)))
    monkeypatch.setattr(jobs, "get_backends", lambda: Backends("cpu", "cpu", "x264", "h264"))
    settings = Settings(presets_dir=ROOT / "presets", media_dir=tmp_path / "media")
    return SimpleNamespace(Session=Session, later=later, settings=settings)


def fetching(source, presets, settings, backends, notes, progress, run_id):
    progress("download", f"fetching {source}")
    download.fetch(source, settings.media_dir / "sources")


def events(queue):
    with queue.Session() as db:
        return [(e.stage, e.message) for e in db.query(Event).order_by(Event.id)]


def test_a_tiktok_job_waits_until_tiktok_can_be_reached(queue, monkeypatch):
    monkeypatch.setattr(get_settings(), "tiktok_proxy", f"socks5h://127.0.0.1:{closed_port()}")
    monkeypatch.setattr(get_settings(), "media_dir", queue.settings.media_dir)
    for _ in range(4):
        jobs.run_job("t1", queue.Session, queue.settings, fetching)
    with queue.Session() as db:
        job = db.get(Job, "t1")
        assert (job.status, job.stage, job.error) == ("queued", jobs.TIKTOK_WAITING, None)
        assert jobs.waiting(job)
        assert jobs.next_turn(db, datetime.now(UTC)) is None
        assert jobs.next_turn(db, datetime.now(UTC) + jobs.TIKTOK_EVERY) == ("job", "t1")
    assert len(queue.later) == 4 and all(300 < delay < 305 for _, delay in queue.later)
    told = events(queue)
    assert told[0][0] == "download"
    assert [stage for stage, _ in told[1:]] == [jobs.TIKTOK_WAITING] * 2  # not one for each try
    assert "tunnel is down" in told[-1][1] and "starts by itself" in told[-1][1]
    assert "Retry" not in told[-1][1]


def test_a_tiktok_job_gives_up_after_days_and_retry_starts_over(queue):
    down = tiktok.GatewayDown("the tunnel is down")
    began = datetime.now(UTC)
    assert jobs.wait_for_tiktok("t1", queue.Session, down, began)
    late = began + jobs.TIKTOK_PATIENCE
    assert jobs.wait_for_tiktok("t1", queue.Session, down, late - timedelta(minutes=5))
    assert not jobs.wait_for_tiktok("t1", queue.Session, down, late)
    with queue.Session() as db:  # as Retry does
        db.get(Job, "t1").created_at = late
        db.commit()
    assert jobs.wait_for_tiktok("t1", queue.Session, down, late)


def test_what_waiting_cant_fix_fails_at_once(queue, monkeypatch):
    monkeypatch.setattr(get_settings(), "tiktok_proxy", "")
    monkeypatch.setattr(get_settings(), "media_dir", queue.settings.media_dir)
    jobs.run_job("t1", queue.Session, queue.settings, fetching)
    with queue.Session() as db:
        job = db.get(Job, "t1")
        assert job.status == "failed" and "NordVPN login" in job.error
    assert queue.later == []


def test_the_researchers_lookups_take_the_backup_too(nord, settings, monkeypatch):
    [backup] = backed_up(settings, nord.port)
    monkeypatch.setattr(get_settings(), "tiktok_proxy", f"socks5h://127.0.0.1:{closed_port()}")
    monkeypatch.setattr(get_settings(), "media_dir", settings.media_dir)
    went = []

    class Site:
        def __init__(self, options):
            went.append(options.get("proxy"))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def extract_info(self, url, download=False):
            return {"id": "7234567890123456789", "title": "A video"}

    monkeypatch.setattr(yt_dlp, "YoutubeDL", Site)
    assert research._info(VIDEO)["title"] == "A video"
    assert went == [backup]
