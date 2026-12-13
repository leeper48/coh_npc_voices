"""
The small pictures on the row buttons, drawn here so no image files are
needed: a speaker, a dimmed and crossed-out speaker, a play triangle, dice
and a padlock.
"""
import customtkinter as ctk
from PIL import Image, ImageDraw

SIZE = 20      # as shown
_DRAWN = 80    # drawn larger and shrunk, for smooth edges
LIGHT = "#dce4ee"
DIM = "#6b6b6b"

_cache = {}


def _canvas():
    image = Image.new("RGBA", (_DRAWN, _DRAWN), (0, 0, 0, 0))
    return image, ImageDraw.Draw(image)


def _speaker_shape(draw, color):
    draw.rectangle((8, 30, 24, 50), fill=color)
    draw.polygon([(24, 30), (42, 14), (42, 66), (24, 50)], fill=color)


def _speaker(muted):
    image, draw = _canvas()
    if muted:
        _speaker_shape(draw, DIM)
        draw.line((10, 12, 70, 68), fill=DIM, width=7)
    else:
        _speaker_shape(draw, LIGHT)
        draw.arc((34, 26, 58, 54), -55, 55, fill=LIGHT, width=6)
        draw.arc((26, 14, 72, 66), -50, 50, fill=LIGHT, width=6)
    return image


def _play(enabled):
    image, draw = _canvas()
    draw.polygon([(22, 14), (66, 40), (22, 66)], fill=LIGHT if enabled else DIM)
    return image


def _dice():
    image, draw = _canvas()
    draw.rounded_rectangle((10, 10, 70, 70), radius=12, outline=LIGHT, width=6)
    for x, y in ((25, 25), (55, 25), (40, 40), (25, 55), (55, 55)):
        draw.ellipse((x - 6, y - 6, x + 6, y + 6), fill=LIGHT)
    return image


BLUE = "#3b8ed0"   # the app's own button blue
GRAY = "#8a8a8a"


def _padlock(locked):
    """Closed and blue when the cursor is locked; open and gray when free."""
    image, draw = _canvas()
    color = BLUE if locked else GRAY
    draw.rounded_rectangle((14, 36, 66, 72), radius=7, fill=color)
    if locked:
        draw.arc((22, 8, 58, 52), 180, 360, fill=color, width=8)
        draw.line((22, 30, 22, 38), fill=color, width=8)
        draw.line((58, 30, 58, 38), fill=color, width=8)
    else:
        # the shackle lifted and swung open to the right
        draw.arc((38, 2, 74, 46), 180, 360, fill=color, width=8)
        draw.line((70, 24, 70, 30), fill=color, width=8)
        draw.line((42, 24, 42, 38), fill=color, width=8)
    draw.ellipse((35, 46, 45, 56), fill="#2b2b2b")
    draw.rectangle((38, 52, 42, 63), fill="#2b2b2b")
    return image


def get(name):
    """name: 'speaker', 'muted', 'play', 'play_none', 'dice', 'locked' or 'unlocked'."""
    if name not in _cache:
        image = {
            "speaker": lambda: _speaker(False),
            "muted": lambda: _speaker(True),
            "play": lambda: _play(True),
            "play_none": lambda: _play(False),
            "dice": _dice,
            "locked": lambda: _padlock(True),
            "unlocked": lambda: _padlock(False),
        }[name]()
        _cache[name] = ctk.CTkImage(light_image=image, dark_image=image, size=(SIZE, SIZE))
    return _cache[name]
