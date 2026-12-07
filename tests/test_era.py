from contextlib import nullcontext
from datetime import datetime

import pytest

from agentic_editor import era, research, tiktok
from agentic_editor.download import YouTubeBusy

LISTED = {"Bailando": 1999}  # the catalogue's date is early here; MusicBrainz knows better
YEARS = {"Mi Gran Noche": 1967, "El Rey": 1971, "Teorema": 1980, "Amiga": 1983,
         "Bailando": 2014, "Perdido": 1990, "La Bamba": 1958}  # fmt: skip
ARTISTS = {"Mi Gran Noche": "Raphael", "El Rey": "Vicente Fernandez", "Teorema": "Miguel Bose",
           "Amiga": "Alexandre Pires", "Bailando": "Enrique Iglesias", "Perdido": "Nobody Known",
           "La Bamba": "Ritchie Valens"}  # fmt: skip


class Planner:
    def __init__(self, *rounds, music=True):
        self.rounds, self.music, self.asked = list(rounds), music, []

    def chat_json(self, messages, schema, **kwargs):
        self.asked.append(messages[-1]["content"])
        artists = self.rounds.pop(0) if self.rounds else []
        return {"music": self.music, "artists": artists}


def catalogue(artist):
    """Each artist's songs here, plus a later one and a live take, which aren't songs to use."""
    rows = [
        {"trackName": t, "artistName": a, "releaseDate": f"{LISTED.get(t, 1980)}-01-01"}
        for t, a in ARTISTS.items()
        if a == artist
    ]
    rows.append({"trackName": "Nuevo", "artistName": artist, "releaseDate": "2005-01-01"})
    rows.append({"trackName": "Otra (En Vivo)", "artistName": artist, "releaseDate": "1990-01-01"})
    rows.append({"trackName": "Ajena", "artistName": "Another", "releaseDate": "1970-01-01"})
    return rows


def ident(text):
    return (research.plain(text).replace(" ", "") + "x" * 11)[:11]


def youtube(query, count):
    """Each song's official video; a stream of it first for "El Rey"."""
    title = next(t for t, a in ARTISTS.items() if query == f"{a} {t}")
    artist = ARTISTS[title]
    if title == "Perdido":  # only someone else's video turns up
        return [{"id": ident("other"), "title": "Fortnite gameplay", "channel": "Gamer"}]
    official = {"id": ident(title), "title": f"{artist} - {title}", "duration": 200,
                "channel": f"{artist}VEVO", "channel_is_verified": True}  # fmt: skip
    if title == "El Rey":
        return [{**official, "id": ident("stream"), "live_status": "was_live"}, official]
    if title == "Teorema":  # only Shorts: one a game's, then a good one
        return [
            {"url": f"https://www.youtube.com/shorts/{ident(which)}", "title": f"{artist} {title}"}
            for which in ("game", title)
        ]
    return [official]


def info(url):
    if ident("game") in url:
        return {"title": "Miguel Bose Teorema", "categories": ["Gaming"], "media_type": "short"}
    title = next(t for t in ARTISTS if ident(t) in url)
    short = "/shorts/" in url
    return {"title": f"{ARTISTS[title]} - {title}", "duration": 40 if short else 200,
            "media_type": "short" if short else "video", "channel_is_verified": True,
            "channel": f"{ARTISTS[title]}VEVO"}  # fmt: skip


def released(reels):
    return {id(r): YEARS[r.song] for r in reels if r.song in YEARS}


@pytest.fixture(autouse=True)
def no_catalogue(monkeypatch):
    monkeypatch.setattr(era, "itunes", catalogue)


def run(planner, context=None, find=lambda query, n: []):
    return research.run(
        "",
        lambda: nullcontext(planner),
        used=set(),
        seen=set(),
        progress=lambda message, value: None,
        find=find,
        info=info,
        songs=youtube,
        released=released,
        pause=0,
        context=context
        or research.Context(
            handle="clasicosantesdel2000",
            posted=["\U0001f3b5 La Bamba (1958) - Ritchie Valens"],
        ),
    )


def test_real_older_songs_of_the_named_singers_each_once_and_no_streams_or_games():
    llm = Planner(
        ["Raphael", "Enrique Iglesias", "Nobody Known", "Ritchie Valens", "Vicente Fernandez"],
        ["Raphael", "Miguel Bose", "Alexandre Pires"],  # asked again while short
    )
    result = run(llm)
    assert sorted(r.song.split(" - ")[0] for r in result.reels) == [
        "Amiga", "El Rey", "Mi Gran Noche", "Teorema",
    ]  # fmt: skip
    assert all(r.youtube and int(r.year) < 2000 for r in result.reels)
    assert result.left_out == {
        "from 2000 or later": 1,  # Bailando
        "posted or shown before": 1,  # La Bamba
        era.NO_VIDEO: 1,  # Perdido
        era.JUNK_VIDEO: 1,  # the game's Short
    }
    assert "La Bamba (1958)" in llm.asked[0] and "Ritchie Valens" in llm.asked[1]


def test_it_stops_at_the_number_wanted_and_a_page_not_of_songs_is_searched_as_usual():
    def found(llm, **options):
        return era.run(
            "", 2000, lambda: nullcontext(llm), set(), set(), lambda *a: None,
            research.Context(handle="x"), released, lambda q, n: [], info, youtube, 0, **options,
        )  # fmt: skip

    llm = Planner(["Raphael", "Miguel Bose", "Alexandre Pires"])
    assert len(found(llm, count=2).reels) == 2 and len(llm.asked) == 1
    assert found(Planner([], music=False)) is None


@pytest.mark.parametrize(
    ("title", "later"),
    [
        ("Raphael - Mi Gran Noche (En Vivo 2015)", True),
        ("Paul Anka - Diana (1959 vs. 2000)", True),
        ("Raphael - Mi Gran Noche (Remasterizado 2011)", False),
        ("Raphael - Mi Gran Noche (1967)", False),
    ],
)
def test_a_video_dated_after_the_era_is_a_later_take(title, later):
    assert era.later_year(title, 2000) is later


def test_every_music_research_looks_on_youtube_and_tiktok_not_just_what_was_ticked(monkeypatch):
    monkeypatch.setattr(tiktok, "up", lambda settings=None: True)
    assert research.song_sites(("instagram",)) == ("instagram", "shorts", "tiktok")
    assert research.song_sites(("songs",)) == ("songs", "tiktok")
    monkeypatch.setattr(tiktok, "up", lambda settings=None: False)
    assert research.song_sites(("shorts", "songs")) == ("shorts", "songs")


@pytest.mark.parametrize(
    ("title", "later"),
    [
        ("Carlos Rivera, Raphael - Estar Enamorado (Video Oficial)", True),  # a new duet
        ("Mercedes Sosa - Razón de Vivir (Official Video) ft. Lila Downs", True),
        ("Serrat & Sabina - Cantares/Y Nos Dieron Las Diez", True),
        ("Shakira - Antología (Official Live Video)", True),  # live, undated
        ("Paul Anka - Times of Your Life (Paul Anka in Concert, 1979)", False),
        ("Maná - Oye Mi Amor (Video Oficial)", False),
        ("Mecano - Hijo de la Luna", False),
        ("Gustavo Cerati - Bocanada (11 Episodios Sinfónicos)", True),
        ("Raphael - Mi Gran Noche (Symphonic)", True),
    ],
)
def test_an_old_song_in_a_later_recording_is_not_taken(title, later):
    assert era.later_take(title, 2000) is later


@pytest.mark.parametrize(
    "title",
    [
        "Vicente Fernández - Acá Entre Nos (Letra Oficial)",
        "Roberto Carlos - Amigo (Áudio Oficial)",
        "Héctor Lavoe - Periódico de Ayer (Visualizador Oficial)",
        "Dean Martin - Everybody Loves Somebody (Official Animated Video)",
    ],
)
def test_a_video_without_the_singer_to_see_is_not_taken(title):
    song = era.Song(artist=title.split(" - ")[0], title=title.split(" - ")[1].split(" (")[0])
    assert era.youtube_videos(song, lambda q, n: [{"id": "a" * 11, "title": title}]) == []


def test_a_model_that_names_nobody_leaves_the_usual_searches_to_it():
    assert (
        era.run(
            "", 2000, lambda: nullcontext(Planner()), set(), set(), lambda *a: None,
            research.Context(handle="x"), released, lambda q, n: [], info, youtube, 0,
        )
        is None
    )  # fmt: skip


@pytest.mark.parametrize("where", ["search", "video"])
def test_youtube_refusing_leaves_the_page_to_the_usual_searches(where):
    def refuse(*args):
        raise YouTubeBusy("confirm you're not a bot", datetime.now())

    assert (
        era.run(
            "", 2000, lambda: nullcontext(Planner(["Raphael", "Miguel Bose"])), set(), set(),
            lambda *a: None, research.Context(handle="x"), released, lambda q, n: [],
            refuse if where == "video" else info, refuse if where == "search" else youtube, 0,
        )
        is None
    )  # fmt: skip


def test_a_cover_that_only_mentions_the_singer_is_not_the_song():
    song = era.Song(artist="Luis Alberto Spinetta", title="Barro Tal Vez")
    cover = research.Reel("yt:x", "", "", account="Cande y Paulo")
    assert era.anothers(cover, "Cande y Paulo - Barro Tal Vez (Luis Alberto Spinetta)", song)
    assert not era.anothers(cover, "Spinetta - Barro Tal Vez (1982)", song)
    own = research.Reel("yt:y", "", "", account="Luis Alberto Spinetta")
    assert not era.anothers(own, "Barro Tal Vez", song)
