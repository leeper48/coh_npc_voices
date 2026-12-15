"""
A spoken warning a few seconds before a power with a crash wears off.

Some powers end with a crash: Power Surge, as it wears off, drains 55% of
your Endurance, which can drop your shield toggles.  The game
writes nothing to the chat log when the crash comes, only when the power
is used ("You activated the Power Surge power."), so the warning counts
from then.

How long each power lasts is in CRASH_POWERS, and can be changed in
config.json ("crash_powers": {"Power Surge": 30}), in seconds.  The
warning comes WARN_SECONDS before the end.

So that a power's real length can be checked, what the log says in the
seconds around the end (toggles shutting off, mostly) is written to
Sidekick's own log.
"""
import logging
import os
import re
import threading
import time

import cnv.lib.settings as settings

log = logging.getLogger(__name__)

# how long each power lasts before it crashes, in seconds
CRASH_POWERS = {
    "Power Surge": 30,
}
CONFIG_KEY = "crash_powers"
# the switch on the Configuration tab
TOGGLE = "Crash Countdown"
WARN_SECONDS = 5
# spoken if the countdown recordings aren't there
WARNING = "{power} crashing in five seconds"
# The countdown: "Crash in five!", "Four!" ... "One!", recorded once with
# ElevenLabs, in clip_lib/_countdown/<voice>/5.wav ... 1.wav.  Each number is
# played on its second: "five" five seconds before the crash, "one" one
# second before.  It names no power, so every crash uses it.
COUNTDOWN_FOLDER = "_countdown"
COUNTDOWN_VOICE_KEY = "crash_countdown_voice"
COUNTDOWN_VOICE = "Daniel"
# how far before the end of "Crash in five!" the word "five" starts
FIVE_FROM_END = 0.45
# the game writes "You activated" a little after the click
LOG_DELAY = 0.3
# after the end, what the log says for this long is noted
NOTE_SECONDS = 20

ACTIVATED = re.compile(r"^You activated the (.+) power\.$")
# a new login or another character: whatever was counting is off
LOGIN = re.compile(r"^(Welcome to City of Heroes, |Your chat is now being logged\.)")

_timers = {}  # power -> threading.Event that stops its countdown
_noting = {}  # power -> (activated at, note until)
_lock = threading.Lock()


def durations():
    out = dict(CRASH_POWERS)
    out.update(settings.get_config_key(CONFIG_KEY, {}) or {})
    return out


def cancel_all(reason):
    with _lock:
        for power, stop in _timers.items():
            stop.set()
            log.info("%s crash warning off: %s", power, reason)
        _timers.clear()
        _noting.clear()


def observe(line_string, speak, now=None):
    """
    Follow one chat log line (without its date and time).  `speak` is
    called with the warning's text when it is time.
    """
    now = time.monotonic() if now is None else now
    if LOGIN.search(line_string):
        cancel_all("new login")
        return

    with _lock:
        for power, (started, until) in list(_noting.items()):
            if now > until:
                del _noting[power]
            elif re.search(r"^(Shutting off|You are|Your |Not enough endurance)", line_string):
                log.info("%s, %.0f s after it was used: %s", power, now - started, line_string)

    match = ACTIVATED.search(line_string)
    if not match:
        return
    power = match.group(1)
    seconds = durations().get(power)
    if not seconds:
        return
    if not settings.get_toggle(settings.taggify(TOGGLE), "on"):
        log.info("%s used: the %s switch is off", power, TOGGLE)
        return

    crash_at = now - LOG_DELAY + seconds
    sounds = _countdown()
    stop = threading.Event()

    def count_down():
        if sounds is None:
            if stop.wait(max(0, crash_at - WARN_SECONDS - time.monotonic())):
                return
            log.info("%s crash warning", power)
            speak(WARNING.format(power=power))
        else:
            # "Crash in five!" starts early, so that "five" falls on its second
            first = crash_at - 5 - max(0.0, sounds[5].get_length() - FIVE_FROM_END)
            for number in (5, 4, 3, 2, 1):
                at = first if number == 5 else crash_at - number
                if stop.wait(max(0, at - time.monotonic())):
                    return
                if not settings.get_toggle(settings.taggify(TOGGLE), "on"):
                    return  # switched off meanwhile
                if number == 5:
                    log.info("%s crash countdown", power)
                _play(sounds[number])
        with _lock:
            if _timers.get(power) is stop:
                _timers.pop(power, None)

    with _lock:
        old = _timers.pop(power, None)
        if old:
            old.set()
        _timers[power] = stop
        _noting[power] = (now, now + seconds + NOTE_SECONDS)
    threading.Thread(target=count_down, name="crash countdown", daemon=True).start()
    log.info("%s used: crash in %s s", power, seconds)


_loaded = {}


def _countdown():
    """The countdown's five recordings as pygame Sounds by number, or None."""
    voice = settings.get_config_key(COUNTDOWN_VOICE_KEY, COUNTDOWN_VOICE) or COUNTDOWN_VOICE
    if voice not in _loaded:
        try:
            import pygame
            folder = os.path.join(settings.clip_library_dir(), COUNTDOWN_FOLDER, voice)
            _loaded[voice] = {n: pygame.mixer.Sound(os.path.join(folder, "%d.wav" % n)) for n in (5, 4, 3, 2, 1)}
        except Exception as err:
            log.warning("No crash countdown recordings for %s: %s", voice, err)
            _loaded[voice] = None
    return _loaded[voice]


def _play(sound):
    try:
        import pygame
        sound.set_volume(settings.get_volume(settings.MASTER_VOLUME_KEY))
        pygame.mixer.find_channel(True).play(sound)
    except Exception as err:
        log.warning("Could not play the crash countdown: %s", err)
