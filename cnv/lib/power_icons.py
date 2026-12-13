"""
Power icons from the game's own files, for the Macros tab.

The icons are textures in the game's .pigg archives (read only, never
changed): Issue 24's set in assets/issue24/stage1b.pigg, Homecoming's newer
and changed ones in assets/live/texture_gui.pigg.  Each is a small header and
a DDS picture.  They are saved once as PNG files in cache/power_icons, named
as the game names them ("ElectricalBlast_ChargedBolts"), which is the name
/macro_image takes.
"""
import glob
import io
import json
import logging
import os
import re
import struct
import threading
import zlib

import cnv.lib.settings as settings

log = logging.getLogger(__name__)

ICON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "cache", "power_icons"))
INDEX = os.path.join(ICON_DIR, "index.json")
VERSION = 1
# later archives win: Homecoming's live icons replace Issue 24's
ARCHIVES = ("issue24/stage1b.pigg", "live/texture_gui.pigg")
FOLDER = "/icons/powers/"

_ready = threading.Event()
_names = []          # the icon names, sorted
_lock = threading.Lock()


def game_dir():
    """The game's folder: from the chat log folder (…/accounts/<name>/Logs)."""
    logdir = settings.get_config_key("logdir") or ""
    parts = os.path.normpath(logdir).split(os.sep)
    lowered = [p.lower() for p in parts]
    if "accounts" in lowered:
        return os.sep.join(parts[:lowered.index("accounts")])
    return None


def _read_dir(path):
    """(name, size, offset, packed size) of each file in a .pigg archive."""
    with open(path, "rb") as f:
        magic, _, _, header_size, _, count = struct.unpack("<IHHHHI", f.read(16))
        if magic != 0x123:
            return []
        f.seek(header_size)
        entries = [struct.unpack("<IIIIIII16sI", f.read(48)) for _ in range(count)]
        _, name_count, size = struct.unpack("<III", f.read(12))
        blob = f.read(size)
    names, at = [], 0
    for _ in range(name_count):
        length, = struct.unpack_from("<I", blob, at)
        at += 4
        names.append(blob[at:at + length].rstrip(b"\0").decode("latin1"))
        at += length
    return [(names[e[1]], e[2], e[4], e[8]) for e in entries]


def _texture_to_png(data):
    """A .texture (header, then DDS) as PNG bytes and the game's own name."""
    from PIL import Image
    header_size, = struct.unpack_from("<i", data, 0)
    # the header holds the original path, capitals and all
    match = re.search(rb"TX2([^\0]+)", data[:header_size])
    if not match:
        raise ValueError("no name in the header")
    name = os.path.basename(match.group(1).decode("latin1").replace("\\", "/"))
    name = re.sub(r"\.(texture|dds|tga)$", "", name, flags=re.I)
    picture = Image.open(io.BytesIO(data[header_size:])).convert("RGBA")
    out = io.BytesIO()
    picture.save(out, "PNG")
    return name, out.getvalue()


def _extract():
    root = game_dir()
    if not root:
        log.warning("Power icons: can't find the game folder from the chat log folder")
        return []
    found = {}
    for archive in ARCHIVES:
        path = os.path.join(root, "assets", *archive.split("/"))
        if not os.path.exists(path):
            continue
        entries = [e for e in _read_dir(path) if FOLDER in e[0].lower() and e[0].lower().endswith(".texture")]
        with open(path, "rb") as f:
            for name, size, offset, packed in entries:
                f.seek(offset)
                data = f.read(packed or size)
                if packed:
                    data = zlib.decompress(data)
                try:
                    icon, png = _texture_to_png(data)
                except Exception as err:
                    log.debug("Power icon %s skipped: %s", name, err)
                    continue
                found[icon.lower()] = (icon, png)
    os.makedirs(ICON_DIR, exist_ok=True)
    for icon, png in found.values():
        with open(os.path.join(ICON_DIR, icon + ".png"), "wb") as out:
            out.write(png)
    names = sorted((icon for icon, _ in found.values()), key=str.lower)
    with open(INDEX, "w", encoding="utf-8") as out:
        json.dump({"version": VERSION, "names": names}, out)
    log.info("Power icons: %d saved from the game", len(names))
    return names


def _load():
    global _names
    try:
        names = None
        if os.path.exists(INDEX):
            with open(INDEX, encoding="utf-8") as f:
                index = json.load(f)
            if index.get("version") == VERSION:
                names = index["names"]
        if names is None:
            names = _extract()
        with _lock:
            _names = names
    except Exception as err:
        log.warning("Power icons could not be read: %s", err)
    finally:
        _ready.set()


def start_loading():
    """Read (or, the first time, extract) the icons on the side."""
    if not _ready.is_set() and not getattr(start_loading, "started", False):
        start_loading.started = True
        threading.Thread(target=_load, name="power icons", daemon=True).start()


def ready():
    return _ready.is_set()


def names():
    with _lock:
        return list(_names)


def icon_path(name):
    return os.path.join(ICON_DIR, name + ".png")


def readable(name):
    """"ElectricalAssault_ChargedBolts" -> "Electrical Assault: Charged Bolts"."""
    parts = [re.sub(r"(?<=[a-z])(?=[A-Z0-9])|(?<=[A-Z])(?=[A-Z][a-z])", " ", p) for p in name.split("_") if p]
    if len(parts) >= 2:
        return parts[0] + ": " + " ".join(parts[1:])
    return parts[0] if parts else name


def macro(icon, tooltip, command):
    """The /macro_image line: quotes inside become single quotes."""
    clean = lambda text: (text or "").replace('"', "'").strip()
    return '/macro_image "%s" "%s" "%s"' % (icon, clean(tooltip), clean(command))
