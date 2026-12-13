"""
Keeps count of the ElevenLabs credits Sidekick spends.

ElevenLabs says what each line cost (the "character-cost" it sends back with
the audio), and that is what is counted here.  The newer models cost less than
one credit per character, so counting characters runs well over the bill.

The count lives in elevenlabs_usage.json next to the app, by PC and by day:

    {"pcs": {"<PC name>": {"days": {"2026-12-13": {"credits": 19,
                                                     "characters": 48,
                                                     "requests": 1}}}}}

Each PC adds only to its own part, so when the file is shared between PCs
(cnv/lib/sync.py) the parts can be merged without losing or doubling a line.
Speech is made in more than one process, so every change re-reads the file
and replaces it whole.

The total shown runs from the day the ElevenLabs plan renews
("elevenlabs_reset_day" in config.json, 1 when not set), the way the
ElevenLabs Subscription page counts.  If the API key has the "User: Read"
permission the account's own figures are shown as well.
"""
import json
import logging
import os
import platform
import threading
import time
from datetime import date, datetime

log = logging.getLogger(__name__)

USAGE_FILE = "elevenlabs_usage.json"
# what the counts before credits were read are filed under
EARLIER = "earlier"
DAYS_KEPT = 100
# lines are recorded on more than one thread at a time
_lock = threading.Lock()


def _this_pc():
    return platform.node() or "this PC"


def _upgrade(data):
    """
    Files written before the count was by PC (and by credit) have "days" and
    "months" at the top.  Their counts were characters, not credits, so the
    credits of those days are unknown (None) until filled in.
    """
    if not isinstance(data, dict):
        return {"pcs": {}}
    pcs = data.get("pcs")
    if not isinstance(pcs, dict):
        pcs = {}
    if "days" in data and EARLIER not in pcs:
        pcs[EARLIER] = {"days": {
            day: {
                "credits": None,
                "characters": entry.get("characters", 0),
                "requests": entry.get("requests", 0),
            }
            for day, entry in (data.get("days") or {}).items()
        }}
    return {"pcs": pcs}


def read(path=USAGE_FILE):
    try:
        with open(path, encoding="utf-8") as handle:
            return _upgrade(json.load(handle))
    except (OSError, ValueError):
        return {"pcs": {}}


def write(data, path=USAGE_FILE):
    scratch = "%s.%s.tmp" % (path, os.getpid())
    with open(scratch, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1)
    for _ in range(5):
        try:
            os.replace(scratch, path)
            return
        except PermissionError:
            time.sleep(0.05)  # another process is mid-replace
    os.replace(scratch, path)


def _better(a, b):
    """Of two copies of one PC's day, the one that knows more."""
    if a is None:
        return b
    if b is None:
        return a
    if a.get("requests", 0) != b.get("requests", 0):
        return a if a.get("requests", 0) > b.get("requests", 0) else b
    # same lines: prefer the copy whose credits are known
    return b if a.get("credits") is None and b.get("credits") is not None else a


def merge(mine, theirs):
    """
    Two copies of the count (this PC's and the shared folder's) as one.  Each
    PC only ever adds to its own days, so for every PC and day the copy with
    more lines is the newer one.
    """
    mine, theirs = _upgrade(mine), _upgrade(theirs)
    out = {"pcs": {}}
    for pc in set(mine["pcs"]) | set(theirs["pcs"]):
        a = (mine["pcs"].get(pc) or {}).get("days") or {}
        b = (theirs["pcs"].get(pc) or {}).get("days") or {}
        out["pcs"][pc] = {"days": {day: _better(a.get(day), b.get(day)) for day in set(a) | set(b)}}
    return out


def record(characters, credits=None):
    """
    Add one line to today's count.  credits is what ElevenLabs said it cost;
    when it didn't say, the characters are counted, as ElevenLabs used to.
    """
    with _lock:
        try:
            day = datetime.now().strftime("%Y-%m-%d")
            data = read()
            days = data["pcs"].setdefault(_this_pc(), {}).setdefault("days", {})
            entry = days.setdefault(day, {"credits": 0, "characters": 0, "requests": 0})
            entry["credits"] = (entry.get("credits") or 0) + int(
                characters if credits is None else credits
            )
            entry["characters"] = entry.get("characters", 0) + int(characters)
            entry["requests"] = entry.get("requests", 0) + 1
            for old in sorted(days)[:-DAYS_KEPT]:
                del days[old]
            write(data)
        except Exception as err:  # never let bookkeeping stop a line being spoken
            log.warning("Could not record ElevenLabs usage: %s", err)


def period_start(today=None):
    """The day the current ElevenLabs plan period began."""
    from cnv.lib import settings  # here: settings is heavy, and imports a lot

    today = today or date.today()
    try:
        reset_day = int(settings.get_config_key("elevenlabs_reset_day", 1) or 1)
    except (TypeError, ValueError):
        reset_day = 1
    reset_day = max(1, min(28, reset_day))
    if today.day >= reset_day:
        return today.replace(day=reset_day)
    if today.month == 1:
        return today.replace(year=today.year - 1, month=12, day=reset_day)
    return today.replace(month=today.month - 1, day=reset_day)


def counts():
    """(credits today, credits this plan period, lines this plan period)"""
    today = date.today()
    today_key = today.strftime("%Y-%m-%d")
    start_key = period_start(today).strftime("%Y-%m-%d")
    day_credits = period_credits = period_lines = 0
    for section in read()["pcs"].values():
        for day, entry in ((section or {}).get("days") or {}).items():
            credits = entry.get("credits") or 0
            if day == today_key:
                day_credits += credits
            if start_key <= day <= today_key:
                period_credits += credits
                period_lines += entry.get("requests", 0)
    return day_credits, period_credits, period_lines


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
    today, period, _ = counts()
    start = period_start()
    line = "ElevenLabs: {:,} credits today, {:,} since {} {}".format(
        today, period, start.strftime("%b"), start.day
    )
    if account_figures:
        used, allowance, reset = account_figures
        line += "  |  account: {:,} of {:,} used".format(used, allowance)
        if allowance:
            line += " ({:.0f}%)".format(100.0 * used / allowance)
        if reset:
            line += ", resets " + reset.strftime("%b %d").replace(" 0", " ")
    return line
