"""Which singers a page's story carousels (carousel.py) could be about, worked out from the
page itself, so nobody has to type names (owner: "it should analyse my channel and suggest
the singers by itself").

- The page's own posts are read the ways the app already reads a page: through the
  person's connected Instagram account of that name (its autopilot's history when it has
  one, else Meta's list of its posts: captions, likes, comments), and for a page that isn't
  connected the way a research reads a source page: a web search for its reels, each then
  looked up, kept only when it is the page's own.
- The planning model reads the captions and says which singers they name. A name is kept
  only when a caption really has it (in its words, or run together in a #tag): the model
  also "names" singers it merely knows sing a song.
- A singer counts only with a Wikipedia article in the page's language that is about a
  singer or a band (Wikidata's word, else the article's first lines): carousel.make tells
  its story from that article. It is found the way make finds it, so what is suggested can
  always be made.
- Singers the page hasn't posted yet come from Wikipedia too: the articles its search finds
  most like the page's best singers' ("morelike:"), the singers and bands among them. No
  model chooses them, so none is invented.
- A page whose posts can't be read (not connected, and the search finds nothing) goes on
  from the stories already made for it, and the result says so."""

import logging
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from agentic_editor import instagram, niche, research
from agentic_editor.caption import MUSICIAN
from agentic_editor.carousel import LANGS, Web, norm
from agentic_editor.db import ChannelPilot, InstagramChannel, StoryPost
from agentic_editor.llm import LLMError

log = logging.getLogger(__name__)

POSTS = 40  # the page's latest posts read
CAPTION = 300  # letters of a caption the model reads: the singer is named at its start
BATCH = 20  # captions the model reads at once
COVERED = 8  # of the singers the page posted, the best this many are looked up
SEEDS = 4  # singers whose like are looked for
NEW = 6  # singers the page hasn't posted, at most
# Of them, those like one same singer, when there are singers enough to share the places:
# a band's members would fill the list.
PER_SEED = 2
ASKED = 6  # singers ideas are asked for: favourites of the page and new ones (see pick)
FAVOURITES = 3  # of them, singers the page already posted
# A post's snippet in a search result: "7,335 likes, 34 comments - page on May 3, 2026: ..."
LIKED = re.compile(r"([\d.,]+)\s*([KkMm]?)\s+likes?,\s*([\d.,]+)\s*([KkMm]?)\s+comments?")
# What an article about a record, a song or a tour says first, not one about who sings it.
WORK = re.compile(
    r"\b(álbum|album|canción|canzone|chanson|canção|song|sencillo|single|singolo|brano|EP|"
    r"gira|tour|película|film|disco)\b",
    re.I,
)
# The Italian words for a woman who sings, which caption.MUSICIAN doesn't have.
SINGER = re.compile(MUSICIAN.pattern + "|cantautr|cantatric", re.I)
NAMES = (
    "Below are the captions of posts of the Instagram page @{page}, a page about "
    "{language} music. Give every singer or band a caption names as who sings its song or "
    "who its story is about: name (the stage name, spelled as the caption spells it) and "
    "posts (the numbers of the captions that name them). Only names written in these "
    "captions: never one you only know sings the song, never the page's own name, never a "
    "song's title (a caption often begins 'SINGER — SONG (year)' or 'Song – Singer': the "
    "singer is the person or band, not the song). No caption names one: an empty list."
    "\n\n{captions}"
)


@dataclass
class Post:
    caption: str
    likes: int | None = None
    comments: int | None = None
    link: str = ""


@dataclass
class Read:
    """A page's posts as far as they could be read: how, or why not."""

    posts: list[Post] = field(default_factory=list)
    how: str = ""
    why: str = ""


@dataclass
class Singer:
    name: str
    kind: str  # "covered": the page posted them; "new": alike, not posted yet
    why: str
    article: str = ""  # their Wikipedia article in the page's language
    posts: int = 0  # the page's posts that name them
    reactions: int | None = None  # likes and comments on those posts, when known
    stories: int = 0  # story posts already made about them for the page
    title: str = ""  # the article's title
    qid: str | None = None
    lead: str = ""  # the article's first lines


@dataclass
class Suggested:
    singers: list[Singer]
    message: str
    posts_read: int = 0

    def rows(self, chosen: list[Singer]) -> list[dict]:
        """As the result is stored: what the web shows of each, and whether ideas were
        asked for them."""
        used = {id(s) for s in chosen}
        shown = ("name", "kind", "why", "article", "posts", "reactions", "stories")
        return [
            {k: v for k, v in asdict(s).items() if k in shown} | {"used": id(s) in used}
            for s in self.singers
        ]


# ---------------------------------------------------------------- reading the page


def reactions(post: Post) -> int | None:
    """Likes and comments as the autopilot counts them (pilot.reactions): a comment is
    worth two likes. None when neither is known."""
    if post.likes is None and post.comments is None:
        return None
    return (post.likes or 0) + 2 * (post.comments or 0)


def connected(page: str, Session: sessionmaker, owner_id: str | None, api=instagram) -> Read | None:
    """The page's posts through the person's own connected Instagram account of that name;
    None when they have none."""
    with Session() as db:
        row = db.scalar(
            select(InstagramChannel).where(
                InstagramChannel.owner_id == owner_id,
                func.lower(InstagramChannel.username) == page,
            )
        )
        if row is None:
            return None
        pilot = db.scalar(select(ChannelPilot).where(ChannelPilot.channel_id == row.id))
        history = list(pilot.history or []) if pilot is not None else []
        channel = instagram.Channel(id=row.id, username=row.username, access_token=row.access_token)
    how = "through its connected Instagram account"
    if not history:  # no autopilot has read it: ask Meta as the autopilot would
        try:
            media = api.get_media(channel, POSTS)
        except instagram.InstagramError as exc:
            return Read(why=f"Meta didn't give its posts: {exc}")
        history = [
            {
                "caption": m.get("caption") or "",
                "likes": m.get("like_count"),
                "comments": m.get("comments_count"),
                "link": m.get("permalink") or "",
            }
            for m in media
        ]
    posts = [
        Post(h.get("caption") or "", h.get("likes"), h.get("comments"), h.get("link") or "")
        for h in history[:POSTS]
    ]
    return Read([p for p in posts if p.caption.strip()], how)


def searched(page: str, find=research._engines, info=research._info, pause=None) -> Read:
    """The page's reels as a research reads a source page that isn't signed in to
    (research.from_sources, look_up): searched for by its name and looked up one by one,
    kept when the look-up says the reel is the page's; one Instagram won't show keeps what
    the search engine said of it, when that names the page as its poster."""
    try:
        reels = research.from_sources(
            [f"instagram:{page}"], find=find, pause=pause, each=POSTS // 2
        )
        research.look_up(reels, info)
    except Exception as exc:  # the engines and Instagram are third parties
        log.info("couldn't search for @%s's posts: %s", page, exc)
        return Read(why=f"the search for its posts failed: {str(exc)[:120]}")
    posts = []
    for reel in reels:
        if reel.looked_up:
            if reel.handle == page and reel.caption.strip():
                posts.append(Post(reel.caption, reel.likes, reel.comments, reel.url))
        elif niche.poster_of(reel.url, reel.title, reel.snippet) == page:
            said = reel.snippet.split(":", 1)[-1].strip(' "“”') or reel.title
            post = Post(said, link=reel.url)
            if counts := LIKED.search(reel.snippet):
                post.likes = niche.number(counts.group(1), counts.group(2))
                post.comments = niche.number(counts.group(3), counts.group(4))
            posts.append(post)
    if not posts:
        return Read(why="it isn't connected here, and a web search found none of its posts")
    return Read(posts[:POSTS], "found by a web search")


def read_page(page: str, Session: sessionmaker, owner_id: str | None, api=instagram) -> Read:
    """The page's latest posts: its connected account's, else what a search finds."""
    found = connected(page, Session, owner_id, api)
    if found is not None and found.posts:
        return found
    looked = searched(page)
    if not looked.posts and found is not None and found.why:
        looked.why = f"{found.why}; {looked.why}"
    return looked


def stories_of(page: str, Session: sessionmaker) -> list[tuple[str, str]]:
    """The stories (singer, idea) made or being made for a page, by anyone: its posts so
    far, as far as the app knows them."""
    with Session() as db:
        rows = db.scalars(
            select(StoryPost)
            .where(StoryPost.kind == "post", StoryPost.status != "failed")
            .order_by(StoryPost.created_at.desc())
            .limit(300)
        ).all()
        asked = [dict(r.asked or {}) for r in rows]
    return [
        (a["singer"], a.get("idea", ""))
        for a in asked
        if a.get("singer") and str(a.get("page", "")).lower() == page
    ]


# ---------------------------------------------------------------- the names


def named_in(name: str, caption: str) -> bool:
    """Whether a caption has the name: as whole words ("Mina" isn't in "camina"), or run
    together as a #tag or @name is ("#luismiguel")."""
    wanted = norm(name)
    if len(wanted) < 2:
        return False
    if f" {wanted} " in f" {norm(caption)} ":
        return True
    tags = {norm(t).replace(" ", "") for t in re.findall(r"[#@]([\w.]+)", caption)}
    return len(wanted) >= 5 and wanted.replace(" ", "") in tags


def names(llm, page: str, lang: str, captions: list[str]) -> list[str]:
    """The singers the captions name, as the planning model reads them, each kept only
    when a caption really has the name (see the module's doc)."""
    schema = {
        "type": "object",
        "properties": {
            "singers": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "posts": {"type": "array", "items": {"type": "integer"}},
                    },
                    "required": ["name", "posts"],
                },
            }
        },
        "required": ["singers"],
    }
    found: dict[str, str] = {}
    for start in range(0, len(captions), BATCH):
        group = captions[start : start + BATCH]
        told = "\n".join(
            f"{n}. {' '.join(c.split())[:CAPTION]}" for n, c in enumerate(group, start + 1)
        )
        prompt = NAMES.format(page=page, language=LANGS.get(lang, lang), captions=told)
        try:
            got = llm.chat_json([{"role": "user", "content": prompt}], schema, temperature=0.0)
        except LLMError as exc:
            log.info("the model couldn't read captions %d on: %s", start + 1, exc)
            continue
        for row in got.get("singers") or []:
            name = " ".join(str((row or {}).get("name", "")).split())[:80]
            if norm(name) in ("", norm(page)) or norm(name).replace(" ", "") == norm(page):
                continue
            if any(named_in(name, c) for c in captions):
                found.setdefault(norm(name), name)
            else:
                log.info("left out %r: no caption of @%s names it", name, page)
    return list(found.values())


def bare(title: str) -> str:
    """An article's title without what tells it from others: "Yuri (cantante)" -> "Yuri"."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", title).strip()


def same_name(name: str, title: str) -> bool:
    """Whether an article found by a search for a name is that name's: one's words are all
    the other's ("Juanga" finds "Juan Gabriel", which the caption didn't say)."""
    a, b = set(norm(name).split()), set(norm(bare(title)).split())
    return bool(a and b) and (a <= b or b <= a)


def about_a_singer(lead: str) -> bool:
    """What an article's first sentence says, when Wikidata doesn't: a singer or a band,
    and not one of their records."""
    first = re.split(r"(?<=[.!?])\s", lead.strip(), maxsplit=1)[0][:400]
    return bool(SINGER.search(first)) and not WORK.search(first)


def article_of(web: Web, name: str, lang: str) -> dict:
    """The singer's article as carousel.make will find it, when it is theirs."""
    found = web.article(name, lang)
    if not found or found.get("ambiguous") or not same_name(name, found["title"]):
        return {}
    return found


def spelled(name: str, title: str) -> str:
    """The name as its article spells it, when it is the same name: a caption's "ROCIO
    DURCAL" is shown as "Rocío Dúrcal"."""
    return bare(title) if norm(bare(title)) == norm(name) else name


def singers_only(web: Web, found: list[Singer]) -> list[Singer]:
    """Those whose article is about a singer or a band: Wikidata's word, else its lead's."""
    known = web.musicians([s.qid for s in found if s.qid])
    if known is None:
        log.info("Wikidata didn't answer: singers told by their articles' first lines")
    return [
        s
        for s in found
        if (s.qid in known if known is not None and s.qid else about_a_singer(s.lead))
    ]


def numbers(count: int, what: str) -> str:
    many = what[:-1] + "ies" if what.endswith("y") else what + "s"
    return f"{count} {what if count == 1 else many}"


def covered_from_posts(
    web: Web, lang: str, found: list[str], posts: list[Post], stories: list[tuple[str, str]]
) -> list[Singer]:
    """The singers the page's posts name, the best liked first, each with its article."""
    counted = []
    for name in found:
        theirs = [p for p in posts if named_in(name, p.caption)]
        known = [r for r in map(reactions, theirs) if r is not None]
        counted.append((name, len(theirs), sum(known) if known else None))
    counted.sort(key=lambda row: (row[2] or 0, row[1]), reverse=True)
    singers: dict[str, Singer] = {}
    # Past the best COVERED when some have no article (a song's title the model took for a
    # singer), but not through a long list: each is a search.
    for name, count, liked in counted[: COVERED * 2]:
        if len(singers) >= COVERED:
            break
        article = article_of(web, name, lang)
        if not article or article["title"] in singers:
            continue
        why = f"in {numbers(count, 'post')} of the page"
        if liked is not None:
            why += f" ({liked:,} likes and comments)"
        made = sum(norm(s) == norm(name) for s, _ in stories)
        if made:
            why += f"; {numbers(made, 'story')} already made"
        singers[article["title"]] = Singer(
            spelled(name, article["title"]), "covered", why, article["url"], count, liked, made,
            article["title"], article.get("qid"), article["text"][:400],
        )  # fmt: skip
    return singers_only(web, list(singers.values()))


def covered_from_stories(web: Web, lang: str, stories: list[tuple[str, str]]) -> list[Singer]:
    """The singers of the stories already made for the page, the most told first."""
    counts: dict[str, list] = {}
    for singer, _ in stories:
        counts.setdefault(norm(singer), [singer, 0])[1] += 1
    singers: dict[str, Singer] = {}
    for name, made in sorted(counts.values(), key=lambda row: -row[1])[:COVERED]:
        article = article_of(web, name, lang)
        if not article or article["title"] in singers:
            continue
        why = f"{numbers(made, 'story')} already made for the page"
        singers[article["title"]] = Singer(
            spelled(name, article["title"]), "covered", why, article["url"], stories=made,
            title=article["title"], qid=article.get("qid"), lead=article["text"][:400],
        )  # fmt: skip
    return singers_only(web, list(singers.values()))


def alike(web: Web, lang: str, covered: list[Singer], known: set[str]) -> list[Singer]:
    """Singers and bands the page hasn't posted, most like its best ones first: Wikipedia's
    own "more like this" of each of the first SEEDS, those nearest to several first, up to
    PER_SEED for each. `known`: the names (norm) the page already posted, whatever their
    article."""
    scores: dict[str, float] = {}
    seen: dict[str, tuple[dict, str]] = {}
    for seed in covered[:SEEDS]:
        for place, hit in enumerate(web.alike(seed.title, lang)):
            title = hit["title"]
            if norm(bare(title)) in known or any(title == s.title for s in covered):
                continue
            scores[title] = scores.get(title, 0.0) + 1.0 / (1 + place)
            seen.setdefault(title, (hit, seed.name))
    ranked = sorted(scores, key=lambda title: -scores[title])[: NEW * 5]
    musicians = web.musicians([seen[t][0].get("qid") for t in ranked])
    new: list[Singer] = []
    taken: dict[str, int] = {}
    each = max(PER_SEED, -(-NEW // max(1, len(covered[:SEEDS]))))
    for title in ranked:
        if len(new) >= NEW:
            break
        hit, like = seen[title]
        if taken.get(like, 0) >= each:
            continue
        if musicians is not None and hit.get("qid") not in musicians:
            continue
        # As carousel.make will look for them: by the plain name, else by the whole title
        # ("Yuri" finds a Russian name's page, "Yuri (cantante)" the singer).
        for name in dict.fromkeys((bare(title), title)):
            article = web.article(name, lang)
            if article and article["title"] == title and not article.get("ambiguous"):
                break
        else:
            continue
        if musicians is None and not about_a_singer(article["text"][:400]):
            continue
        taken[like] = taken.get(like, 0) + 1
        new.append(
            Singer(
                name,
                "new",
                f"not on the page yet; like {like}, by Wikipedia's most similar articles",
                article["url"],
                title=title,
                qid=hit.get("qid"),
            )
        )
    return new


def suggest(
    page: str,
    lang: str,
    planner: Callable,
    web: Web,
    read: Callable[[], Read],
    stories: list[tuple[str, str]] | None = None,
    progress: Callable[[str], None] = lambda message: None,
) -> Suggested:
    """Singers for a page's stories, each with why: those its posts name (the best liked
    first) and others like them it hasn't posted (see the module's doc). `read()` gives the
    page's posts, `stories` the (singer, idea) already made for it. It never fails for a
    page it can't read: it goes on from the stories, and its message says what it did."""
    page = page.lower().lstrip("@")
    stories = stories or []
    progress(f"reading @{page}'s posts")
    try:
        got = read()
    except Exception as exc:  # whatever reading a page breaks on, the stories are still there
        log.warning("couldn't read @%s: %s", page, exc)
        got = Read(why=f"{type(exc).__name__}: {str(exc)[:120]}")
    posts = [p for p in got.posts if p.caption.strip()]
    found: list[str] = []
    if posts:
        progress(f"finding the singers in {len(posts)} posts")
        # The model is open for the captions only: the web is read with it closed, as it
        # holds the GPU that videos wait for (see carousel.make).
        with planner() as llm:
            found = names(llm, page, lang, [p.caption for p in posts])
    covered: list[Singer] = []
    if found:
        progress("checking the singers' Wikipedia articles")
        covered = covered_from_posts(web, lang, found, posts, stories)
    language = LANGS.get(lang, lang)
    if covered:
        message = (
            f"Read {numbers(len(posts), 'post')} of @{page} ({got.how}): "
            f"{numbers(len(covered), 'singer')} with a {language} Wikipedia article."
        )
    else:
        if posts:
            message = (
                f"Read {numbers(len(posts), 'post')} of @{page} ({got.how}), but none names "
                f"a singer with a {language} Wikipedia article. "
            )
        else:
            message = f"Couldn't read @{page}'s posts ({got.why or 'nothing came back'}). "
        covered = covered_from_stories(web, lang, stories) if stories else []
        if covered:
            message += "Suggested from the stories already made for it."
        else:
            message += (
                "No story made for it names one either: type a singer or two once, and the "
                "next suggestions go on from them."
            )
    new: list[Singer] = []
    if covered:
        progress("looking for singers like them")
        known = {norm(n) for n in found} | {norm(s) for s, _ in stories}
        new = alike(web, lang, covered, known)
    return Suggested(covered + new, message, len(posts))


def pick(singers: list[Singer], count: int = ASKED) -> list[Singer]:
    """The singers ideas are asked for: up to FAVOURITES the page posted (they come best
    liked first) and new ones for the rest; either side's places go to the other when it
    has too few."""
    old = [s for s in singers if s.kind == "covered"]
    new = [s for s in singers if s.kind == "new"]
    favourites = max(FAVOURITES, count - len(new))
    chosen = old[:favourites] + new[: count - min(len(old), favourites)]
    return chosen[:count]


def fresh(ideas: list[dict], stories: list[tuple[str, str]]) -> list[dict]:
    """The ideas that aren't a story already made for the page: one about the same singer
    whose words (and years) are mostly an earlier story's is left out."""

    def words(text: str, singer: str) -> set[str]:
        kept = {w for w in norm(text).split() if len(w) > 3 or w.isdigit()}
        return kept - set(norm(singer).split())

    def told(idea: dict) -> bool:
        singer = str(idea.get("singer", ""))
        mine = words(str(idea.get("idea", "")), singer)
        for made_singer, made_idea in stories:
            if not same_name(singer, made_singer):
                continue
            theirs = words(made_idea, made_singer)
            shared = len(mine & theirs)
            if shared >= 2 and shared >= 0.6 * min(len(mine), len(theirs)):
                return True
        return False

    return [idea for idea in ideas if not told(idea)]
