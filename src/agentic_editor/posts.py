"""The Posts tab (story carousels, carousel.py): its operations, and the same as MCP tools.

`operations` holds what the web routes (api.py) do, each with its checks (the story_posts
feature, the post being the account's own), so Claude's tools go through the same ones and
a refusal comes back as the tool's error. `add_tools` puts the tools on the Animations
tab's MCP server (animate/mcp_tools.Studio): same endpoint, keys and limit.

Claude's main work here is reading: the person posting often can't read the post's
language, so get_story_post lays each slide's exact words beside the source's sentence
they were taken from, and get_story_slide gives the picture as it will be posted.
"""

import io
import shutil
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Literal

import anyio
from fastapi import HTTPException
from mcp.server.mcpserver import Context, Image
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agentic_editor import carousel, features, jobs
from agentic_editor.animate.mcp_tools import CHANGE, MAX_WORKING, READ, WAIT_MOST
from agentic_editor.db import Setting, StoryPost

FEATURE = "story_posts"
SHOWN = 40  # the newest posts and idea lists the tab (and Claude) lists
LARGEST = (carousel.W, carousel.H)  # a slide's picture as Claude gets it: a slide's size
HEAVIEST = 600_000  # and at most these bytes without being saved again
GLOSS_NOTE = (
    "a machine translation into Hinglish made by the editor's own model: it may be wrong, "
    "so translate the original yourself and say where the two differ"
)
CHECK = (
    "The text to check is the original-language text ('text'). For the cover and each "
    "slide: translate it yourself for the person, in the person's language; compare it "
    "with source_sentence (a slide's text should be that sentence, nothing added or "
    "changed); say plainly whether it is right, and point out any wrong fact, name, year, "
    "grammar or spelling mistake, or a sentence that makes no sense without the one left "
    "out before it. get_story_slide shows each picture as it will be posted."
)

Lang = Literal["it", "es", "en", "fr", "pt"]
PostId = Annotated[str, Field(description="The post's id (from list_story_posts).")]


class StoryRequest(BaseModel):
    """A story carousel for one of the pages: who it is about and what happened."""

    # Names a file in presets/carousels, so only what an Instagram name may hold.
    page: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9._]{0,39}$")
    singer: str = Field(min_length=2, max_length=80)
    idea: str = Field(min_length=5, max_length=300)
    lang: Lang = "it"


class StoryIdeasRequest(BaseModel):
    """Story ideas for singers someone names, or (a page and no singers) for the singers
    the page itself suggests (pagesingers.py)."""

    singers: list[str] = Field(default=[], max_length=5)
    page: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_][A-Za-z0-9._]{0,39}$")
    lang: Lang | None = None  # None: the page's own (its look's file), else Italian


def operations(*, settings) -> SimpleNamespace:
    """The Posts tab's operations, each a route's work: called by the web routes and by
    Claude's tools, so both go through the same checks and refusals (HTTPException). A
    post is only ever its owner's, an admin's included."""

    def story_user(account, session: Session) -> None:
        if not features.enabled(account, FEATURE, session):
            raise HTTPException(403, "the Posts tab isn't on for this account yet")

    def view(found: StoryPost) -> dict:
        return {
            "id": found.id, "kind": found.kind, "asked": found.asked, "status": found.status,
            "message": found.message, "error": found.error, "result": found.result or {},
            "created_at": found.created_at,
        }  # fmt: skip

    def find(post_id: str, session: Session, account) -> StoryPost:
        story_user(account, session)
        found = session.get(StoryPost, post_id)
        if found is None or found.owner_id != account.id:
            raise HTTPException(404, "no such post")
        return found

    def start(kind: str, asked: dict, account, session: Session) -> dict:
        found = StoryPost(owner_id=account.id, kind=kind, asked=asked)
        session.add(found)
        session.commit()
        jobs.make_story(found.id)
        return view(found)

    def list_posts(account, session: Session) -> dict:
        story_user(account, session)
        looks = settings.presets_dir / "carousels"
        rows = session.scalars(
            select(StoryPost)
            .where(StoryPost.owner_id == account.id)
            .order_by(StoryPost.created_at.desc())
            .limit(SHOWN)
        )
        pages = sorted(p.stem for p in looks.glob("*.yaml") if p.stem != "default")
        mine = session.get(Setting, f"story_page:{account.id}")
        return {
            "pages": pages,
            # The page this person last worked on, and each page's language when its look
            # says it: the form starts on them.
            "page": mine.value if mine is not None and mine.value in pages else None,
            "langs": {p: lang for p in pages if (lang := carousel.look_for(p, looks).lang)},
            "posts": [view(r) for r in rows],
        }

    def remember_page(page: str, account, session: Session) -> None:
        session.merge(Setting(key=f"story_page:{account.id}", value=page.lower()))

    def get_post(post_id: str, account, session: Session) -> dict:
        return view(find(post_id, session, account))

    def make_post(body: StoryRequest, account, session: Session) -> dict:
        story_user(account, session)
        remember_page(body.page, account, session)
        return start("post", body.model_dump(), account, session)

    def make_ideas(body: StoryIdeasRequest, account, session: Session) -> dict:
        story_user(account, session)
        singers = [s.strip()[:80] for s in body.singers if s.strip()]
        if not singers and not body.page:
            raise HTTPException(422, "choose a page, or name at least one singer")
        asked: dict = {"singers": singers, "lang": body.lang or "it"}
        if body.page:
            page = body.page.lower()
            look = carousel.look_for(page, settings.presets_dir / "carousels")
            asked |= {"page": page, "lang": body.lang or look.lang or "it"}
            remember_page(page, account, session)
        return start("ideas", asked, account, session)

    def slide(post_id: str, number: int, account, session: Session) -> Path:
        """The file of the post's picture `number` (the cover is 0)."""
        found = find(post_id, session, account)
        path = jobs.story_folder(settings, found.id) / f"{number:02d}.jpg"
        if number < 0 or not path.is_file():
            raise HTTPException(404, "no such slide")
        return path

    def packed(post_id: str, account, session: Session) -> tuple[str, bytes]:
        """The post's id and a zip of its pictures, caption and review."""
        found = find(post_id, session, account)
        folder = jobs.story_folder(settings, found.id)
        texts = (folder / "caption.txt", folder / "review.txt")
        files = [*sorted(folder.glob("*.jpg")), *texts]
        if not any(f.suffix == ".jpg" and f.is_file() for f in files):
            raise HTTPException(404, "no slides to download")
        made = io.BytesIO()
        with zipfile.ZipFile(made, "w") as z:  # JPEGs don't compress further
            for f in files:
                if f.is_file():
                    z.write(f, f.name)
        return found.id, made.getvalue()

    def delete_post(post_id: str, account, session: Session) -> dict:
        found = find(post_id, session, account)
        if found.status == "running":
            raise HTTPException(409, "it is still being made")
        shutil.rmtree(jobs.story_folder(settings, found.id), ignore_errors=True)
        session.delete(found)
        session.commit()
        return {"ok": True}

    return SimpleNamespace(
        list_posts=list_posts, get_post=get_post, make_post=make_post, make_ideas=make_ideas,
        slide=slide, packed=packed, delete_post=delete_post,
    )  # fmt: skip


# ---------------------------------------------------------------- as Claude reads them


def working(view: dict) -> bool:
    return view["status"] in ("queued", "running")


def language(code: str | None) -> str:
    return carousel.LANGS.get(code or "", code or "")


def title(view: dict) -> str:
    asked = view["asked"]
    if view["kind"] == "ideas":
        if not asked.get("singers") and asked.get("page"):
            return f"Story ideas for @{asked['page']}, from its own posts"
        return "Story ideas: " + ", ".join(asked.get("singers") or [])
    return f"{asked.get('singer', '')}: {asked.get('idea', '')}"


def next_step(view: dict) -> str:
    if view["status"] == "queued":
        return "Waiting its turn (one is made at a time). Call wait_for_story_post."
    if view["status"] == "running":
        return f"Being made ({view['message'] or 'starting'}). Call wait_for_story_post."
    if view["status"] == "failed":
        return f"It failed: {view.get('error')}. Nothing to check; it can be asked for again."
    if view["kind"] == "ideas":
        return "Show the person the ideas; create_story_post makes the one they choose."
    return (
        "Check the cover and every slide as how_to_check says, look at the pictures with "
        "get_story_slide, and tell the person what each says and whether anything is wrong."
    )


def pictures_of(result: dict, page: str) -> list[list[int]] | None:
    """Which pictures (numbered from 1, the cover first) each kept slide is on: a long
    sentence goes on over the next picture. None when the page's look changed since the
    post was made, so the count no longer tells."""
    words = carousel.look_for(page).words
    found, n = [], 2
    for s in result.get("slides") or []:
        if s.get("kept"):
            count = len(carousel.pieces(s.get("text", ""), words))
            found.append(list(range(n, n + count)))
            n += count
    return found if n - 1 == len(result.get("files") or []) else None


def summary(view: dict, base: str) -> dict:
    asked = view["asked"]
    out = {
        "id": view["id"],
        "kind": view["kind"],
        "title": title(view),
        "language": language(asked.get("lang")),
        "status": view["status"],
        "created_at": view["created_at"].isoformat(timespec="seconds"),
    }
    if view["kind"] == "post":
        out["page"] = asked.get("page")
        out["pictures"] = len(view["result"].get("files") or [])
    else:
        out["ideas"] = len(view["result"].get("ideas") or [])
    if view["message"] and working(view):
        out["message"] = view["message"]
    if view["error"]:
        out["error"] = view["error"]
    out["posts_url"] = f"{base}/posts/"
    return out


def readable(view: dict, base: str) -> dict:
    """A post as Claude gets it to check: the words in their language as the thing to
    verify, each beside its source sentence and second source, the editor's own
    translation marked as a machine's; or an idea list's ideas."""
    asked, result = view["asked"], view["result"]
    out = summary(view, base)
    out["message"], out["error"] = view["message"], view["error"]
    if view["kind"] == "ideas":
        out["singers"] = asked.get("singers") or []
        if asked.get("page"):
            out["page"] = asked["page"]
        if "singers" in result or result.get("note"):
            # Asked for a page alone: the singers its own posts suggested, each with why
            # (and whether ideas were asked for them), and what was read of the page.
            out["suggested_singers"] = result.get("singers") or []
            out["how_the_singers_were_found"] = result.get("note", "")
        out["ideas"] = [
            {
                "singer": i.get("singer", ""),
                "kind": i.get("kind", ""),
                "idea": i.get("idea", ""),
                "cover_headline": i.get("hook", ""),
                "why": i.get("why", ""),
            }
            for i in result.get("ideas") or []
        ]
        out["next"] = next_step(view)
        return out
    out["singer"], out["idea"] = asked.get("singer"), asked.get("idea")
    out["language_code"] = asked.get("lang")
    if view["status"] == "done":
        slides = result.get("slides") or []
        kept = [s for s in slides if s.get("kept")]
        on = pictures_of(result, asked.get("page") or "")
        out["how_to_check"] = CHECK
        out["machine_translation_note"] = GLOSS_NOTE
        out["cover"] = {
            "picture": 1,
            "text": result.get("cover", ""),
            "highlighted_words": result.get("highlight", ""),
            "machine_translation": result.get("cover_meaning", ""),
            # The cover is the model's own headline, checked against the kept sentences.
            "check": result.get("cover_why") or "OK",
        }
        out["story_year"] = result.get("year")
        out["slides"] = [
            {
                "number": n,
                **({"pictures": on[n - 1]} if on else {}),
                "text": s.get("text", ""),
                "source_sentence": s.get("quote", ""),
                "second_source": s.get("also", ""),
                "machine_translation": s.get("meaning", ""),
                **(
                    {"source_sentence_machine_translation": s["quote_meaning"]}
                    if s.get("quote_meaning")
                    else {}
                ),
            }
            for n, s in enumerate(kept, 1)
        ]
        out["left_out"] = [
            {"text": s.get("text", ""), "source_sentence": s.get("quote", ""), "why": s.get("why")}
            for s in slides
            if not s.get("kept")
        ]
        out["caption"] = result.get("caption", "")
        out["sources"] = result.get("sources") or []
        out["photos"] = [
            {
                "found_on": p.get("page", ""),
                "picture_url": p.get("url", ""),
                "title": p.get("title", ""),
                "face_match": p.get("score"),
                "says_the_story_year": bool(p.get("era")),
            }
            for p in result.get("photos") or []
        ]
        # Links open on the site for someone signed in.
        out["picture_urls"] = [
            f"{base}/api/posts/{view['id']}/slides/{n}" for n in range(out["pictures"])
        ]
        out["zip_url"] = f"{base}/api/posts/{view['id']}/zip"
    out["next"] = next_step(view)
    return out


def small_jpeg(path: Path) -> bytes:
    """The slide's picture for a tool's answer: as it is when it is a slide's size and
    light enough, else made to fit in LARGEST and saved again."""
    from PIL import Image as Picture

    with Picture.open(path) as opened:
        fits = opened.width <= LARGEST[0] and opened.height <= LARGEST[1]
        if fits and opened.format == "JPEG" and path.stat().st_size <= HEAVIEST:
            return path.read_bytes()
        picture = opened.convert("RGB")
    picture.thumbnail(LARGEST)
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=85, optimize=True)
    return out.getvalue()


# ---------------------------------------------------------------- the tools


def add_tools(studio, ops) -> None:
    """The Posts tab's tools on the Animations tab's server (`studio`, mcp_tools.Studio):
    called as the same account, counted by the same limit."""
    tool = studio.server.tool

    def not_too_many(account, session: Session) -> None:
        count = session.scalar(
            select(func.count())
            .select_from(StoryPost)
            .where(StoryPost.owner_id == account.id, StoryPost.status.in_(("queued", "running")))
        )
        if count >= MAX_WORKING:
            raise ToolError(f"{count} posts are being made already; wait for them to finish")

    @tool(annotations=READ)
    async def list_story_posts(
        ctx: Context,
        limit: Annotated[int, Field(ge=1, le=SHOWN, description="How many, newest first.")] = 20,
    ) -> dict:
        """The Posts tab: the account's story carousels (picture posts that tell one true
        story about a singer) and story-idea lists, newest first, with their status; and
        the Instagram pages that have their own look."""
        found, request = await studio.call(ctx, lambda a, s, r: ops.list_posts(a, s))
        base = studio.base(request)
        return {
            "pages": found["pages"],
            "page_languages": found["langs"],
            "posts": [summary(v, base) for v in found["posts"][:limit]],
        }

    @tool(annotations=READ)
    async def get_story_post(ctx: Context, post_id: PostId) -> dict:
        """One story post, to check before it is posted: the cover and each slide's exact
        words in the post's language (the text to verify), the source sentence each was
        taken from, the second source that says the same, the editor's machine
        translation (may be wrong), the sentences left out and why, the caption, the
        sources and where the photos are from. For an idea list: its ideas."""
        view, request = await studio.call(ctx, lambda a, s, r: ops.get_post(post_id, a, s))
        return readable(view, studio.base(request))

    @tool(annotations=READ)
    async def get_story_slide(
        ctx: Context,
        post_id: PostId,
        number: Annotated[
            int, Field(ge=1, le=99, description="The picture, from 1 (the cover) as printed.")
        ] = 1,
    ) -> Image:
        """One picture of a story post as it will be posted (JPEG), to read what is
        really printed on it and see the photo. get_story_post says how many there are
        and which slide's words each carries."""
        path, _ = await studio.call(ctx, lambda a, s, r: ops.slide(post_id, number - 1, a, s))
        data = await anyio.to_thread.run_sync(small_jpeg, path)
        return Image(data=data, format="jpeg")

    @tool(annotations=READ)
    async def wait_for_story_post(
        ctx: Context,
        post_id: PostId,
        max_seconds: Annotated[int, Field(ge=1, le=WAIT_MOST)] = 40,
    ) -> dict:
        """Waits while a story post (or idea list) is waiting its turn or being made, up
        to max_seconds, then gives it as get_story_post does. A post takes about five
        minutes: call it again while `still_working` is true."""
        end = time.monotonic() + max_seconds
        counted = True
        while True:
            view, request = await studio.call(
                ctx, lambda a, s, r: ops.get_post(post_id, a, s), counted=counted
            )
            counted = False
            if not working(view) or time.monotonic() >= end:
                found = readable(view, studio.base(request))
                found["still_working"] = working(view)
                return found
            await anyio.sleep(min(2.0, max(0.0, end - time.monotonic())))

    @tool(annotations=CHANGE)
    async def create_story_post(
        ctx: Context,
        page: Annotated[
            str,
            Field(
                description="The Instagram page it is for, without @ (list_story_posts "
                "gives the pages with their own look; another page gets the default look)."
            ),
        ],
        singer: Annotated[str, Field(description="The singer or band the story is about.")],
        idea: Annotated[
            str,
            Field(description="The story, in one line: 'her punk debut at Sanremo 1978'."),
        ],
        lang: Annotated[
            Lang,
            Field(description="The post's language: it, es, en, fr or pt."),
        ] = "it",
    ) -> dict:
        """Starts a story carousel: the editor reads about the singer, keeps only
        sentences of the source that a second source confirms, finds photos and draws
        the slides. Takes about five minutes; call wait_for_story_post next."""

        def work(account, session, request):
            body = StoryRequest(page=page.strip().lstrip("@"), singer=singer, idea=idea, lang=lang)
            ops.list_posts(account, session)  # refused first when the tab is off
            not_too_many(account, session)
            return ops.make_post(body, account, session)

        view, request = await studio.call(ctx, work)
        return readable(view, studio.base(request))

    @tool(annotations=CHANGE)
    async def suggest_story_ideas(
        ctx: Context,
        page: Annotated[
            str | None,
            Field(
                description="The Instagram page the stories are for, without @. Given with "
                "no singers, the editor reads the page's own posts and works out the singers "
                "itself: those it posts that do best, and others like them it hasn't posted."
            ),
        ] = None,
        singers: Annotated[
            list[str] | None,
            Field(
                description="Up to five singers or bands to find stories about; leave out "
                "to have the page's own posts say which."
            ),
        ] = None,
        lang: Annotated[
            Lang | None,
            Field(description="The page's language; left out, the page's own (else Italian)."),
        ] = None,
    ) -> dict:
        """Starts a list of story ideas: for the singers named, or (a page and no
        singers) for the singers the page's own posts suggest, from their news and
        Wikipedia articles, leaving out stories already made for the page. Takes a few
        minutes; call wait_for_story_post next (it also says which singers were suggested
        and why), then create_story_post with the idea the person chooses. One of page
        and singers is needed."""

        def work(account, session, request):
            body = StoryIdeasRequest(
                singers=singers or [], page=(page or "").strip().lstrip("@") or None, lang=lang
            )
            ops.list_posts(account, session)
            not_too_many(account, session)
            return ops.make_ideas(body, account, session)

        view, request = await studio.call(ctx, work)
        return readable(view, studio.base(request))
