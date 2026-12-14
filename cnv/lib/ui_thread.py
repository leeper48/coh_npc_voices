"""
Run the steps that touch Tk on the one thread that owns Tk.

Setting up a line to record (the character's engine and effects) touches
Tk.  Speech runs in a process of its own (cnv/tabs/character.py starts it),
where Tk makes a hidden window the first time it is used and belongs to that
thread for good; a call from any other thread failed with "main thread is not
in main loop", and the line was lost.

So the speech thread claims Tk (own()) before anything else touches it, and
other threads hand it the work with run(); it does that work whenever it
calls pump().  The slow part, the recording itself, can go anywhere.

In a process where nothing has claimed Tk (the window's own, a script), the
main thread is the owner when a window loop pumps, and otherwise the work is
done where it is asked for.
"""
import queue
import threading
import time
from concurrent.futures import Future

_calls = queue.Queue()
_owner = [None]
_last_pump = [0.0]
# no pump for this long, and no owner: there is no loop, do the work in place
NO_PUMP_SECONDS = 2.0


def own():
    """This thread owns Tk in this process: make its hidden root here."""
    import tkinter
    if tkinter._default_root is None:
        root = tkinter.Tk()
        root.withdraw()
    _owner[0] = threading.current_thread()


def run(fn, timeout=60.0):
    """fn() on the thread that owns Tk; its result (or its exception) here."""
    owner = _owner[0]
    here = threading.current_thread()
    if owner is None:
        if here is threading.main_thread() or time.monotonic() - _last_pump[0] > NO_PUMP_SECONDS:
            return fn()
    elif here is owner or not owner.is_alive():
        return fn()
    future = Future()
    _calls.put((fn, future))
    return future.result(timeout)


def pump():
    """Called often by the owning thread: do what the other threads asked for."""
    _last_pump[0] = time.monotonic()
    while True:
        try:
            fn, future = _calls.get_nowait()
        except queue.Empty:
            return
        if not future.set_running_or_notify_cancel():
            continue
        try:
            future.set_result(fn())
        except BaseException as err:  # passed back to whoever asked
            future.set_exception(err)
