from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest

from agentic_editor import research
from agentic_editor.llm import LLMError
from agentic_editor.research import Reel

NOW = datetime(2026, 10, 30, tzinfo=UTC)


class Planner:
    """The planning model: searches for the description, and a rating per reel from
    whether its caption says "Bryan Adams"."""

    def __init__(self, broken=False):
        self.asked = []
        self.broken = broken

    def chat_json(self, messages, schema, **kwargs):
        prompt = messages[-1]["content"]
        self.asked.append(prompt)
        if self.broken:
            raise LLMError("no answer")
        if "queries" in schema["properties"]:
            return {
                "brief": "Bryan Adams singing live",
                "music": True,
                "queries": ["Bryan Adams live", "#summerof69", "Bryan Adams live", "  "],
            }
        if "questions" in schema["properties"]:
            return {"questions": QUESTIONS}
        if "entries" in schema["properties"]:
            assert "Bryan Adams" in prompt  # the PDF's text
            if "laid out any way" in prompt:  # research.READ_LIST: the whole listing
                return {"entries": [{"section": "", "number": 0, "song": e["song"],
                                     "singer": e["singer"], "year": "", "words": "",
                                     "top": e["top"], "bottom": e["bottom"]}
                                    for e in PDF_ENTRIES]}  # fmt: skip
            return {"entries": PDF_ENTRIES}
        if "kind" in schema["properties"]:
            message = prompt.rsplit("Their message: ", 1)[-1]
            if message.lower().startswith("why"):
                return {"kind": "answer", "reply": "#1 fits best: fits.", "request": ""}
            return {
                "kind": "refine",
                "reply": "Looking for older Bryan Adams concerts.",
                "request": "Bryan Adams live concerts from the 1980s",
            }
        reels = [line for line in prompt.split("\n") if line[:1].isdigit()]
        return {
            "ratings": [
                {
                    **NAMELESS,
                    "n": n,
                    "relevance": 9 if "Bryan Adams" in line else 1,
                    "why": "fits",
                }
                for n, line in enumerate(reels, 1)
            ]
        }


# The songs the fake model reads from a PDF; the second has nothing to find.
PDF_ENTRIES = [
    {"singer": "Bryan Adams", "song": "Heaven", "top": "Il capolavoro\\ndel 1985",
     "bottom": "Seguici", "year": "1984"},
    # a year the PDF doesn't write is the model's own: dropped
    {"singer": "Nobody", "song": "Nothing", "top": "", "bottom": "", "year": "1999"},
    {"singer": " ", "song": " ", "top": "a heading", "bottom": "", "year": ""},  # no song: left out
]  # fmt: skip


def pdf(lines: list[str]) -> bytes:
    """A one-page PDF with these lines of text, as a word processor's export has them."""

    def escaped(line: str) -> str:
        return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    text = " ".join(f"({escaped(line)}) Tj 0 -16 Td" for line in lines)
    content = f"BT /F1 12 Tf 72 720 Td {text} ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(content)} >>\nstream\n{content}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = "%PDF-1.4\n", []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n{body}\nendobj\n"
    table = "".join(f"{offset:010d} 00000 n \n" for offset in offsets)
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n{table}"
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF"
    return out.encode("latin-1")


# The fields a rating always has, as the model leaves them when the caption doesn't say.
NAMELESS = {"why": "", "song": "", "artist": "", "matches": "", "preset": "", "preset_why": "",
            "usable": True}  # fmt: skip
QUESTIONS = [
    {"question": "Live or studio?", "choices": ["Live", "Studio", " live ", ""]},
    {"question": "Which era?", "choices": ["80s", "90s"]},
    {"question": "  ", "choices": ["a", "b"]},  # no question: dropped
    # The presets decide these: dropped.
    {"question": "What language should the subtitles be in?", "choices": ["it", "en"]},
    {"question": "Isolated vocals or the full mix?", "choices": ["Vocals", "Full"]},
    {"question": "What aspect ratio?", "choices": ["9:16", "1:1"]},
    {"question": "Short punchy edits or longer clips?", "choices": ["Short", "Long"]},
]


def hit(code, title="", body=""):
    return {"href": f"https://www.instagram.com/reel/{code}/?igsh=x", "title": title, "body": body}


@pytest.mark.parametrize(
    ("link", "code"),
    [
        ("https://www.instagram.com/reel/DcafVd6BocI/", "DcafVd6BocI"),
        ("https://instagram.com/reels/DcafVd6BocI?utm_source=ig", "DcafVd6BocI"),
        ("https://www.instagram.com/p/CAjcakIDpkV/?stkn=MWhp", "CAjcakIDpkV"),
        ("https://www.instagram.com/thevideoattic/reel/DcafVd6BocI/", "DcafVd6BocI"),
        ("https://www.instagram.com/thevideoattic/", None),
        ("https://www.youtube.com/watch?v=abc", None),
    ],
)
def test_a_reel_is_known_by_its_code_however_it_is_linked(link, code):
    assert research.code_of(link) == code


def test_the_request_is_understood_and_searched_with_the_model_s_searches():
    llm = Planner()
    brief, queries, music = research.plan(llm, "muje Bryan Adams ke live gaane dundh de")
    assert music is True
    assert brief == "Bryan Adams singing live"
    # The request's own words aren't searched ("gaane" finds Hindi songs), and too few
    # searches are asked for once more.
    assert queries == ["Bryan Adams live", "summerof69"]
    assert len(llm.asked) == 2 and "muje Bryan Adams" in llm.asked[0]
    # A model that can't answer still leaves the request to search.
    assert research.plan(Planner(broken=True), "Bryan Adams live") == (
        "",
        ["Bryan Adams live"],
        None,
    )


def test_searches_find_each_reel_once_and_go_on_past_a_failing_engine():
    asked = []

    def find(query, count):
        asked.append(query)
        if "broken" in query:
            raise TimeoutError("no engine answered")
        return [hit("AAAAA1", "first"), hit("BBBBB2"), {"href": "https://example.com/x"}]

    reels, failed = research.search(["live", "broken", "again"], find, pause=0)
    assert [r.code for r in reels] == ["AAAAA1", "BBBBB2"]
    assert reels[0].url == "https://www.instagram.com/reel/AAAAA1/"
    assert reels[0].title == "first" and reels[0].query == "live"
    assert failed == ["broken"]
    assert asked[0] == "site:instagram.com/reel live"


def test_a_reel_instagram_wont_show_keeps_what_the_search_said():
    shown = Reel("AAAAA1", research.reel_url("AAAAA1"), "q", snippet="from the engine")
    hidden = Reel("BBBBB2", research.reel_url("BBBBB2"), "q", snippet="from the engine")

    def info(url):
        if "BBBBB2" in url:
            raise RuntimeError("login required")
        return {
            "uploader": "The Video Attic",
            "description": "Bryan Adams live",
            "like_count": 2100,
            "comment_count": 40,
            "timestamp": 1761782400,
            "thumbnail": "https://cdn/x.jpg",
        }

    research.look_up([shown, hidden], info, workers=2)
    assert shown.looked_up and shown.account == "The Video Attic" and shown.likes == 2100
    assert shown.comments == 40 and shown.posted.year == 2025
    assert not hidden.looked_up and hidden.likes is None and hidden.snippet == "from the engine"


def test_once_youtube_asks_to_wait_its_other_videos_arent_asked():
    """A research looks up a hundred videos: once YouTube asks this computer to wait, the
    YouTube ones left keep what the search said, and asking them would only lengthen it."""
    from agentic_editor.download import YouTubeBusy

    shorts = [Reel(f"yt:short{i:05d}", f"https://www.youtube.com/shorts/short{i:05d}", "q")
              for i in range(5)]  # fmt: skip
    reel = Reel("AAAAA1", research.reel_url("AAAAA1"), "q")
    asked = []

    def info(url):
        asked.append(url)
        if "youtube" in url:
            raise YouTubeBusy("not a bot", datetime.now(UTC))
        return {"uploader": "The Video Attic", "like_count": 2100}

    research.look_up([*shorts, reel], info, workers=1)
    assert [u for u in asked if "youtube" in u] == [shorts[0].url]
    assert not any(s.looked_up for s in shorts)
    assert reel.looked_up and reel.likes == 2100


def test_virality_counts_reactions_and_how_fast_they_came():
    old = Reel("A", "", "", likes=10_000, posted=NOW - timedelta(days=1000))
    new = Reel("B", "", "", likes=10_000, posted=NOW - timedelta(days=2))
    small = Reel("C", "", "", likes=50, comments=5, posted=NOW - timedelta(days=2))
    unknown = Reel("D", "", "")
    research.spread([old, new, small, unknown], NOW)
    assert new.virality == 1.0
    assert new.virality > old.virality > small.virality > unknown.virality == 0.0


def test_a_viral_reel_that_doesnt_fit_stays_below_one_that_does():
    fits = Reel("A", "", "", relevance=0.9, virality=0.1)
    viral = Reel("B", "", "", relevance=0.2, virality=1.0)
    both = Reel("C", "", "", relevance=0.9, virality=0.9)
    unrated = Reel("D", "", "", relevance=None, virality=0.5)
    ranked = research.rank([viral, unrated, fits, both])
    assert [r.code for r in ranked] == ["C", "A", "D", "B"]


def test_a_research_finds_rates_and_ranks_leaving_out_what_was_edited():
    llm = Planner()
    opened = []

    def planner():
        opened.append(1)
        return nullcontext(llm)

    def find(query, count):
        return [hit("USED01"), hit("SEEN01"), hit("ADAMS1"), hit("OTHER1")]

    def info(url):
        about = {
            "ADAMS1": ("Bryan Adams - Summer of 69 live", 900),
            "SEEN01": ("Bryan Adams Heaven, Rock in Rio", 300),
            "OTHER1": ("funny cat videos", 90_000),
        }
        caption, likes = about[research.code_of(url)]
        return {"uploader": "x", "description": caption, "like_count": likes}

    steps = []
    result = research.run(
        "Bryan Adams live",
        planner,
        used={"USED01"},
        seen={"SEEN01"},
        progress=lambda message, value: steps.append(value),
        find=find,
        info=info,
        pause=0,
    )
    # Edited, shown before and unrelated (a viral cat video) are all left out.
    assert [r.code for r in result.reels] == ["ADAMS1"]
    assert (result.used, result.repeats, result.unrelated) == (1, 1, 1)
    assert result.left_out == {"edited": 1, "shown before": 1, "didn't fit": 1}
    assert result.queries[0] == "Bryan Adams live" and result.brief == "Bryan Adams singing live"
    assert result.reels[0].relevance == 0.9 and result.considered == 2
    # The rating is asked with the brief, and the request as they wrote it.
    assert "Bryan Adams singing live (their words: Bryan Adams live)" in llm.asked[-1]
    assert len(opened) == 2  # the model holds the GPU only to plan and to rate
    assert steps == sorted(steps)


def test_one_account_fills_at_most_two_of_the_eight_but_a_song_may_come_again():
    def reel(code, handle, song, score, account=""):
        return Reel(code, "", "", handle=handle, account=account, song=song, score=score)

    ranked = [
        reel("A1", "attic", "Heaven - Bryan Adams", 0.9, "The Video Attic"),
        reel("A2", "attic", "Summer of 69 - Bryan Adams", 0.85, "Attic Two"),
        reel("A3", "attic", "Run to You - Bryan Adams", 0.8),  # a third from @attic
        reel("B1", "rockblog", "heaven – bryan adams", 0.75),  # another reel of Heaven
        reel("C1", "", "", 0.65, "No Handle"),  # known by its display name alone
        reel("C2", "", "", 0.6, "No Handle"),
        reel("C3", "", "", 0.55, "No Handle"),
        reel("D1", "", "", 0.5),  # nothing known of its account: no cap
        reel("D2", "", "", 0.45),
        reel("B2", "other", "Heaven - Bryan Adams", 0.42),  # a third reel of Heaven
        reel("E1", "vault", "Caruso - Lucio Dalla", 0.4),
        reel("E2", "vault", "Felicità - Al Bano", 0.3),
    ]
    picked, passed, cutoff = research.pick(ranked, count=8)
    assert [r.code for r in picked] == ["A1", "A2", "B1", "C1", "C2", "D1", "D2", "E1"]
    assert passed == {"same account": 2, "same song": 1} and cutoff == 0.3


def test_the_rated_song_and_artist_are_named_together():
    class Rater:
        def chat_json(self, messages, schema, **kwargs):
            first = {**NAMELESS, "n": 1, "relevance": 8, "song": "Heaven", "artist": "Bryan Adams"}
            return {"ratings": [first, {**NAMELESS, "n": 2, "relevance": 8, "artist": "Queen"}]}

    reels = [Reel("A", "", ""), Reel("B", "", "")]
    research.rate(Rater(), "80s rock", reels)
    assert [(r.song, r.artist) for r in reels] == [("Heaven - Bryan Adams", "Bryan Adams"),
                                                  ("", "Queen")]  # fmt: skip


def test_an_account_s_name_is_read_from_how_people_write_it():
    assert research.handle_of("@VoicesHQ") == "voiceshq"
    assert research.handle_of("https://www.instagram.com/the.vocal_vault/?hl=en") == (
        "the.vocal_vault"
    )
    assert research.handle_of("voiceshq ") == "voiceshq"
    assert research.handle_of("not an account!") is None


def test_presets_are_described_by_what_they_make():
    from agentic_editor.presets import load_presets
    from agentic_editor.settings import ROOT

    about = research.describe_presets(load_presets(ROOT / "presets"))
    assert "isolated vocals" in about["voicehq-9x16"]
    assert "Song: {song}" in about["voicehq-9x16"]
    assert "post caption in 'es'" in about["song-stories-es-9x16"]


class AccountPlanner(Planner):
    """Reads an account's reels into a summary, and rates with a song and a preset."""

    def chat_json(self, messages, schema, **kwargs):
        prompt = messages[-1]["content"]
        if "summary" in schema["properties"]:
            self.asked.append(prompt)
            return {"summary": "Isolated vocals of 80s rock singers, Bryan Adams most liked."}
        reply = super().chat_json(messages, schema, **kwargs)
        for rating, line in zip(reply.get("ratings", []), prompt.split("Reels:\n")[-1].split("\n"),
                                strict=False):  # fmt: skip
            rating.update(song=line.split("caption: ")[-1].split(" |")[0], matches="vocals",
                          preset="voicehq-9x16", preset_why="vocals only")  # fmt: skip
        return reply


def test_an_account_is_learned_from_its_own_reels():
    llm = AccountPlanner()

    def find(query, count):
        return [hit("OWN001"), hit("OWN002"), hit("OTHER1")]

    def info(url):
        code = research.code_of(url)
        channel = "voiceshq" if code.startswith("OWN") else "someone"
        likes = {"OWN001": 50, "OWN002": 900}.get(code, 10)
        return {"channel": channel, "description": f"vocals {code}", "like_count": likes}

    learned = research.learn("voiceshq", lambda: nullcontext(llm), lambda *a: None, find, info, 0)
    assert learned.own == ["OWN002", "OWN001"]  # best liked first
    assert learned.summary.startswith("Isolated vocals")
    assert learned.best[0] == {"code": "OWN002", "likes": 900, "caption": "vocals OWN002"}
    assert "900 likes: vocals OWN002" in llm.asked[-1]

    nobody = research.learn(
        "voiceshq", lambda: nullcontext(llm), lambda *a: None, find, lambda url: {}, 0
    )
    assert nobody == research.Learned("", [], [])


def test_a_research_for_an_account_finds_reels_like_its_own_but_not_its_own(all_instagram):
    llm = AccountPlanner()

    def find(query, count):
        return [hit("OWN001"), hit("OWN009"), hit("ADAMS1"), hit("ADAMS2")]

    def info(url):
        code = research.code_of(url)
        if code == "OWN009":  # one of its own the account's learning didn't find
            return {"channel": "voiceshq", "description": "Bryan Adams vocals"}
        return {"channel": "attic", "description": f"Bryan Adams {code}", "like_count": 100}

    context = research.Context(
        handle="voiceshq",
        summary="Isolated vocals of 80s rock singers.",
        presets={"voicehq-9x16": "Vocals only; isolated vocals", "podcast-9x16": "Podcast"},
        own={"OWN001"},
    )
    result = research.run(
        "", lambda: nullcontext(llm), set(), set(), lambda *a: None, find, info, 0, context
    )
    assert [r.code for r in result.reels] == ["ADAMS1", "ADAMS2"]
    assert result.left_out == {"the account's own": 2}
    plan_prompt, rate_prompt = llm.asked[0], llm.asked[-1]
    assert "@voiceshq" in plan_prompt and "voicehq-9x16: Vocals only" in plan_prompt
    assert "Isolated vocals of 80s rock singers" in rate_prompt
    first = result.reels[0]
    assert (first.song, first.preset, first.preset_why) == (
        "Bryan Adams ADAMS1",
        "voicehq-9x16",
        "vocals only",
    )
    assert result.queries[0] == "Bryan Adams live"  # no focus: the model's searches only


def test_feedback_steers_planning_and_rating_and_hidden_accounts_stay_out(all_instagram):
    llm = AccountPlanner()

    def find(query, count):
        return [hit("ADAMS1"), hit("ADAMS2"), hit("ADAMS3")]

    def info(url):
        code = research.code_of(url)
        channel = "spampage" if code == "ADAMS3" else "attic"
        return {"channel": channel, "description": f"Bryan Adams {code}", "like_count": 100}

    context = research.Context(
        liked=[research.taste_line("Heaven - Bryan Adams", "", "attic")],
        disliked=[
            research.taste_line("", "Bryan Adams karaoke cover", "covers", "Not the real singer")
        ],
        hidden={"spampage"},
    )
    result = research.run(
        "Bryan Adams",
        lambda: nullcontext(llm),
        set(),
        set(),
        lambda *a: None,
        find,
        info,
        0,
        context,
    )
    assert [r.code for r in result.reels] == ["ADAMS1", "ADAMS2"]
    assert result.left_out == {"hidden account": 1}
    for prompt in (llm.asked[0], llm.asked[-1]):  # planning, rating
        assert "liked before, which show their taste" in prompt
        assert ":\n- Heaven - Bryan Adams (@attic)" in prompt
        assert "- Bryan Adams karaoke cover (@covers): Not the real singer" in prompt
    # The owner wants variety: some searches go elsewhere, and unlike isn't rated lower.
    assert "the rest deliberately different ones" in llm.asked[0]
    assert "don't rate it lower for that" in llm.asked[-1]
    plain = Planner()
    research.plan(plain, "Bryan Adams")
    assert "liked before" not in plain.asked[0]  # no feedback, nothing said of it


def test_a_model_that_cant_plan_an_account_s_searches_leaves_its_name_and_presets():
    context = research.Context(handle="voiceshq", presets={"v": "Vocals only; isolated"})
    assert research.plan(Planner(broken=True), "", context) == (
        "",
        ["voiceshq", "Vocals only"],
        None,
    )


def test_a_research_the_engines_turned_away_says_so():
    def find(query, count):
        raise TimeoutError

    with pytest.raises(RuntimeError, match="didn't answer"):
        research.run(
            "x", lambda: nullcontext(Planner()), set(), set(), lambda *a: None, find, pause=0
        )


def test_an_empty_search_is_no_reels_but_a_failing_engine_is_a_failure(monkeypatch):
    from agentic_editor import websearch

    def engine(query, count, page=1):
        if query.endswith("busy"):
            raise TimeoutError("timed out")
        return []

    monkeypatch.setattr(websearch, "_engines", lambda: [("yahoo", engine)])
    reels, failed = research.search(["empty", "busy"], pause=0)
    assert reels == [] and failed == ["busy"]


def test_every_reel_gets_a_preset_to_edit_it_with():
    context = research.Context(presets={"voicehq-9x16": "vocals", "vocal-music-it-9x16": "it"})
    reels = [Reel("A", "", "", preset="vocal-music-it-9x16"), Reel("B", "", "")]
    research.suggest(reels, context)
    assert [r.preset for r in reels] == ["vocal-music-it-9x16"] * 2
    assert "chose most" in reels[1].preset_why
    alone = [Reel("C", "", "")]
    research.suggest(alone, context)
    assert alone[0].preset == "voicehq-9x16" and "first preset" in alone[0].preset_why


def test_questions_come_with_their_choices_each_once():
    context = research.Context(handle="voiceshq", summary="Isolated vocals.", presets={"v": "V"})
    llm = Planner()
    asked = research.ask(llm, "muje italian gaane", context)
    assert asked == [
        {"question": "Live or studio?", "choices": ["Live", "Studio"]},
        {"question": "Which era?", "choices": ["80s", "90s"]},
    ]
    assert "@voiceshq, which posts: Isolated vocals." in llm.asked[0]
    assert "Their request: muje italian gaane" in llm.asked[0]
    assert research.ask(Planner(broken=True), "x") == []  # the research goes on without


def test_the_answers_are_part_of_what_to_find():
    answers = [
        {"question": "Live or studio?", "answer": "Live"},
        {"question": "Which era?", "answer": "  "},
    ]
    assert research.with_answers("Bryan Adams", answers) == (
        "Bryan Adams\nTheir answers to the researcher's questions:\n- Live or studio? Live"
    )
    assert research.with_answers("", answers).startswith("Their answers")
    assert research.with_answers("Bryan Adams", []) == "Bryan Adams"


def test_a_model_that_cant_plan_searches_the_request_without_the_answers():
    asked = research.with_answers("Bryan Adams", [{"question": "Live?", "answer": "Live"}])
    assert research.plan(Planner(broken=True), asked) == ("", ["Bryan Adams"], None)
    context = research.Context(handle="voiceshq", presets={"v": "Vocals only; isolated"})
    answers_only = research.with_answers("", [{"question": "Live?", "answer": "Live"}])
    assert research.plan(Planner(broken=True), answers_only, context)[1][0] == "voiceshq"


def test_the_chat_is_told_each_pick_with_its_reasoning():
    from types import SimpleNamespace

    item = SimpleNamespace(
        rank=0, code="ADAMS1", url="https://www.instagram.com/reel/ADAMS1/", handle="attic",
        account="Attic", song="Heaven - Bryan Adams", relevance=0.9, why="live and loud",
        matches="live rock", preset="v", preset_why="vocals",
        likes=900, comments=12, per_day=30.5, virality=0.8, score=0.81, caption="Heaven, live 1985",
    )  # fmt: skip
    found = SimpleNamespace(
        brief="Bryan Adams live", handle="voiceshq", description="", queries=["Bryan Adams live"],
        answers=[{"question": "Live or studio?", "answer": "Live"}], left_out={"didn't fit": 3},
        considered=9, items=[item],
    )  # fmt: skip
    about = research.describe(found)
    assert "What was looked for: Bryan Adams live" in about
    assert "- Live or studio? Live" in about and "3 didn't fit" in about
    assert "#1 reel by @attic: song Heaven - Bryan Adams; fit 9/10 (live and loud)" in about
    assert "900 likes, 12 comments, 30.5 a day; viral 80%; score 0.81" in about
    reply = research.chat(Planner(), about, [("Editor", "hi")], "why #1?")
    assert reply.kind == "answer" and reply.reply == "#1 fits best: fits."


@pytest.mark.parametrize(
    ("link", "code"),
    [
        ("https://www.youtube.com/shorts/qOADrQfaGPY", "yt:qOADrQfaGPY"),
        ("https://youtube.com/shorts/qOADrQfaGPY?feature=share", "yt:qOADrQfaGPY"),
        ("https://www.youtube.com/watch?v=qOADrQfaGPY", "yt:qOADrQfaGPY"),  # edited from one
        ("https://youtu.be/qOADrQfaGPY", "yt:qOADrQfaGPY"),
        ("https://www.youtube.com/@ChiaraTomao", None),
    ],
)
def test_youtube_links_have_codes_too(link, code):
    assert research.code_of(link) == code
    if code:
        assert research.reel_url(code) == "https://www.youtube.com/shorts/qOADrQfaGPY"


def test_a_research_finds_youtube_shorts_too_but_never_videos():
    llm = Planner()
    asked = []

    def find(query, count):
        asked.append(query)
        if query.startswith("site:youtube.com/shorts"):
            return [
                {"href": "https://www.youtube.com/shorts/SHORT000001"},
                {"href": "https://www.youtube.com/shorts/LONGVIDEO01"},  # says it's longer
                {"href": "https://www.youtube.com/watch?v=WATCHVIDEO1"},  # a video: skipped
            ]
        return [hit("ADAMS1")]

    def info(url):
        if "SHORT000001" in url:
            return {"channel": "Chiara", "uploader_id": "@ChiaraTomao", "media_type": "short",
                    "duration": 30, "title": "Bryan Adams live", "description": "Summer of 69",
                    "view_count": 27885, "like_count": 320}  # fmt: skip
        if "LONGVIDEO01" in url:
            return {"channel": "Full", "uploader_id": "@full", "media_type": "video",
                    "duration": 600, "title": "Bryan Adams full concert"}  # fmt: skip
        return {"channel": "attic", "description": "Bryan Adams live", "like_count": 900}

    result = research.run(
        "Bryan Adams live", lambda: nullcontext(llm), set(), set(), lambda *a: None, find, info,
        0, sites=("instagram", "shorts"),
    )  # fmt: skip
    assert sorted(r.code for r in result.reels) == ["ADAMS1", "yt:SHORT000001"]
    assert result.left_out == {"not a Short": 1}
    assert {q.split(" ")[0] for q in asked} == {research.SITE, "site:youtube.com/shorts"}
    short = next(r for r in result.reels if r.short)
    assert (short.account, short.handle, short.views, short.likes) == (
        "Chiara",
        "chiaratomao",
        27885,
        320,
    )
    assert short.url == "https://www.youtube.com/shorts/SHORT000001"
    assert short.caption == "Bryan Adams live\nSummer of 69"
    rate_prompt = llm.asked[-1]
    assert "YouTube Short | account: Chiara" in rate_prompt
    assert "Instagram reel | account: attic" in rate_prompt


def test_a_research_can_search_x_for_posts_with_a_video():
    llm = Planner()
    asked = []

    def find(query, count):
        asked.append(query)
        if query.startswith("site:x.com"):
            return [
                {"href": "https://x.com/apriloverdosed/status/2118429544122307015"},
                {"href": "https://twitter.com/aqueenofmagic/status/2120637694032167172"},
                {"href": "https://x.com/someone"},  # a profile, not a post
            ]
        return [hit("ADAMS1")]

    def info(url):
        if "2118429544122307015" in url:
            return {"uploader": "zee", "uploader_id": "apriloverdosed", "duration": 25.7,
                    "description": "Bryan Adams live at Wembley", "view_count": 3831,
                    "like_count": 157, "width": 720, "height": 1280}  # fmt: skip
        if "2120637694032167172" in url:
            raise RuntimeError("No video could be found in this tweet")
        return {"channel": "attic", "description": "Bryan Adams live", "like_count": 900}

    result = research.run(
        "Bryan Adams live", lambda: nullcontext(llm), set(), set(), lambda *a: None, find, info,
        0, sites=("instagram", "x"),
    )  # fmt: skip
    assert sorted(r.code for r in result.reels) == ["ADAMS1", "x:2118429544122307015"]
    assert result.left_out == {"no video": 1}
    assert any(q.startswith("site:x.com video ") for q in asked)
    post = next(r for r in result.reels if r.on_x)
    assert (post.account, post.handle, post.views, post.likes, post.duration) == (
        "zee", "apriloverdosed", 3831, 157, 25.7,
    )  # fmt: skip
    assert post.url == "https://x.com/i/status/2118429544122307015"
    assert "X post | account: zee" in llm.asked[-1]
    # Its link, edited, counts as used by its code, whichever way it was written.
    assert research.code_of("https://twitter.com/apriloverdosed/status/2118429544122307015") == (
        "x:2118429544122307015"
    )
    assert research.code_of("https://x.com/i/status/2118429544122307015?s=20") == (
        "x:2118429544122307015"
    )


def test_a_post_with_a_few_videos_gives_its_first():
    reel = research.Reel("x:2116650098016825456", research.reel_url("x:2116650098016825456"), "q")

    def info(url):
        return {"_type": "playlist", "uploader": "matty", "uploader_id": "ffsmatty_",
                "like_count": 4323, "entries": [
                    {"duration": 90.4, "width": 946, "height": 720, "like_count": 4323},
                    {"duration": 18.5, "width": 962, "height": 720},
                ]}  # fmt: skip

    research.look_up([reel], info)
    assert (reel.duration, reel.width, reel.height) == (90.4, 946, 720)
    assert reel.handle == "ffsmatty_" and not reel.no_video


def test_a_daily_research_doesnt_search_x():
    assert "x" in research.SITES and "x" not in research.DAILY_SITES


def test_low_quality_reels_stay_out_and_sd_ranks_below_hd(all_instagram):
    llm = Planner()

    def find(query, count):
        return [hit("HDREEL001"), hit("SDREEL001"), hit("LOWREEL01")]

    sizes = {"HDREEL001": (1088, 1936), "SDREEL001": (540, 960), "LOWREEL01": (240, 426)}

    def info(url):
        code = research.code_of(url)
        width, height = sizes[code]
        formats = [
            {"width": width // 2, "height": height // 2, "tbr": 300},
            {"width": width, "height": height, "tbr": 2474.2},
            {"vcodec": "none", "tbr": 128},  # audio alone
        ]
        return {"channel": code.lower(), "description": "Bryan Adams live", "like_count": 900,
                "formats": formats}  # fmt: skip

    result = research.run(
        "Bryan Adams live", lambda: nullcontext(llm), set(), set(), lambda *a: None, find, info, 0
    )
    assert [r.code for r in result.reels] == ["HDREEL001", "SDREEL001"]
    assert result.left_out == {"low quality": 1}
    hd, sd = result.reels
    assert (hd.width, hd.height, hd.bitrate, hd.quality) == (1088, 1936, 2474.2, "HD")
    assert sd.quality == "SD" and sd.score < hd.score
    assert research.Reel(code="x", url="", query="").quality == ""  # not known


def test_a_research_looks_at_the_accounts_source_pages_too(all_instagram):
    llm = Planner()
    asked = []

    def find(query, count):
        asked.append(query)
        if query.endswith('"bestvocals"'):  # the source page, by name
            return [hit("PAGEREEL1"), hit("FANREEL01")]
        return [hit("ADAMS1")]

    def info(url):
        code = research.code_of(url)
        if code.startswith("yt:"):
            return {"channel": "Chiara", "uploader_id": "@ChiaraTomao", "title": "Bryan Adams",
                    "media_type": "short", "duration": 30}  # fmt: skip
        channel = {"PAGEREEL1": "bestvocals", "FANREEL01": "bestvocals_fans"}.get(code, "attic")
        return {"channel": channel, "description": f"Bryan Adams {code}", "like_count": 100}

    def channel(url, count):
        # Two pages share the 20 places of the 50 rated: 10 asked of each.
        assert url == "https://www.youtube.com/@ChiaraTomao/shorts" and count == 10
        return [{"url": "https://www.youtube.com/shorts/CHIARA00001", "title": "Bryan Adams live"},
                {"url": "https://www.youtube.com/watch?v=NOTASHORT01"}]  # fmt: skip

    context = research.Context(sources=["youtube:@ChiaraTomao", "instagram:bestvocals"])
    result = research.run(
        "Bryan Adams", lambda: nullcontext(llm), set(), set(), lambda *a: None, find, info, 0,
        context, channel=channel,
    )  # fmt: skip
    found = {r.code: r.query for r in result.reels}
    # The page's own reel and the channel's Short; the fan page found by the name isn't kept.
    assert found == {
        "yt:CHIARA00001": "from @ChiaraTomao",
        "PAGEREEL1": "from @bestvocals",
        "ADAMS1": "Bryan Adams live",
    }

    def broken(url, count):
        raise RuntimeError("channel gone")

    context = research.Context(sources=["youtube:@gone"])
    kept = research.run(
        "Bryan Adams", lambda: nullcontext(Planner()), set(), set(), lambda *a: None, find, info,
        0, context, channel=broken,
    )  # fmt: skip
    assert [r.code for r in kept.reels] == ["ADAMS1"]  # one page failing costs only its reels


def test_the_trend_radar_shows_fresh_fast_reels_and_songs_several_accounts_post():
    from types import SimpleNamespace

    now = datetime(2026, 10, 30, tzinfo=UTC)

    def item(code, handle, song, days_ago, per_day):
        posted = (now - timedelta(days=days_ago)).replace(tzinfo=None)  # as the database has it
        return SimpleNamespace(code=code, handle=handle, account="", song=song,
                               posted_at=posted, per_day=per_day)  # fmt: skip

    items = [
        item("A", "attic", "Heaven - Bryan Adams", 2, 900.0),
        item("B", "rockblog", "Heaven - Bryan Adams", 5, 300.0),
        item("A", "attic", "Heaven - Bryan Adams", 2, 900.0),  # found again: once
        item("C", "attic", "Summer of 69 - Bryan Adams", 1, 5000.0),
        item("D", "attic", "Summer of '69 - Bryan Adams", 3, 10.0),  # one account only
        item("E", "old", "Heaven - Bryan Adams", 30, 99999.0),  # posted too long ago
        SimpleNamespace(code="F", handle="x", account="", song="", posted_at=None, per_day=None),
    ]
    reels, songs = research.trends(items, now)
    assert [r.code for r in reels] == ["C", "A", "B", "D"]
    assert songs == [research.SongTrend("Heaven - Bryan Adams", 2, 2, 1200.0)]


def test_a_pdf_of_songs_is_read_and_each_song_searched_for():
    text = research.read_pdf(pdf(["1. Bryan Adams - Heaven (1984)", "Sopra: Il capolavoro"]))
    assert "Bryan Adams - Heaven" in text and "Sopra: Il capolavoro" in text
    entries = research.pdf_entries(Planner(), text)
    assert entries == [
        {"singer": "Bryan Adams", "song": "Heaven", "top": "Il capolavoro\ndel 1985",
         "bottom": "Seguici", "year": "1984"},
        {"singer": "Nobody", "song": "Nothing", "top": "", "bottom": "", "year": ""},
    ]  # fmt: skip

    asked = []

    def find(query, count):
        asked.append(query)
        if "Nobody" in query:
            return []
        return [hit("HEAVEN001"), hit("HEAVEN002"), hit("USED00001"), hit("CATS00001")]

    def info(url):
        code = research.code_of(url)
        about = "cat videos" if code.startswith("CATS") else "Bryan Adams Heaven live"
        return {"channel": code.lower(), "description": about, "like_count": 100}

    llm = Planner()
    given = research.run_pdf(
        entries, lambda: nullcontext(llm), {"USED00001"}, set(), lambda *a: None, find, info, 0
    )
    assert [(entry, r.code) for entry, r in given] == [(0, "HEAVEN001"), (0, "HEAVEN002")]
    assert any("Bryan Adams Heaven" in q for q in asked)
    assert "the song 'Heaven' by Bryan Adams" in llm.asked[-1]

    def down(query, count):
        raise TimeoutError

    with pytest.raises(RuntimeError, match="didn't answer"):
        research.run_pdf(
            entries, lambda: nullcontext(llm), set(), set(), lambda *a: None, down, pause=0
        )


@pytest.mark.parametrize(
    ("top", "bottom", "placed_top", "placed_bottom"),
    [
        # The model ran the "Bottom text:" line into the top.
        ("Live Aid 1985: the show\nFollow for more", "", "Live Aid 1985: the show",
         "Follow for more"),
        # Read right already: kept.
        ("Il successo del 1977", "Seguici", "Il successo del 1977", "Seguici"),
        # A label's second line stays with it; words the PDF doesn't have stay put.
        ("Mina at 32\nsinging live\nFollow for more", "Seguici", "Mina at 32\nsinging live",
         "Follow for more\nSeguici"),
    ],
)  # fmt: skip
def test_a_pdf_songs_words_go_above_or_below_as_the_pdf_labels_them(
    top, bottom, placed_top, placed_bottom
):
    text = "\n".join([
        "Songs - Top text: the best ones",  # a heading before the songs: not this song's
        "1) Queen - Bohemian Rhapsody", "Top text: Live Aid 1985: the show",
        "Bottom text: Follow for more",
        "2) Mina - Grande", "- Above: Mina at 32", "singing live", "Below: Follow for more",
        "3) Tozzi - Ti amo", "Sopra: Il successo del 1977", "Sotto: Seguici",
    ])  # fmt: skip
    song = {"Live": "Bohemian Rhapsody", "Il s": "Ti amo", "Mina": "Grande"}[top[:4]]
    entry = {"singer": "", "song": song, "top": top, "bottom": bottom}
    assert research.placed(entry, text) == {**entry, "top": placed_top, "bottom": placed_bottom}


def test_a_pdf_song_gets_up_to_four_reels_and_is_searched_again_when_none_fit():
    class Rater:
        def chat_json(self, messages, schema, **kwargs):
            reels = [line for line in messages[-1]["content"].split("\n") if line[:1].isdigit()]
            return {"ratings": [
                {**NAMELESS, "n": n, "relevance": 9, "why": "fits", "song": "Heaven",
                 "artist": "Bryan Adams"}
                for n, _ in enumerate(reels, 1)
            ]}  # fmt: skip

    asked = []

    def find(query, count):
        asked.append(query)
        if "Nobody" in query:
            # Nothing the first time; the second searches, with other words, find one.
            return [hit("NOTHING01")] if "performance" in query else []
        return [hit(f"HEAVEN00{n}") for n in range(6)]

    def info(url):
        code = research.code_of(url)
        return {"channel": code.lower(), "description": "Bryan Adams live", "like_count": 100}

    entries = [{"singer": "Bryan Adams", "song": "Heaven", "top": "", "bottom": ""},
               {"singer": "Nobody", "song": "Nothing", "top": "", "bottom": ""}]  # fmt: skip
    given = research.run_pdf(
        entries, lambda: nullcontext(Rater()), set(), set(), lambda *a: None, find, info, 0
    )
    assert [(e, r.code) for e, r in given] == [
        (0, "HEAVEN000"), (0, "HEAVEN001"), (0, "HEAVEN002"), (0, "HEAVEN003"), (1, "NOTHING01")
    ]  # fmt: skip
    # Heaven's reels fitted at once: it was searched for once.
    assert not any("Heaven" in q and "performance" in q for q in asked)


def _listing():
    return [
        {"number": n, "section": f"{d}-{d + 9}", "song": f"Song {d} {n}",
         "singer": "Armando Manzanero" if n == 2 else f"Singer {n}", "year": str(d + n),
         "lines": [f"Line {n}"], "labelled": {}}
        for d in (1960, 1970, 1980)
        for n in range(1, 6)
    ]  # fmt: skip


class _Planner:
    def __init__(self, pick, kept=None):
        self.pick, self.kept, self.prompts = pick, kept, []

    def chat_json(self, messages, schema, temperature=0.0):
        self.prompts.append(messages[0]["content"])
        return self.pick if len(self.prompts) == 1 else {"keep": self.kept}


def test_a_persons_words_about_a_pdf_list_become_checked_choices():
    from agentic_editor import research

    planner = _Planner({
        "sections": ["1960-1969", "1970-1979", "the 2000s"], "first": 3, "last": 0,
        "year_from": 0, "year_to": 0, "judge": "", "swap": False, "line": "top",
        "presets": {"1960-1969": "p60", "1970-1979": "made-up"},
        "understood": "60s y 70s, del 3 en adelante",
    })  # fmt: skip
    chosen = research.pdf_choose(
        planner, "sirf 60s aur 70s, top 2 ho chuke", _listing(), {"p60": "Sixties"}
    )
    # Sections, numbers and years are applied in code; names that aren't there are dropped.
    assert chosen["keep"] == [2, 3, 4, 7, 8, 9]
    assert chosen["presets"] == {"1960-1969": "p60"} and chosen["line"] == "top"
    assert "1980-1989 (1-5)" in planner.prompts[0] and "p60: Sixties" in planner.prompts[0]
    assert len(planner.prompts) == 1  # nothing to judge song by song


def test_what_only_knowing_each_song_tells_is_judged_song_by_song():
    from agentic_editor import research

    planner = _Planner({
        "sections": [], "first": 1, "last": 0, "year_from": 1972, "year_to": 1985,
        "judge": "leave out Armando Manzanero", "swap": False, "line": "bottom",
        "presets": {}, "understood": "",
    }, kept=[5, 7, 8, 99])  # fmt: skip
    chosen = research.pdf_choose(planner, "72 se 85 tak, Manzanero nahi", _listing(), {})
    # Years 1972-1985 leave 1970s 2-5 and 1980s 1-5; the judge keeps only what it was shown.
    assert chosen["keep"] == [7, 8] and chosen["line"] == "bottom"
    assert "leave out Armando Manzanero" in planner.prompts[1]
    assert "6 | 1970-1979 | 2 | Song 1970 2 | Armando Manzanero | 1972" in planner.prompts[1]


def test_any_pdf_the_rule_cant_read_is_read_by_the_model_whole(monkeypatch):
    from agentic_editor import research

    monkeypatch.setattr(research, "LIST_WINDOW", 60)
    monkeypatch.setattr(research, "LIST_OVERLAP", 25)
    text = "Intro words here\n" + "\n".join(f"Row {n}: some song text {n}" for n in range(6))
    windows = research._windows(text)
    assert len(windows) > 1 and all(len(w) <= 60 + 30 for w in windows)

    class Reader:
        def __init__(self):
            self.calls = 0

        def chat_json(self, messages, schema, temperature=0.0):
            self.calls += 1
            row = lambda n, words: {"section": "", "number": 0, "song": f"Song {n}",  # noqa: E731
                                    "singer": "Singer", "year": "1985" if n else "85",
                                    "words": words, "top": "", "bottom": ""}  # fmt: skip
            # Each window reads song 0 again, the first time cut short.
            return {"entries": [row(0, "cut" if self.calls == 1 else "the whole line"),
                                row(self.calls, "")]}  # fmt: skip

    reader = Reader()
    listing = research.pdf_listing(reader, text)
    assert listing[0]["lines"] == ["the whole line"]  # the fuller reading stays
    assert listing[0]["year"] == "" and listing[1]["year"] == "1985"
    assert [e["number"] for e in listing] == list(range(1, len(listing) + 1))
    assert {e["section"] for e in listing} == {"All"} and reader.calls == len(windows)


def test_a_list_of_anything_is_searched_as_itself_not_as_a_song():
    from contextlib import nullcontext

    from agentic_editor import research

    asked, wishes = [], []

    def find(query, count):
        asked.append(query)
        return [hit("TOPGUN")]

    class Rater(Planner):
        def chat_json(self, messages, schema, **kwargs):
            wishes.append(messages[-1]["content"])
            return super().chat_json(messages, schema, **kwargs)

    entries = [{"song": "Top Gun", "singer": "Tony Scott", "top": "", "bottom": ""}]
    research.run_pdf(entries, lambda: nullcontext(Rater()), set(), set(), lambda *a: None,
                     find, lambda url: {"description": "Top Gun"}, 0, kind="films")  # fmt: skip
    assert "Top Gun Tony Scott" in asked[0] and not any("live" in q for q in asked)
    assert any("one of a list of films" in w for w in wishes)
    assert research.is_songs("canciones") and not research.is_songs("military aircraft")
    assert research.guess_kind("The 600 best Spanish-language songs") == "songs"
    assert research.guess_kind("Top 100 fighter jets of all time") == "items"


def test_a_pdf_title_read_as_a_section_and_by_words_are_tidied():
    from agentic_editor import research

    class Reader:
        def chat_json(self, messages, schema, temperature=0.0):
            row = lambda section, song, by: {"section": section, "number": 1, "song": song,  # noqa: E731
                                             "singer": by, "year": "", "words": "",
                                             "top": "", "bottom": ""}  # fmt: skip
            return {"entries": [row("My favourite war films", "Saving Private Ryan",
                                    "directed by Steven Spielberg"),
                                row("", "Dunkirk", "Christopher Nolan"),
                                row("", "Top Gun", "by Tony Scott")]}  # fmt: skip

    listing = research.pdf_listing(Reader(), "War films\nSaving Private Ryan")
    assert [(e["section"], e["number"], e["song"], e["singer"]) for e in listing] == [
        ("All", 1, "Saving Private Ryan", "Steven Spielberg"),
        ("All", 2, "Dunkirk", "Christopher Nolan"),
        ("All", 3, "Top Gun", "Tony Scott"),
    ]


def test_one_artist_fills_two_places_first_and_more_only_when_places_are_left():
    def reel(code, artist, score):
        return Reel(code, "", "", handle=code.lower(), artist=artist, score=score)

    ranked = [reel(f"Q{n}", "Queen", 0.9 - n / 100) for n in range(5)] + [
        reel("A1", "Bryan Adams", 0.5),
        reel("L1", "Laura Pausini", 0.4),
    ]
    picked, passed, _ = research.pick(ranked, count=4)
    assert [r.code for r in picked] == ["Q0", "Q1", "A1", "L1"]
    assert passed == {"same artist": 3}
    # 15 places and too few artists: the best of Queen fill them, four of hers at most.
    picked, passed, _ = research.pick(ranked)
    assert [r.code for r in picked] == ["Q0", "Q1", "A1", "L1", "Q2", "Q3"]
    assert passed == {"same artist": 1}


def test_a_featured_singer_doesnt_make_another_song_or_artist():
    def reel(code, song, artist, score):
        return Reel(code, "", "", handle=code.lower(), song=song, artist=artist, score=score)

    ranked = [
        reel("J1", "Faithfully - Journey", "Journey", 0.9),
        reel("J2", "Faithfully - Journey (feat. Steve Perry)", "Journey (feat. Steve Perry)", 0.8),
        reel("J3", "Faithfully – Journey ft. Steve Perry", "Journey ft. Steve Perry", 0.7),
        reel("B1", "Livin' on a Prayer - Bon Jovi", "Bon Jovi", 0.6),
    ]
    picked, passed, _ = research.pick(ranked)
    assert [r.code for r in picked] == ["J1", "J2", "B1"] and passed == {"same song": 1}


def test_an_artist_asked_for_by_name_may_fill_the_research_a_song_still_twice():
    def reel(code, song, score):
        return Reel(code, "", "", handle=code.lower(), song=song, artist="Adele", score=score)

    ranked = [reel(f"A{n}", f"Song {n // 2} - Adele", 0.9 - n / 100) for n in range(8)]
    ranked.append(reel("A9", "Song 0 - Adele", 0.5))  # a third reel of one song
    picked, passed, _ = research.pick(ranked, asked="Adele ke best live songs")
    assert len(picked) == 8 and passed == {"same song": 1}
    picked, _, _ = research.pick(ranked, count=2, asked="female pop singers live")
    assert len(picked) == 2  # not asked for by name: two of her first
    picked, _, _ = research.pick(ranked, asked="female pop singers live")
    assert len(picked) == 4  # and four when the places would stay empty


def test_source_pages_get_40_of_every_100_shown_the_searches_60():
    def reel(code, score, source="", artist=""):
        handle = "gira" if source else code.lower()
        return Reel(code, "", "", handle=handle, artist=artist, score=score, source=source)

    # One page, all one singer, all better than the searches' reels.
    page = [reel(f"P{n}", 0.99 - n / 100, "instagram:gira", "Mina") for n in range(10)]
    searched = [reel(f"S{n}", 0.8 - n / 100) for n in range(12)]
    picked, passed, cutoff = research.pick(page + searched, count=15, sourced=6)
    codes = [r.code for r in picked]
    # 6 from the page though it is one account of one singer; 9 from the searches.
    assert codes == [f"P{n}" for n in range(6)] + [f"S{n}" for n in range(9)]
    assert passed == {} and cutoff == pytest.approx(0.93)  # P6, the best left

    # A page with too few: the searches fill its places; and the other way round.
    picked, _, _ = research.pick(page[:2] + searched, count=15, sourced=6)
    assert [r.code for r in picked] == ["P0", "P1"] + [f"S{n}" for n in range(12)]
    picked, _, _ = research.pick(page + searched[:3], count=15, sourced=6)
    assert [r.code for r in picked] == [f"P{n}" for n in range(6)] + ["S0", "S1", "S2"] + [
        f"P{n}" for n in range(6, 10)
    ]

    # Two pages share the 6 places, 3 each; a song still comes twice at most.
    other = [reel(f"Q{n}", 0.97 - n / 100, "youtube:@q") for n in range(5)]
    for r in other:
        r.handle = "q"
    picked, passed, _ = research.pick(page + other + searched, count=15, sourced=6)
    handles = [r.handle for r in picked]
    assert handles.count("gira") == 3 and handles.count("q") == 3
    assert passed == {"same account": 7}  # P3 to P9: the first page had its 3

    # Without source pages nothing changes: two of one account.
    picked, _, _ = research.pick(page + searched, count=15)
    assert sum(r.handle == "gira" for r in picked) == 2


def test_a_research_with_a_source_page_rates_20_of_its_reels_and_shows_6(all_instagram):
    llm = Planner()

    def find(query, count):
        if query.endswith('"gira"'):  # the source page, by name
            return [hit(f"GIRA{n:05}") for n in range(40)]
        return [hit(f"WEB{n:06}") for n in range(40)]

    def info(url):
        code = research.code_of(url)
        likes = 1000 - int(code[-2:])
        owner = "gira" if code.startswith("GIRA") else code.lower()
        return {"channel": owner, "description": f"Bryan Adams {code}", "like_count": likes}

    context = research.Context(sources=["instagram:gira"])
    result = research.run(
        "Bryan Adams", lambda: nullcontext(llm), set(), set(), lambda *a: None, find, info, 0,
        context,
    )  # fmt: skip
    assert result.considered == research.MAX_REELS == 50
    assert len(result.reels) == research.SHOWN == 15
    assert sum(r.source == "instagram:gira" for r in result.reels) == 6


def song(vid, title, channel, duration=240, verified=True, **more):
    """A video as YouTube's search lists it (yt-dlp, flat)."""
    return {"id": vid, "url": f"https://www.youtube.com/watch?v={vid}", "title": title,
            "channel": channel, "channel_is_verified": verified, "duration": duration,
            "view_count": 1_000_000, **more}  # fmt: skip


class SongPlanner(Planner):
    """Rates as Planner does, and says a TV show's medley isn't a song's video to edit."""

    def chat_json(self, messages, schema, **kwargs):
        reply = super().chat_json(messages, schema, **kwargs)
        if "ratings" in reply:
            lines = [ln for ln in messages[-1]["content"].split("\n") if ln[:1].isdigit()]
            for rating, line in zip(reply["ratings"], lines, strict=True):
                rating["usable"] = "Late Late Show" not in line
        return reply


SONGS_FOUND = [
    song("SONGOWN0001", "Bryan Adams - Summer Of 69 (Official Video)", "Bryan Adams"),
    song("SONGLABEL01", "Bryan Adams Heaven Full Video Song", "T-Series"),
    song("SONGVEVO001", "Run To You", "BryanAdamsVEVO", verified=None),
    song("SONGTOPIC01", "Heaven", "Bryan Adams - Topic"),  # a still picture
    song("SONGFAN0001", "Bryan Adams - Heaven", "Bryan Adams Fan", verified=None),
    song("SONGJUKEBOX", "Bryan Adams Jukebox | Best Of", "T-Series", duration=3000),
    song("SONGLYRICS1", "Bryan Adams - Heaven (Lyrics)", "Lyrics Hub"),
    song("SONGLIVE001", "Bryan Adams live", "Bryan Adams", duration=None, live_status="is_live"),
    song("SONGSHORTED", "Bryan Adams Heaven", "T-Series", duration=150),  # its page: a Short
    song("SONGTVSHOW1", "Bryan Adams - Heaven | The Late Late Show", "The Late Late Show"),
    {"id": "SHORT000009", "url": "https://www.youtube.com/shorts/SHORT000009",
     "title": "Bryan Adams", "channel": "Bryan Adams", "channel_is_verified": True},
]  # fmt: skip


def song_info(url):
    vid = url.rsplit("=", 1)[1]
    listed = next(e for e in SONGS_FOUND if e["id"] == vid)
    return {"channel": listed["channel"], "channel_is_verified": listed["channel_is_verified"],
            "uploader_id": "@" + listed["channel"].replace(" ", ""), "title": listed["title"],
            "description": "Bryan Adams", "duration": listed["duration"], "like_count": 5000,
            "media_type": "short" if vid == "SONGSHORTED" else "video",
            "formats": [{"width": 3840, "height": 2160, "tbr": 9000}]}  # fmt: skip


def test_whole_songs_are_found_on_youtube_on_the_singers_or_a_labels_channel():
    llm = SongPlanner()
    asked = []

    def songs(query, count):
        asked.append((query, count))
        return SONGS_FOUND

    def find(query, count):
        raise AssertionError("whole songs aren't searched with the engines")

    result = research.run(
        "Bryan Adams songs reels", lambda: nullcontext(llm), set(), set(), lambda *a: None,
        find, song_info, 0, sites=("songs",), songs=songs,
    )  # fmt: skip
    assert sorted(r.code for r in result.reels) == ["yt:SONGLABEL01", "yt:SONGOWN0001",
                                                     "yt:SONGVEVO001"]  # fmt: skip
    assert result.left_out == {
        "not a song's video": 4,  # the jukebox, the lyrics, the stream, the Short's page
        "not the artist's or a label's channel": 2,  # the Topic one, the fan's
        "not a song video to edit": 1,  # the model's word on the TV show's medley
    }
    assert asked == [("Bryan Adams live", 40), ("summerof69", 40)]  # YouTube's first pages
    first = next(r for r in result.reels if r.code == "yt:SONGOWN0001")
    assert first.url == "https://www.youtube.com/watch?v=SONGOWN0001" and first.full
    assert (first.kind, first.channel_kind, first.duration, first.quality) == (
        "YouTube song (whole video)", "own", 240.0, "HD")  # fmt: skip
    kinds = {r.code: r.channel_kind for r in result.reels}
    assert kinds["yt:SONGLABEL01"] == "label" and kinds["yt:SONGVEVO001"] == "own"
    rate_prompt = llm.asked[-1]
    assert "YouTube song (whole video) | account: T-Series" in rate_prompt
    assert "SONGJUKEBOX" not in str(llm.asked)  # never looked up nor rated


def test_a_search_for_reels_is_asked_of_youtube_without_reel_words():
    assert research.song_query("Arijit Singh viral reels live") == "Arijit Singh live"
    assert research.song_query("Atif Aslam sad lyrics status") == "Atif Aslam sad"
    assert research.song_query("instagram reels") == "instagram reels"  # nothing left: as it was


@pytest.mark.parametrize(
    ("channel", "verified", "title", "kind"),
    [
        ("Bryan Adams", True, "Bryan Adams - Heaven (Official Video)", "own"),
        ("Ricchi e Poveri Official", True, "Ricchi E Poveri - Sarà perché ti amo", "own"),
        ("SonyMusicIndiaVEVO", None, "Sitaare", "own"),
        ("T-Series", True, "Tum Hi Ho Full Video", "label"),
        ("Zee Music Company", True, "Qaafirana 8K Video", "label"),
        ("The Late Late Show", True, "Bryan Adams Medley | The Late Late Show", ""),
        ("Umberto Tozzi Official", True, "Gloria", ""),  # the model's artist tells
        ("Bryan Adams - Topic", True, "Heaven", None),
        ("ARIJIT SINGH JABRA FAN", None, "Arijit Singh - Kesariya", None),
        ("", True, "Heaven", None),
    ],
)
def test_a_songs_channel_is_known_by_its_name_badge_and_title(channel, verified, title, kind):
    assert research.channel_kind(channel, verified, title) == kind


@pytest.mark.parametrize(
    ("title", "duration", "fit"),
    [
        ("BTS (방탄소년단) 'Dynamite' Official MV", 230, True),
        ("Status Quo - Rockin' All Over The World", 220, True),
        ("Kesariya - Full Video | Brahmāstra", 268, True),
        ("Kesariya (Lyrical) | Brahmāstra", 268, False),
        ("Kesariya Full Audio Song", 268, False),
        ("Arijit Singh Jukebox", 3000, False),
        ("Kesariya", 60, False),  # a clip
        ("Kesariya (Slowed + Reverb)", 300, False),
        ("Atif Aslam Mashup 2", 300, False),
        ("Juda Hoke Bhi (Lo-fi Mix) - Atif Aslam", 259, False),
        ("Woh Lamhe — Atif Aslam, but she sang it back | EDM Remix", 311, False),
        ("Twin Strings - Tribute to Atif Aslam (Sing-along Session)", 307, False),
        ("Kya Hua Tera Wada | Atif Aslam (Ai Cover)", 240, False),
    ],
)
def test_only_a_songs_own_video_is_taken(title, duration, fit):
    link = "https://www.youtube.com/watch?v=x"
    assert (research.not_a_song(link, title, duration) == "") is fit


def test_the_model_judges_a_verified_channel_it_doesnt_know_by_the_singer_it_names():
    def reel(channel, artist, usable=True, kind=""):
        return Reel("yt:" + channel[:11].ljust(11, "x"), "", "", account=channel, artist=artist,
                    full=True, usable=usable, channel_kind=kind)  # fmt: skip

    named = reel("Umberto Tozzi Official", "Umberto Tozzi")
    trusted = reel("Jasleen Royal", "Arijit Singh")
    trusted.title = "Heeriye (Official Video) Jasleen Royal ft Arijit Singh"
    reupload = reel("Ivan Vasconcelos", "Laura Pausini")  # verified, and the model said yes
    reupload.title = "DARE TO LIVE (VIVERE) - LAURA PAUSINI & ANDREA BOCELLI - (2009)"
    refused = reel("Mirchi Plus", "Arijit Singh", usable=False, kind="label")
    unjudged = reel("Some Channel", "", usable=None)
    research.judge_songs([named, trusted, reupload, refused, unjudged])
    assert (named.channel_kind, named.unfit) == ("own", "")
    assert (trusted.channel_kind, trusted.unfit) == ("judged", "")
    assert reupload.unfit == research.OFF_CHANNEL
    assert refused.unfit == unjudged.unfit == research.NOT_USABLE


def test_a_label_channel_gives_up_to_five_songs_and_a_singer_asked_for_all():
    def songs(channel, artist=None):
        return [Reel(f"yt:{channel[:3]}{n:08d}", "", "", account=channel, full=True,
                     song=f"Song {n}", artist=artist or f"Singer {n}", score=1 - n / 100)
                for n in range(8)]  # fmt: skip

    picked, passed, _ = research.pick(songs("T-Series"), 30)
    assert len(picked) == 5 and passed == {"same account": 3}
    picked, passed, _ = research.pick(
        songs("Arijit Singh", "Arijit Singh"), 30, asked="Arijit Singh ke gaane"
    )
    assert len(picked) == 8 and passed == {}
    reels = [Reel(f"IG{n:06d}", "", "", account="page", score=1 - n / 100) for n in range(4)]
    assert len(research.pick(reels, 30)[0]) == 2  # a page's reels still two at most
    # Of one singer not asked for, on many channels: four songs, where reels have two.
    eros = [Reel(f"yt:EROS{n:07d}", "", "", account=f"channel {n}", full=True, song=f"Song {n}",
                 artist="Eros Ramazzotti", score=1 - n / 100) for n in range(6)]  # fmt: skip
    picked, passed, _ = research.pick(eros, 4)
    assert len(picked) == 4 and passed == {}
    mina = Reel("yt:OTHER000001", "", "", account="x", full=True, artist="Mina", score=0.1)
    picked, passed, _ = research.pick([*eros, mina], 5)
    assert [r.artist for r in picked][-1] == "Mina" and passed == {"same artist": 2}
    assert len(research.pick(eros, 30)[0]) == 6  # places left: more of him, up to eight
    for r in eros:
        r.full, r.code = False, r.code[3:]
    assert len(research.pick(eros, 5)[0]) == 4  # reels: two, then up to four


def test_with_whole_songs_more_are_rated_and_shown():
    many = [song(f"MANY{n:07d}", f"Singer {n} - Song {n}", f"Singer {n}") for n in range(150)]
    looked = []

    def info(url):
        looked.append(url)
        n = int(url[-7:])
        return {"channel": f"Singer {n}", "channel_is_verified": True,
                "title": f"Singer {n} - Song {n}", "description": "Bryan Adams",
                "duration": 240, "media_type": "video", "like_count": 1000 + n}  # fmt: skip

    result = research.run(
        "Bryan Adams", lambda: nullcontext(Planner()), set(), set(), lambda *a: None,
        lambda q, c: [], info, 0, sites=("songs",), songs=lambda q, c: many,
    )  # fmt: skip
    assert len(looked) == research.SONGS_REELS == 120
    assert len(result.reels) == research.SONGS_SHOWN == 30


def test_a_source_channel_gives_its_whole_songs_when_they_are_searched_for():
    asked = []

    def channel(url, count):
        asked.append(url)
        if url.endswith("/videos"):
            return [{"url": "https://www.youtube.com/watch?v=CHANSONG001", "title": "Heaven",
                     "duration": 250},
                    {"url": "https://www.youtube.com/watch?v=CHANSTREAM1", "title": "Live now",
                     "duration": None, "live_status": "was_live"}]  # fmt: skip
        return [{"url": "https://www.youtube.com/shorts/CHANSHORT01", "title": "Heaven"}]

    found = research.from_sources(["youtube:@BryanAdams"], channel=channel, each=5, songs=True)
    assert [(r.code, r.full, r.channel_kind, r.url) for r in found] == [
        ("yt:CHANSHORT01", False, "", "https://www.youtube.com/shorts/CHANSHORT01"),
        ("yt:CHANSONG001", True, "source", "https://www.youtube.com/watch?v=CHANSONG001"),
    ]
    assert asked == ["https://www.youtube.com/@BryanAdams/shorts",
                     "https://www.youtube.com/@BryanAdams/videos"]  # fmt: skip
    assert len(research.from_sources(["youtube:@BryanAdams"], channel=channel)) == 1


def test_a_pdf_song_can_be_found_as_its_whole_video():
    entries = [{"song": "Summer Of 69", "singer": "Bryan Adams"}]
    given = research.run_pdf(
        entries, lambda: nullcontext(SongPlanner()), set(), set(), lambda *a: None,
        lambda q, c: [], song_info, 0, sites=("songs",), songs=lambda q, c: SONGS_FOUND,
    )  # fmt: skip
    codes = [r.code for _, r in given]
    # Only the three a reel can be edited from, of the ten YouTube listed.
    assert sorted(codes) == ["yt:SONGLABEL01", "yt:SONGOWN0001", "yt:SONGVEVO001"]
    assert all(research.kind_of(c, f"https://www.youtube.com/watch?v={c[3:]}").startswith(
        "YouTube song") for c in codes)  # fmt: skip


def test_a_youtube_code_is_a_whole_song_by_its_link():
    watch, short = "https://www.youtube.com/watch?v=abc", "https://www.youtube.com/shorts/abc"
    assert research.kind_of("yt:abc", watch) == "YouTube song (whole video)"
    assert research.kind_of("yt:abc", short) == research.kind_of("yt:abc") == "YouTube Short"
    assert research.song_url("yt:abc") == watch


def test_the_searches_are_taken_in_turn_so_the_first_dont_fill_what_is_looked_up():
    def find(query, count):
        first = query.split()[-1]
        return [hit(f"{first}{n:05}") for n in range(30)]

    reels, _ = research.search(["Ana", "Juan", "Luis"], find, 0)
    assert [r.code for r in reels[:6]] == ["Ana00000", "Juan00000", "Luis00000",
                                           "Ana00001", "Juan00001", "Luis00001"]  # fmt: skip
    assert [r.query for r in reels[:3]] == ["Ana", "Juan", "Luis"] and len(reels) == 90
    # A reel two searches find keeps the first that reached it.
    both = research.search(
        ["Ana", "Ana again"],
        lambda q, c: [hit("SAME1"), hit(q.split(" ", 1)[1].replace(" ", "") + "XX")],
        0,
    )
    assert [(r.code, r.query) for r in both[0]] == [("SAME1", "Ana"), ("AnaXX", "Ana"),
                                                    ("AnaagainXX", "Ana again")]  # fmt: skip


def test_a_singers_own_channel_a_search_turns_up_gives_its_latest_songs_too():
    # The search names the singer, so the verified "Bryan Adams" is their own channel,
    # though the title doesn't say "Bryan Adams - ...".
    own = song("ADAMSHEAVEN", "Heaven", "Bryan Adams", channel_url="https://www.youtube.com/@ba")
    fan = song("FANCOPY0001", "Bryan Adams - Heaven", "BA Fans", verified=None,
               channel_url="https://www.youtube.com/@fans")  # fmt: skip
    listed = []

    def channel(url, count):
        listed.append((url, count))
        return [{"url": "https://www.youtube.com/watch?v=ADAMSRUNTOU", "title": "Run To You",
                 "duration": 280, "channel": None},
                {"url": "https://www.youtube.com/watch?v=ADAMSJUKEBX", "title": "Jukebox",
                 "duration": 3000}]  # fmt: skip

    def info(url):
        vid = url.rsplit("=", 1)[1]
        mine = vid.startswith("ADAMS")
        return {"channel": "Bryan Adams" if mine else "BA Fans", "channel_is_verified": mine,
                "title": vid, "duration": 280, "description": "Bryan Adams",
                "media_type": "video", "like_count": 100}  # fmt: skip

    result = research.run(
        "Bryan Adams", lambda: nullcontext(SongPlanner()), set(), set(), lambda *a: None,
        lambda q, c: [], info, 0, sites=("songs",), channel=channel,
        songs=lambda q, c: [own, fan],
    )  # fmt: skip
    assert listed == [("https://www.youtube.com/@ba/videos", research.OWN_SONGS)]
    found = {r.code: (r.query, r.channel_kind, r.account) for r in result.reels}
    assert found == {
        "yt:ADAMSHEAVEN": ("Bryan Adams live", "own", "Bryan Adams"),
        "yt:ADAMSRUNTOU": ("Bryan Adams's own channel", "own", "Bryan Adams"),
    }


def test_instagram_takes_at_most_a_tenth_of_what_a_research_shows():
    llm = Planner()

    def find(query, count):
        n = abs(hash(query)) % 1000
        if query.startswith("site:youtube.com/shorts"):
            return [{"href": f"https://www.youtube.com/shorts/S{n:03d}{i:07d}"} for i in range(12)]
        return [hit(f"IG{n:03d}{i:05d}") for i in range(12)]

    def info(url):
        code = research.code_of(url)
        if code.startswith(research.YOUTUBE):
            return {"channel": code, "uploader_id": "@" + code[3:], "media_type": "short",
                    "duration": 30, "title": "Bryan Adams live", "like_count": 500}  # fmt: skip
        return {"channel": code.lower(), "description": "Bryan Adams live", "like_count": 900}

    looked = []

    def counting(url):
        looked.append(url)
        return info(url)

    result = research.run(
        "Bryan Adams live", lambda: nullcontext(llm), set(), set(), lambda *a: None, find,
        counting, 0, sites=("instagram", "shorts"),
    )  # fmt: skip
    instagram = [r for r in result.reels if r.on_instagram]
    assert len(result.reels) == research.SHOWN
    assert len(instagram) == max(1, int(research.SHOWN * research.INSTAGRAM_SHOWN)) == 1
    assert result.left_out["Instagram's share"] >= 1
    # Most of what is looked up is YouTube's, though the engines found as many reels.
    assert sum("instagram.com" in u for u in looked) <= round(research.MAX_REELS * 0.2)


def test_instagram_few_keeps_youtube_s_order_and_instagram_s_room():
    reels = [Reel(f"IG{i}", "", "") for i in range(30)] + [
        Reel(f"yt:Y{i:010d}", "", "") for i in range(30)
    ]
    kept = research.instagram_few(reels, 20)
    assert len(kept) == 20 and sum(r.on_instagram for r in kept) == 4  # 20% of 20
    assert [r.code for r in kept if r.youtube] == [f"yt:Y{i:010d}" for i in range(16)]


def test_still_pictures_ai_and_lyric_edits_are_left_out_before_rating():
    def short(title, caption=""):
        return Reel("yt:S0000000001", "", "", title=title, caption=f"{title}\n{caption}")

    about = "Quimbara\nProvided to YouTube by Universal Music Group\n\nQuimbara"
    track = Reel("yt:Q0000000001", "", "", full=True, title="Quimbara", caption=about)
    assert research.not_wanted(track, music=True) == research.STILL
    assert research.not_wanted(short("Como la Flor / Selena AI Shorts"), False) == research.AI_MADE
    assert research.not_wanted(short("Selena #ai #music"), True) == research.AI_MADE
    # Someone asking for AI pictures gets them.
    assert research.not_wanted(short("Selena AI Shorts"), False, wants_ai=True) == ""
    for title in ("Como La Flor - Selena #lyrics", "Top 10 Italian Songs of the 80s",
                  "best Italian Songs From 80s", "Ricchi E Poveri Keyboard Cover",
                  "WHICH 1980 CONCERT WOULD YOU GO TO?"):  # fmt: skip
        assert research.not_wanted(short(title), music=True) == research.NOT_PERFORMED, title
    # A singer singing stays; a ranking is fine where it isn't music.
    assert research.not_wanted(short("Ricchi E Poveri LIVE 1983 Sara perche ti amo"), True) == ""
    assert research.not_wanted(short("Top 5 special forces of Latin America"), False) == ""
    # Whole songs' titles are judged by NOT_A_SONG instead; an Instagram reel is never "still".
    assert research.not_wanted(Reel("C0DE", "", "", caption="Provided to YouTube by X"), True) == ""


def test_ai_baby_researches_leave_out_tiktok_and_youtube_videos_under_45_seconds():
    # The two requests the rule was asked for, as they were stored, and ones it isn't for.
    for wanted in (
        "ai video for baby AI-generated videos featuring cute babies or infants.",
        " Find viral, high-action slapstick reels of joyful, laughing AI babies",
        "AI bachche wali videos",
    ):
        assert research.wants_ai_babies(wanted), wanted
    for wanted in ("funny babies laughing", "AI videos of cats", "Selena live in 1994"):
        assert not research.wants_ai_babies(wanted), wanted

    def video(code, duration):
        return Reel(code, "", "", title="AI baby skiing", duration=duration)

    assert research.too_short(video("tt:7300000000000000001", 12.0)) == research.TOO_SHORT
    assert research.too_short(video("tt:7300000000000000002", 44.9)) == research.TOO_SHORT
    assert research.too_short(video("tt:7300000000000000003", 45.0)) == ""
    assert research.too_short(video("tt:7300000000000000004", 62.0)) == ""
    # YouTube Shorts follow the same rule: most of the short ones came from there.
    assert research.too_short(video("yt:S0000000001", 12.0)) == research.TOO_SHORT
    assert research.too_short(video("yt:S0000000002", 56.0)) == ""
    # A length that isn't known can't be judged; Instagram and X are left alone.
    assert research.too_short(video("tt:7300000000000000005", None)) == ""
    assert research.too_short(video("yt:S0000000003", None)) == ""
    assert research.too_short(video("C0DE", 12.0)) == ""
    assert research.TOO_SHORT == "shorter than 45 s"


def test_instagram_keeps_its_tenth_of_a_short_list_too():
    def reels(youtube, instagram):
        return [Reel(f"yt:Y{i:010d}", "", "") for i in range(youtube)] + [
            Reel(f"IG{i}", "", "") for i in range(instagram)
        ]

    kept, dropped = research.instagram_share(reels(19, 3), 0.1)
    assert sum(r.on_instagram for r in kept) == 2 and dropped == 1  # 2 of 21, not 3 of 22
    kept, dropped = research.instagram_share(reels(27, 3), 0.1)
    assert sum(r.on_instagram for r in kept) == 3 and dropped == 0
    kept, dropped = research.instagram_share(reels(2, 2), 0.1)
    assert sum(r.on_instagram for r in kept) == 1 and dropped == 1  # one may always stay
    assert research.instagram_share(reels(0, 5), 1.0) == (reels(0, 5), 0)


def test_a_typed_request_leaves_out_what_is_only_related():
    class Halfway(Planner):
        def chat_json(self, messages, schema, **kwargs):
            reply = super().chat_json(messages, schema, **kwargs)
            if "ratings" in schema["properties"]:
                for rating in reply["ratings"]:
                    rating["relevance"] = 5
            return reply

    def find(query, count):
        return [hit("HALF01")]

    def info(url):
        return {"uploader": "x", "description": "Bryan Adams interview", "like_count": 900}

    asked = research.run("Bryan Adams live", lambda: nullcontext(Halfway()), set(), set(),
                         lambda *a: None, find, info, 0)  # fmt: skip
    assert asked.reels == [] and asked.left_out["didn't fit"] == 1


@pytest.mark.parametrize("music", [True, False])
def test_whole_songs_are_searched_only_when_the_research_is_music(music):
    class Military(Planner):
        def chat_json(self, messages, schema, **kwargs):
            reply = super().chat_json(messages, schema, **kwargs)
            return {**reply, "music": music} if "queries" in schema["properties"] else reply

    songs_asked = []

    def songs(query, count):
        songs_asked.append(query)
        return []

    research.run(
        "special forces combat footage", lambda: nullcontext(Military()), set(), set(),
        lambda *a: None, lambda q, c: [], lambda u: {}, 0,
        sites=("instagram", "shorts", "songs"), songs=songs,
    )  # fmt: skip
    assert bool(songs_asked) == music
    assert "songs" in research.DAILY_SITES


def test_a_rating_that_breaks_off_is_asked_again_in_halves_and_unrated_reels_stay_out(
    all_instagram,
):
    class Breaks(Planner):
        """Can't answer for more than 5 reels at once, nor ever for the reel BROKEN."""

        def chat_json(self, messages, schema, **kwargs):
            prompt = messages[-1]["content"]
            if "ratings" in schema["properties"]:
                listed = [line for line in prompt.split("\n") if line[:1].isdigit()]
                if len(listed) > 5 or "BROKEN" in prompt:
                    raise LLMError("did not return JSON")
            return super().chat_json(messages, schema, **kwargs)

    reels = [Reel(f"R{i}", "", "", caption="Bryan Adams live") for i in range(10)]
    research.rate(Breaks(), "Bryan Adams", reels)
    assert all(r.relevance == 0.9 for r in reels)

    def find(query, count):
        return [hit("GOOD01"), hit("BROKEN"), hit("GOOD02")]

    def info(url):
        code = research.code_of(url)
        return {"channel": code.lower(), "description": f"Bryan Adams live {code}", "like_count": 9}

    result = research.run(
        "Bryan Adams live", lambda: nullcontext(Breaks()), set(), set(), lambda *a: None, find,
        info, 0,
    )  # fmt: skip
    assert sorted(r.code for r in result.reels) == ["GOOD01", "GOOD02"]
    assert result.left_out["couldn't be rated"] == 1


def test_a_short_youtube_wouldnt_show_is_left_out():
    def find(query, count):
        if query.startswith("site:youtube.com/shorts"):
            return [{"href": "https://www.youtube.com/shorts/SHOWS000001"},
                    {"href": "https://www.youtube.com/shorts/PRIVATE0001",
                     "body": "Enjoy the videos and music you love"}]  # fmt: skip
        return []

    def info(url):
        if "PRIVATE0001" in url:
            raise RuntimeError("Private video")
        return {"channel": "Chiara", "uploader_id": "@chiara", "media_type": "short",
                "duration": 30, "title": "Bryan Adams live", "like_count": 9}  # fmt: skip

    result = research.run(
        "Bryan Adams live", lambda: nullcontext(Planner()), set(), set(), lambda *a: None, find,
        info, 0, sites=("shorts",),
    )  # fmt: skip
    assert [r.code for r in result.reels] == ["yt:SHOWS000001"]
    assert result.left_out["couldn't be looked up"] == 1


@pytest.mark.parametrize(
    ("handle", "words", "asked", "year"),
    [
        ("clasicosantesdel2000", "", "", 2000),
        ("rapbefore2000", "", "", 2000),
        ("oldies", "text on the reel: canciones antes del año 2000", "", 2000),
        ("clasicosantesdel2000", "", "boleros from 1975", 2000),
        ("clasicosantesdel2000", "", "Shakira 2005 hits", None),  # this time they ask later
        ("voiceshq", "text on the reel: raw vocals", "", None),
        ("", "text on the reel: before 2000", "", None),  # no account: only their words
    ],
)
def test_a_page_of_music_before_a_year_says_so_in_its_name_or_on_its_reels(
    handle, words, asked, year
):
    context = research.Context(handle=handle, presets={"p": words})
    assert research.before_year(context, asked) == year


def test_an_era_page_searches_beyond_its_artists_and_gets_no_later_or_half_fitting_songs(
    monkeypatch,
):
    monkeypatch.setattr(research, "INSTAGRAM_SHOWN", 1.0)  # these are all Instagram's
    songs = {"OLD001": 9, "NEW001": 9, "HALF01": 5, "NOYEAR": 7}

    class Era(Planner):
        def chat_json(self, messages, schema, **kwargs):
            if "ratings" not in schema["properties"]:
                return super().chat_json(messages, schema, **kwargs)
            self.asked.append(messages[-1]["content"])
            lines = [x for x in messages[-1]["content"].split("\n") if x[:1].isdigit()]
            return {
                "ratings": [
                    {**NAMELESS, "n": n, "song": code, "relevance": songs[code]}
                    for n, line in enumerate(lines, 1)
                    for code in songs
                    if code in line
                ]
            }

    llm = Era()
    run = lambda context: research.run(  # noqa: E731
        "",
        lambda: nullcontext(llm),
        used=set(),
        seen=set(),
        progress=lambda message, value: None,
        find=lambda query, count: [hit(code, code, code) for code in songs],
        info=lambda url: {"uploader": url, "description": research.code_of(url)},
        pause=0,
        context=context,
        channel=lambda url, count: [],
        released=lambda reels: {
            id(r): {"OLD001": 1988, "NEW001": 2002}[r.code]
            for r in reels
            if r.code in ("OLD001", "NEW001")
        },
    )
    # With a source page the era page goes the usual way: strict about the year all the same.
    result = run(research.Context(handle="clasicosantesdel2000", sources=["youtube:@x"]))
    assert [r.code for r in result.reels] == ["OLD001"]
    assert result.left_out == {"didn't fit": 1, "from 2000 or later": 1, "year not confirmed": 1}
    assert "songs first released before 2000" in llm.asked[0]
    assert "A song from 2000 or later is 0" in llm.asked[-1]

    llm.asked.clear()
    result = run(research.Context(handle="voiceshq"))  # no era: as before
    assert sorted(r.code for r in result.reels) == sorted(songs)
    assert not any("before 2000" in prompt for prompt in llm.asked)
