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
    pool = [
        picture("Anna Oxa a Sanremo 1978", YOUNG + np.float32([0, 0, 0.02])),
        picture("Anna Oxa nel 1979, Festivalbar", YOUNG + np.float32([0.02, 0, 0])),
        picture("Anna Oxa, 1977", YOUNG),
        picture("Un'emozione da poco", YOUNG),  # no year: kept by the young face
        picture("Anna Oxa a Sanremo 2023", TODAY),  # today's face: kept, after those
        picture("Dal 1978 a oggi: i look", TODAY),  # says 1978, shows today's face
        picture("Matia Bazar 1978", OTHER),  # someone else of that year: never
    ]
    kept = carousel.choose(pool, [TODAY], cosine, 1978, want=10)
    titles = [c["title"] for c in kept]
    assert "Matia Bazar 1978" not in titles and len(kept) == 6
    # The pictures of then first; "from 1978 to today" isn't of then, for its face is today's.
    assert [c["era"] for c in kept] == [True, True, True, False, False, False]
    assert {"Anna Oxa a Sanremo 2023", "Dal 1978 a oggi: i look"} <= set(titles[3:])
    # Without pictures that say the year, the young face is never learnt: today's only.
    alone = carousel.choose(
        [picture("Anna Oxa", YOUNG), picture("Anna Oxa oggi", TODAY)],
        [TODAY],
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
    assert "none with the singer's face" in review


def test_a_year_near_the_story_s_counts_and_one_far_from_it_doesn_t():
    assert carousel.of_year({"title": "Sanremo 1979", "page": "", "url": ""}, 1978)
    assert not carousel.of_year({"title": "Sanremo 2023", "page": "", "url": ""}, 1978)
    assert not carousel.of_year({"title": "Sanremo 1979", "page": "", "url": ""}, None)


def test_a_long_sentence_gets_smaller_letters_and_still_fits_below_the_face():
    anton = carousel.fonts_dir() / "Anton-Regular.ttf"
    *_, big = carousel.fit("NEL 1989 VINCE IL FESTIVAL.", anton, 84)
    assert big == 84
    album = (
        "Lo stesso anno pubblica l'album d'esordio, Oxanna, e il singolo Un'emozione da poco, "
        "uno dei brani più noti del suo repertorio insieme con altre canzoni come È tutto un "
        "attimo, Donna con te, Quando nasce un amore, Senza di me, Storie, Senza pietà, Tutti "
        "i brividi del mondo e Ti lascerò."
    ).upper()
    font, lines, size = carousel.fit(album, anton, 84)
    assert carousel.SMALLEST < size < 84
    assert " ".join(lines) == album  # every word is on the slide
    assert all(font.getlength(li) <= carousel.W - 140 for li in lines)
    assert int(size * 1.08) * len(lines) <= carousel.H * 0.55 - 170
