"""
Keeps count of the characters Sidekick sends to ElevenLabs, which is what
ElevenLabs charges for.

The count lives in elevenlabs_usage.json next to the app.  Speech is made in
more than one process, so every change re-reads the file and replaces it whole.

If the API key has the "User: Read" permission the real account figures
(used / allowance / reset date) are available too; without it only Sidekick's
own count is known.
"""
import json
import logging
import os
import threading
import time
from datetime import datetime

log = logging.getLogger(__name__)

USAGE_FILE = "elevenlabs_usage.json"
# lines are recorded on more than one thread at a time
_lock = threading.Lock()


def _read():
    try:
        with open(USAGE_FILE, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def record(characters):
    """Add one request of this many characters to today's and this month's count."""
    with _lock:
        try:
            now = datetime.now()
            day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
            data = _read()
            days = data.setdefault("days", {})
            months = data.setdefault("months", {})
            for table, key in ((days, day), (months, month)):
                entry = table.setdefault(key, {"characters": 0, "requests": 0})
                entry["characters"] += int(characters)
                entry["requests"] += 1
            # a couple of months of days is plenty
            for old in sorted(days)[:-62]:
                del days[old]

            scratch = "%s.%s.tmp" % (USAGE_FILE, os.getpid())
            with open(scratch, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=1)
            for _ in range(5):
                try:
                    os.replace(scratch, USAGE_FILE)
                    break
                except PermissionError:
                    time.sleep(0.05)  # another process is mid-replace
        except Exception as err:  # never let bookkeeping stop a line being spoken
            log.warning("Could not record ElevenLabs usage: %s", err)


def counts():
    """(characters today, characters this month, requests this month)"""
    now = datetime.now()
    data = _read()
    today = data.get("days", {}).get(now.strftime("%Y-%m-%d"), {})
    month = data.get("months", {}).get(now.strftime("%Y-%m"), {})
    return today.get("characters", 0), month.get("characters", 0), month.get("requests", 0)


def account(client):
    """
    The account's own figures as (used, allowance, reset datetime), or None
    when the API key isn't allowed to read them.
    """
    try:
        subscription = client.user.get_subscription()
        reset = subscription.next_character_count_reset_unix
        return (
            subscription.character_count,
            subscription.character_limit,
            datetime.fromtimestamp(reset) if reset else None,
        )
    except Exception as err:
        log.debug("ElevenLabs account figures not available: %s", err)
        return None


def summary(account_figures=None):
    """One line for the window."""
    today, month, _ = counts()
    line = "ElevenLabs: {:,} characters today, {:,} this month".format(today, month)
    if account_figures:
        used, allowance, reset = account_figures
        line += "  |  account: {:,} of {:,} used".format(used, allowance)
        if allowance:
            line += " ({:.0f}%)".format(100.0 * used / allowance)
        if reset:
            line += ", resets " + reset.strftime("%b %d").replace(" 0", " ")
    return line
