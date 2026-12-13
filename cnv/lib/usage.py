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

Without that permission, the credits left are counted here: set_balance()
keeps the balance the Subscription page showed ("elevenlabs_balance" in
config.json) with what had already been counted that day, and the credits
counted since are taken off it.  It holds until the plan renews.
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


def record(characters, credits=None, path=USAGE_FILE):
    """
    Add one line to today's count.  credits is what ElevenLabs said it cost;
    when it didn't say, the characters are counted, as ElevenLabs used to.
    """
    with _lock:
        try:
            day = datetime.now().strftime("%Y-%m-%d")
            data = read(path)
            days = data["pcs"].setdefault(_this_pc(), {}).setdefault("days", {})
            entry = days.setdefault(day, {"credits": 0, "characters": 0, "requests": 0})
            entry["credits"] = (entry.get("credits") or 0) + int(
                characters if credits is None else credits
            )
            entry["characters"] = entry.get("characters", 0) + int(characters)
            entry["requests"] = entry.get("requests", 0) + 1
            for old in sorted(days)[:-DAYS_KEPT]:
                del days[old]
            write(data, path)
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


def _credits_since(day_key):
    total = 0
    for section in read()["pcs"].values():
        for day, entry in ((section or {}).get("days") or {}).items():
            if day >= day_key:
                total += entry.get("credits") or 0
    return total


def set_balance(credits, today=None):
    """The balance the ElevenLabs Subscription page shows now."""
    from cnv.lib import settings

    day_key = (today or date.today()).strftime("%Y-%m-%d")
    settings.set_config_key("elevenlabs_balance", {
        "credits": int(credits),
        "day": day_key,
        # what was counted that day before the balance was read
        "counted_before": _credits_since(day_key),
    })


def remaining(today=None):
    """Credits left by our own count, or None when there's no balance for this plan period."""
    from cnv.lib import settings

    balance = settings.get_config_key("elevenlabs_balance", None)
    if not isinstance(balance, dict) or "credits" not in balance:
        return None
    day_key = balance.get("day", "")
    start_key = period_start(today).strftime("%Y-%m-%d")
    if day_key < start_key:
        return None  # the plan has renewed since: the balance is out of date
    spent = _credits_since(day_key) - (balance.get("counted_before") or 0)
    return int(balance["credits"]) - spent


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


def share_used(account_figures=None):
    """How much of the plan's credits is used, 0 to 1, or None when not known."""
    if account_figures:
        used, allowance, _ = account_figures
        return max(0.0, min(1.0, used / float(allowance))) if allowance else None
    from cnv.lib import settings

    balance = settings.get_config_key("elevenlabs_balance", None)
    left = remaining()
    if left is None or not isinstance(balance, dict) or not balance.get("credits"):
        return None
    return max(0.0, min(1.0, 1 - left / float(balance["credits"])))


def summary(account_figures=None):
    """One line for the window."""
    today, period, _ = counts()
    start = period_start()
    line = "ElevenLabs: {:,} credits today, {:,} since {} {}".format(
        today, period, start.strftime("%b"), start.day
    )
    left = None if account_figures else remaining()
    if left is not None:
        line = "ElevenLabs: {:,} credits left  |  {:,} used today".format(left, today)
    if account_figures:
        used, allowance, reset = account_figures
        line = "ElevenLabs: {:,} of {:,} credits left  |  {:,} used today".format(
            allowance - used, allowance, today)
        if reset:
            line += "  |  renews " + reset.strftime("%b %d").replace(" 0", " ")
    return line


# --- OpenAI -------------------------------------------------------------
# OpenAI doesn't let an ordinary API key read the account's balance or bill,
# so what Sidekick spends is worked out here from each line, at OpenAI's
# published prices, and kept like the ElevenLabs count (by PC and day; the
# "credits" are thousandths of a dollar).  It is an estimate: a few cents
# either way over a month.
OPENAI_FILE = "openai_usage.json"
# dollars a minute of speech for the models that are paid by the audio made
OPENAI_DOLLARS_PER_MINUTE = {"gpt-4o-mini-tts": 0.015}
# dollars a million characters for the ones paid by the text sent
OPENAI_DOLLARS_PER_MILLION_CHARACTERS = {"tts-1": 15.0, "tts-1-hd": 30.0}


def openai_dollars(model, characters, seconds):
    for name, price in OPENAI_DOLLARS_PER_MINUTE.items():
        if (model or "").startswith(name):
            return price * seconds / 60.0
    for name, price in OPENAI_DOLLARS_PER_MILLION_CHARACTERS.items():
        if model == name:
            return price * characters / 1e6
    return OPENAI_DOLLARS_PER_MINUTE["gpt-4o-mini-tts"] * seconds / 60.0


def record_openai(model, characters, seconds):
    thousandths = int(round(openai_dollars(model, characters, seconds) * 1000))
    record(characters, max(thousandths, 1), path=OPENAI_FILE)


def openai_counts(today=None):
    """(dollars today, dollars this calendar month)"""
    today = today or date.today()
    today_key = today.strftime("%Y-%m-%d")
    month_key = today.strftime("%Y-%m-")
    day = month = 0
    for section in read(OPENAI_FILE)["pcs"].values():
        for key, entry in ((section or {}).get("days") or {}).items():
            spent = entry.get("credits") or 0
            if key == today_key:
                day += spent
            if key.startswith(month_key):
                month += spent
    return day / 1000.0, month / 1000.0


def openai_budget():
    """The monthly amount set for OpenAI ("openai_monthly_budget" in config.json), or None."""
    from cnv.lib import settings
    try:
        budget = float(settings.get_config_key("openai_monthly_budget", 0) or 0)
    except (TypeError, ValueError):
        return None
    return budget if budget > 0 else None


def openai_share_used():
    budget = openai_budget()
    if not budget:
        return None
    return max(0.0, min(1.0, openai_counts()[1] / budget))


def openai_summary():
    today, month = openai_counts()
    line = "OpenAI (estimated): ${:.2f} this month, ${:.2f} today".format(month, today)
    budget = openai_budget()
    if budget:
        line = "OpenAI (estimated): ${:.2f} of ${:.2f} left this month  |  ${:.2f} used today".format(
            max(0.0, budget - month), budget, today)
    return line
