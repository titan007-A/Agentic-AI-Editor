from contextlib import nullcontext

import numpy as np
from PIL import Image

from agentic_editor import carousel
from agentic_editor.carousel import Slide
from agentic_editor.settings import ROOT

# The Italian article, as Wikipedia has it (shortened).
FIRST = (
    "Anna Oxa, pseudonimo di Anna Hoxha (Bari, 28 aprile 1961), è una cantautrice italiana. "
    "Il 26 gennaio 1978 ha debuttato, prodotta da Ivano Fossati, al Festival di Sanremo, "
    "cantando Un'emozione da poco, brano scritto per lei dallo stesso Fossati insieme al "
    "bassista Guido Guglielminetti: si presenta vestita da punk, con un look androgino creato "
    "per lei da Ivan Cattaneo. Si è classificata seconda, dopo aver conquistato il primo posto "
    "della categoria «Interpreti». Lo stesso anno pubblica l'album d'esordio, Oxanna (RCA). "
    "Nel 1989 vince il Festival con Ti lascerò."
)
SECOND = (
    "Anna Oxa is an Italian singer. In 1978 she debuted at Sanremo with Un'emozione da poco "
    "and released her first album, Oxanna."
)


def test_a_slide_is_a_whole_sentence_of_the_source_said_by_a_second_one_too():
    never = lambda *a: ""  # noqa: E731

    def judge(quote, confirm=never):
        sentence = carousel.source_sentence(FIRST, quote) or quote
        slide = Slide(carousel.slide_text(sentence), sentence)
        return carousel.check(slide, FIRST, SECOND, "Anna Oxa", confirm)

    # A clause the model quoted becomes its whole sentence (whose names the English article
    # doesn't all have), also when the model gave the clause a capital of its own.
    for clause in (
        "si presenta vestita da punk, con un look androgino",
        "Brano scritto per lei dallo stesso Fossati: si presenta vestita da punk.",
    ):
        widened = judge(clause)
        assert widened.quote.startswith("Il 26 gennaio 1978"), clause
        assert widened.why.startswith("no second source for: ")
    # A sentence of more words than a slide holds even in small letters is left out.
    long = "Anna Oxa " + "canta e balla " * 30 + "a Sanremo."
    assert carousel.check(Slide(long, long), long, long, "Anna Oxa", never).why == (
        "too long for a slide"
    )
    # A quote in the model's own words is the source's sentence it says.
    reworded = judge("Nel 1989 ha vinto il Festival di Sanremo con Ti lascerò")
    assert reworded.text == "Nel 1989 vince il Festival con Ti lascerò."
    # Asides in brackets are left out; the sentence's names are in the English article.
    kept = judge("Lo stesso anno pubblica l'album d'esordio, Oxanna (RCA).")
    assert kept.kept and kept.text == "Lo stesso anno pubblica l'album d'esordio, Oxanna."
    assert kept.also == "Wikipedia in another language"
    # A name the second article doesn't have needs a trusted page that says it.
    alone = judge("Si è classificata seconda, dopo aver conquistato il primo posto")
    assert not alone.kept and alone.why == "no second source for: interpreti"
    asked = []

    def corriere(singer, tokens, text):
        asked.append(tokens)
        return "https://www.corriere.it/x"

    said = judge("Si è classificata seconda, dopo aver conquistato il primo posto", corriere)
    assert said.kept and said.also == "https://www.corriere.it/x" and asked == [["interpreti"]]
    # Words of the model's own are never a slide: a sentence that isn't the source's.
    made_up = Slide("Anna Oxa era la bassista di Fossati.", "Anna Oxa era la bassista di Fossati.")
    assert carousel.check(made_up, FIRST, SECOND, "Anna Oxa", never).why == (
        "its sentence isn't in the source"
    )
    piece = Slide("Brano scritto per lei.", "brano scritto per lei dallo stesso Fossati")
    assert "a piece of a sentence" in carousel.check(piece, FIRST, SECOND, "Anna Oxa", never).why


def test_a_trusted_page_counts_only_when_it_says_the_facts_together():
    assert carousel.trusted("https://bari.corriere.it/notizie/x.shtml")
    assert not carousel.trusted("http://www.johnnyz.com/AZ.txt")
    assert not carousel.trusted("https://it.wikipedia.org/wiki/Anna_Oxa")
    page = "Anna Oxa a Sanremo: il look punk lo creò Ivan Cattaneo nel 1978."
    assert carousel.says_it(page, "Anna Oxa", ["cattaneo", "1978"])
    far = "Anna Oxa a Sanremo. " + "parole " * 400 + "Ivan Cattaneo, 1978."
    assert not carousel.says_it(far, "Anna Oxa", ["cattaneo", "1978"])


def unit(*values):
    v = np.array(values, dtype=np.float32)
    return v / np.linalg.norm(v)


def cosine(a, b):
    return float(np.dot(a, b))


TODAY, YOUNG = unit(1, 0, 0), unit(0.3, 1, 0)  # the singer now, and at 17: cosine 0.29
OTHER = unit(0, 0, 1)


def picture(title, *faces, page="https://news.example/x"):
    return {
        "title": title,
        "page": page,
        "url": page + "/p.jpg",
        "found": [((10, 10, 100 - 10 * n, 100 - 10 * n), f) for n, f in enumerate(faces)],
    }


def test_the_singer_of_the_story_s_year_is_learnt_from_pictures_that_say_it():
    # Five numbers a face: the singer now, at 17 in four photos (each a little different,
    # as photos are), and someone else.
    now, other = unit(1, 0, 0, 0, 0), unit(0, 0, 0, 0, 1)
    a, b = unit(0.35, 1, 0.5, 0, 0), unit(0.35, 1, -0.5, 0, 0)
    c, d = unit(0.35, 1, 0, 0.5, 0), unit(0.35, 1, 0, -0.5, 0)
    pool = [
        picture("Anna Oxa a Sanremo 1978", a),
        picture("Anna Oxa nel 1979, Festivalbar", b),
        picture("Anna Oxa, 1977", c),
        picture("Un'emozione da poco", d),  # no year: kept by the young face
        picture("Anna Oxa a Sanremo 2023", now),  # today's face: kept, after those
        picture("Dal 1978 a oggi: i look", now),  # says 1978, shows today's face
        picture("Matia Bazar 1978", other),  # someone else of that year: never
    ]
    # Three pictures of then: only those ("from 1978 to today" isn't of then, for its face
    # is today's).
    kept = carousel.choose(pool, [now], cosine, 1978, want=10)
    assert sorted(c["title"] for c in kept) == [
        "Anna Oxa a Sanremo 1978",
        "Anna Oxa nel 1979, Festivalbar",
        "Anna Oxa, 1977",
    ]
    # The same photo from another site (the same face, a hair off) is shown once.
    copy = picture("Anna Oxa 1978 foto", a + np.float32([0, 0, 0, 0, 0.01]), page="https://b/y")
    again = carousel.choose([*pool, copy], [now], cosine, 1978, want=10)
    assert len(again) == 3
    # Without pictures that say the year, the young face is never learnt: today's only.
    alone = carousel.choose(
        [picture("Anna Oxa", a), picture("Anna Oxa oggi", now)],
        [now],
        cosine,
        1978,
        want=10,
    )
    assert [c["title"] for c in alone] == ["Anna Oxa oggi"]


class Writer:
    """The planning model: picks sentences (one of them a clause, one not the source's),
    and translates."""

    def __init__(self):
        self.asked = []

    def chat_json(self, messages, schema, **kwargs):
        prompt = messages[-1]["content"]
        self.asked.append(prompt)
        if "lines" in schema["properties"]:
            count = len([li for li in prompt.splitlines() if li[:1].isdigit()])
            return {"lines": [f"{n}. matlab {n}" for n in range(1, count + 1)]}
        return {
            "cover": "Anna Oxa debutta a Sanremo nel 1978",
            "highlight": "Anna Oxa",
            "year": 1978,
            "slides": [
                {"quote": "Lo stesso anno pubblica l'album d'esordio, Oxanna (RCA)."},
                {"quote": "Nel 1989 vince il Festival con Ti lascerò."},
                {"quote": "Anna Oxa suonava la chitarra elettrica."},
            ],
            "photo_queries": ["Anna Oxa 1978"],
        }


class Wiki(carousel.Web):
    def __init__(self):
        pass

    def article(self, name, lang, title=None):
        if lang == "it":
            return {
                "title": "Anna Oxa",
                "text": FIRST,
                "url": "https://it.wikipedia.org/wiki/Anna_Oxa",
                "image": None,
                "links": {"en": "Anna Oxa"},
                "qid": None,
            }
        return {
            "title": "Anna Oxa",
            "text": SECOND,
            "url": "https://en.wikipedia.org/wiki/Anna_Oxa",
            "image": None,
            "links": {},
            "qid": None,
        }

    def confirm(self, singer, tokens, text):
        return "https://www.rai.it/x" if "1989" in tokens else ""


def test_a_carousel_is_the_checked_sentences_and_its_caption_is_too(tmp_path):
    made = carousel.make("Anna Oxa", "her debut", "it", lambda: nullcontext(Writer()), Wiki(), None)
    assert [s.text for s in made.kept] == [
        "Lo stesso anno pubblica l'album d'esordio, Oxanna.",
        "Nel 1989 vince il Festival con Ti lascerò.",
    ]
    assert made.kept[1].also == "https://www.rai.it/x"
    assert [s.why for s in made.slides if not s.kept] == ["its sentence isn't in the source"]
    assert made.year == 1978 and made.cover_why == ""
    # The caption is the kept sentences and a question, never the model's own story.
    assert made.caption.startswith("Lo stesso anno pubblica")
    assert made.caption.endswith("Conoscevi questa storia? Scrivilo nei commenti.")
    assert [s.meaning for s in made.kept] == ["matlab 2", "matlab 3"]

    written = carousel.write(made, tmp_path, "artistisenzaautotune", ROOT / "fonts")
    assert [p.name for p in written] == ["00.jpg", "01.jpg", "02.jpg"]
    assert Image.open(written[0]).size == (1080, 1350)
    review = (tmp_path / "review.txt").read_text()
    assert "source sentence: Nel 1989 vince il Festival con Ti lascerò." in review
    assert "doosra source: https://www.rai.it/x" in review
    assert "Anna Oxa suonava la chitarra" in review  # left out, and said why
    assert "none found: add your own" in review


def test_slides_come_in_the_article_s_order_and_no_more_than_a_carousel_holds():
    told = [f"Nel {1970 + n} canta la canzone numero {n} al Festival." for n in range(12)]

    class Backwards(Writer):
        def chat_json(self, messages, schema, **kwargs):
            got = super().chat_json(messages, schema, **kwargs)
            if "slides" in got:
                got["slides"] = [{"quote": q} for q in reversed(told)]
            return got

    class Long(Wiki):
        def article(self, name, lang, title=None):
            return super().article(name, lang, title) | {"text": " ".join(told)}

        def confirm(self, singer, tokens, text):
            raise AssertionError("the article in another language says them all")

    made = carousel.make("Anna Oxa", "x", "it", lambda: nullcontext(Backwards()), Long(), None)
    assert [s.text for s in made.kept] == told[: carousel.MOST_SLIDES - 1]
    assert {s.why for s in made.slides if not s.kept} == {"more than a carousel holds"}


def test_a_quote_of_a_whole_paragraph_is_a_slide_for_each_sentence():
    told = [f"Nel {1970 + n} canta la canzone numero {n} al Festival." for n in range(3)]

    class Paragraph(Writer):
        def chat_json(self, messages, schema, **kwargs):
            got = super().chat_json(messages, schema, **kwargs)
            if "slides" in got:
                got["slides"] = [{"quote": " ".join(told)}]
            return got

    class Short(Wiki):
        def article(self, name, lang, title=None):
            return super().article(name, lang, title) | {"text": " ".join(told)}

    made = carousel.make("Anna Oxa", "x", "it", lambda: nullcontext(Paragraph()), Short(), None)
    assert [s.text for s in made.kept] == told


def test_a_year_near_the_story_s_counts_and_one_far_from_it_doesn_t():
    assert carousel.of_year({"title": "Sanremo 1979", "page": "", "url": ""}, 1978)
    assert not carousel.of_year({"title": "Sanremo 2023", "page": "", "url": ""}, 1978)
    assert not carousel.of_year({"title": "Sanremo 1979", "page": "", "url": ""}, None)


ALBUM = (
    "Lo stesso anno pubblica l'album d'esordio, Oxanna, e il singolo Un'emozione da poco, "
    "uno dei brani più noti del suo repertorio insieme con altre canzoni come È tutto un "
    "attimo, Donna con te, Quando nasce un amore, Senza di me, Storie, Senza pietà, Tutti "
    "i brividi del mondo e Ti lascerò."
)


def test_a_long_sentence_goes_on_over_the_next_slide_where_a_clause_ends():
    assert carousel.pieces("Nel 1989 vince il Festival con Ti lascerò.", 24) == [
        "Nel 1989 vince il Festival con Ti lascerò."
    ]
    runs = carousel.pieces(ALBUM, 24)
    assert len(runs) == 3
    assert runs[0].endswith("da poco…") and runs[1].startswith("…uno dei brani")
    assert runs[1].endswith("Donna con te…") and runs[2].startswith("…Quando nasce")
    # every word is on a slide, none twice
    words = " ".join(runs).replace("…", " ").split()
    assert [w.rstrip(",") for w in words] == [w.rstrip(",") for w in ALBUM.split()]
    assert all(len(r.split()) <= 24 for r in runs)


def test_a_page_s_carousels_keep_its_own_look(tmp_path):
    (tmp_path / "default.yaml").write_text("accent: '#123456'\n")
    (tmp_path / "mypage.yaml").write_text("font: Anton-Regular.ttf\nupper: true\nwords: 20\n")
    mine = carousel.look_for("@MyPage", tmp_path)
    assert (mine.font, mine.upper, mine.words, mine.accent) == (
        "Anton-Regular.ttf",
        True,
        20,
        carousel.Look().accent,
    )
    assert carousel.look_for("another", tmp_path).accent == "#123456"
    # every page's file in the repository is a look whose fonts are there
    for path in (ROOT / "presets" / "carousels").glob("*.yaml"):
        look = carousel.look_for(path.stem, path.parent)
        assert (ROOT / "fonts" / look.font).exists() and (ROOT / "fonts" / look.cover_font).exists()
        assert look.mark in ("colour", "box") and look.align in ("center", "left")


def test_a_story_slide_s_words_stay_under_the_picture_of_the_face():
    import numpy as np

    photo = np.full((1600, 1200, 3), 200, np.uint8)  # a light picture
    face = (500, 300, 260, 320)  # x, y, w, h in it
    look = carousel.Look(panel="#000000")
    slide = carousel.draw(photo, face, ALBUM[:150], "", False, "page", "it", ROOT / "fonts", look)
    pixels = np.asarray(slide)
    # the picture fills the top; the bottom, where the words are, is the page's colour
    assert pixels[60, 540].mean() > 150
    rows = [y for y in range(carousel.H) if pixels[y, :, :].mean() < 30]
    assert rows and min(rows) > 600


def test_the_model_reads_the_part_of_a_long_article_the_story_is_in():
    lead = "Mia Martini è stata una cantante italiana."
    early = ["Nel 1971 pubblica Oltre la collina. " * 40] * 12  # her early years, at length
    rumour = "Negli anni ottanta una diceria vuole che porti sfortuna, e nel 1989 torna a Sanremo."
    late = "Muore nel 1995."
    article = "\n".join([lead, *early, rumour, late])
    assert article.index(rumour) > 10000
    read = carousel.about(article, "la diceria che portasse sfortuna, Sanremo 1989", "Mia Martini")
    assert read.startswith(lead) and rumour in read and len(read) <= 10000
    assert carousel.about("short", "x", "y") == "short"


def test_a_short_form_with_a_full_stop_does_not_end_a_sentence():
    text = "In America lo chiamano Mr. Volare, e il disco resta primo. Poi torna in Italia."
    assert carousel.sentences(text) == [
        "In America lo chiamano Mr. Volare, e il disco resta primo.",
        "Poi torna in Italia.",
    ]


def test_a_subject_that_is_not_a_person_gets_its_article_s_own_pictures():
    import numpy as np

    class Pictures:
        def picture(self, url, smallest=500):
            if "small" in url:
                return None
            return np.zeros((800, 1200 if "1945" in url else 600, 3), np.uint8)

    urls = [
        "https://upload.wikimedia.org/a/USS_Indianapolis_1937.jpg",
        "https://upload.wikimedia.org/thumb/a/USS_Indianapolis_1937.jpg/1200px-USS_Indianapolis_1937.jpg",
        "https://upload.wikimedia.org/a/small_icon.jpg",
        "https://upload.wikimedia.org/a/Survivors_1945.jpg",
        None,
    ]
    got = carousel.own_pictures(urls, Pictures(), 1945, 5)
    assert [p["title"] for p in got] == ["survivors_1945.jpg", "uss_indianapolis_1937.jpg"]
    assert got[0]["era"] and got[0]["face"] is None


def test_a_band_s_photos_go_by_faces_and_only_a_ship_s_are_its_article_s_own():
    class Faceless:
        def find(self, img):
            return []

        def match(self, a, b):
            return 0.0

    class Subject(Wiki):
        """Wikidata's answers: a human or not, and which items are singers or bands."""

        def __init__(self, qid, human, musicians):
            self.qid, self.human, self.known = qid, human, musicians

        def article(self, name, lang, title=None):
            return super().article(name, lang, title) | {"qid": self.qid}

        def is_person(self, qid):
            return self.human

        def musicians(self, qids):
            return self.known

        def portraits(self, name, qid):
            return []

        def article_pictures(self, title, lang):
            return []

    def photos_by(web):
        said = []
        writer = lambda: nullcontext(Writer())  # noqa: E731
        carousel.make("Pooh", "x", "it", writer, web, Faceless(), said.append)
        return [m for m in said if "photos" in m]

    by_face, own = ["finding photos with the singer's face"], ["taking the article's own photos"]
    # A band (P31 musical group) isn't a human, but is one of the page's singers.
    assert photos_by(Subject("Q1242174", False, {"Q1242174"})) == by_face
    assert photos_by(Subject("Q1146037", False, set())) == own  # a ship
    assert photos_by(Subject("Q1146037", False, None)) == by_face  # Wikidata didn't answer
    assert photos_by(Subject("Q201392", True, set())) == by_face  # a singer


def test_a_sentence_that_points_back_comes_with_the_one_before_it():
    told = [
        "Nel 1989 sposa il tennista Bjorn Borg a Milano.",
        "Nel 2002 il tennista svedese si sposera con Patricia Ostfeldt.",
        "In seguito a questo matrimonio lei denuncia Borg per bigamia nel 2002.",
    ]

    class Last(Writer):
        def chat_json(self, messages, schema, **kwargs):
            got = super().chat_json(messages, schema, **kwargs)
            if "slides" in got:
                got["slides"] = [{"quote": told[0]}, {"quote": told[2]}]
            return got

    class Short(Wiki):
        def article(self, name, lang, title=None):
            return super().article(name, lang, title) | {"text": " ".join(told)}

    made = carousel.make("Anna Oxa", "x", "it", lambda: nullcontext(Last()), Short(), None)
    assert [s.text for s in made.kept] == told
    assert not carousel.before(" ".join(told), told[1])  # says it all itself


def test_a_wikipedia_heading_is_never_a_sentence_nor_the_one_pointed_back_to():
    told = [
        "Nel 1989 sposa il tennista Bjorn Borg a Milano.",
        "In seguito a questo matrimonio lei denuncia Borg per bigamia nel 2002.",
    ]
    # As Wikipedia's plain text has it: the heading on a line of its own.
    text = f"{told[0]}\n\n=== Il matrimonio con il tennista Bjorn Borg ===\n{told[1]}"
    assert carousel.sentences(text) == told
    assert carousel.before(text, told[1]) == told[0]

    class Last(Writer):
        def chat_json(self, messages, schema, **kwargs):
            got = super().chat_json(messages, schema, **kwargs)
            if "slides" in got:
                got["slides"] = [{"quote": told[1]}]
            return got

    class Short(Wiki):
        def article(self, name, lang, title=None):
            return super().article(name, lang, title) | {"text": text}

    made = carousel.make("Anna Oxa", "x", "it", lambda: nullcontext(Last()), Short(), None)
    assert [s.text for s in made.kept] == told
    assert not any("=" in s.text for s in made.slides)


def test_a_full_carousel_leaves_out_its_longest_sentence_first():
    def slide(text, **kw):
        s = carousel.Slide(text, text, kept=True, **kw)
        return s

    short = [slide(f"Nel {1980 + n} accade la cosa numero {n}.") for n in range(5)]
    long = slide(ALBUM)  # three pages
    context = slide("Nel 2002 il tennista si sposa ancora.", needs_only=True)
    point = slide(
        "In seguito a questo matrimonio lei lo denuncia.",
        needs=context.quote,
    )
    slides = [short[0], long, *short[1:], context, point]
    carousel.fit_slides(slides, 8)
    assert not long.kept and long.why == "more than a carousel holds"
    assert all(s.kept for s in [*short, context, point])
    # no room for the one pointing back: the sentence there only for it goes too
    carousel.fit_slides(slides, 5)
    assert not point.kept and not context.kept
    assert context.why == "only there for a sentence left out"


def test_the_image_search_is_google_s_with_a_key_and_bing_s_always():
    import html as h
    import json as j

    def bing_item(url, page):
        return 'm="' + h.escape(j.dumps({"murl": url, "purl": page, "t": "b"})) + '"'

    class Answer:
        status_code = 200

        def __init__(self, text="", data=None):
            self.text, self.data = text, data

        def json(self):
            return self.data

    class Http:
        def __init__(self):
            self.posted = 0

        def post(self, url, json=None, headers=None):
            self.posted += 1
            return Answer(
                data={
                    "images": [
                        {"imageUrl": "https://g/1.jpg", "link": "https://news/a", "title": "g"},
                        {
                            "imageUrl": "https://g/2.jpg",
                            "link": "https://www.alamy.com/x",
                            "title": "g",
                        },
                    ]
                }
            )

        def get(self, url, params=None):
            return Answer(
                " ".join(
                    [
                        bing_item("https://b/1.jpg", "https://blog/b"),
                        bing_item("https://g/1.jpg", "https://news/a"),  # Google found it too
                    ]
                )
            )

    web = carousel.Web(serper_key="k")
    web.http = Http()
    assert [f["url"] for f in web.images("Anna Oxa 1978")] == ["https://g/1.jpg", "https://b/1.jpg"]
    keyless = carousel.Web()
    keyless.http = Http()
    assert [f["url"] for f in keyless.images("Anna Oxa")] == ["https://b/1.jpg", "https://g/1.jpg"]
    assert keyless.http.posted == 0  # no key (the Mac): Bing's only, as before


def test_a_failed_google_image_search_says_why_in_the_log_and_bing_s_is_used(caplog):
    import html as h
    import json as j

    import httpx

    bing = 'm="' + h.escape(j.dumps({"murl": "https://b/1.jpg", "purl": "https://blog/b"})) + '"'

    def web(serper):
        sent = []

        def answer(request):
            sent.append((request.url.host, request.headers.get("x-api-key")))
            if request.url.host == "google.serper.dev":
                return serper(request)
            return httpx.Response(200, text=bing)

        return carousel.Web(httpx.MockTransport(answer), serper_key="SECRET-KEY"), sent

    def timeout(request):
        raise httpx.ReadTimeout("timed out", request=request)

    cases = {
        "HTTP 401": lambda r: httpx.Response(401, json={"message": "Unauthorized."}),
        "HTTP 403": lambda r: httpx.Response(403, json={"message": "Forbidden"}),
        "HTTP 429": lambda r: httpx.Response(429, json={"message": "Too many requests"}),
        "HTTP 502": lambda r: httpx.Response(502, text="<html>Bad gateway</html>"),
        "HTTP 200, not serper's JSON": lambda r: httpx.Response(200, text="<html>"),
        "ReadTimeout": timeout,
    }
    for why, serper in cases.items():
        caplog.clear()
        searcher, sent = web(serper)
        assert [f["url"] for f in searcher.images("Anna Oxa")] == ["https://b/1.jpg"]
        warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert warned == [f"serper.dev's image search failed ({why}): Bing's only"]
        assert "SECRET-KEY" not in caplog.text
        # The key goes to serper.dev only.
        assert sent == [("google.serper.dev", "SECRET-KEY"), ("www.bing.com", None)]
