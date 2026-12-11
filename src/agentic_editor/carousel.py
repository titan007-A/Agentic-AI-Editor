"""Story carousels: picture posts of 3 to 8 slides that tell one true story about a singer,
or about any subject with a Wikipedia article (a person, a ship, a battle, a disaster, an
ocean), the way pages like @songss post them (a photo, a headline in tall letters, "SWIPE"; then
the story a sentence a slide). For the owner's pages in languages they don't read, so
nothing in them may be wrong: every word on a slide is a source's, and every photo has the
singer's face in it.

The facts (make):
- The story is told from the singer's Wikipedia article in the page's language. The planning
  model only chooses its sentences; the slide is the sentence itself (asides in brackets
  left out), never words of the model's own: told to keep to the source's words it still
  wrote "debutta", "cantato" and "the bassist" of its own.
- A slide is kept only when its sentence is in the article word for word, is a whole
  sentence (a clause like "si presenta vestita da punk..." is widened to its sentence) and
  every name and number in it is also in a second source: the article in another language,
  or a page of a trusted site (TRUSTED) that is opened and read, the singer and the facts
  close together in its text. A web page that only has the right words in a search snippet
  doesn't count: a fan's text file and a paper on YouTube's songs did.
- The caption is the kept sentences and a question for the comments: the model's own
  caption said she came "second in the performers' category" where the article says she
  won it and came second overall.
- review.txt says, for the owner, each slide's meaning in Hinglish (the model's translation,
  marked as such), its source sentence and both sources.

The photos:
- The reference is the singer's face in pictures that are surely of them: the lead picture
  of their Wikipedia articles and Wikidata's picture, and Commons files with the whole name
  in their title, each with one face only.
- Pictures come from an image search (Bing's, no key); a site whose pictures are other
  pages' posts (Instagram, TikTok, Pinterest...) is left out. A picture is kept only when a
  face in it is the singer's (OpenCV's SFace on YuNet's faces, cosine 0.40 and up).
- A story of 1978 wants the singer of 1978, whose face matches today's weakly (0.28-0.38 for
  Anna Oxa at 17). So the young face is learnt from the search: pictures that say a year
  near the story's, with one main face that half-matches today's, and that agree with two
  or more others of them, are the singer then; a picture is then kept by today's face or by
  that one, and pictures of the story's time come first.
- A subject Wikidata calls neither a human nor a singer or band (a ship, a battle, an
  ocean) has no face to check a search's pictures by: its photos are its Wikipedia
  article's own and Commons files with its name, the story's year first. A band's go by
  its members' faces, as a singer's do. A person's are those too when big enough, as well as
  the search's (an image search can answer with someone else's pictures altogether).
- Stock libraries (Alamy, Getty...) are left out too: their previews carry watermarks. When
  three or more pictures are of the story's time, only those are used.

The slides (write, draw):
- Each page has its own look, the same on every post: fonts, colours, capitals, how marked
  words stand out, alignment (presets/carousels/<page>.yaml, Look).
- The cover is the picture with the headline over its bottom; a story slide is the picture
  above and the words on the page's colour below it, so the words never cross the face. A
  sentence too long for one slide goes on over the next ("…"), cut where a clause ends.

Ideas (ideas): for the singers that did best on a page, their news of the last two weeks
(Google News) and their Wikipedia articles, from which the model proposes stories. Which
singers those are, the page's own posts say (pagesingers.py)."""

import html
import json
import logging
import re
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import httpx
from PIL import Image, ImageDraw, ImageFont

from agentic_editor import logs, websearch
from agentic_editor.llm import LLMError

log = logging.getLogger(__name__)

W, H = 1080, 1350  # Instagram's portrait post
LANGS = {"it": "Italian", "es": "Spanish", "en": "English", "fr": "French", "pt": "Portuguese"}
SWIPE = {"it": "SCORRI", "es": "DESLIZA", "en": "SWIPE", "fr": "FAIS DÉFILER", "pt": "DESLIZE"}
ASK = {
    "it": "Conoscevi questa storia? Scrivilo nei commenti.",
    "es": "¿Conocías esta historia? Cuéntanos en los comentarios.",
    "en": "Did you know this story? Tell us in the comments.",
    "fr": "Tu connaissais cette histoire ? Dis-le en commentaire.",
    "pt": "Você conhecia essa história? Conte nos comentários.",
}
SAME = 0.40  # SFace cosine at which two faces are one person (OpenCV says 0.363)
YOUNG = 0.28  # a face that half-matches today's: maybe the singer decades younger
ERA_SAME = 0.45  # and to count as the young singer, this close to one taken as them
ONE_PHOTO = 0.88  # faces this alike are one photo (another site's copy, another crop)
NEAR_YEAR = 2  # a picture "of the story's time" says a year within this of it
# A sentence longer than this is too long for a carousel; up to it, a long one goes on
# over the next slides (pieces()).
MOST_WORDS = 70
MOST_SLIDES = 10  # a carousel's slides, the cover among them: people stop swiping
SKIP_SITES = (
    "instagram.",
    "tiktok.",
    "facebook.",
    "fbcdn.",
    "pinterest.",
    "pinimg.",
    "x.com",
    "twitter.",
    "threads.",
    "lookaside.",
    # Stock libraries: their previews carry their watermark across the picture.
    "alamy.",
    "gettyimages.",
    "istockphoto.",
    "shutterstock.",
    "dreamstime.",
    "depositphotos.",
    "123rf.",
    "stock.adobe.",
    "agefotostock.",
    "bridgemanimages.",
    "mondadoriportfolio.",
    "fotoarena.",
    "photo12.",
)
# Sites whose word counts as a second source: newspapers, broadcasters, music magazines and
# reference sites with an editor.
TRUSTED = (
    "rai.it",
    "rainews.it",
    "raiplay.it",
    "repubblica.it",
    "corriere.it",
    "lastampa.it",
    "ilsole24ore.com",
    "ansa.it",
    "ilfattoquotidiano.it",
    "ilmessaggero.it",
    "ilgiornale.it",
    "fanpage.it",
    "today.it",
    "sorrisi.com",
    "rockol.it",
    "allmusicitalia.it",
    "rollingstone.it",
    "billboard.it",
    "hitparadeitalia.it",
    "vanityfair.it",
    "radiodeejay.it",
    "rtl.it",
    "elpais.com",
    "elmundo.es",
    "abc.es",
    "lavanguardia.com",
    "rtve.es",
    "20minutos.es",
    "eluniversal.com.mx",
    "milenio.com",
    "infobae.com",
    "clarin.com",
    "lanacion.com.ar",
    "eltiempo.com",
    "rollingstone.com",
    "billboard.com",
    "allmusic.com",
    "discogs.com",
    "bbc.co.uk",
    "bbc.com",
    "theguardian.com",
    "nytimes.com",
    "songfacts.com",
    "grammy.com",
    "treccani.it",
    "britannica.com",
    "musicbrainz.org",
    "people.com",
    "variety.com",
    # beyond music: news agencies, history, science, the sea, the armed forces
    "reuters.com",
    "apnews.com",
    "ilpost.it",
    "focus.it",
    "nationalgeographic.com",
    "nationalgeographic.it",
    "nationalgeographic.com.es",
    "muyinteresante.es",
    "history.com",
    "smithsonianmag.com",
    "si.edu",
    "nasa.gov",
    "noaa.gov",
    "nps.gov",
    "loc.gov",
    "archives.gov",
    "history.navy.mil",
    "army.mil",
    "defense.gov",
    "iwm.org.uk",
    "livescience.com",
    "scientificamerican.com",
    "newscientist.com",
)
YUNET = "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx"
SFACE = "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx"
WIKI_UA = "agentic-editor/0.1 (story carousels; local research tool)"
WIKI_WAIT = 60.0  # the longest Wikimedia's "try again in N seconds" is waited
UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
}


class CarouselError(RuntimeError):
    pass


# ---------------------------------------------------------------- text checks


def norm(text: str) -> str:
    """Letters and digits only, lower case, without accents: how words are compared."""
    plain = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^\w]+", " ", plain.lower()).split())


def names_numbers(text: str) -> set[str]:
    """The names (words with a capital, not the sentence's first) and numbers of a text."""
    first = text.split()[0] if text.split() else ""
    return {norm(t) for t in re.findall(r"[A-ZÀ-Ý][\wÀ-ÿ'’]+|\d{2,}", text) if t != first}


# Words ending in a full stop that don't end a sentence ("Mr. Volare").
SHORT_FOR = {"mr", "mrs", "ms", "dr", "st", "jr", "sr", "sig", "dott", "prof", "ing", "sen", "on"}


# A sentence that points back ("In seguito a questo matrimonio": Borg's third, told the
# sentence before, not hers) is wrong alone: it comes with the sentence before it. ("The
# same year" only leaves the year unsaid, and stays a slide of its own.)
POINTS_BACK = re.compile(
    r"^(?:\W*[\w']+\W+){0,4}?(?:quest[oaie]|quest'|tale|tali|this|these|those"
    r"|such|est[oae]s?|dich[oa]s?|cet|cette|ces)\b",
    re.IGNORECASE,
)


def before(source: str, sentence: str) -> str:
    """The source's sentence before this one, when this one points back; else ""."""
    if not POINTS_BACK.match(sentence):
        return ""
    told = sentences(source)
    n = next((i for i, s in enumerate(told) if s == sentence), 0)
    return told[n - 1] if n > 0 else ""


# Wikipedia's plain text keeps its section headings as lines ("== Vita privata =="): never a
# sentence, nor the one a sentence opening its section points back to.
HEADING = re.compile(r"^[ \t]*=+[^\n]*=+[ \t]*$", re.MULTILINE)


def sentences(source: str) -> list[str]:
    out = []
    for piece in re.split(r"(?<=[.!?])[ \t]+|\n+", HEADING.sub("", source)):
        piece = piece.strip()
        if not piece:
            continue
        if out and out[-1].endswith(".") and out[-1][:-1].rsplit(" ", 1)[-1].lower() in SHORT_FOR:
            out[-1] += " " + piece
        else:
            out.append(piece)
    return out


def source_sentence(source: str, quote: str, share: float = 0.6, least: int = 4) -> str:
    """The source's own sentence a quote of the model's is: the model quotes clauses of a
    sentence whose subject came before ("brano scritto per lei ..."), capitalises them, or
    words them a little its own way ("ha vinto" for "vince"). The sentence with most of the
    quote's words (`share` of them, `least` at the least; words of three letters or more,
    and numbers), so a slide is always a whole sentence of the source and never a piece;
    empty when no sentence has them."""
    words = lambda text: {w for w in norm(text).split() if len(w) > 2 or w.isdigit()}  # noqa: E731
    wanted = words(quote)
    if not wanted:
        return ""
    found = max(sentences(source), key=lambda s: len(wanted & words(s)), default="")
    shared = len(wanted & words(found))
    return found if shared >= least and shared >= share * len(wanted) else ""


def slide_text(sentence: str) -> str:
    """A source sentence as a slide: asides in brackets out, a capital and a full stop.
    Never cut at a comma ("Il 45 giri con lato A ..., tratto dall'album Oxanna" lost the
    "reached number one" that made it a sentence)."""
    text = re.sub(r"\s*\([^)]*\)", "", sentence).strip().rstrip(",;:")
    text = text[:1].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else text + "."


def says_it(text: str, singer: str, tokens: list[str], window: int = 600) -> bool:
    """Whether a page has the singer's name and every token close together (within
    `window` letters of one place), not scattered over a long page."""
    plain = norm(text)
    key = norm(singer).split()[-1]
    for found in re.finditer(re.escape(key), plain):
        part = plain[max(0, found.start() - window) : found.end() + window]
        if all(t in part for t in tokens):
            return True
    return False


def trusted(url: str) -> bool:
    site = urlparse(url).netloc.lower()
    return "wikipedia" not in site and any(site == t or site.endswith("." + t) for t in TRUSTED)


@dataclass
class Slide:
    text: str
    quote: str  # the source's sentence it is
    kept: bool = False
    why: str = ""  # why it was left out
    also: str = ""  # where else it is said
    meaning: str = ""  # in Hinglish, for the owner (the model's translation)
    quote_meaning: str = ""
    needs: str = ""  # the source sentence before it, which it points back to
    needs_only: bool = False  # not chosen: only there for the one pointing back to it


def check(slide: Slide, first: str, second: str, singer: str, confirm: Callable) -> Slide:
    """Keep or leave out a slide (see the module's doc); `confirm(singer, tokens, text)`
    finds a trusted page that says what the second article doesn't."""
    if slide.quote[:1].islower():
        slide.why = "a piece of a sentence, not a whole one"
    elif len(norm(slide.quote)) < 25 or norm(slide.quote)[:80] not in norm(first):
        slide.why = "its sentence isn't in the source"
    elif len(slide.text.split()) > MOST_WORDS:
        slide.why = "too long for a slide"
    else:
        missing = sorted(n for n in names_numbers(slide.text) if n not in norm(second))
        if not missing:
            slide.also = "Wikipedia in another language"
        else:
            slide.also = confirm(singer, missing, slide.text) or ""
            if not slide.also:
                slide.why = "no second source for: " + ", ".join(missing)
    slide.kept = not slide.why
    return slide


# ---------------------------------------------------------------- sources


class Web:
    """The web as the carousel reads it; tests give their own."""

    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        pause: float = 1.0,
        serper_key: str = "",
    ):
        self.http = httpx.Client(timeout=40, headers=UA, follow_redirects=True, transport=transport)
        self.pause = pause
        self.serper_key = serper_key

    def wiki(self, url: str, **params) -> dict:
        """A Wikimedia API answer, slowly: it turns quick askers away with an empty page,
        and its search (a few searches in a row are enough) with "429" and how many
        seconds to wait, which are waited: asked again sooner, a singer with an article
        came back as one without."""
        told = 0.0
        for wait in (self.pause, self.pause * 4, self.pause * 10, self.pause * 10):
            time.sleep(max(wait, told))
            try:
                # Wikimedia turns a browser's name from a script away: it asks scripts to
                # say what they are (its User-Agent policy). Bing wants a browser's.
                r = self.http.get(url, params=params, headers={"User-Agent": WIKI_UA})
            except httpx.HTTPError:
                continue
            if r.status_code == 200 and r.content.strip():
                return r.json()
            after = r.headers.get("retry-after", "") if r.status_code == 429 else ""
            # With no pause (a test's web) nothing is waited for.
            told = min(float(after), WIKI_WAIT) if after.isdigit() and self.pause else 0.0
        return {}

    def article(self, name: str, lang: str, title: str | None = None) -> dict:
        """A Wikipedia article: its text, title, address, lead picture, other languages."""
        api = f"https://{lang}.wikipedia.org/w/api.php"
        if title is None:
            found = self.wiki(
                api, action="query", list="search", srsearch=name, srlimit=1, format="json"
            )
            hits = found.get("query", {}).get("search", [])
            if not hits:
                return {}
            title = hits[0]["title"]
        got = self.wiki(
            api,
            action="query",
            titles=title,
            redirects=1,
            format="json",
            prop="extracts|pageimages|langlinks|pageprops",
            explaintext=1,
            piprop="original",
            lllimit=50,
        )
        page = next(iter(got.get("query", {}).get("pages", {}).values()), {})
        if not page.get("extract"):
            return {}
        title = page.get("title", title)
        return {
            "title": title,
            # Invisible joiners after a full stop made the slide add a second one.
            "text": re.sub("[\u200b-\u200d\u2060\ufeff]", "", page["extract"]),
            "url": f"https://{lang}.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}",
            "image": (page.get("original") or {}).get("source"),
            "links": {link["lang"]: link["*"] for link in page.get("langlinks", [])},
            "qid": (page.get("pageprops") or {}).get("wikibase_item"),
            # A page that lists what a name may mean ("Mina"): about no one.
            "ambiguous": "disambiguation" in (page.get("pageprops") or {}),
        }

    def alike(self, title: str, lang: str, count: int = 25) -> list[dict]:
        """The articles Wikipedia's search finds most like this one (its "morelike:"), the
        most alike first: each one's title and Wikidata item. Albums and songs are among
        them (see musicians); pages that list a name's meanings are not."""
        got = self.wiki(
            f"https://{lang}.wikipedia.org/w/api.php",
            action="query",
            generator="search",
            gsrsearch=f"morelike:{title}",
            gsrnamespace=0,
            gsrlimit=count,
            prop="pageprops",
            format="json",
        )
        pages = sorted(
            (got.get("query", {}).get("pages", {}) or {}).values(),
            key=lambda page: page.get("index", 0),
        )
        return [
            {"title": page["title"], "qid": (page.get("pageprops") or {}).get("wikibase_item")}
            for page in pages
            if "disambiguation" not in (page.get("pageprops") or {})
        ]

    def musicians(self, qids: list[str]) -> set[str] | None:
        """Which of these Wikidata items are a singer, a musician or a band: its occupation
        or what it is says so, in any language. None when Wikidata didn't answer."""
        ids = [q for q in dict.fromkeys(qids) if re.fullmatch(r"Q\d+", q or "")]
        if not ids:
            return set()
        query = (
            "SELECT DISTINCT ?item WHERE { VALUES ?item { "
            + " ".join(f"wd:{q}" for q in ids)
            + " } { ?item wdt:P106/wdt:P279* wd:Q639669 } UNION { ?item wdt:P106 wd:Q177220 } "
            "UNION { ?item wdt:P31/wdt:P279* wd:Q2088357 } }"
        )
        got = self.wiki("https://query.wikidata.org/sparql", query=query, format="json")
        if "results" not in got:
            return None
        return {
            row["item"]["value"].rsplit("/", 1)[-1]
            for row in got["results"].get("bindings", [])
            if row.get("item", {}).get("value")
        }

    def is_person(self, qid: str | None) -> bool:
        """Whether Wikidata says the subject is a human (P31 = Q5): a person's photos are
        chosen by their face, a ship's, a battle's or an ocean's are the article's own.
        Without an answer, a person."""
        if not qid:
            return True
        got = self.wiki(
            "https://www.wikidata.org/w/api.php",
            action="wbgetclaims",
            entity=qid,
            property="P31",
            format="json",
        )
        claims = got.get("claims", {}).get("P31")
        if not claims:
            return True
        return any(
            ((c.get("mainsnak", {}).get("datavalue") or {}).get("value") or {}).get("id") == "Q5"
            for c in claims
        )

    def by_face(self, qid: str | None) -> bool:
        """Whether the subject's photos are chosen by a face: a person's, and a singer's or
        a band's (musicians) as before any subject could have a carousel. A band isn't a
        human to Wikidata, but its name alone finds other things' pictures ("Pooh": Winnie
        the Pooh; "Queen": Queen Elizabeth). Without an answer, by a face."""
        if self.is_person(qid):
            return True
        known = self.musicians([qid])
        return known is None or qid in known

    def article_pictures(self, title: str, lang: str) -> list[str]:
        """The pictures in a Wikipedia article (no drawings: SVGs, flags, icons, maps)."""
        got = self.wiki(
            f"https://{lang}.wikipedia.org/w/api.php",
            action="query",
            titles=title,
            generator="images",
            gimlimit=40,
            prop="imageinfo",
            iiprop="url",
            iiurlwidth=1200,
            format="json",
        )
        urls = []
        for page in (got.get("query", {}).get("pages", {}) or {}).values():
            name = page.get("title", "").lower()
            if not re.search(r"\.(jpe?g|png|tiff?)$", name) or re.search(
                r"flag|logo|icon|map|coat_of_arms|stemma|bandiera|mappa|symbol",
                name.replace(" ", "_"),
            ):
                continue
            info = (page.get("imageinfo") or [{}])[0]
            urls.append(info.get("thumburl") or info.get("url"))
        return [u for u in urls if u]

    def portraits(self, name: str, qid: str | None) -> list[str]:
        """Pictures surely of the singer: Wikidata's (P18), and Commons files with the
        whole name in their title."""
        urls = []
        if qid:
            got = self.wiki(
                "https://www.wikidata.org/w/api.php",
                action="wbgetclaims",
                entity=qid,
                property="P18",
                format="json",
            )
            for claim in got.get("claims", {}).get("P18", []):
                file = claim["mainsnak"]["datavalue"]["value"]
                urls.append(
                    f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(file)}?width=1200"
                )
        got = self.wiki(
            "https://commons.wikimedia.org/w/api.php",
            action="query",
            generator="search",
            gsrsearch=f'filetype:bitmap "{name}"',
            gsrnamespace=6,
            gsrlimit=15,
            prop="imageinfo",
            iiprop="url",
            iiurlwidth=1200,
            format="json",
        )
        for page in (got.get("query", {}).get("pages", {}) or {}).values():
            if norm(name) in norm(page["title"]):
                urls.append((page.get("imageinfo") or [{}])[0].get("thumburl"))
        return [u for u in urls if u]

    def images(self, query: str, count: int = 35) -> list[dict]:
        """An image search: each picture's address, its page and its title. Google's
        through serper.dev when there is a key, and Bing's (no key) always, together: Bing
        by December 2026 answered a script's "Loredana Bertè" with slides about classical
        music, or nothing. A picture of someone else is left out later, by its face."""
        found = []
        if self.serper_key:
            failed = "no answer"
            try:
                r = self.http.post(
                    "https://google.serper.dev/images",
                    json={"q": query, "num": 40},
                    headers={"X-API-KEY": self.serper_key},
                )
                failed = f"HTTP {r.status_code}"
                if r.status_code == 200:
                    found += [
                        {
                            "url": i.get("imageUrl", ""),
                            "page": i.get("link", ""),
                            "title": i.get("title", ""),
                        }
                        for i in r.json().get("images", [])
                    ]
                    failed = ""
            except httpx.HTTPError as exc:
                failed = type(exc).__name__  # a timeout, no connection
            except (ValueError, AttributeError):
                failed += ", not serper's JSON"
            if failed:
                # A wrong or used-up key (401, 403, 429) shows in the server's log; the key
                # itself never does.
                log.warning("serper.dev's image search failed (%s): Bing's only", failed)
        try:
            r = self.http.get(
                "https://www.bing.com/images/async",
                params={"q": query, "first": 0, "count": count, "mmasync": 1},
            )
            for raw in re.findall(r'\bm="(\{[^"]+\})"', r.text):
                try:
                    item = json.loads(html.unescape(raw))
                except ValueError:
                    continue
                found.append(
                    {
                        "url": item.get("murl", ""),
                        "page": item.get("purl", ""),
                        "title": item.get("t", ""),
                    }
                )
        except httpx.HTTPError:
            pass
        seen, out = set(), []
        for f in found:
            sites = urlparse(f["page"]).netloc + urlparse(f["url"]).netloc
            if f["url"] and f["url"] not in seen and not any(s in sites for s in SKIP_SITES):
                seen.add(f["url"])
                out.append(f)
        return out

    def picture(self, url: str, smallest: int = 500):
        """A picture as OpenCV's BGR array; None for one that can't be had, or whose short
        side is under `smallest` (a slide wants 500 at least; a face to know the singer by
        can be smaller). Wikimedia answers pictures asked for quickly with "429, slow down":
        those are asked again after a wait."""
        import cv2
        import numpy as np

        site = urlparse(url).netloc
        wikimedia = "wikimedia.org" in site or "wikipedia.org" in site
        r = None
        for wait in (0, 3 * self.pause, 8 * self.pause) if wikimedia else (0,):
            time.sleep(wait)
            try:
                r = self.http.get(
                    url, timeout=25, headers={"User-Agent": WIKI_UA} if wikimedia else None
                )
            except httpx.HTTPError:
                return None
            if r.status_code != 429:
                break
        if r is None or r.status_code != 200 or len(r.content) < 8000:
            return None
        img = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
        if img is None or min(img.shape[:2]) < smallest:
            return None
        return img

    def pages(self, query: str) -> list[str]:
        """Pages a web search finds: Google's through serper.dev when there is a key, then
        the editor's engines (websearch.py). Not Bing's own result page: to a script it
        answers any search with the same pages about "Anna" (a film, a university)."""
        links = []
        if self.serper_key:
            try:
                r = self.http.post(
                    "https://google.serper.dev/search",
                    json={"q": query, "num": 10},
                    headers={"X-API-KEY": self.serper_key},
                )
                links += [h.get("link", "") for h in r.json().get("organic", [])]
            except (httpx.HTTPError, ValueError):
                pass
        try:
            links += [hit.get("href", "") for hit in websearch.search(query, 10)]
        except Exception as exc:  # the engines: whatever goes wrong is theirs
            log.info("couldn't search for a second source: %s", exc)
        return list(dict.fromkeys(link for link in links if link))

    def page_text(self, url: str) -> str:
        try:
            r = self.http.get(url, timeout=25)
        except httpx.HTTPError:
            return ""
        if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
            return ""
        body = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", r.text)
        return html.unescape(re.sub(r"<[^>]+>", " ", body))

    def confirm(self, singer: str, tokens: list[str], text: str) -> str:
        """A trusted site's page that says it too, opened and read: its address, or ''."""
        longest = sorted(
            {
                norm(w)
                for w in re.findall(r"[\wÀ-ÿ]+", text)
                if len(w) >= 5 and norm(w) not in norm(singer) and norm(w) not in tokens
            },
            key=len,
            reverse=True,
        )[:3]
        # The facts alone first, then with the sentence's longest words: a search of many
        # words finds nothing on the smaller engines.
        seen = set()
        for query in (
            f'"{singer}" ' + " ".join(tokens),
            f'"{singer}" ' + " ".join(tokens + longest),
        ):
            for link in self.pages(query):
                if link in seen or not trusted(link):
                    continue
                seen.add(link)
                if says_it(self.page_text(link), singer, tokens):
                    return link
        return ""

    def news(self, name: str, lang: str) -> list[dict]:
        """The singer's news of the last two weeks, from Google News."""
        where = {
            "it": ("it", "IT", "IT:it"),
            "es": ("es-419", "MX", "MX:es-419"),
            "fr": ("fr", "FR", "FR:fr"),
            "pt": ("pt-BR", "BR", "BR:pt-419"),
        }
        hl, gl, ceid = where.get(lang, ("en", "US", "US:en"))
        try:
            r = self.http.get(
                "https://news.google.com/rss/search",
                params={"q": f'"{name}" when:14d', "hl": hl, "gl": gl, "ceid": ceid},
            )
            root = ET.fromstring(r.content)
        except (httpx.HTTPError, ET.ParseError):
            return []
        items = []
        for item in root.iter("item"):
            said = re.sub("<[^>]+>", " ", html.unescape(item.findtext("description") or ""))
            items.append(
                {
                    "title": item.findtext("title") or "",
                    "date": item.findtext("pubDate") or "",
                    "text": " ".join(said.split()),
                    "link": item.findtext("link") or "",
                }
            )
        return items[:8]


# ---------------------------------------------------------------- faces


class Faces:
    """OpenCV's YuNet (finds faces) and SFace (one person or not), downloaded once."""

    def __init__(self, models_dir: Path):
        import cv2

        folder = models_dir / "opencv"
        paths = {}
        for name, url in (("yunet", YUNET), ("sface", SFACE)):
            path = folder / f"{name}.onnx"
            if not path.exists():
                with logs.download_progress(f"the {name} face model", folder):
                    partial = path.with_suffix(".part")
                    urllib.request.urlretrieve(url, partial)
                    partial.replace(path)
            paths[name] = str(path)
        self.detector = cv2.FaceDetectorYN.create(paths["yunet"], "", (320, 320), 0.8)
        self.recogniser = cv2.FaceRecognizerSF.create(paths["sface"], "")
        self.cosine = cv2.FaceRecognizerSF_FR_COSINE

    def find(self, img) -> list[tuple]:
        """Each face in a picture: (box row: x, y, w, h, landmarks, score; its feature)."""
        h, w = img.shape[:2]
        self.detector.setInputSize((w, h))
        _, found = self.detector.detect(img)
        faces = []
        for row in found if found is not None else []:
            faces.append((row, self.recogniser.feature(self.recogniser.alignCrop(img, row))))
        return faces

    def match(self, a, b) -> float:
        return float(self.recogniser.match(a, b, self.cosine))


def of_year(cand: dict, year: int | None) -> bool:
    """Whether a picture says it is from the story's time: a year within NEAR_YEAR of it in
    its title, its page's address or its own."""
    if not year:
        return False
    said = " ".join((cand.get("title", ""), cand.get("page", ""), cand.get("url", "")))
    found = re.findall(r"(?<!\d)(1[0-9]\d\d|20[0-3]\d)(?!\d|px)", said)
    return any(abs(int(y) - year) <= NEAR_YEAR for y in found)


def best(found: list[tuple], refs: list, match: Callable) -> tuple[float, object, object]:
    """The face of `found` most like any of `refs`: (score, its box, its feature)."""
    top, box, feat = 0.0, None, None
    for row, f in found:
        score = max((match(f, r) for r in refs), default=0.0)
        if score > top:
            top, box, feat = score, row, f
    return top, box, feat


def choose(
    pool: list[dict], refs: list, match: Callable, year: int | None, want: int
) -> list[dict]:
    """The pictures with the singer's face, the story's time first (see the module's doc).
    Each of `pool` has "found" (its faces), "title", "page", "url"; those kept get "face"
    (the box to crop around), "score" and "era"."""
    for c in pool:
        c["era"] = of_year(c, year)
    cands = []
    for i, c in enumerate(pool):
        score, _, feat = best(c["found"], refs, match)
        sizes = sorted((row[2] * row[3] for row, _ in c["found"]), reverse=True)
        alone = len(sizes) == 1 or sizes[0] > 3 * sizes[1]
        if c["era"] and alone and score >= YOUNG:
            cands.append((i, feat))
    young = [
        (i, f) for i, f in cands if sum(match(f, g) >= ERA_SAME for j, g in cands if j != i) >= 2
    ]
    kept = []
    for n, c in enumerate(pool):
        now, box, feat = best(c["found"], refs, match)
        others = [f for i, f in young if i != n]  # never a picture against its own face
        then, box2, feat2 = (
            best(c["found"], others, match) if len(others) >= 2 else (0.0, None, None)
        )
        if now >= SAME or then >= ERA_SAME:
            c.update(face=box if now >= then else box2, score=max(now, then), now=now, then=then)
            c["feat"] = feat if now >= then else feat2
            # A page that says the year may show today's face ("from 1978 to today").
            c["era"] = c["era"] and (not young or then > now + 0.15)
            kept.append(c)
    if sum(c["era"] for c in kept) >= 3:  # enough of the story's time: only those
        kept = [c for c in kept if c["era"]]
    kept.sort(key=lambda c: (c["era"], c["score"] > 0.5, c.get("pixels", 0)), reverse=True)
    # Every photo a different one: the same photo comes from many sites, cropped or not.
    chosen = []
    for c in kept:
        if all(match(c["feat"], d["feat"]) < ONE_PHOTO for d in chosen):
            chosen.append(c)
    return chosen[:want]


# ---------------------------------------------------------------- drawing


def fonts_dir() -> Path:
    from agentic_editor.settings import get_settings

    return get_settings().fonts_dir


@dataclass
class Look:
    """How one page's carousels look, the same on every post: presets/carousels/<page>.yaml
    (any of these keys; default.yaml for a page without its own file)."""

    font: str = "Montserrat-ExtraBold.ttf"  # a slide's words (a file in fonts/)
    cover_font: str = "Anton-Regular.ttf"  # the cover's headline
    upper: bool = False  # the slides' words in capitals
    cover_upper: bool = True  # the cover's headline in capitals
    text: str = "#FFFFFF"
    accent: str = "#C86EEB"  # the cover's marked words, a slide's years and numbers
    mark: str = "colour"  # how marked words stand out: colour | box (a block of accent)
    align: str = "center"  # center | left
    panel: str = "#0B0B10"  # the colour under the words
    size: int = 62  # a slide's letters at their largest
    cover_size: int = 124
    words: int = 26  # most words on one slide: a longer sentence goes on over the next
    lang: str = ""  # the language the page writes in (it, es, en...), when its file says


def look_for(page: str, directory: Path | None = None) -> Look:
    """The page's look from its file (default.yaml when it has none; Look() without both)."""
    import yaml

    if directory is None:
        from agentic_editor.settings import get_settings

        directory = get_settings().presets_dir / "carousels"
    for name in (page.lower().lstrip("@"), "default"):
        path = directory / f"{name}.yaml"
        if path.exists():
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            return Look(**{k: v for k, v in data.items() if k in Look.__dataclass_fields__})
    return Look()


def pieces(text: str, most: int) -> list[str]:
    """A sentence in runs of at most `most` words, one per slide, cut where a clause ends
    (after a comma, colon or semicolon) nearest an even share; every word is kept, a cut
    run ends with "…" and the next begins with one."""
    words = text.split()
    n = -(-len(words) // most)
    if n <= 1:
        return [text]
    ends = [i + 1 for i, w in enumerate(words[:-1]) if w[-1] in ",;:"]
    cuts, start = [], 0
    for k in range(1, n):
        target = start + round((len(words) - start) / (n - k + 1))
        near = [e for e in ends if start < e <= start + most and len(words) - e <= most * (n - k)]
        cut = min(near, key=lambda e: abs(e - target)) if near else target
        if abs(cut - target) > most // 3:
            cut = target
        cuts.append(cut)
        start = cut
    runs = [words[a:b] for a, b in zip([0, *cuts], [*cuts, len(words)], strict=True)]
    out = []
    for i, run in enumerate(runs):
        piece = " ".join(run)
        if i < len(runs) - 1:
            piece = piece.rstrip(",;:") + "…"
        if i:
            piece = "…" + piece
        out.append(piece)
    return out


def rgb(colour: str) -> tuple[int, int, int]:
    colour = colour.lstrip("#")
    return tuple(int(colour[i : i + 2], 16) for i in (0, 2, 4))


def wrap(text: str, font, width: float) -> list[str]:
    """Words in lines no wider than `width` (a single longer word gets a line of its own)."""
    lines: list[str] = []
    for word in text.split():
        if lines and font.getlength(lines[-1] + " " + word) <= width:
            lines[-1] += " " + word
        else:
            lines.append(word)
    return lines


SMALLEST = 44  # the smallest letters a slide's words get, on a 1080-wide slide


def fit(text: str, path: Path, size: int, room: float, width: float = W - 160):
    """The biggest letters, from `size` down to SMALLEST, at which the words fit in
    `room` pixels of height. (font, lines, size)."""
    while True:
        font = ImageFont.truetype(str(path), size)
        lines = wrap(text, font, width)
        fits = all(font.getlength(li) <= width for li in lines)
        if size <= SMALLEST or (fits and int(size * 1.12) * len(lines) <= room):
            return font, lines, size
        size -= 2


def place(img, face, width: int, height: int, top_room: int, bottom_room: int):
    """The picture cut to width×height, filling it, the face (x, y, w, h) clear of the
    `top_room` and `bottom_room` pixels the words and names take: centred in what is left,
    and when it is bigger than that, its top a little under top_room."""
    picture = Image.fromarray(img[:, :, ::-1].copy())  # OpenCV's BGR to RGB
    w, h = picture.size
    scale = max(width / w, height / h)
    nw, nh = int(w * scale) + 1, int(h * scale) + 1
    picture = picture.resize((nw, nh), Image.LANCZOS)
    if face is None:
        cx, y0 = nw / 2, nh * 0.12
    else:
        fx, fy, fw, fh = (v * scale for v in face[:4])
        cx = fx + fw / 2
        free = height - top_room - bottom_room
        # the face and a little hair above it, in the free band
        want = fh * 1.25
        y0 = fy - fh * 0.25 - top_room - max(0.0, (free - want) * 0.4)
    x = int(min(max(cx - width / 2, 0), nw - width))
    y = int(min(max(y0, 0), nh - height))
    return picture.crop((x, y, x + width, y + height))


def lines_of(d, lines, font, size, colour, accent, marks, mark, align, y, panel):
    """Draws words line by line from y: marked ones (and, on slides, numbers) in accent,
    or on a block of it. Returns the y under the last line."""
    step = int(size * 1.12)
    for line in lines:
        width = d.textlength(line, font=font)
        x = 80 if align == "left" else (W - width) / 2
        for word in line.split():
            marked = any(c.isdigit() for c in word) if marks is None else norm(word) in marks
            if marked and mark == "box":
                pad = size * 0.14
                x += pad * 0.6  # room for the block, clear of the word before
                # around the letters as they are drawn (fonts differ in where they sit)
                left, high, right, low = d.textbbox((x, y), word, font=font)
                d.rounded_rectangle(
                    (left - pad, high - pad * 0.7, right + pad, low + pad * 0.7),
                    radius=int(size * 0.12),
                    fill=accent,
                )
                d.text((x, y), word, font=font, fill=panel)
                x += pad * 0.6
            else:
                d.text((x, y), word, font=font, fill=accent if marked else colour)
            x += d.textlength(word + " ", font=font)
        y += step
    return y


def draw(
    img,
    face,
    text: str,
    mark: str,
    cover: bool,
    handle: str,
    lang: str,
    fonts: Path | None = None,
    look: Look | None = None,
    number: str = "",
) -> Image.Image:
    """One slide in the page's look. The cover: the picture filling it, the headline over
    its bottom (marked words in accent), the swipe word. A story slide: the picture above,
    the words on the page's colour below it, so they never cross the face; the page's name
    and the slide's number at the foot."""
    fonts = fonts or fonts_dir()
    look = look or Look()
    panel, colour, accent = rgb(look.panel), rgb(look.text), rgb(look.accent)
    canvas = Image.new("RGB", (W, H), panel)
    d = ImageDraw.Draw(canvas)
    foot = 120  # the page's name and the slide's number
    if cover:
        headline = text.upper() if look.cover_upper else text
        font, lines, size = fit(headline, fonts / look.cover_font, look.cover_size, H * 0.34)
        block = int(size * 1.12) * len(lines)
        top = H - foot - 30 - block
        if img is not None:
            canvas.paste(place(img, face, W, H, 90, H - top + 40), (0, 0))
        shade = Image.new("L", (1, H))
        for yy in range(H):
            t = (yy - (top - H * 0.16)) / (H * 0.2)
            shade.putpixel((0, yy), int(255 * max(0.0, min(1.0, t)) ** 1.4))
        canvas = Image.composite(Image.new("RGB", (W, H), panel), canvas, shade.resize((W, H)))
        d = ImageDraw.Draw(canvas)
        marks = set(norm(mark).split())
        lines_of(d, lines, font, size, colour, accent, marks, look.mark, look.align, top, panel)
        said = SWIPE.get(lang, "SWIPE")
        small = ImageFont.truetype(str(fonts / "Montserrat-ExtraBold.ttf"), 32)
        sw = d.textlength(said, font=small)
        d.text((W - 80 - 46 - sw, H - foot + 38), said, font=small, fill=accent)
        ax, ay = W - 80 - 30, H - foot + 58
        d.line((ax, ay, ax + 30, ay), fill=accent, width=5)
        d.polygon([(ax + 32, ay), (ax + 18, ay - 11), (ax + 18, ay + 11)], fill=accent)
    else:
        words = text.upper() if look.upper else text
        font, lines, size = fit(words, fonts / look.font, look.size, H * 0.40)
        block = int(size * 1.12) * len(lines)
        top = H - foot - block
        photo_h = top - 40
        if img is not None:
            canvas.paste(place(img, face, W, photo_h + 140, 0, 200), (0, 0))
            fade = Image.new("L", (1, H))
            for yy in range(H):
                t = (yy - (photo_h - 160)) / 300
                fade.putpixel((0, yy), int(255 * max(0.0, min(1.0, t)) ** 1.2))
            canvas = Image.composite(Image.new("RGB", (W, H), panel), canvas, fade.resize((W, H)))
            d = ImageDraw.Draw(canvas)
        lines_of(d, lines, font, size, colour, accent, None, look.mark, look.align, top, panel)
    small = ImageFont.truetype(str(fonts / "Montserrat-Bold.ttf"), 28)
    dim = tuple(int(c * 0.6 + p * 0.4) for c, p in zip(colour, panel, strict=True))
    d.text((80, H - foot + 42), "@" + handle.lstrip("@").lower()[:28], font=small, fill=dim)
    if number and not cover:
        d.text(
            (W - 80 - d.textlength(number, font=small), H - foot + 42), number, font=small, fill=dim
        )
    return canvas


# ---------------------------------------------------------------- the carousel


@dataclass
class Carousel:
    singer: str
    idea: str
    lang: str
    cover: str = ""
    highlight: str = ""
    cover_why: str = ""  # why the cover doesn't hold, '' when it does
    cover_meaning: str = ""
    year: int | None = None
    slides: list[Slide] = field(default_factory=list)
    caption: str = ""
    sources: list[str] = field(default_factory=list)
    photos: list[dict] = field(default_factory=list)

    @property
    def kept(self) -> list[Slide]:
        return [s for s in self.slides if s.kept]


STORY = (
    "You make a story carousel for an Instagram page: picture slides that tell one true "
    "story about {singer}: {idea}. Write in {language}.\nFrom the SOURCE below give: cover "
    "(a headline under 14 words that the source makes true, in {language}), highlight (1-3 "
    "words of the cover to colour), year (the year the story happens), slides (5 to 7 "
    "sentences of the source that, read in order, tell this story and what the cover "
    "promises, not everything about {singer}; prefer sentences under 30 words; each 'quote' "
    "copied word for word from the source, one whole sentence), and photo_queries (3 short image "
    "searches for pictures of {singer} at the time of this story: name, year, event).\n\n"
    "SOURCE:\n{source}"
)
GLOSS = (
    "Translate each numbered line into simple Hinglish (Hindi in Latin letters, English for "
    "names and common terms), exactly, adding nothing and leaving nothing out. Give one line "
    "for each, in order.\n\n{lines}"
)


def about(source: str, idea: str, singer: str, most: int = 10000) -> str:
    """The part of an article a story is in, for the model to read: its opening paragraph
    and the paragraphs with most of the idea's words and years, in the article's order, up
    to `most` letters. A long article tells the 1980s far below its first 10,000 letters:
    asked for the rumour that kept Mia Martini off the stage, the model was shown only her
    early years and told her whole career."""
    if len(source) <= most:
        return source
    paragraphs = [p for p in source.split("\n") if p.strip()]
    wanted = {w for w in norm(idea).split() if len(w) > 3 or w.isdigit()}
    wanted -= set(norm(singer).split())
    scores = [len(wanted & set(norm(p).split())) for p in paragraphs]
    chosen, size = {0}, len(paragraphs[0])
    for i in sorted(range(1, len(paragraphs)), key=lambda i: (-scores[i], i)):
        if scores[i] and size + len(paragraphs[i]) <= most:
            chosen.add(i)
            size += len(paragraphs[i])
    return "\n".join(paragraphs[i] for i in sorted(chosen))[:most]


def plan(llm, singer: str, idea: str, lang: str, source: str) -> dict:
    schema = {
        "type": "object",
        "properties": {
            "cover": {"type": "string"},
            "highlight": {"type": "string"},
            "year": {"type": "integer"},
            "slides": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"quote": {"type": "string"}},
                    "required": ["quote"],
                },
            },
            "photo_queries": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["cover", "highlight", "year", "slides", "photo_queries"],
    }
    prompt = STORY.format(
        singer=singer,
        idea=idea,
        language=LANGS.get(lang, lang),
        source=about(source, idea, singer),
    )
    return llm.chat_json([{"role": "user", "content": prompt}], schema, temperature=0.3)


def gloss(llm, lines: list[str]) -> list[str]:
    if not lines:
        return []
    schema = {
        "type": "object",
        "properties": {"lines": {"type": "array", "items": {"type": "string"}}},
        "required": ["lines"],
    }
    told = "\n".join(f"{n}. {line}" for n, line in enumerate(lines, 1))
    try:
        got = llm.chat_json(
            [{"role": "user", "content": GLOSS.format(lines=told)}], schema, temperature=0.0
        )["lines"]
    except (LLMError, KeyError, TypeError):
        return [""] * len(lines)
    got = [re.sub(r"^\d+\.\s*", "", g) for g in got]
    return (got + [""] * len(lines))[: len(lines)]


def file_of(url: str) -> str:
    """A picture's file name, the same for a Commons file and its thumbnails."""
    title = unquote(urlparse(url or "").path.rsplit("/", 1)[-1]).replace(" ", "_")
    return re.sub(r"^\d+px-", "", title).lower()


def own_pictures(urls: list, web: Web, year: int | None, want: int) -> list[dict]:
    """For a subject that isn't a person (a ship, a battle, an ocean): the Wikipedia and
    Commons pictures of it, big enough for a slide, the story's time first. No image
    search: nothing tells a search's pictures of the right ship from others."""
    pool, seen = [], set()
    for url in urls:
        if not url or file_of(url) in seen:
            continue
        seen.add(file_of(url))
        img = web.picture(url)
        if img is None:
            continue
        cand = {"url": url, "page": url, "title": file_of(url), "img": img, "face": None}
        cand.update(score=0.0, era=of_year(cand, year), pixels=img.shape[0] * img.shape[1])
        pool.append(cand)
        if len(pool) >= 3 * want:
            break
    pool.sort(key=lambda c: (c["era"], c["pixels"]), reverse=True)
    return pool[:want]


def fit_slides(slides: list[Slide], room: int) -> None:
    """Leave out kept slides until they take no more than `room` pages: the one taking the
    most pages first (more of the story beats one long sentence), the latest of equals; a
    sentence kept only as the one another points back to goes with it, and one pointing
    back goes with the one it points to."""

    def tidy() -> None:
        for s in slides:
            if s.kept and s.needs and not any(t.kept and t.quote == s.needs for t in slides):
                s.kept, s.why = False, "it points back to a sentence left out"
        for s in slides:
            later = [t for t in slides if t.needs == s.quote]
            if s.kept and later and not any(t.kept for t in later) and s.needs_only:
                s.kept, s.why = False, "only there for a sentence left out"

    tidy()
    while sum(len(pieces(s.text, Look.words)) for s in slides if s.kept) > room:
        kept = [s for s in slides if s.kept]
        longest = max(reversed(kept), key=lambda s: len(pieces(s.text, Look.words)))
        longest.kept, longest.why = False, "more than a carousel holds"
        tidy()


def make(
    singer: str,
    idea: str,
    lang: str,
    planner: Callable,
    web: Web,
    faces: Faces | None,
    progress: Callable[[str], None] = lambda message: None,
) -> Carousel:
    """Research, write and check a carousel, and choose its photos (see the module's doc).
    `planner()` opens the planning model; `faces` None makes one without photos."""
    progress("reading the Wikipedia articles")
    first = web.article(singer, lang)
    if not first:
        raise CarouselError(f"no {LANGS.get(lang, lang)} Wikipedia article for {singer!r}")
    others = [x for x in ("en", "it", "es", "fr") if x != lang and x in first["links"]][:2]
    seconds = [web.article(singer, x, first["links"][x]) for x in others]
    second = "\n".join(a.get("text", "") for a in seconds)
    out = Carousel(singer, idea, lang)
    out.sources = [first["url"]] + [a["url"] for a in seconds if a]

    progress("choosing the story's sentences")
    with planner() as llm:
        try:
            story = plan(llm, singer, idea, lang, first["text"])
        except LLMError as exc:
            raise CarouselError(f"the planning model couldn't plan the story: {exc}") from exc
        out.cover, out.highlight = story["cover"].strip(), story["highlight"].strip()
        year = story.get("year")
        out.year = year if isinstance(year, int) and 1000 < year < 2100 else None
        for picked in story["slides"]:
            # A quote of several sentences (a whole paragraph, asked for one) is a slide
            # for each of them: a slide is one sentence.
            for quoted in sentences(picked["quote"]):
                sentence = source_sentence(first["text"], quoted) or quoted
                told = [sentence]
                while len(told) < 3 and before(first["text"], told[0]):
                    told.insert(0, before(first["text"], told[0]))
                for n, said in enumerate(told):
                    slide = Slide(slide_text(said), said, needs=told[n - 1] if n else "")
                    slide.needs_only = n < len(told) - 1
                    if all(norm(slide.text) != norm(s.text) for s in out.slides):
                        out.slides.append(slide)
    # In the article's order (the story's), whatever order the model gave them in.
    place_of = lambda s: first["text"].find(s.quote)  # noqa: E731
    out.slides.sort(key=lambda s: (place_of(s) < 0, place_of(s)))
    # Outside the model: searching for second sources takes minutes, and an open model
    # holds the GPU that videos wait for.
    progress("checking every slide against a second source")
    for slide in out.slides[: 2 * MOST_SLIDES]:
        if slide.needs and not any(s.kept and s.quote == slide.needs for s in out.slides):
            slide.why = "it points back to a sentence left out"
            continue
        check(slide, first["text"], second, singer, web.confirm)
    fit_slides(out.slides, MOST_SLIDES - 1)  # the cover is one
    missing = sorted(
        n for n in names_numbers(out.cover) if n not in norm(first["text"]) or n not in norm(second)
    )
    out.cover_why = (
        ("names or numbers not in both sources: " + ", ".join(missing)) if missing else ""
    )
    kept = out.kept
    with planner() as llm:
        meanings = gloss(llm, [out.cover] + [s.text for s in kept] + [s.quote for s in kept])
    out.cover_meaning = meanings[0] if meanings else ""
    for n, slide in enumerate(kept):
        slide.meaning = meanings[1 + n]
        slide.quote_meaning = meanings[1 + len(kept) + n]
    # The caption is the checked sentences, never the model's own words (see the module's doc).
    out.caption = " ".join(s.text for s in kept) + (
        "\n\n" + ASK.get(lang, ASK["en"]) if kept else ""
    )

    if faces is not None and kept and not web.by_face(first.get("qid")):
        progress("taking the article's own photos")
        out.photos = own_pictures(
            [
                first.get("image"),
                *web.article_pictures(first["title"], lang),
                *web.portraits(singer, first.get("qid")),
            ],
            web,
            out.year,
            len(kept) + 1,
        )
    elif faces is not None and kept:
        progress("finding photos with the singer's face")
        refs, pool, seen = [], [], set()
        for url in (
            [first.get("image")]
            + [a.get("image") for a in seconds]
            + web.portraits(singer, first.get("qid"))
        ):
            img = web.picture(url, smallest=150) if url else None
            found = faces.find(img) if img is not None else []
            if len(found) == 1:  # one face only: surely the singer's
                refs.append(found[0][1])
            # Wikipedia's and Commons' pictures are free to use and surely of the singer:
            # slide photos too when big enough (an image search may find nothing usable).
            file = file_of(url)
            if found and min(img.shape[:2]) >= 500 and file not in seen:
                seen.add(file)
                pool.append(
                    {
                        "url": url,
                        "page": url,
                        "title": file,
                        "img": img,
                        "found": found,
                        "pixels": img.shape[0] * img.shape[1],
                    }
                )
        if refs:
            queries = [q for q in story.get("photo_queries", [])[:3] if q.strip()]
            if out.year:
                queries += [f"{singer} {out.year}", f"{singer} {str(out.year)[:3]}0s"]
            for query in queries or [singer]:
                for cand in web.images(query):
                    if cand["url"] in seen:
                        continue
                    seen.add(cand["url"])
                    img = web.picture(cand["url"])
                    found = faces.find(img) if img is not None else []
                    if found:
                        cand.update(img=img, found=found, pixels=img.shape[0] * img.shape[1])
                        pool.append(cand)
            out.photos = choose(pool, refs, faces.match, out.year, len(kept) + 1)
        else:
            log.info("no picture surely of %s to know their face by", singer)
    return out


def write(
    out: Carousel, folder: Path, handle: str, fonts: Path | None = None, look: Look | None = None
) -> list[Path]:
    """The slides as JPEGs (in the page's look), caption.txt, review.txt (for the owner)
    and review.json."""
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.jpg"):
        old.unlink()
    look = look or look_for(handle)
    pages = [(out.cover, out.highlight, True)] + [
        (piece, "", False) for s in out.kept for piece in pieces(s.text, look.words)
    ]
    written = []
    for n, (text, mark, cover) in enumerate(pages):
        photo = out.photos[n % len(out.photos)] if out.photos else None
        image = draw(
            photo["img"] if photo else None,
            photo["face"] if photo else None,
            text,
            mark,
            cover,
            handle,
            out.lang,
            fonts,
            look,
            f"{n + 1}/{len(pages)}",
        )
        path = folder / f"{n:02d}.jpg"
        image.save(path, quality=92)
        written.append(path)
    (folder / "caption.txt").write_text(out.caption + "\n", encoding="utf-8")
    lines = [
        f"# {out.singer}: {out.idea}",
        "",
        f"Cover: {out.cover}",
        f"  matlab (machine translation): {out.cover_meaning}",
        f"  check: {out.cover_why or 'OK'}",
        "",
    ]
    for n, s in enumerate(out.kept, 1):
        lines += [
            f"Slide {n}: {s.text}",
            f"  matlab (machine translation): {s.meaning}",
            f"  source sentence: {s.quote}",
            f"  doosra source: {s.also}",
            "",
        ]
    lines += ["Left out:"] + [f"  - {s.text}  ({s.why})" for s in out.slides if not s.kept]
    lines += ["", "Sources: " + " | ".join(out.sources), "", "Photos:"]
    for p in out.photos:
        when = f"says {out.year}" if p.get("era") else "year not known"
        how = f"face {p['score']:.2f}" if p.get("face") is not None else "the article's own"
        lines.append(f"  - {p['page']} ({how}, {when})")
    if not out.photos:
        lines.append("  (none found: add your own)")
    (folder / "review.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    plain = {k: v for k, v in out.__dict__.items() if k not in ("slides", "photos")}
    plain["slides"] = [s.__dict__ for s in out.slides]
    plain["photos"] = [
        {k: p[k] for k in ("url", "page", "title", "score", "era") if k in p} for p in out.photos
    ]
    (folder / "review.json").write_text(
        json.dumps(plain, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return written


# ---------------------------------------------------------------- ideas

IDEAS = (
    "You plan story carousels for an Instagram page in {language}: each one ONE surprising, "
    "emotional or little-known true story about one of the subjects below (a person, a song, "
    "a ship, a battle, a disaster, a place...), with a hook that makes people swipe. Recent "
    "news works when it is surprising; little-known stories behind famous things work best. "
    "From the material below give 8 ideas, each one a story the material itself tells "
    "(never invent): singer (the subject, as named below), kind ('recent' or 'past'), idea (one "
    "line, in English: what the story is), hook (the cover headline, in {language}, under "
    "14 words), why (one line in English: why people would care).{made}\n\n{material}"
)
MADE = (
    "\nThe page already posted these stories: never propose one of them again, nor the "
    "same story in other words:\n{stories}"
)


def ideas(
    singers: list[str],
    lang: str,
    planner: Callable,
    web: Web,
    progress: Callable[[str], None] = lambda message: None,
    made: list[tuple[str, str]] | None = None,
) -> list[dict]:
    """Story ideas for these subjects (singers, or any person or thing with a Wikipedia
    article), from their news and Wikipedia articles. `made`: the stories (singer, idea)
    the page already posted, which the model is told to leave out (pagesingers.fresh drops
    the ones it proposes all the same)."""
    lines = []
    for name in singers:
        progress(f"reading about {name}")
        news, art = web.news(name, lang), web.article(name, lang)
        lines.append(f"## {name}")
        lines += [f"- NEWS {n['date'][:16]}: {n['title']} — {n['text'][:200]}" for n in news]
        lines.append(f"- WIKIPEDIA: {art.get('text', '')[:2500]}")
    schema = {
        "type": "object",
        "properties": {
            "ideas": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        k: {"type": "string"} for k in ("singer", "kind", "idea", "hook", "why")
                    },
                    "required": ["singer", "kind", "idea", "hook", "why"],
                },
            }
        },
        "required": ["ideas"],
    }
    told = "\n".join(f"- {singer}: {idea}" for singer, idea in (made or [])[:40])
    prompt = IDEAS.format(
        language=LANGS.get(lang, lang),
        material="\n".join(lines),
        made=MADE.format(stories=told) if told else "",
    )
    with planner() as llm:
        try:
            got = llm.chat_json([{"role": "user", "content": prompt}], schema)
        except LLMError as exc:
            raise CarouselError(f"the planning model couldn't propose ideas: {exc}") from exc
    return got.get("ideas", [])
