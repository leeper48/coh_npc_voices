"""
The small pictures on the row buttons, drawn here so no image files are
needed: a speaker, a dimmed and crossed-out speaker, and a play triangle.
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


def get(name):
    """name: 'speaker', 'muted', 'play', 'play_none' or 'dice'."""
    if name not in _cache:
        image = {
            "speaker": lambda: _speaker(False),
            "muted": lambda: _speaker(True),
            "play": lambda: _play(True),
            "play_none": lambda: _play(False),
            "dice": _dice,
        }[name]()
        _cache[name] = ctk.CTkImage(light_image=image, dark_image=image, size=(SIZE, SIZE))
    return _cache[name]
