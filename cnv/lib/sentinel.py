"""
Smart Sentinel button: summons Voltaic Sentinel, and puts it back if a press
switched it off.

Voltaic Sentinel is placed with "powexeclocation me Voltaic Sentinel", and a
second press switches the one that's out off.  Sidekick reads the chat log to
follow the Sentinel, but the game doesn't always say when it goes, so the
button only holds back when a Sentinel was summoned a moment ago
(TRUST_SECONDS).  Otherwise it tries.  If the press switched a Sentinel off
after all, the game says so, and when the power has recharged a few seconds
later Sidekick summons it again.

- In the game: /bind ctrl+F13 "powexeclocation me Voltaic Sentinel"
  (GAME_KEY; Sidekick presses it for you, so it's never pressed by hand).
- The button: Y on the controller, or Ctrl+F11 (TRIGGER_NAME) on the
  keyboard.
- Only while City of Heroes is the window in front.

What the chat log says (and the window title, below):
  "You focus your electrical powers to form a Voltaic Sentinel!"  -> out
  "Shutting off Voltaic Sentinel."                                -> gone
  "Welcome to City of Heroes, ..." (logging in)                   -> gone
  "Passcode accepted for ..." (going into a supergroup base)      -> gone
Not "Pet command failed, no active pets": the game says that while a
Voltaic Sentinel is out too (it isn't a pet to pet commands).
Changing maps (a zone, a base, a mission) writes nothing to the log, but
the game window's title is the map's name: when it changes, the Sentinel
is gone.
"""
import ctypes
import glob
import logging
import os
import re
import threading
import time
from ctypes import wintypes

import cnv.lib.settings as settings
from cnv.lib import cursor_lock

log = logging.getLogger(__name__)

TOGGLE = "Smart Sentinel Button"
POWER = "Voltaic Sentinel"
TRIGGER_NAME = "Ctrl+F11"
GAME_KEY_NAME = "Ctrl+F13"

MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
VK_F11 = 0x7A
WM_HOTKEY = 0x0312
PM_REMOVE = 0x0001
HOTKEY_ID = 0x5354  # any number of our own

# scan codes, which games read
SCAN_CTRL = 0x1D
# F13: no keyboard has it, so no character binds it, and a press on a
# character without the Sentinel bind does nothing.  (Ctrl+F12 reached such a
# character as plain F12, which can be a costume change.)
SCAN_F13 = 0x64
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008

# after a summon is sent, presses wait this long for the log to say it's out
# (casting takes a moment); if it never does (recharging, no endurance), the
# next press tries again
PENDING_SECONDS = 3.0
# a Sentinel summoned this recently is taken to be out; after that a press
# tries, in case it went without a word
TRUST_SECONDS = 20.0
# a shut-off this soon after a press was the press's doing
PRESS_ECHO_SECONDS = 4.0
TICK = 0.05
TITLE_CHECK_SECONDS = 0.5
XINPUT_Y = 0x8000

OUT = re.compile(r"You focus your electrical powers to form a Voltaic Sentinel!")
# A mezz (sleep, stun, hold) drops the Sentinel without a word, but a few
# seconds later the game always says it has recharged, and it never says so
# while the Sentinel is out.
GONE = re.compile(r"Shutting off Voltaic Sentinel\.|Voltaic Sentinel is recharged\.|"
                  r"Welcome to City of Heroes, |Passcode accepted for ")
SHUT_OFF = re.compile(r"Shutting off Voltaic Sentinel\.")
# lines that only a character with the power gets (GONE also matches logins)
SENTINEL_NAMED = re.compile(r"Shutting off Voltaic Sentinel\.|Voltaic Sentinel is recharged\.")
WELCOME = re.compile(r"Welcome to City of Heroes, (.+?)!")
# characters that have summoned a Voltaic Sentinel: the button only works
# for them ("sentinel_characters" in config.json)
CHARACTERS_KEY = "sentinel_characters"
_character = [None]  # who is logged in, from the log
# a new login.  Changing character doesn't always say "Welcome" in the log
# (not when chat logging starts after it), so who is playing isn't known.
NEW_LOGIN = re.compile(r"Your chat is now being logged\.")
# a login that names you, while the game hands out free respecs
RESPEC_LOGIN = re.compile(r"You have granted a free\s+GM respec to (.+?)\.\s*$")
# a power used on yourself: "HIT <you>! Your Hasten power is autohit." then
# "<you> HITS you! Hasten power was autohit."
SELF_HIT_FIRST = re.compile(r"HIT (.+)! Your (.+) power is autohit\.")
SELF_HIT_SECOND = re.compile(r"(?:^|\d\d:\d\d:\d\d )(.+) HITS you! (.+) power was autohit\.")
_previous = [None]  # the last line's self-hit, if it was one
# a Voltaic Sentinel line since the last login: whoever it is has one
_seen_this_login = [False]
RECHARGED = re.compile(r"Voltaic Sentinel is recharged\.")

user32 = ctypes.windll.user32

out = threading.Event()
_pending_until = [0.0]
_out_since = [0.0]      # when the log last said it's out
_pressed_at = [-1e9]    # when this button last sent the summon
_resummon = [False]     # a press switched it off: summon again once recharged


class _KeyInput(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _Input(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", _KeyInput), ("pad", ctypes.c_byte * 32)]

    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def _key(scan, up=False):
    item = _Input(type=1)  # INPUT_KEYBOARD
    item.ki = _KeyInput(0, scan, KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if up else 0), 0, 0)
    return item


# Ctrl is held a moment around the key, as a hand would: sent as one burst,
# a busy game could read the key after it had seen Ctrl let go.
KEY_GAP_SECONDS = 0.04


def _send_keys(*keys):
    items = (_Input * len(keys))(*keys)
    user32.SendInput(len(keys), items, ctypes.sizeof(_Input))


def _press_game_key():
    _send_keys(_key(SCAN_CTRL))
    try:
        time.sleep(KEY_GAP_SECONDS)
        _send_keys(_key(SCAN_F13))
        time.sleep(KEY_GAP_SECONDS)
        _send_keys(_key(SCAN_F13, True))
        time.sleep(KEY_GAP_SECONDS)
    finally:
        _send_keys(_key(SCAN_CTRL, True))


def _known_characters():
    return list(settings.get_config_key(CHARACTERS_KEY, []) or [])


def observe(line, now=None):
    """Follow the Sentinel in a chat log line."""
    now = time.monotonic() if now is None else now
    welcome = WELCOME.search(line) or RESPEC_LOGIN.search(line)
    first, second = SELF_HIT_FIRST.search(line), SELF_HIT_SECOND.search(line)
    if second and _previous[0] == second.groups():
        _character[0] = second.group(1).strip()
    _previous[0] = first.groups() if first else None
    if welcome:
        _character[0] = welcome.group(1).strip()
        _seen_this_login[0] = False
    elif NEW_LOGIN.search(line):
        _character[0] = None
        _seen_this_login[0] = False
    if OUT.search(line) or SENTINEL_NAMED.search(line):
        _seen_this_login[0] = True
    if OUT.search(line) and _character[0]:
        known = _known_characters()
        if _character[0] not in known:
            settings.set_config_key(CHARACTERS_KEY, known + [_character[0]])
            log.info("%s has a %s: the button works for them", _character[0], POWER)
    if OUT.search(line):
        if not out.is_set():
            log.info("%s is out", POWER)
        out.set()
        _out_since[0] = now
        _pending_until[0] = 0.0
        _resummon[0] = False
    elif GONE.search(line):
        if out.is_set():
            log.info("%s is gone", POWER)
        out.clear()
        if SHUT_OFF.search(line) and now - _pressed_at[0] < PRESS_ECHO_SECONDS:
            log.info("The press switched a %s off: summoning it again once it recharges", POWER)
            _resummon[0] = True
        elif RECHARGED.search(line) and _resummon[0]:
            _resummon[0] = False
            log.info("%s recharged: %s", POWER, _send(now))
        elif not RECHARGED.search(line):
            _resummon[0] = False


_title = [None]


def map_changed(title):
    """The game window's title (the map's name) is now this."""
    if not title:
        return  # game closed or loading: nothing to go by
    if _title[0] is not None and title != _title[0]:
        log.info("Map changed (%s -> %s)", _title[0], title)
        if out.is_set():
            log.info("%s is gone (new map)", POWER)
        out.clear()
        _pending_until[0] = 0.0
        _resummon[0] = False
    _title[0] = title


def _game_title():
    game = cursor_lock._game_window()
    if not game:
        return None
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(game, buffer, 256)
    return buffer.value


def _game_in_front():
    game = cursor_lock._game_window()
    return bool(game) and user32.GetForegroundWindow() == game


def _send(now):
    if not _game_in_front():
        return "game not in front"
    _pending_until[0] = now + PENDING_SECONDS
    _pressed_at[0] = now
    _press_game_key()
    return "summoned"


def pressed(now=None):
    """The button was pressed: summon unless one was just summoned.  Returns what was done."""
    now = time.monotonic() if now is None else now
    # a key press on a character without the Sentinel does nothing, but press
    # only for one known to have a Sentinel, or once this login has shown one
    if not _seen_this_login[0]:
        if _character[0] is None:
            return "not pressed: no %s seen since you logged in" % POWER
        if _character[0] not in _known_characters():
            return "not pressed: %s has no %s" % (_character[0], POWER)
    if now < _pending_until[0]:
        return "on its way"
    if _resummon[0]:
        return "summoning again once it recharges"
    if out.is_set() and now - _out_since[0] < TRUST_SECONDS:
        return "already out"
    done = _send(now)
    if done == "summoned" and out.is_set():
        done = "summoned (not sure it was gone)"
    return done


class _LogTail:
    """The newest chat log, read as it grows."""

    def __init__(self, logdir):
        self.logdir = logdir
        self.path = None
        self.handle = None
        self.checked = 0.0

    def lines(self):
        now = time.monotonic()
        if now >= self.checked:
            self.checked = now + 2
            logs = sorted(glob.glob(os.path.join(self.logdir, "chatlog*.txt")))
            if logs and logs[-1] != self.path:
                if self.handle:
                    self.handle.close()
                self.path = logs[-1]
                self.handle = open(self.path, encoding="utf-8", errors="ignore")
                # what the log already holds says whether a Sentinel is out
                # now; after that only new lines are read
                self._catch_up()
        if not self.handle:
            return []
        return self.handle.readlines()

    def _catch_up(self):
        for line in self.handle:
            observe(line)


def _run():
    registered = user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_NOREPEAT, VK_F11)
    if not registered:
        log.warning("%s is taken by another program: the Smart Sentinel button can't work", TRIGGER_NAME)
        return
    log.info("Smart Sentinel button: Y on the controller or %s (the game's bind: %s)", TRIGGER_NAME, GAME_KEY_NAME)
    logdir = settings.get_config_key("logdir")
    tail = _LogTail(logdir) if logdir else None
    msg = wintypes.MSG()
    get_state = cursor_lock._xinput()
    held, connected, next_scan = {}, set(), 0.0
    on, checked, title_checked = True, 0.0, 0.0
    while True:
        now = time.monotonic()
        if now >= title_checked:
            title_checked = now + TITLE_CHECK_SECONDS
            map_changed(_game_title())
        if now >= checked:
            checked = now + 1
            on = settings.get_toggle(settings.taggify(TOGGLE), "on")
        if get_state is not None and on:
            # an empty controller slot is slow to ask about: only now and then
            pads = range(4) if now >= next_scan else sorted(connected)
            if now >= next_scan:
                next_scan = now + 2
            for pad in pads:
                state = cursor_lock._XState()
                if get_state(pad, ctypes.byref(state)) != 0:
                    connected.discard(pad)
                    held.pop(pad, None)
                    continue
                connected.add(pad)
                down = bool(state.Gamepad.wButtons & XINPUT_Y)
                if down and not held.get(pad):
                    log.info("Sentinel button (Y): %s", pressed())
                held[pad] = down
        if tail:
            for line in tail.lines():
                observe(line)
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                if on:
                    log.info("Sentinel button (%s): %s", TRIGGER_NAME, pressed())
        time.sleep(TICK)


def start():
    threading.Thread(target=_run, name="smart sentinel", daemon=True).start()
