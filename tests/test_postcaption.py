"""Every animation's post caption: three short paragraphs about the reel, then hashtags."""

from agentic_editor.animate import planner, postcaption
from agentic_editor.animate.plan import Plan, Song
from agentic_editor.llm import LLMError
from tests.test_animate import long_plan, reply_for, sample_plan, story_plan


class CaptionModel:
    """The planner model: caption replies in turn (or an error), and the reel's replies
    for anything else."""

    def __init__(self, *captions, reels=()):
        self.captions = list(captions)
        self.reels = list(reels)
        self.asked: list[list[dict]] = []

    def chat_json(self, messages, schema, temperature=0.3):
        if schema is not postcaption.SCHEMA:
            return self.reels.pop(0)
        self.asked.append(messages)
        reply = self.captions.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def reply(*paragraphs, tags=("#history", "#lostcity")):
    return {"paragraphs": list(paragraphs), "hashtags": list(tags)}


GOOD = reply(
    "A whole city vanished into the desert, and nobody knew where.",
    "In 1992 a satellite found its tracks, under 4,000 years of sand.",
    "Why do you think it vanished? Tell us in the comments and follow for more.",
)


def sung(plan: Plan, title="Koi Apna Hoga", artist="Tony Kakkar") -> Plan:
    song = Song(query=f"{title} {artist}", title=title, artist=artist, video="own",
                start=0, end=10, language="hi")  # fmt: skip
    return plan.model_copy(update={"song": song})


def test_a_reels_caption_is_three_paragraphs_about_it_then_its_hashtags():
    model = CaptionModel(GOOD)
    text = postcaption.describe(model, sample_plan(), "the lost city of Ubar")
    paragraphs = text.split("\n\n")
    assert len(paragraphs) == 4 and paragraphs[0].startswith("A whole city vanished")
    assert paragraphs[3] == "#history #lostcity #animation #reels"
    system, user = model.asked[0][0]["content"], model.asked[0][1]["content"]
    assert system == postcaption.GUIDE.format(language="English")
    assert "Topic: the lost city of Ubar" in user
    assert "- In 1992 a satellite found its tracks. [on screen: 300 AD" not in user  # years
    assert "- It lay under 4,000 years of sand. [on screen: under the sand / 4,000]" in user
    assert "[on screen: Why did it vanish? / A hidden cave]" in user


def test_a_reel_told_in_spanish_gets_a_spanish_caption():
    model = CaptionModel(GOOD)
    postcaption.describe(model, sample_plan(voice="ef_dora"))
    assert "in Spanish:" in model.asked[0][0]["content"]


def test_a_name_the_reel_doesnt_have_sends_it_back_then_it_is_put_together():
    made_up = reply("A lost city.", "Indiana Jones found it in Egypt.", "Which one?")
    model = CaptionModel(made_up, GOOD)
    assert postcaption.describe(model, sample_plan()).startswith("A whole city")
    # "Indiana" opens its sentence: caption.unsupported_terms lets a sentence's first word be.
    said = model.asked[1][-1]["content"]
    assert "Not in the reel, leave them out: Jones, Egypt." in said
    for stuck in (CaptionModel(made_up, made_up), CaptionModel(LLMError("no answer"))):
        opening, middle, ending, tags = postcaption.describe(stuck, sample_plan()).split("\n\n")
        assert opening == "The Lost City."
        assert (
            middle == "A whole city vanished into the desert. In 1992 a satellite found its tracks."
        )
        assert ending.startswith("What do you think? Tell us in the comments")
        assert tags.endswith("#animation #reels")


def test_the_third_paragraph_must_ask_something():
    silent = reply("A lost city.", "It lay under the sand.", "Follow for more.")
    model = CaptionModel(silent, GOOD)
    assert postcaption.describe(model, sample_plan()).startswith("A whole city")
    assert "The third paragraph must ask people a question" in model.asked[1][-1]["content"]


def test_a_reel_to_a_song_has_the_songs_credit_written_by_us():
    model = CaptionModel(reply(
        "Kuch rishte waqt se pare hote hain. ✨",
        "Maya walks down her street, and Leo waves hello before she gives him a gift.",
        "Sound on 🎧 | Tag someone who is your safe place. Who came to mind?",
        tags=["#love #SteveP", "#memories"],
    ))  # fmt: skip
    text = postcaption.describe(model, sung(story_plan()))
    *paragraphs, credit, tags = text.split("\n\n")
    assert len(paragraphs) == 3 and credit == "(Song credit: Koi Apna Hoga, Tony Kakkar)"
    # The song's and singer's tags come from its credit; the model's follow.
    assert tags.startswith("#koiapnahoga #tonykakkar #love #stevep #memories")
    assert tags.endswith("#animation #animatedreel #storytelling #reels")
    assert model.asked[0][0]["content"] == postcaption.SONG_GUIDE
    assert "The song: Koi Apna Hoga, Tony Kakkar" in model.asked[0][1]["content"]


def test_the_credit_is_the_writers_when_it_wrote_one_and_never_a_videos_credits():
    plan = sung(story_plan())
    written = plan.model_copy(update={
        "caption": "Love.\n\n(Song credit: Mangal Rang, Arijit Singh, Shreya Ghoshal)\n\n#love"
    })  # fmt: skip
    assert postcaption.credit(written) == "(Song credit: Mangal Rang, Arijit Singh, Shreya Ghoshal)"
    messy = sung(story_plan(), title="Namit M,Nitesh T| Ranbir K,Sai |AR Rahman,Arijit",
                 artist="Ramayana: Mangal Rang")  # fmt: skip
    messy = messy.model_copy(update={
        "song": messy.song.model_copy(update={"query": "Ramayana: Mangal Rang (Full Video)"})
    })  # fmt: skip
    assert postcaption.credit(messy) == "(Song credit: Ramayana: Mangal Rang)"
    assert postcaption.credit(sample_plan()) == ""
    nested = plan.model_copy(update={
        "caption": "Old times.\n\n(Song credit: Piano Man (Original Mix), Billy Joel)\n\n#x"
    })  # fmt: skip
    assert postcaption.credit(nested) == "(Song credit: Piano Man (Original Mix), Billy Joel)"
    assert postcaption.song_tags(nested) == ("#pianoman", "#billyjoel")
    assert postcaption.song_tags(written) == ("#mangalrang", "#arijitsingh", "#shreyaghoshal")


def test_a_song_reel_with_no_good_answer_keeps_what_its_writer_wrote():
    plan = sung(story_plan()).model_copy(update={"caption": "Sath mein hi zindagi hai ❤️"})
    assert postcaption.describe(CaptionModel(LLMError("x")), plan) == "Sath mein hi zindagi hai ❤️"


def test_tags_drop_what_a_model_leaks_into_them_and_end_with_the_base_ones():
    line = postcaption.tag_line(
        ["#tastytool_calloftextuser", "#" + "a" * 40, "#reels", "#history"], last=("#reels",)
    )
    assert line == "#history #reels"


def test_a_caption_answer_is_capped_and_never_asked_again_with_more_room():
    class Client(CaptionModel):
        max_reply, longer_reply = 4096, 8192

        def chat_json(self, messages, schema, temperature=0.3):
            self.seen = (self.max_reply, self.longer_reply)
            return super().chat_json(messages, schema, temperature)

    model = Client(GOOD)
    postcaption.describe(model, sample_plan())
    assert model.seen == (postcaption.TOKENS, None)
    assert (model.max_reply, model.longer_reply) == (4096, 8192)


def test_a_draft_a_change_and_a_scene_again_each_end_with_the_caption():
    plan = long_plan()  # long enough for a short reel: no fix is asked
    model = CaptionModel(
        GOOD, GOOD, GOOD, reels=[reply_for(plan), reply_for(plan), plan.scenes[0].model_dump()]
    )
    brief = planner.Brief("the lost city of Ubar", length="short")
    drafted, _ = planner.draft(model, brief, [])
    assert drafted.caption.startswith("A whole city vanished")
    changed, _ = planner.change(model, plan, "make the caption shorter", brief)
    assert "The person asked: make the caption shorter" in model.asked[1][1]["content"]
    assert changed.caption.startswith("A whole city vanished")
    redone = planner.redo_scene(model, plan, 0, idea=brief.idea)
    assert redone.caption.startswith("A whole city vanished") and len(model.asked) == 3
