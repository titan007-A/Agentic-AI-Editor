"""The Posts tab: who may use it, what it takes, and that its files stay its owner's."""

import pytest

from agentic_editor import carousel, features, jobs
from agentic_editor.db import StoryPost


def test_posts_are_off_for_other_accounts_by_default():
    assert features.DEFAULTS["story_posts"] == ("siddhant", "ujjwal")


@pytest.mark.parametrize("page", ["../default", "a/b", ".hidden", ""])
def test_page_names_cannot_leave_the_looks_folder(page):
    from agentic_editor.api import StoryRequest

    with pytest.raises(ValueError):
        StoryRequest(page=page, singer="Mina", idea="her first song")


def test_a_failed_story_never_stays_running(tmp_path, monkeypatch):
    from agentic_editor.db import make_sessionmaker
    from agentic_editor.settings import Settings

    settings = Settings(media_dir=tmp_path)
    Session = make_sessionmaker(tmp_path / "app.db")
    with Session() as db:
        db.add(StoryPost(id="p1", asked={"page": "x", "singer": "Mina", "idea": "a story",
                                         "lang": "it"}))  # fmt: skip
        db.commit()

    def broken(*args, **kwargs):
        raise carousel.CarouselError("no article")

    monkeypatch.setattr(carousel, "make", broken)
    router = type("R", (), {"planner": None})()
    jobs.run_story("p1", Session, settings, router=router, faces=object())
    with Session() as db:
        found = db.get(StoryPost, "p1")
        assert (found.status, found.error) == ("failed", "no article")
