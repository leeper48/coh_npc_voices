"""
Run a little work on the window's own thread.

Setting up a line to record (the character's engine and effects) touches
Tk, and Tk calls from the speech threads failed now and then with "main
thread is not in main loop", losing the line.  So the speech threads hand
that step to the window's thread, which runs it on its next tick (pump(),
called by sidekick.py every TICK_MS) and passes the result back.  The slow
part, the recording itself, stays on the speech threads.

Without a window (a script, a test) nothing calls pump(), and the work is
done where it is asked for, as before.
"""
import queue
import threading
import time
from concurrent.futures import Future

_calls = queue.Queue()
_last_pump = [0.0]
# no pump for this long: there is no window loop, do the work in place
NO_PUMP_SECONDS = 2.0


def run(fn, timeout=30.0):
    """fn() on the window's thread; its result (or its exception) here."""
    if threading.current_thread() is threading.main_thread():
        return fn()
    if time.monotonic() - _last_pump[0] > NO_PUMP_SECONDS:
        return fn()
    future = Future()
    _calls.put((fn, future))
    return future.result(timeout)


def pump():
    """Called on the window's thread: do what the other threads asked for."""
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
