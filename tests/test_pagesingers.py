"""Singers suggested from a page's own posts: nothing here reaches the web or a model."""

from contextlib import nullcontext

from agentic_editor import carousel, instagram, jobs, pagesingers
from agentic_editor.db import ChannelPilot, InstagramChannel, StoryPost, User, make_sessionmaker
from agentic_editor.pagesingers import Post, Read
from agentic_editor.settings import Settings

PAGE = "vozsinautotune"
CAPTIONS = [
    "🎤 La Incondicional - Luis Miguel (1989) en vivo, sin autotune",
    "Así camina la voz de ROCÍO DÚRCAL en directo #rociodurcal #vozreal",
    "Luis Miguel otra vez: Hasta que me olvides",
    "La voz de Juanga en Bellas Artes",
    "Cuando calienta el sol. #vozsinautotune",
]
POSTS = [
    Post(CAPTIONS[0], likes=900, comments=50),
    Post(CAPTIONS[1], likes=4000, comments=100),
    Post(CAPTIONS[2], likes=300, comments=0),
    Post(CAPTIONS[3], likes=10, comments=0),
    Post(CAPTIONS[4], likes=5, comments=0),
]


class Model:
    """The planning model: says the names it is given to say, and counts its calls."""

    def __init__(self, said):
        self.said, self.asked = said, []

    def chat_json(self, messages, schema, **kwargs):
        self.asked.append(messages[0]["content"])
        if "ideas" in schema["properties"]:
            return {"ideas": self.said}
        return {"singers": [{"name": name, "posts": [1]} for name in self.said]}


def planner(model):
    return lambda: nullcontext(model)


def never():
    raise AssertionError("the model isn't opened for this")


ARTICLES = {
    # title: (Wikidata item, first lines, a page that lists a name's meanings)
    "Luis Miguel": ("Q1", "Luis Miguel es un cantante mexicano.", False),
    "Rocío Dúrcal": ("Q2", "Rocío Dúrcal fue una cantante española.", False),
    "Juan Gabriel": ("Q3", "Juan Gabriel fue un cantautor mexicano.", False),
    "Cristian Castro": ("Q4", "Cristian Castro es un cantante mexicano.", False),
    "Yuri (cantante)": ("Q5", "Yuri es una cantante mexicana.", False),
    "Yuri": ("Q6", "Yuri es un nombre de pila.", True),
    "Romance (álbum)": ("Q7", "Romance es el octavo álbum del cantante Luis Miguel.", False),
    "Mina": ("Q8", "Una mina es una explotación de minerales.", False),
    "La Quinta Estación": ("Q9", "La Quinta Estación fue un grupo musical.", False),
}
MUSICIANS = {"Q1", "Q2", "Q3", "Q4", "Q5", "Q9"}
ALIKE = {
    "Rocío Dúrcal": ["Juan Gabriel", "Luis Miguel", "Solo en inglés", "Yuri (cantante)"],
    "Luis Miguel": ["Romance (álbum)", "Cristian Castro", "Juan Gabriel", "Yuri (cantante)"],
}
# What a search for a name finds first, when it isn't the article of that very title.
FINDS = {"Juanga": "Juan Gabriel", "Yuri": "Yuri"}


class Wiki(carousel.Web):
    def __init__(self, wikidata=True):
        self.wikidata, self.searched = wikidata, []

    def article(self, name, lang, title=None):
        self.searched.append(name)
        title = title or FINDS.get(name, name)
        if lang != "es" or title not in ARTICLES:
            return {}
        qid, text, ambiguous = ARTICLES[title]
        return {
            "title": title,
            "text": text,
            "url": f"https://es.wikipedia.org/wiki/{title.replace(' ', '_')}",
            "image": None,
            "links": {},
            "qid": qid,
            "ambiguous": ambiguous,
        }

    def alike(self, title, lang, count=25):
        found = [{"title": t, "qid": ARTICLES.get(t, ("Q99",))[0]} for t in ALIKE.get(title, [])]
        return found

    def musicians(self, qids):
        return {q for q in qids if q in MUSICIANS} if self.wikidata else None

    def news(self, name, lang):
        return []


def suggest(model, web=None, read=lambda: Read(POSTS, "found by a web search"), stories=None):
    return pagesingers.suggest(PAGE, "es", planner(model), web or Wiki(), read, stories)


def test_a_singer_is_only_one_a_caption_really_names():
    # The model also gives a singer it merely knows sings the song, the page's own name
    # and a name that is a piece of another word.
    model = Model(
        ["Luis Miguel", "Rocio Durcal", "Luis Mi", "Mina", "VozSinAutotune", "Shakira", "", "L"]
    )
    found = pagesingers.names(model, PAGE, "es", CAPTIONS)
    assert found == ["Luis Miguel", "Rocio Durcal"]
    assert len(model.asked) == 1 and "1. 🎤 La Incondicional" in model.asked[0]
    # A name run together in a #tag counts; a short word inside one doesn't.
    assert pagesingers.named_in("Rocío Dúrcal", "en directo #rociodurcal")
    assert not pagesingers.named_in("Mina", "Así camina #caminante")
    assert not pagesingers.named_in("Sol", "#solos")


def test_every_suggestion_is_in_a_caption_or_a_source():
    model = Model(["Luis Miguel", "Rocío Dúrcal", "Shakira", "Bad Bunny"])
    found = suggest(model)
    in_sources = {t for titles in ALIKE.values() for t in titles}
    for singer in found.singers:
        named = any(pagesingers.named_in(singer.name, c) for c in CAPTIONS)
        assert named or singer.title in in_sources, singer.name
    assert not {"Shakira", "Bad Bunny"} & {s.name for s in found.singers}
    assert len(model.asked) == 1  # the captions only: the new singers are Wikipedia's


def test_the_page_s_singers_come_best_liked_first_and_new_ones_are_not_on_it():
    found = suggest(Model(["Luis Miguel", "Rocío Dúrcal"]), stories=[("Luis Miguel", "x y z")])
    covered = [s for s in found.singers if s.kind == "covered"]
    new = [s for s in found.singers if s.kind == "new"]
    assert [(s.name, s.posts, s.reactions) for s in covered] == [
        ("Rocío Dúrcal", 1, 4200),
        ("Luis Miguel", 2, 1300),
    ]
    assert covered[0].why == "in 1 post of the page (4,200 likes and comments)"
    assert covered[1].why.endswith("; 1 story already made") and covered[1].stories == 1
    # New: nearest to both first; never a singer of the page, a record, or an article that
    # isn't there. "Yuri" alone finds a name's page, so she is asked for by her whole title.
    assert [s.name for s in new] == ["Juan Gabriel", "Yuri (cantante)", "Cristian Castro"]
    assert all(s.article.startswith("https://es.wikipedia.org/wiki/") for s in found.singers)
    assert new[0].why == (
        "not on the page yet; like Rocío Dúrcal, by Wikipedia's most similar articles"
    )
    assert found.message == (
        "Read 5 posts of @vozsinautotune (found by a web search): 2 singers with a Spanish "
        "Wikipedia article."
    )
    assert found.posts_read == 5
    # What is stored for the web: no article text, and which ones ideas were asked for.
    rows = found.rows(pagesingers.pick(found.singers))
    assert set(rows[0]) == {
        "name",
        "kind",
        "why",
        "article",
        "posts",
        "reactions",
        "stories",
        "used",
    }
    assert all(row["used"] for row in rows)


def test_a_singer_needs_an_article_about_a_singer_in_the_page_s_language():
    # "Juanga" finds Juan Gabriel's article, which no caption names; "Mina" (were it in a
    # caption) an article about mines; an Italian page finds no Spanish articles at all.
    posts = [*POSTS, Post("La mina de oro, por Mina", likes=9999)]
    found = suggest(Model(["Juanga", "Mina", "Luis Miguel"]), read=lambda: Read(posts, "x"))
    assert [s.name for s in found.singers if s.kind == "covered"] == ["Luis Miguel"]
    none = pagesingers.suggest(
        PAGE, "it", planner(Model(["Luis Miguel"])), Wiki(), lambda: Read(POSTS, "x")
    )
    assert none.singers == []
    assert "none names a singer with a Italian Wikipedia article" in none.message
    # Without Wikidata's word, the article's first lines tell a singer from a record.
    blind = suggest(Model(["Luis Miguel", "Mina"]), Wiki(wikidata=False), lambda: Read(posts, "x"))
    assert [s.name for s in blind.singers if s.kind == "covered"] == ["Luis Miguel"]
    assert [s.name for s in blind.singers if s.kind == "new"] == [
        "Cristian Castro",
        "Juan Gabriel",
        "Yuri (cantante)",
    ]
    assert pagesingers.about_a_singer("Yuri es una cantante mexicana. Su álbum...")
    assert not pagesingers.about_a_singer("Romance es el octavo álbum del cantante Luis Miguel.")


def test_a_page_that_can_t_be_read_goes_on_from_its_stories_and_says_so():
    def blocked():
        raise ConnectionError("login required")

    stories = [("Rocío Dúrcal", "her last concert"), ("rocío dúrcal", "x"), ("Nadie", "y")]
    found = pagesingers.suggest(PAGE, "es", never, Wiki(), blocked, stories)
    assert [(s.name, s.kind, s.why) for s in found.singers][:1] == [
        ("Rocío Dúrcal", "covered", "2 stories already made for the page")
    ]
    assert [s.name for s in found.singers if s.kind == "new"] == [
        "Juan Gabriel",
        "Luis Miguel",
        "Yuri (cantante)",
    ]
    assert found.message == (
        "Couldn't read @vozsinautotune's posts (ConnectionError: login required). "
        "Suggested from the stories already made for it."
    )
    # Nothing to go on: no singers, a message, and still no failure.
    empty = pagesingers.suggest(PAGE, "es", never, Wiki(), lambda: Read(why="it is private"), [])
    assert empty.singers == [] and empty.posts_read == 0
    assert empty.message.startswith("Couldn't read @vozsinautotune's posts (it is private). No ")

    # The model failing on the captions is the same as no names.
    class Broken:
        def chat_json(self, *args, **kwargs):
            raise pagesingers.LLMError("no answer")

    silent = suggest(Broken(), stories=stories)
    assert silent.message.startswith("Read 5 posts of @vozsinautotune (found by a web search), ")
    assert silent.singers[0].name == "Rocío Dúrcal"


def test_new_singers_are_shared_among_the_page_s_best_ones():
    # A band's members are Wikipedia's nearest to the band: they don't fill the list.
    class Bands(Wiki):
        def article(self, name, lang, title=None):
            found = {"title": name, "text": f"{name} es un cantante.", "qid": "Q1"}
            return found | {"url": f"https://es.wikipedia.org/wiki/{name}"}

        def alike(self, title, lang, count=25):
            return [{"title": f"{title} member {n}", "qid": "Q1"} for n in range(5)]

    S = pagesingers.Singer
    seeds = [S(f"Band {n}", "covered", "", title=f"Band {n}") for n in range(5)]
    new = pagesingers.alike(Bands(), "es", seeds, set())
    bands = [s.name.split(" member")[0] for s in new]
    assert len(new) == 6 and set(bands) == {"Band 0", "Band 1", "Band 2", "Band 3"}
    assert max(bands.count(b) for b in bands) == 2
    assert len(pagesingers.alike(Bands(), "es", seeds[:1], set())) == 5


def test_ideas_are_asked_for_favourites_and_new_singers_and_never_a_story_made():
    S = pagesingers.Singer
    old = [S(f"old{n}", "covered", "") for n in range(5)]
    new = [S(f"new{n}", "new", "") for n in range(6)]
    names = lambda found: [s.name for s in found]  # noqa: E731
    assert names(pagesingers.pick(old + new)) == ["old0", "old1", "old2", "new0", "new1", "new2"]
    assert names(pagesingers.pick(old[:1] + new)) == [
        "old0",
        "new0",
        "new1",
        "new2",
        "new3",
        "new4",
    ]
    assert names(pagesingers.pick(old + new[:1])) == [
        "old0",
        "old1",
        "old2",
        "old3",
        "old4",
        "new0",
    ]
    assert pagesingers.pick([]) == []
    ideas = [
        {"singer": "Anna Oxa", "idea": "The punk look of her 1978 Sanremo debut"},
        {"singer": "Anna Oxa", "idea": "Her 1989 win with Ti lascerò"},
        {"singer": "Mina", "idea": "her punk debut at Sanremo 1978"},
    ]
    made = [("Anna Oxa", "her punk debut at Sanremo 1978")]
    assert pagesingers.fresh(ideas, made) == ideas[1:]
    assert pagesingers.fresh(ideas, []) == ideas


def hit(code, title="", body=""):
    return {"href": f"https://www.instagram.com/reel/{code}/", "title": title, "body": body}


def test_a_page_that_isn_t_connected_is_read_as_a_research_reads_a_source_page():
    asked = []

    def find(query, count):
        asked.append(query)
        return [
            hit("AAA11"),
            hit("BBB22"),
            hit(
                "CCC33",
                body=f"7,335 likes, 34 comments - {PAGE} on May 3, 2026: “José José en vivo”",
            ),
            hit("DDD44", body="12 likes, 1 comments - otherpage on May 3, 2026: “Shakira”"),
        ]

    def info(url):
        if "AAA11" in url:
            return {
                "channel": PAGE,
                "description": CAPTIONS[0],
                "like_count": 900,
                "comment_count": 50,
            }
        if "BBB22" in url:
            return {"channel": "someoneelse", "description": "Shakira - Antología"}
        raise RuntimeError("login required")

    found = pagesingers.searched(PAGE, find, info, pause=0)
    assert asked == [f'site:instagram.com/reel "{PAGE}"']
    assert found.how == "found by a web search"
    assert [(p.caption, p.likes, p.comments) for p in found.posts] == [
        (CAPTIONS[0], 900, 50),
        ("José José en vivo", 7335, 34),
    ]
    # Nothing found, or the engines failing: why, never an error.
    assert pagesingers.searched(PAGE, lambda q, c: [], info, pause=0).why.startswith(
        "it isn't connected here"
    )

    def down(query, count):
        raise ConnectionError("no engine answered")

    assert pagesingers.searched(PAGE, down, info, pause=0).posts == []


def test_a_connected_page_is_read_through_its_own_account(tmp_path):
    Session = make_sessionmaker(tmp_path / "app.db")
    with Session() as db:
        db.add_all(
            [
                User(id="me", username="me", password_hash="x"),
                User(id="other", username="other", password_hash="x"),
            ]
        )
        db.flush()
        db.add(
            InstagramChannel(id="ig1", owner_id="me", username="VozSinAutotune", access_token="t")
        )
        db.commit()

    class Meta:
        asked = 0

        def get_media(self, channel, most):
            Meta.asked += 1
            assert (channel.id, channel.access_token) == ("ig1", "t")
            return [
                {"caption": CAPTIONS[0], "like_count": 9, "comments_count": 1, "permalink": "l"},
                {"caption": None},
            ]

    found = pagesingers.connected(PAGE, Session, "me", Meta())
    assert found.how == "through its connected Instagram account"
    assert [(p.caption, p.likes, p.comments, p.link) for p in found.posts] == [
        (CAPTIONS[0], 9, 1, "l")
    ]
    # Another person's connection isn't used; Meta refusing is why it couldn't be read.
    assert pagesingers.connected(PAGE, Session, "other", Meta()) is None

    class Refuses:
        def get_media(self, channel, most):
            raise instagram.InstagramError("token no longer valid", 190)

    assert "token no longer valid" in pagesingers.connected(PAGE, Session, "me", Refuses()).why
    # What its autopilot already read is used without asking Meta again.
    with Session() as db:
        db.add(
            ChannelPilot(
                id="p1",
                owner_id="me",
                channel_id="ig1",
                history=[{"caption": CAPTIONS[1], "likes": 4, "comments": 2}],
            )
        )
        db.commit()
    Meta.asked = 0
    kept = pagesingers.connected(PAGE, Session, "me", Meta())
    assert [(p.caption, p.likes) for p in kept.posts] == [(CAPTIONS[1], 4)] and Meta.asked == 0


def story(Session, post_id, tmp_path, **kwargs):
    router = type("R", (), {"planner": staticmethod(kwargs.pop("planner"))})()
    jobs.run_story(post_id, Session, Settings(media_dir=tmp_path), router=router, **kwargs)
    with Session() as db:
        return db.get(StoryPost, post_id)


def test_ideas_for_a_page_alone_are_for_the_singers_it_suggests(tmp_path, monkeypatch):
    Session = make_sessionmaker(tmp_path / "app.db")
    with Session() as db:
        db.add(
            StoryPost(
                id="made1",
                kind="post",
                status="done",
                asked={
                    "page": PAGE,
                    "singer": "Luis Miguel",
                    "lang": "es",
                    "idea": "how he recorded Romance in 1991",
                },
            )
        )
        db.add(
            StoryPost(
                id="other",
                kind="post",
                status="done",
                asked={"page": "anotherpage", "singer": "Mina", "idea": "x", "lang": "it"},
            )
        )
        db.add(StoryPost(id="i1", kind="ideas", asked={"page": PAGE, "singers": [], "lang": "es"}))
        db.add(StoryPost(id="i2", kind="ideas", asked={"singers": ["Mina"], "lang": "it"}))
        db.commit()
    asked_for = []
    proposed = [
        {
            "singer": "Luis Miguel",
            "kind": "past",
            "idea": "Recording Romance in 1991",
            "hook": "h",
            "why": "w",
        },
        {
            "singer": "Juan Gabriel",
            "kind": "past",
            "idea": "Bellas Artes, 1990",
            "hook": "h",
            "why": "w",
        },
    ]

    def ideas(singers, lang, planner, web, progress, made=None):
        asked_for.append((singers, lang, made))
        return list(proposed)

    monkeypatch.setattr(carousel, "ideas", ideas)
    model = Model(["Luis Miguel", "Rocío Dúrcal"])
    found = story(
        Session,
        "i1",
        tmp_path,
        planner=planner(model),
        web=Wiki(),
        read=lambda: Read(POSTS, "found by a web search"),
    )
    assert (found.status, found.error) == ("done", None)
    made = [("Luis Miguel", "how he recorded Romance in 1991")]
    assert asked_for == [
        (
            ["Rocío Dúrcal", "Luis Miguel", "Juan Gabriel", "Yuri (cantante)", "Cristian Castro"],
            "es",
            made,
        )
    ]
    # The ideas as the web already shows them, without the story made before; the singers
    # and why; what was read.
    assert found.result["ideas"] == proposed[1:]
    assert [(s["name"], s["kind"], s["used"]) for s in found.result["singers"]][:3] == [
        ("Rocío Dúrcal", "covered", True),
        ("Luis Miguel", "covered", True),
        ("Juan Gabriel", "new", True),
    ]
    assert found.result["note"].startswith("Read 5 posts of @vozsinautotune")
    assert found.result["posts_read"] == 5

    # Singers typed by hand: as before, the page isn't read and nothing is suggested.
    def unread():
        raise AssertionError("the page isn't read when singers are named")

    asked_for.clear()
    typed = story(Session, "i2", tmp_path, planner=never, web=Wiki(), read=unread)
    assert (typed.status, typed.result) == ("done", {"ideas": proposed})
    assert asked_for == [(["Mina"], "it", None)]


def test_a_page_nothing_is_known_of_gives_a_message_not_a_failure(tmp_path):
    Session = make_sessionmaker(tmp_path / "app.db")
    with Session() as db:
        db.add(StoryPost(id="i1", kind="ideas", asked={"page": PAGE, "singers": [], "lang": "es"}))
        db.commit()
    found = story(
        Session, "i1", tmp_path, planner=never, web=Wiki(), read=lambda: Read(why="it is private")
    )
    assert found.status == "done" and found.result["ideas"] == []
    assert found.result["singers"] == [] and "Couldn't read" in found.result["note"]


def test_the_model_is_told_the_stories_the_page_already_posted():
    model = Model([{"singer": "Mina", "kind": "past", "idea": "i", "hook": "h", "why": "w"}])
    made = [("Mina", "her last concert in 1978")]
    got = carousel.ideas(["Mina"], "it", planner(model), Wiki(), made=made)
    assert got == model.said and "- Mina: her last concert in 1978" in model.asked[0]
    carousel.ideas(["Mina"], "it", planner(model), Wiki())
    assert "already posted" not in model.asked[1]


def test_wikipedia_s_like_articles_and_wikidata_s_singers_are_read_from_their_answers():
    web = Wiki.__new__(carousel.Web)
    answers = {
        "es.wikipedia.org": {
            "query": {
                "pages": {
                    "2": {
                        "index": 2,
                        "title": "Yuri (cantante)",
                        "pageprops": {"wikibase_item": "Q5"},
                    },
                    "1": {
                        "index": 1,
                        "title": "Juan Gabriel",
                        "pageprops": {"wikibase_item": "Q3"},
                    },
                    "3": {"index": 3, "title": "Yuri", "pageprops": {"disambiguation": ""}},
                }
            }
        },
        "query.wikidata.org": {
            "results": {"bindings": [{"item": {"value": "http://www.wikidata.org/entity/Q3"}}]}
        },
    }
    asked = []

    def wiki(url, **params):
        asked.append((url, params))
        return next((v for k, v in answers.items() if k in url), {})

    web.wiki = wiki
    assert web.alike("Luis Miguel", "es") == [
        {"title": "Juan Gabriel", "qid": "Q3"},
        {"title": "Yuri (cantante)", "qid": "Q5"},
    ]
    assert asked[0][1]["gsrsearch"] == "morelike:Luis Miguel"
    assert web.musicians(["Q3", "Q5", None, "x; DROP"]) == {"Q3"}
    assert "wd:Q3 wd:Q5 }" in asked[1][1]["query"] and "DROP" not in asked[1][1]["query"]
    assert web.musicians([]) == set()
    answers.pop("query.wikidata.org")
    assert web.musicians(["Q3"]) is None


def test_wikipedia_s_wait_is_waited_before_asking_again(monkeypatch):
    import httpx

    seen, slept = [], []

    def answer(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(429, headers={"retry-after": "23"}, text="slow down")
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(carousel.time, "sleep", slept.append)
    web = carousel.Web(transport=httpx.MockTransport(answer), pause=1.0)
    assert web.wiki("https://es.wikipedia.org/w/api.php", action="query") == {"ok": True}
    assert slept == [1.0, 23.0] and len(seen) == 2
