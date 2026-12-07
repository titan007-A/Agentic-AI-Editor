from contextlib import nullcontext

import pytest

from agentic_editor import era, research, tiktok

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
        titles = self.rounds.pop(0) if self.rounds else []
        songs = [{"title": t, "artist": ARTISTS.get(t, "Someone")} for t in titles]
        return {"music": self.music, "songs": songs}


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


def run(planner, context=None, count=30, find=lambda query, n: []):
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


def test_only_confirmed_older_songs_each_once_and_no_streams_or_games():
    llm = Planner(
        ["Mi Gran Noche", "Bailando", "Perdido", "Unheard Of", "La Bamba", "El Rey"],
        ["Mi Gran Noche", "Teorema", "Amiga"],  # asked again while short
    )
    result = run(llm)
    assert sorted(r.song.split(" - ")[0] for r in result.reels) == [
        "Amiga", "El Rey", "Mi Gran Noche", "Teorema",
    ]  # fmt: skip
    assert all(r.youtube for r in result.reels)
    assert result.left_out == {
        "from 2000 or later": 1,
        era.UNCONFIRMED: 1,
        "posted or shown before": 1,
        era.NO_VIDEO: 1,
        era.JUNK_VIDEO: 1,
    }
    assert "La Bamba (1958)" in llm.asked[0] and "Mi Gran Noche - Raphael" in llm.asked[1]


def test_it_stops_at_the_number_wanted_and_a_page_not_of_songs_is_searched_as_usual():
    llm = Planner(["Mi Gran Noche", "Teorema", "Amiga"])
    result = era.run(
        "", 2000, lambda: nullcontext(llm), set(), set(), lambda *a: None,
        research.Context(handle="x"), released, lambda q, n: [], info, youtube, 0, count=2,
    )  # fmt: skip
    assert len(result.reels) == 2 and len(llm.asked) == 1
    history = Planner([], music=False)
    assert (
        era.run(
            "", 2000, lambda: nullcontext(history), set(), set(), lambda *a: None,
            research.Context(handle="x"), released, lambda q, n: [], info, youtube, 0,
        )
        is None
    )  # fmt: skip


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
