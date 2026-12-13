"""
Alt+V, anywhere in Windows (the game included): bring Sidekick to the front
(and attach to the log if it is not attached yet),
or tuck it away behind the other windows (the game comes to the front)
when it already is in front.

Windows hands the key to whoever registered it, so while Sidekick runs the
game no longer sees Alt+V.
"""
import ctypes
import logging
import threading
from ctypes import wintypes

log = logging.getLogger(__name__)

MOD_ALT = 0x0001
MOD_NOREPEAT = 0x4000
VK_V = 0x56
WM_HOTKEY = 0x0312
HOTKEY_ID = 0x5356  # any number of our own
NAME = "Alt+V"

user32 = ctypes.windll.user32

# set by the listening thread, cleared by the window when it has acted
pressed = threading.Event()


def _listen():
    # a hot key belongs to the thread that registers it, and is announced in
    # that thread's message queue
    if not user32.RegisterHotKey(None, HOTKEY_ID, MOD_ALT | MOD_NOREPEAT, VK_V):
        log.warning("%s is taken by another program, so it can't show and hide Sidekick", NAME)
        return
    log.info("%s shows and hides Sidekick", NAME)
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
            pressed.set()
    user32.UnregisterHotKey(None, HOTKEY_ID)


def start():
    threading.Thread(target=_listen, name="hotkey", daemon=True).start()


def _window(root):
    """The Windows window of a tk root (tk puts its own frame inside it)."""
    return user32.GetParent(root.winfo_id()) or root.winfo_id()


user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]
HWND_BOTTOM = 1
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x1, 0x2, 0x10


def _tuck_away(hwnd):
    """
    Behind every other window, and the game (or the next window) in front.
    Not minimized: Windows keeps the picture of a covered window, so it comes
    back at once, where a minimized one takes over a second to draw again.
    """
    user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)
    from cnv.lib import cursor_lock
    if cursor_lock._game_window():
        cursor_lock.game_to_front()
        return
    # the next window down that someone can see
    other = user32.GetWindow(hwnd, 0)  # GW_HWNDFIRST
    while other:
        if other != hwnd and user32.IsWindowVisible(other) and not user32.IsIconic(other) \
                and not user32.GetWindow(other, 4) and user32.GetWindowTextLengthW(other):
            user32.SetForegroundWindow(other)
            return
        other = user32.GetWindow(other, 2)  # GW_HWNDNEXT


def toggle(root):
    """Front and visible: tuck it behind.  Anything else: bring it to the front."""
    hwnd = _window(root)
    if root.state() == "normal" and user32.GetForegroundWindow() == hwnd:
        _tuck_away(hwnd)
        return
    root.deiconify()
    root.lift()
    # above everything for a moment, so it comes up over the game
    root.attributes("-topmost", True)
    root.update()
    root.attributes("-topmost", False)
    user32.SetForegroundWindow(hwnd)
    root.focus_force()


def check(root, on_press=None):
    """
    Called from the window's own loop: act on a press, if there was one.
    on_press, if given, is called on every press as well.
    """
    if pressed.is_set():
        pressed.clear()
        try:
            toggle(root)
        except Exception as err:
            log.warning("Could not show or hide the window: %s", err)
        if on_press:
            try:
                on_press()
            except Exception as err:
                log.warning("Alt+V: %s", err)
