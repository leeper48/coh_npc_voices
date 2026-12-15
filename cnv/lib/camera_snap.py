"""
A switch for the camera snap on W.

Many players end their W bind with camturn, which swings the camera behind
the character each time W is pressed.  This keeps, for every character key
file ("<name>key.txt") in the binds folder (config.json "binds_dir"), two
small bind files in a "wcam" folder beside them:

  <name>_off.txt   W without camturn, and PageUp as it was plus loading...
  <name>_on.txt    ...this one: W and PageUp as they were.

and points the key file's Alt+End at its own _off file.  So in the game Alt+End
turns the snap off (pressing it again keeps it off), and PageUp, besides what
it always does, turns it back on.  PageUp also gets camturn at its end, so it
swings the camera behind at once (switch: "PageUp Snaps Camera Behind").
F14 is bound to camturn alone, for Sidekick to press when RB is.

Every few seconds the folder is looked over, so a new character's key file
(copied from another) is set up as soon as it is saved: loading it in the
game (Ctrl+F, say) makes Alt+End work.  A key file saved in the game while the
snap was off (it then holds W without camturn, and PageUp loading the _on
file) is put back as it was.

A key file whose W has no camturn is left alone.  Before a key file is first
changed, a copy is kept in wcam/backup.
"""
import glob
import logging
import os
import re
import shutil
import threading
import time

import cnv.lib.settings as settings

log = logging.getLogger(__name__)

TOGGLE = "Alt+End Turns Off W Camera Snap"
# PageUp (which turns the snap back on) also swings the camera behind at once
PAGEUP_TOGGLE = "PageUp Snaps Camera Behind"
FOLDER_KEY = "binds_dir"
SUBFOLDER = "wcam"
BACKUP = "backup"
EVERY = 5.0          # seconds between looks at the folder
SETTLE = 2.0         # a file changed this recently may still be being written
# Alt+End: free in the game's binds, and clear of keys other programs (an
# AutoHotkey script, say) often take for themselves, as Alt+W was
SWITCH_KEY = "ALT+END"
# a key that only swings the camera behind: Sidekick presses it when RB is
# pressed (cursor_lock).  F14: no keyboard has it, so nothing else binds it.
SNAP_KEY = "F14"
# keys this once used for that: their camturn line is taken out again
OLD_SNAP_KEYS = ("CTRL+HOME",)
# keys this once used: given back ("nop") when they still load an _off file
OLD_SWITCH_KEYS = ("ALT+W",)

_seen = {}           # key file -> its modified time when last looked at
MAX_BIND = 255       # the longest command the game takes in one bind
_too_long = set()    # key files whose PageUp has no room for camturn


def _binds_dir():
    folder = settings.get_config_key(FOLDER_KEY)
    return folder if folder and os.path.isdir(folder) else None


def _read(path):
    with open(path, "rb") as handle:
        raw = handle.read()
    text = raw.decode("utf-8", errors="surrogateescape")
    newline = "\r\n" if "\r\n" in text else "\n"
    return text.splitlines(), newline


def _write(path, lines, newline):
    data = newline.join(lines) + newline
    with open(path, "wb") as handle:
        handle.write(data.encode("utf-8", errors="surrogateescape"))


def _bind(lines, key):
    """(index, command) of the key's bind; the last one wins, as in the game."""
    found = (None, None)
    pattern = re.compile(r'^%s "(.*)"\s*$' % re.escape(key), re.I)
    for index, line in enumerate(lines):
        match = pattern.match(line)
        if match:
            found = (index, match.group(1))
    return found


def _without_camturn(command):
    return "$$".join(part for part in command.split("$$") if part.strip().lower() != "camturn")


def _has_camturn(command):
    return any(part.strip().lower() == "camturn" for part in (command or "").split("$$"))


def _set(lines, key, command):
    """Put the key's bind in place (every copy of it), or add it at the end."""
    line = '%s "%s"' % (key, command)
    pattern = re.compile(r'^%s "' % re.escape(key), re.I)
    places = [i for i, existing in enumerate(lines) if pattern.match(existing)]
    if not places:
        lines.append(line)
        return True
    changed = False
    for i in places:
        if lines[i] != line:
            lines[i] = line
            changed = True
    return changed


def _one(path, wcam):
    name = os.path.splitext(os.path.basename(path))[0]
    on_file = os.path.join(wcam, name + "_on.txt")
    off_file = os.path.join(wcam, name + "_off.txt")
    load_on = "bindloadfilesilent " + on_file
    lines, newline = _read(path)
    changed = False

    _, page = _bind(lines, "PAGEUP")
    if page and load_on.lower() in page.lower():
        # saved in the game while the snap was off: put it back as it was
        if os.path.exists(on_file):
            on_lines, _ = _read(on_file)
            for key in ("W", "PAGEUP"):
                _, command = _bind(on_lines, key)
                if command is not None:
                    changed |= _set(lines, key, command)
        else:
            page = "$$".join(p for p in page.split("$$") if p.strip().lower() != load_on.lower())
            changed |= _set(lines, "PAGEUP", page)
        log.info("Camera snap: %s was saved with the snap off; put back", os.path.basename(path))

    _, w = _bind(lines, "W")
    if not _has_camturn(w):
        return
    page_at, page = _bind(lines, "PAGEUP")
    # (not a "+" bind: those run again as the key comes up)
    if page and not page.lstrip().startswith("+") and not _has_camturn(page) \
            and settings.get_toggle(settings.taggify(PAGEUP_TOGGLE), "on"):
        # PageUp turns the snap back on: swing the camera behind right away
        if len(page + "$$camturn$$" + load_on) <= MAX_BIND:
            page = page + "$$camturn"
            # only the copy the game uses (the last), the line as it was
            lines[page_at] = re.sub(r'"\s*$', '$$camturn"', lines[page_at], count=1)
            changed = True
        elif path not in _too_long:
            _too_long.add(path)
            log.info("Camera snap: PageUp in %s is too long to add camturn", os.path.basename(path))

    off = ['W "%s"' % _without_camturn(w),
           'PAGEUP "%s"' % ((page + "$$" + load_on) if page else load_on)]
    on = ['W "%s"' % w]
    if page:
        on.append('PAGEUP "%s"' % page)
    for target, rows in ((off_file, off), (on_file, on)):
        if not os.path.exists(target) or _read(target)[0] != rows:
            _write(target, rows, "\r\n")

    changed |= _set(lines, SWITCH_KEY, "bindloadfilesilent " + off_file)
    changed |= _set(lines, SNAP_KEY, "camturn")
    for old in OLD_SNAP_KEYS:
        stale = '%s "camturn"' % old
        if any(line.lower() == stale.lower() for line in lines):
            lines[:] = [line for line in lines if line.lower() != stale.lower()]
            changed = True
    for old in OLD_SWITCH_KEYS:
        _, command = _bind(lines, old)
        if command and command.lower().startswith("bindloadfilesilent ") and command.lower().endswith("_off.txt"):
            changed |= _set(lines, old, "nop")
    if changed:
        backup = os.path.join(wcam, BACKUP, os.path.basename(path))
        if not os.path.exists(backup):
            os.makedirs(os.path.dirname(backup), exist_ok=True)
            shutil.copy2(path, backup)
        _write(path, lines, newline)
        log.info("Camera snap: Alt+End set up in %s", os.path.basename(path))


def scan():
    folder = _binds_dir()
    if not folder:
        return
    wcam = os.path.join(folder, SUBFOLDER)
    os.makedirs(wcam, exist_ok=True)
    now = time.time()
    for path in glob.glob(os.path.join(folder, "*key.txt")):
        try:
            mtime = os.path.getmtime(path)
            if _seen.get(path) == mtime or now - mtime < SETTLE:
                continue
            _one(path, wcam)
            _seen[path] = os.path.getmtime(path)
        except Exception as err:
            log.warning("Camera snap: could not set up %s: %s", os.path.basename(path), err)


def _run():
    while True:
        try:
            if settings.get_toggle(settings.taggify(TOGGLE), "on"):
                scan()
        except Exception as err:
            log.warning("Camera snap: %s", err)
        time.sleep(EVERY)


def start():
    threading.Thread(target=_run, name="camera snap", daemon=True).start()
