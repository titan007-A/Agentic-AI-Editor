"""The Posts tab over MCP (posts.add_tools): Claude reads a story post to check its words
against their sources, sees its pictures, and starts posts and idea lists through the
tab's own queue; only the account's own, and only with the Posts tab on."""

import base64
import io
import json
from contextlib import nullcontext

import anyio
import httpx2
import pytest
from mcp.client.client import Client
from PIL import Image
from sqlalchemy import select

from agentic_editor import accounts, carousel, jobs, mcp_access, pagesingers, posts
from agentic_editor.animate import mcp_tools
from agentic_editor.db import Setting, StoryPost
from tests import test_carousel
from tests.test_mcp import BASE, call, claude, make_key, refused, run
from tests.test_mcp import site as site  # the editor, as test_mcp sets it up

IDEA = {
    "singer": "Anna Oxa",
    "kind": "past",
    "idea": "her punk debut at Sanremo 1978",
    "hook": "La debuttante punk che sconvolse Sanremo",
    "why": "a 16-year-old nobody knew came second",
}
POST = {"page": "artistisenzaautotune", "singer": "Anna Oxa", "idea": "her debut", "lang": "it"}
EVERY = {
    "list_story_posts": {},
    "get_story_post": {"post_id": "x"},
    "get_story_slide": {"post_id": "x", "number": 1},
    "wait_for_story_post": {"post_id": "x", "max_seconds": 1},
    "create_story_post": POST,
    "suggest_story_ideas": {"singers": ["Mina"]},
}


class Writer(test_carousel.Writer):
    def chat_json(self, messages, schema, **kwargs):
        if "ideas" in schema["properties"]:
            self.asked.append(messages[-1]["content"])
            return {"ideas": [IDEA]}
        return super().chat_json(messages, schema, **kwargs)


class Wiki(test_carousel.Wiki):
    def news(self, name, lang):
        return []


@pytest.fixture
def tab(site, monkeypatch):
    """The site with the Posts tab on for the admin, and its queue's work done at once: the
    planning model and Wikipedia are fakes, and there are no faces to find."""
    writer = Writer()
    router = type("Router", (), {"planner": lambda self: nullcontext(writer)})()

    def no_faces(models_dir):
        raise ImportError("no OpenCV in tests")

    monkeypatch.setattr(carousel, "Faces", no_faces)
    monkeypatch.setattr(
        jobs,
        "make_story",
        lambda post_id: jobs.run_story(
            post_id, site.sessions, site.settings, router=router, web=Wiki()
        ),
    )
    turn_on(site, "admin")
    site.writer = writer
    return site


def turn_on(site, *names: str) -> None:
    with site.sessions() as db:
        db.merge(Setting(key="feature:story_posts", value=json.dumps(list(names))))
        db.commit()


def test_claude_reads_a_post_s_words_beside_their_sources_and_sees_its_pictures(tab):
    async def scenario(web, transport):
        async with claude(transport, await make_key(web)) as c:
            assert set(EVERY) <= {t.name for t in (await c.list_tools()).tools}
            assert "Posts tab" in c.instructions
            started = await call(c, "create_story_post", **POST)
            # The fake queue made it at once; from the server's worker it takes minutes.
            assert started["status"] == "queued" and "wait_for_story_post" in started["next"]
            post = await call(c, "wait_for_story_post", post_id=started["id"], max_seconds=5)
            assert (post["status"], post["still_working"]) == ("done", False)
            assert post == {
                **await call(c, "get_story_post", post_id=post["id"]),
                "still_working": False,
            }
            assert (post["page"], post["singer"], post["idea"]) == (
                "artistisenzaautotune", "Anna Oxa", "her debut",
            )  # fmt: skip
            assert (post["language"], post["language_code"]) == ("Italian", "it")
            assert post["posts_url"] == f"{BASE}/posts/"
            # The words to check, in their language, each beside where it comes from.
            assert "original-language text" in post["how_to_check"]
            assert "may be wrong" in post["machine_translation_note"]
            assert post["cover"] == {
                "picture": 1,
                "text": "Anna Oxa debutta a Sanremo nel 1978",
                "highlighted_words": "Anna Oxa",
                "machine_translation": "matlab 1",
                "check": "OK",
            }
            assert post["slides"] == [
                {
                    "number": 1,
                    "pictures": [2],
                    "text": "Lo stesso anno pubblica l'album d'esordio, Oxanna.",
                    "source_sentence": "Lo stesso anno pubblica l'album d'esordio, Oxanna (RCA).",
                    "second_source": "Wikipedia in another language",
                    "machine_translation": "matlab 2",
                    "source_sentence_machine_translation": "matlab 4",
                },
                {
                    "number": 2,
                    "pictures": [3],
                    "text": "Nel 1989 vince il Festival con Ti lascerò.",
                    "source_sentence": "Nel 1989 vince il Festival con Ti lascerò.",
                    "second_source": "https://www.rai.it/x",
                    "machine_translation": "matlab 3",
                    "source_sentence_machine_translation": "matlab 5",
                },
            ]
            assert post["left_out"] == [
                {
                    "text": "Anna Oxa suonava la chitarra elettrica.",
                    "source_sentence": "Anna Oxa suonava la chitarra elettrica.",
                    "why": "its sentence isn't in the source",
                }
            ]
            assert post["caption"].startswith("Lo stesso anno pubblica")
            assert post["sources"] == [
                "https://it.wikipedia.org/wiki/Anna_Oxa",
                "https://en.wikipedia.org/wiki/Anna_Oxa",
            ]
            assert post["photos"] == [] and post["story_year"] == 1978
            assert post["pictures"] == 3
            assert post["picture_urls"][0] == f"{BASE}/api/posts/{post['id']}/slides/0"
            assert post["zip_url"] == f"{BASE}/api/posts/{post['id']}/zip"

            # A picture as it will be posted, small enough for a tool's answer.
            shown = await c.call_tool("get_story_slide", {"post_id": post["id"], "number": 3})
            assert not shown.is_error
            (picture,) = shown.content
            assert (picture.type, picture.mime_type) == ("image", "image/jpeg")
            data = base64.b64decode(picture.data)
            assert Image.open(io.BytesIO(data)).size == (1080, 1350) and len(data) < 700_000
            assert "no such slide" in await refused(
                c, "get_story_slide", post_id=post["id"], number=4
            )

            listed = await call(c, "list_story_posts")
            assert "artistisenzaautotune" in listed["pages"]
            assert listed["posts"] == [
                {
                    "id": post["id"],
                    "kind": "post",
                    "title": "Anna Oxa: her debut",
                    "language": "Italian",
                    "status": "done",
                    "created_at": post["created_at"],
                    "page": "artistisenzaautotune",
                    "pictures": 3,
                    "posts_url": f"{BASE}/posts/",
                }
            ]
            # The web page shows the same post: one table, one queue.
            (on_the_page,) = (await web.get("/api/posts")).json()["posts"]
            assert on_the_page["id"] == post["id"] and on_the_page["result"]["files"]

    run(tab, scenario)


def test_a_big_picture_is_made_smaller_for_claude(tmp_path):
    Image.new("RGB", (2160, 2700), "red").save(tmp_path / "00.jpg")
    assert Image.open(io.BytesIO(posts.small_jpeg(tmp_path / "00.jpg"))).size == (1080, 1350)
    # A slide's own size but heavy: saved again, lighter.
    noise = Image.effect_noise((1080, 1350), 90).convert("RGB")
    noise.save(tmp_path / "01.jpg", quality=100)
    assert (tmp_path / "01.jpg").stat().st_size > posts.HEAVIEST
    lighter = posts.small_jpeg(tmp_path / "01.jpg")
    assert len(lighter) < (tmp_path / "01.jpg").stat().st_size
    assert Image.open(io.BytesIO(lighter)).size == (1080, 1350)


def test_a_long_sentence_s_slide_names_every_picture_it_is_on(monkeypatch):
    long = " ".join(["parola"] * 30)  # over one picture's 26 words
    result = {
        "files": ["00.jpg", "01.jpg", "02.jpg", "03.jpg"],
        "slides": [{"text": long, "kept": True}, {"text": "No.", "kept": False},
                   {"text": "Una frase.", "kept": True}],
    }  # fmt: skip
    monkeypatch.setattr(carousel, "look_for", lambda page: carousel.Look())
    assert posts.pictures_of(result, "x") == [[2, 3], [4]]
    # The page's look changed since: the count no longer tells which picture is whose.
    assert posts.pictures_of({**result, "files": ["00.jpg", "01.jpg"]}, "x") is None


def test_claude_asks_for_story_ideas_and_a_failed_post_says_why(tab, monkeypatch):
    async def scenario(web, transport):
        async with claude(transport, await make_key(web)) as c:
            started = await call(c, "suggest_story_ideas", singers=[" Anna Oxa ", ""], lang="es")
            found = await call(c, "wait_for_story_post", post_id=started["id"], max_seconds=5)
            assert (found["kind"], found["status"]) == ("ideas", "done")
            assert (found["singers"], found["language"]) == (["Anna Oxa"], "Spanish")
            assert found["ideas"] == [
                {
                    "singer": "Anna Oxa",
                    "kind": "past",
                    "idea": "her punk debut at Sanremo 1978",
                    "cover_headline": "La debuttante punk che sconvolse Sanremo",
                    "why": "a 16-year-old nobody knew came second",
                }
            ]
            assert "page in Spanish" in tab.writer.asked[-1]
            assert "create_story_post" in found["next"]
            # Refused where the web page refuses.
            assert "choose a page, or name at least one singer" in await refused(
                c, "suggest_story_ideas", singers=[" "]
            )
            assert "not valid: page" in await refused(
                c, "create_story_post", **{**POST, "page": "../default"}
            )
            assert await refused(c, "create_story_post", **{**POST, "lang": "de"})
            assert "no such slide" in await refused(c, "get_story_slide", post_id=found["id"])

            def broken(*args, **kwargs):
                raise carousel.CarouselError("no Italian Wikipedia article for 'Nobody'")

            monkeypatch.setattr(carousel, "make", broken)
            failed = await call(c, "create_story_post", **{**POST, "singer": "Nobody"})
            failed = await call(c, "get_story_post", post_id=failed["id"])
            assert failed["status"] == "failed" and "slides" not in failed
            assert failed["error"] == "no Italian Wikipedia article for 'Nobody'"
            assert failed["next"].startswith("It failed: no Italian Wikipedia article")

    run(tab, scenario)


def test_claude_asks_for_ideas_with_the_page_alone(tab, monkeypatch):
    # The page's posts (as read) name Anna Oxa; Wikipedia's most like her is Mina.
    class Pages(Wiki):
        def article(self, name, lang, title=None):
            found = super().article("Anna Oxa", lang, title)
            return found if name == "Anna Oxa" else found | {"title": name, "qid": "Q2"}

        def alike(self, title, lang, count=25):
            return [{"title": "Mina", "qid": "Q2"}, {"title": "Oxanna", "qid": "Q3"}]

        def musicians(self, qids):
            return {q for q in qids if q == "Q2"}

    read = []

    def read_page(page, Session, owner_id):
        read.append((page, owner_id))
        caption = "Un'emozione da poco - Anna Oxa, Sanremo 1978"
        return pagesingers.Read([pagesingers.Post(caption, likes=900, comments=4)], "as a test")

    router = type("Router", (), {"planner": lambda self: nullcontext(tab.writer)})()
    monkeypatch.setattr(pagesingers, "read_page", read_page)
    monkeypatch.setattr(pagesingers, "names", lambda llm, page, lang, captions: ["Anna Oxa"])
    monkeypatch.setattr(
        jobs,
        "make_story",
        lambda post_id: jobs.run_story(
            post_id, tab.sessions, tab.settings, router=router, web=Pages()
        ),
    )

    async def scenario(web, transport):
        async with claude(transport, await make_key(web)) as c:
            listed = await call(c, "list_story_posts")
            assert listed["page_languages"]["artistisenzaautotune"] == "it"
            started = await call(c, "suggest_story_ideas", page="@ArtistiSenzaAutotune")
            found = await call(c, "wait_for_story_post", post_id=started["id"], max_seconds=5)
            assert (found["kind"], found["status"], found["language"]) == (
                "ideas", "done", "Italian"
            )  # fmt: skip
            assert found["title"] == "Story ideas for @artistisenzaautotune, from its own posts"
            assert found["page"] == "artistisenzaautotune" and found["singers"] == []
            assert [(s["name"], s["kind"], s["used"]) for s in found["suggested_singers"]] == [
                ("Anna Oxa", "covered", True),
                ("Mina", "new", True),
            ]
            assert found["suggested_singers"][0]["why"] == (
                "in 1 post of the page (908 likes and comments)"
            )
            assert found["how_the_singers_were_found"].startswith(
                "Read 1 post of @artistisenzaautotune (as a test): 1 singer"
            )
            assert [i["singer"] for i in found["ideas"]] == ["Anna Oxa"]
            assert "## Anna Oxa" in tab.writer.asked[-1] and "## Mina" in tab.writer.asked[-1]
            assert read == [("artistisenzaautotune", found_owner(tab))]
            # Neither a page nor a singer: refused as the web page refuses.
            assert "choose a page" in await refused(c, "suggest_story_ideas")
            assert "not valid" in await refused(c, "suggest_story_ideas", page="../default")

    run(tab, scenario)


def found_owner(site) -> str:
    with site.sessions() as db:
        return db.scalars(select(StoryPost.owner_id)).first()


def test_posts_being_made_at_once_are_capped_and_wait_their_turn(tab, monkeypatch):
    queued = []
    monkeypatch.setattr(jobs, "make_story", queued.append)  # they stay queued

    async def scenario(web, transport):
        async with claude(transport, await make_key(web)) as c:
            for _ in range(mcp_tools.MAX_WORKING):
                made = await call(c, "create_story_post", **POST)
            assert "being made already" in await refused(c, "create_story_post", **POST)
            assert "being made already" in await refused(c, "suggest_story_ideas", singers=["Mina"])
            waited = await call(c, "wait_for_story_post", post_id=made["id"], max_seconds=1)
            assert (waited["status"], waited["still_working"]) == ("queued", True)
            assert waited["next"].startswith("Waiting its turn")
            assert "slides" not in waited
        assert len(queued) == mcp_tools.MAX_WORKING

    run(tab, scenario)


def test_without_the_posts_tab_every_posts_tool_refuses(tab):
    async def scenario(web, transport):
        key = await make_key(web)
        turn_on(tab, "riya")
        async with claude(transport, key) as c:
            for name, arguments in EVERY.items():
                said = await refused(c, name, **arguments)
                assert "the Posts tab isn't on for this account yet" in said, name
            await call(c, "list_animations")  # the Animations tab is still theirs
        with tab.sessions() as db:
            assert db.query(StoryPost).count() == 0

    run(tab, scenario)


def test_an_account_with_only_the_posts_tab_connects_to_it_alone(tab):
    turn_on(tab, "admin", "nina")
    with tab.sessions() as db:
        accounts.create(db, "nina", "nina-pass-123", accounts.MEMBER, tab.settings.presets_dir)

    async def scenario(web, transport):
        async with httpx2.AsyncClient(transport=transport, base_url=BASE) as nina:
            login = {"username": "nina", "password": "nina-pass-123"}
            assert (await nina.post("/api/login", json=login)).is_success
            made = await nina.post("/api/mcp/keys", json={"label": "nina's"})
            assert made.status_code == 200, made.text
            async with claude(transport, made.json()["key"]) as c:
                assert (await call(c, "list_story_posts"))["posts"] == []
                assert "animation studio isn't on" in await refused(c, "list_animations")
                assert "animation studio isn't on" in await refused(
                    c, "create_animation", idea="the lost city of Ubar"
                )
        # riya has the Animations tab only, and no Posts tab through her key.
        async with httpx2.AsyncClient(transport=transport, base_url=BASE) as riya:
            login = {"username": "riya", "password": "riya-pass-123"}
            assert (await riya.post("/api/login", json=login)).is_success
            key = (await riya.post("/api/mcp/keys", json={})).json()["key"]
            async with claude(transport, key) as c:
                assert "Posts tab isn't on" in await refused(c, "list_story_posts")

    run(tab, scenario)


def test_claude_never_sees_another_account_s_posts(tab):
    turn_on(tab, "admin", "riya")
    with tab.sessions() as db:
        asked = {**POST, "singer": "Mina"}
        db.add(StoryPost(id="hers1", owner_id=tab.ids.riya, asked=asked, status="done",
                         result={"cover": "Mina", "files": ["00.jpg"], "slides": []}))  # fmt: skip
        db.commit()
    folder = jobs.story_folder(tab.settings, "hers1")
    folder.mkdir(parents=True)
    Image.new("RGB", (1080, 1350)).save(folder / "00.jpg")

    async def scenario(web, transport):
        # The admin sees every account's renders on the site, but not here.
        async with claude(transport, await make_key(web)) as c:
            assert (await call(c, "list_story_posts"))["posts"] == []
            for name in ("get_story_post", "get_story_slide", "wait_for_story_post"):
                assert "no such post" in await refused(c, name, post_id="hers1"), name
        async with httpx2.AsyncClient(transport=transport, base_url=BASE) as riya:
            login = {"username": "riya", "password": "riya-pass-123"}
            assert (await riya.post("/api/login", json=login)).is_success
            key = (await riya.post("/api/mcp/keys", json={})).json()["key"]
            async with claude(transport, key) as c:
                assert [p["id"] for p in (await call(c, "list_story_posts"))["posts"]] == ["hers1"]
                assert (await call(c, "get_story_post", post_id="hers1"))["cover"]["text"] == "Mina"
                shown = await c.call_tool("get_story_slide", {"post_id": "hers1"})
                assert shown.content[0].type == "image"

    run(tab, scenario)


def test_over_stdio_the_posts_are_the_named_account_s(tab):
    tools = tab.app.state.mcp_tools

    async def main():
        async with Client(tools.server) as c:  # in-process: no HTTP request, as over stdio
            assert "not signed in" in await refused(c, "list_story_posts")
            tools.local = mcp_access.Caller(tab.ids.admin, None, False)
            made = await call(c, "create_story_post", **POST)
            assert made["posts_url"] == "http://localhost:8000/posts/"
            tools.local = mcp_access.Caller(tab.ids.riya, None, False)
            assert "Posts tab isn't on" in await refused(c, "get_story_post", post_id=made["id"])

    anyio.run(main)
