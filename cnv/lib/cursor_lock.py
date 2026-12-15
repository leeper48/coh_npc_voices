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
- Letting go of the right stick after a camera pan puts the cursor there too
  (its own switch; not while LT is held).
- While the right stick pans, the cursor is held in a small square where it
  was, so it never reaches an edge (its own switch; not while LT is held).
- Holding RB and moving the right stick turns the camera snap on W off
  (Alt+End, see camera_snap), once: not again until PageUp (or Ctrl+F, or a
  new game window) has turned it back on (its own switch).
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
STICK_TOGGLE = "Right Stick Release Moves Cursor to Top"
GAME_EXE = "cityofheroes.exe"

# The right stick, when it pans the camera (a controller program turning it
# into mouse movement with a button held): let go of it and the cursor goes
# to the top middle too, so the next pan starts from the same clear spot.
# Not while LT is held, as that is a plain cursor (mouse mode).  Shares of
# the stick's full travel.
STICK_MOVED = 0.20       # past this it is panning
STICK_CENTERED = 0.12    # under this it has been let go
STICK_RELEASE = 0.15     # seconds let go before the move (a flick through
                         # the middle while changing direction doesn't count)
LT_HELD = 30             # of 255: LT pressed

# While the right stick pans (City of Heroes in front, LT not held), the
# cursor is kept in a PAN_BOX pixel square around where it was when the pan
# began, so a long pan never carries it to an edge.
PAN_BOX_TOGGLE = "Hold Cursor Still While Panning"
PAN_BOX = 10

# Orbiting the camera with RB held and the right stick turns the camera snap
# on W off (camera_snap: the game's Alt+End), so W doesn't swing it back.
# Sent once; not again until PageUp (the controller's Start) turns it on.
# Right Alt, as the left Alt a controller program sends can go unseen by
# the game; sent as scan codes, as the game reads them.
RB_SNAP_OFF_TOGGLE = "RB Pan Turns Off W Camera Snap"
SCAN_ALT = 0x38          # right Alt with the extended flag
SCAN_END = 0x4F          # End (extended)
KEY_GAP = 0.03           # seconds between the key events
# Pressing RB swings the camera behind the character: F14, which camera_snap
# binds to camturn in each key file.  No keyboard has F14, so no character
# binds it otherwise, and on one without the bind it does nothing.  (Ctrl+Home
# did not: a character without that bind got plain Home, often first person.)
RB_SNAP_TOGGLE = "RB Snaps Camera Behind"
# only a quick tap snaps (on letting go): RB held this long, or used to pan
# with the right stick, doesn't
RB_TAP = 0.5
SCAN_F14 = 0x65
WAIT_FRONT = 1.0         # how long to wait for the game to come forward


class _KeyInput(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _Input(ctypes.Structure):
    class _U(ctypes.Union):
        # big enough for the mouse member, which sets the size
        _fields_ = [("ki", _KeyInput), ("pad", ctypes.c_byte * 32)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def _key(scan, up, extended=True):
    # SCANCODE | EXTENDEDKEY | KEYUP
    flags = 0x0008 | (0x0001 if extended else 0) | (0x0002 if up else 0)
    event = _Input(type=1)                              # INPUT_KEYBOARD
    event.ki = _KeyInput(0, scan, flags, 0, 0)
    ctypes.windll.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_Input))


VK_SHIFT, VK_CONTROL, VK_MENU, VK_PRIOR, VK_F = 0x10, 0x11, 0x12, 0x21, 0x46


def _snap_back_pressed():
    """
    A key that turns the snap back on was pressed: PageUp on its own (the
    controller's Start sends it too), or Ctrl+F (the key file loaded again).
    """
    def down(vk):
        return bool(user32.GetAsyncKeyState(vk) & 0x8000)

    def pressed(vk):   # down now, or since the last look
        return bool(user32.GetAsyncKeyState(vk) & 0x8001)

    if pressed(VK_PRIOR) and not (down(VK_SHIFT) or down(VK_CONTROL) or down(VK_MENU)):
        return True
    return down(VK_CONTROL) and pressed(VK_F)


def _send_snap_off():
    """Right Alt + End, as if typed."""
    _key(SCAN_ALT, False)
    time.sleep(KEY_GAP)
    _key(SCAN_END, False)
    time.sleep(KEY_GAP)
    _key(SCAN_END, True)
    time.sleep(KEY_GAP)
    _key(SCAN_ALT, True)
    log.info("RB pan: camera snap on W off (Alt+End)")


def _send_snap_behind():
    """F14, once the game is in front (RB may have just brought it)."""
    give_up = time.monotonic() + WAIT_FRONT
    while True:
        hwnd = _game_window()
        if hwnd and user32.GetForegroundWindow() == hwnd:
            break
        if time.monotonic() >= give_up:
            return
        time.sleep(0.05)
    _key(SCAN_F14, False, extended=False)
    time.sleep(KEY_GAP)
    _key(SCAN_F14, True, extended=False)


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


def _stick_release(track, pad, now):
    """
    Follow one controller's right stick; when it is let go after a pan with
    City of Heroes in front, the cursor goes to the top middle.  track is
    [panning, time it came back to the middle], kept between calls.
    """
    if pad.bLeftTrigger > LT_HELD:
        # mouse mode: the cursor is the player's
        track[0], track[1] = False, 0.0
        return
    amount = max(abs(pad.sThumbRX), abs(pad.sThumbRY)) / 32767.0
    if amount > STICK_MOVED:
        track[0], track[1] = True, 0.0
    elif track[0] and amount < STICK_CENTERED:
        if not track[1]:
            track[1] = now
        elif now - track[1] >= STICK_RELEASE:
            track[0], track[1] = False, 0.0
            hwnd = _game_window()
            if hwnd and user32.GetForegroundWindow() == hwnd:
                cursor_to_top()


def _stick_panning(pad, boxed):
    """
    The right stick is panning the camera: pushed past STICK_MOVED (or, once
    the box is up, not yet back under STICK_CENTERED) with LT not held.
    """
    if pad.bLeftTrigger > LT_HELD:
        return False
    amount = max(abs(pad.sThumbRX), abs(pad.sThumbRY)) / 32767.0
    return amount > (STICK_CENTERED if boxed else STICK_MOVED)


def _pan_box_around_cursor():
    point = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(point))
    # around the cursor, but all on the screen it is on (the top middle,
    # where RB puts it, is at the very edge)
    screen = _main_screen()
    half = PAN_BOX // 2
    left = min(max(point.x - half, screen.left), screen.right - PAN_BOX)
    top = min(max(point.y - half, screen.top), screen.bottom - PAN_BOX)
    return wintypes.RECT(left, top, left + PAN_BOX, top + PAN_BOX)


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
    stick_top = box_on = rb_snap_off = rb_snap = True
    rb_tap = {}          # pad -> when RB went down, while it may still be a tap
    # the game window in which RB turned the snap off, until PageUp (or
    # Ctrl+F, or a new game window) turns it back on; None while it is on
    snap_off_in = None
    # the square the cursor is held in while panning, or None
    pan_box = None
    # pad ->[panning, monotonic time the stick came back to the middle]
    stick = {}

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
            stick_top = settings.get_toggle(settings.taggify(STICK_TOGGLE), "on")
            box_on = settings.get_toggle(settings.taggify(PAN_BOX_TOGGLE), "on")
            rb_snap_off = settings.get_toggle(settings.taggify(RB_SNAP_OFF_TOGGLE), "on")
            rb_snap = settings.get_toggle(settings.taggify(RB_SNAP_TOGGLE), "on")
        # locking needs a key to unlock with; bringing the game up doesn't
        rb_lock = rb_on and key_works.is_set()
        panning = False
        if snap_off_in is not None:
            hwnd = _game_window()
            if hwnd != snap_off_in or (user32.GetForegroundWindow() == hwnd and _snap_back_pressed()):
                snap_off_in = None
        if get_state is not None and (rb_lock or rb_front or rb_top or stick_top or box_on or rb_snap_off or rb_snap):
            # an empty controller slot is slow to ask about: only now and then
            pads = range(4) if now >= next_scan else sorted(connected)
            if now >= next_scan:
                next_scan = now + 2
            for pad in pads:
                state = _XState()
                if get_state(pad, ctypes.byref(state)) != 0:
                    connected.discard(pad)
                    held.pop(pad, None)
                    stick.pop(pad, None)
                    continue
                connected.add(pad)
                if stick_top:
                    _stick_release(stick.setdefault(pad, [False, 0.0]), state.Gamepad, now)
                if box_on and _stick_panning(state.Gamepad, pan_box is not None):
                    panning = True
                down =bool(state.Gamepad.wButtons & XINPUT_RB)
                if down and not held.get(pad):
                    if rb_lock:
                        set_locked(True)
                    if rb_front:
                        # the cursor goes up once the game is in front
                        game_to_front(then_top=rb_top)
                    elif rb_top:
                        cursor_to_top()
                    rb_tap[pad] = now      # a tap, unless held or used to pan
                stick_out = max(abs(state.Gamepad.sThumbRX), abs(state.Gamepad.sThumbRY)) / 32767.0
                if down and stick_out > STICK_MOVED:
                    rb_tap.pop(pad, None)
                if not down and held.get(pad):
                    # RB let go: a quick tap swings the camera behind
                    pressed = rb_tap.pop(pad, None)
                    if rb_snap and pressed is not None and now - pressed < RB_TAP and _game_window():
                        threading.Thread(target=_send_snap_behind, name="snap behind", daemon=True).start()
                held[pad] = down
                # RB held and the right stick moved: turn the W camera snap
                # off, once, until PageUp turns it back on
                if down and rb_snap_off and snap_off_in is None and stick_out > STICK_MOVED:
                    hwnd = _game_window()
                    if hwnd and user32.GetForegroundWindow() == hwnd:
                        snap_off_in = hwnd
                        # forget PageUp / F presses from before this
                        user32.GetAsyncKeyState(VK_PRIOR)
                        user32.GetAsyncKeyState(VK_F)
                        threading.Thread(target=_send_snap_off, name="snap off", daemon=True).start()

        if panning:
            hwnd = _game_window()
            panning = bool(hwnd) and user32.GetForegroundWindow() == hwnd
        if panning:
            # held in a small square, put back if anything clears it
            if pan_box is None:
                pan_box = _pan_box_around_cursor()
            user32.GetClipCursor(ctypes.byref(current))
            if not _same(current, pan_box):
                user32.ClipCursor(ctypes.byref(pan_box))
            time.sleep(TICK)
            continue
        if pan_box is not None:
            pan_box = None
            user32.ClipCursor(None)
            # (the lock, when on, is put back just below)

        area = _main_screen()
        if locked.is_set():
            user32.GetClipCursor(ctypes.byref(current))
            if not _inside(current, area):
                user32.ClipCursor(ctypes.byref(area))
            was_locked = True
        elif was_locked:
            user32.GetClipCursor(ctypes.byref(current))
            if _same(current, area):
                user32.ClipCursor(None)
            was_locked = False

        time.sleep(TICK)


def start():
    threading.Thread(target=_run, name="cursor lock", daemon=True).start()
