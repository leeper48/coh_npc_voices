"""
Cursor lock: keeps the mouse cursor on the main screen, so mouse look in the
game can't carry it onto another monitor and click in another program.

- Win+Insert or Ctrl+Insert turns it off (never on), so either press always
  means "free".
- RB on a controller turns it on (never off), so a press always means
  "locked".  Only while Win+Insert works, so there's always a quick way out.
- The Lock Cursor button on the Character tab turns it on or off.
- RB also brings City of Heroes to the front and puts the cursor at the top
  middle of the main screen, out of the way (each its own switch).
- A short, bright double blip plays when it locks, a low falling tone when
  it frees (only when it changes).

The lock is Windows' own ClipCursor, put back every few hundredths of a
second, because Windows and programs clear it (switching windows does).  When
the game keeps the cursor inside its own window, that is left alone: it is on
the main screen already.
"""
import ctypes
import logging
import math
import os
import struct
import wave
import winsound
import threading
import time
from ctypes import wintypes

import cnv.lib.settings as settings

log = logging.getLogger(__name__)

NAME = "Win+Insert"
CTRL_NAME = "Ctrl+Insert"
MOD_CONTROL = 0x0002
CTRL_HOTKEY_ID = 0x434D
RB_TOGGLE = "Lock Cursor With RB"
FRONT_TOGGLE = "RB Brings Game to Front"
TOP_TOGGLE = "RB Moves Cursor to Top"
GAME_EXE = "cityofheroes.exe"

MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
VK_INSERT = 0x2D
WM_HOTKEY = 0x0312
HOTKEY_ID = 0x434C  # any number of our own
PM_REMOVE = 0x0001
XINPUT_RB = 0x0200
TICK = 0.02

user32 = ctypes.windll.user32
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]

locked = threading.Event()
# Win+Insert is ours (not held by another program)
key_works = threading.Event()


class _Gamepad(ctypes.Structure):
    _fields_ = [
        ("wButtons", wintypes.WORD), ("bLeftTrigger", ctypes.c_ubyte),
        ("bRightTrigger", ctypes.c_ubyte), ("sThumbLX", ctypes.c_short),
        ("sThumbLY", ctypes.c_short), ("sThumbRX", ctypes.c_short),
        ("sThumbRY", ctypes.c_short),
    ]


class _XState(ctypes.Structure):
    _fields_ = [("dwPacketNumber", wintypes.DWORD), ("Gamepad", _Gamepad)]


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD),
    ]


def _xinput():
    for dll in ("xinput1_4", "xinput1_3", "xinput9_1_0"):
        try:
            return getattr(ctypes.windll, dll).XInputGetState
        except OSError:
            continue
    return None


SOUND_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "cache")
# Locked: two short, bright, rising blips ("click-click").  Free: one
# longer, low tone sliding down ("whoomp").  Different in pitch, length and
# shape, so they can't be mixed up.
SOUND_VERSION = 2


def _tone(rate, seconds, start_freq, end_freq, volume, square=False):
    count = int(rate * seconds)
    frames = []
    phase = 0.0
    for i in range(count):
        freq = start_freq + (end_freq - start_freq) * i / count
        phase += 2 * math.pi * freq / rate
        wave_value = math.sin(phase)
        if square:
            # rounded square: brighter, more "electronic"
            wave_value = max(-1.0, min(1.0, wave_value * 3)) * 0.8
        fade = min(1.0, i / 200, (count - i) / 400)
        frames.append(int(volume * fade * wave_value))
    return frames


def _sound_file(which):
    """The lock or unlock sound, made the first time it's needed."""
    path = os.path.abspath(os.path.join(
        SOUND_DIR, "cursor_lock_%s_v%d.wav" % (which, SOUND_VERSION)))
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rate = 44100
        if which == "on":
            frames = (_tone(rate, 0.05, 880, 880, 7000, square=True)
                      + [0] * int(rate * 0.04)
                      + _tone(rate, 0.06, 1320, 1320, 7000, square=True))
        else:
            frames = _tone(rate, 0.30, 440, 180, 11000)
        with wave.open(path, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            out.writeframes(struct.pack("<%dh" % len(frames), *frames))
    return path


def _beep(on):
    try:
        winsound.PlaySound(
            _sound_file("on" if on else "off"),
            winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
        )
    except Exception as err:
        log.debug("No lock sound: %s", err)


def set_locked(on):
    if on != locked.is_set():
        (locked.set if on else locked.clear)()
        log.info("Cursor lock %s", "on" if on else "off")
        # the border can't be seen over a full screen game; this can be heard
        _beep(on)


_game = [None]


def _is_game(hwnd):
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    process = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid.value)  # query limited
    if not process:
        return False
    try:
        name = ctypes.create_unicode_buffer(520)
        size = wintypes.DWORD(520)
        ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(process, 0, name, ctypes.byref(size))
        return bool(ok) and name.value.lower().endswith("\\" + GAME_EXE)
    finally:
        ctypes.windll.kernel32.CloseHandle(process)


def _game_window():
    """The game's main window, or None when the game isn't running."""
    hwnd = _game[0]
    if hwnd and user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd):
        return hwnd
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        if user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4) and _is_game(hwnd):  # GW_OWNER
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(each, 0)
    _game[0] = found[0] if found else None
    return _game[0]


_bringing = threading.Lock()


def cursor_to_top():
    """The cursor to the top middle of the main screen, out of the way."""
    screen = _main_screen()
    user32.SetCursorPos((screen.left + screen.right) // 2, screen.top)


def game_to_front(then_top=False):
    """
    Bring City of Heroes to the front (restored if minimized or hidden by
    Win+D).  Done on the side, trying again for up to a second: Windows
    sometimes says no the first time, and a full screen game takes a moment
    to come back.
    """
    if _bringing.acquire(blocking=False):
        threading.Thread(target=_bring_game, args=(then_top,), name="game to front", daemon=True).start()


def _bring_game(then_top=False):
    was_in_front = user32.GetForegroundWindow() == _game_window()
    try:
        _bring_game_now()
    finally:
        if then_top:
            cursor_to_top()
            if not was_in_front:
                # the game puts the cursor back where it last had it as it
                # takes the front: move it up again once it has
                time.sleep(0.3)
                cursor_to_top()


def _bring_game_now():
    try:
        hwnd = _game_window()
        if not hwnd:
            log.info("RB: City of Heroes isn't running")
            return
        if user32.GetForegroundWindow() == hwnd:
            return
        for attempt in range(5):
            _try_front(hwnd)
            for _ in range(4):
                time.sleep(0.05)
                if user32.GetForegroundWindow() == hwnd:
                    log.info("RB: City of Heroes brought to the front (try %d)", attempt + 1)
                    return
        log.info("RB: City of Heroes could not be brought to the front")
    finally:
        _bringing.release()


def _try_front(hwnd):
    user32.ShowWindow(hwnd, 9 if user32.IsIconic(hwnd) else 5)  # SW_RESTORE / SW_SHOW
    # Windows lets only the program in front hand the front over: borrow its
    # input for a moment, and nudge the mouse by nothing, which counts as
    # using it (a key tap, like Alt, reaches whatever is in front: on the
    # desktop that opened its menu)
    front = user32.GetForegroundWindow()
    ours = ctypes.windll.kernel32.GetCurrentThreadId()
    theirs = user32.GetWindowThreadProcessId(front, None) if front else 0
    attached = bool(theirs and theirs != ours and user32.AttachThreadInput(ours, theirs, True))
    try:
        user32.mouse_event(0x0001, 0, 0, 0, 0)  # MOUSEEVENTF_MOVE, by 0
        user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x1 | 0x2 | 0x40)   # topmost, shown
        user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x1 | 0x2 | 0x40)   # and back to normal
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetActiveWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(ours, theirs, False)


def _main_screen():
    """The main screen's rectangle, in real pixels."""
    monitor = user32.MonitorFromPoint(wintypes.POINT(0, 0), 1)  # MONITOR_DEFAULTTOPRIMARY
    info = _MonitorInfo()
    info.cbSize = ctypes.sizeof(info)
    user32.GetMonitorInfoW(monitor, ctypes.byref(info))
    return info.rcMonitor


def _inside(inner, outer):
    return (inner.left >= outer.left and inner.top >= outer.top
            and inner.right <= outer.right and inner.bottom <= outer.bottom)


def _same(a, b):
    return (a.left, a.top, a.right, a.bottom) == (b.left, b.top, b.right, b.bottom)


def _run():
    # real pixels, whatever the display scaling, so the rectangles match
    try:
        user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        pass

    win_key = user32.RegisterHotKey(None, HOTKEY_ID, MOD_WIN | MOD_NOREPEAT, VK_INSERT)
    ctrl_key = user32.RegisterHotKey(None, CTRL_HOTKEY_ID, MOD_CONTROL | MOD_NOREPEAT, VK_INSERT)
    if not ctrl_key:
        log.warning("%s is taken by another program; %s still unlocks the cursor", CTRL_NAME, NAME)
    if win_key or ctrl_key:
        key_works.set()
        log.info("%s turn the cursor lock off",
                 " and ".join(n for n, ok in ((NAME, win_key), (CTRL_NAME, ctrl_key)) if ok))
    else:
        # without the key there'd be no quick way out: RB doesn't lock either
        log.warning(
            "%s and %s are taken by other programs, so the cursor lock "
            "only works from the button on the Character tab", NAME, CTRL_NAME
        )

    get_state = _xinput()
    held = {}            # pad -> RB down last time
    connected = set()
    next_scan = 0.0
    msg = wintypes.MSG()
    current = wintypes.RECT()
    was_locked = False
    rb_on, rb_front, rb_top, rb_checked = True, True, True, 0.0

    while True:
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            if msg.message == WM_HOTKEY and msg.wParam in (HOTKEY_ID, CTRL_HOTKEY_ID):
                set_locked(False)  # silent when already free

        now = time.monotonic()
        if now >= rb_checked:
            rb_checked = now + 1
            rb_on = settings.get_toggle(settings.taggify(RB_TOGGLE), "on")
            rb_front = settings.get_toggle(settings.taggify(FRONT_TOGGLE), "on")
            rb_top = settings.get_toggle(settings.taggify(TOP_TOGGLE), "on")
        # locking needs a key to unlock with; bringing the game up doesn't
        rb_lock = rb_on and key_works.is_set()
        if get_state is not None and (rb_lock or rb_front or rb_top):
            # an empty controller slot is slow to ask about: only now and then
            pads = range(4) if now >= next_scan else sorted(connected)
            if now >= next_scan:
                next_scan = now + 2
            for pad in pads:
                state = _XState()
                if get_state(pad, ctypes.byref(state)) != 0:
                    connected.discard(pad)
                    held.pop(pad, None)
                    continue
                connected.add(pad)
                down = bool(state.Gamepad.wButtons & XINPUT_RB)
                if down and not held.get(pad):
                    if rb_lock:
                        set_locked(True)
                    if rb_front:
                        # the cursor goes up once the game is in front
                        game_to_front(then_top=rb_top)
                    elif rb_top:
                        cursor_to_top()
                held[pad] = down

        screen = _main_screen()
        if locked.is_set():
            user32.GetClipCursor(ctypes.byref(current))
            if not _inside(current, screen):
                user32.ClipCursor(ctypes.byref(screen))
            was_locked = True
        elif was_locked:
            user32.GetClipCursor(ctypes.byref(current))
            if _same(current, screen):
                user32.ClipCursor(None)
            was_locked = False

        time.sleep(TICK)


def start():
    threading.Thread(target=_run, name="cursor lock", daemon=True).start()
