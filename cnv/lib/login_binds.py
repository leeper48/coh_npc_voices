"""
Load your binds when a character logs in.

Many players keep each character's binds in a file and load it with a key
of their own (here Ctrl+F: "bindloadfile ...key.txt").  When the log says a
character has logged in, Ctrl+F is pressed for you, a few seconds later and
once the game is in front, so the binds (and camera_snap's Alt+End) are the
latest from the file.

A login the log missed (a character with chat logging off logs nothing until
something turns it on): the first window layout loaded afterwards (PageUp,
which loads one, and here also turns logging on) presses Ctrl+F too, when no
key file has been loaded since the last login, or the log had been silent
for QUIET seconds (the game logs nothing as logging comes back on).

Switch: "Load Binds With Ctrl+F at Login" (off unless ticked: the key does
nothing useful without such a bind).
"""
import ctypes
import logging
import threading
import time

import cnv.lib.settings as settings

log = logging.getLogger(__name__)

TOGGLE = "Load Binds With Ctrl+F at Login"
LOGINS = ("Welcome to City of Heroes, ", "Now entering the Rogue Isles, ")
# Ctrl+F done (by hand or by us): the game logs its key file loading
BINDS_LOADED = "Keybinds file loaded: "
# PageUp: loads a window layout, which Ctrl+F doesn't
PAGEUP_DONE = "Windows file loaded: "
DELAY = 3.0          # seconds after the login line, for the game to settle
PAGEUP_DELAY = 0.5   # after PageUp, so the two keys don't overlap
WAIT_FRONT = 60.0    # how long to wait for the game to be in front
KEY_GAP = 0.03
SCAN_CTRL = 0x1D
SCAN_F = 0x21

_busy = threading.Lock()
# a key file has been loaded since the last login (None: not known yet, as
# after Sidekick starts part way through a session)
_loaded = [None]
# when the last log line came (monotonic seconds), and how long a silence
# means a login may have gone unlogged
_last_line = [None]
QUIET = 120.0


def observe(line_string, login=False):
    """
    Called with each new log line (not old lines read again); login says the
    caller knows it for a login line of another kind (some logins log only
    "You have granted a free ... respec to <name>.").
    """
    now = time.monotonic()
    if _last_line[0] is not None and now - _last_line[0] > QUIET:
        # the log was silent: perhaps logging was off, perhaps another
        # character logged in meanwhile
        _loaded[0] = None
    _last_line[0] = now
    if login or line_string.startswith(LOGINS):
        _loaded[0] = False
        _press(DELAY, "Logged in")
    elif line_string.startswith(BINDS_LOADED):
        _loaded[0] = True
    elif line_string.startswith(PAGEUP_DONE) and not _loaded[0]:
        _press(PAGEUP_DELAY, "PageUp with the binds not loaded since the login")


def _press(delay, why):
    if not settings.get_toggle(settings.taggify(TOGGLE), "off"):
        return
    if _busy.acquire(blocking=False):
        # pressed once: not again for this login, whatever comes next
        _loaded[0] = True
        threading.Thread(target=_load, args=(delay, why), name="load binds", daemon=True).start()


def _key(scan, up):
    from cnv.lib.cursor_lock import _Input, _KeyInput
    event = _Input(type=1)  # INPUT_KEYBOARD
    event.ki = _KeyInput(0, scan, 0x0008 | (0x0002 if up else 0), 0, 0)  # SCANCODE (| KEYUP)
    ctypes.windll.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_Input))


def _load(delay, why):
    from cnv.lib import cursor_lock
    user32 = ctypes.windll.user32
    try:
        time.sleep(delay)
        give_up = time.monotonic() + WAIT_FRONT
        while time.monotonic() < give_up:
            hwnd = cursor_lock._game_window()
            if hwnd and user32.GetForegroundWindow() == hwnd:
                _key(SCAN_CTRL, False)
                time.sleep(KEY_GAP)
                _key(SCAN_F, False)
                time.sleep(KEY_GAP)
                _key(SCAN_F, True)
                time.sleep(KEY_GAP)
                _key(SCAN_CTRL, True)
                log.info("%s: Ctrl+F pressed to load the binds", why)
                return
            time.sleep(0.5)
        log.info("%s, but the game wasn't in front: binds not loaded", why)
    finally:
        _busy.release()
