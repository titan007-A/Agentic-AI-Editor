import numpy as np

from agentic_editor.analysis import layout


def reel(background: int, picture: np.ndarray | None = None) -> np.ndarray:
    """Frames of one background with a hand-sized patch moving over the lower right, or
    `picture` playing in the middle."""
    frames = np.full((8, 320, 180, 3), background, np.uint8)
    for i, frame in enumerate(frames):
        frame[20:40, 20:160] = 40  # a heading
        if picture is None:
            frame[140 + 8 * i : 190 + 8 * i, 90 + 6 * i : 130 + 6 * i] = 150
            frame[120:310:6, 60:179] = 60  # lines of writing
        else:
            frame[90:230] = picture[i]
    return frames


def test_writing_on_a_light_page_is_a_plain_page():
    assert layout.plain_page(reel(225))


def test_footage_on_padding_is_not_a_plain_page():
    noise = np.random.default_rng(0).integers(0, 255, (8, 140, 180, 3), np.uint8)
    assert not layout.plain_page(reel(255, noise))


def test_a_dark_background_is_not_a_page():
    assert not layout.plain_page(reel(5))
