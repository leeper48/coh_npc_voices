"""
Which villain group an enemy you're fighting belongs to.

Many names are used by more than one group (a Rikti Guardian and a Circle of
Thorns Guardian), and Sidekick's game data files each name under one group
only.  So the group is worked out from the fight itself:

1. Their powers.  "Guardian hits you with their Rikti Pistol" and
   "Guardian MISSES! Rikti Pistol power had ..." name the power.  Which group
   uses which power is learned from the combat log (yours, past and present):
   a power counts only once it has been seen used by one group alone, by more
   than one kind of enemy.  Flamethrower, Brawl and the like are used by many
   groups and never count.
2. The other enemies in the same fight vote: groups nearly always fight
   alone.  A Chief Mesmerist (Rikti) a few seconds ago makes an unclear
   Guardian a Rikti.

The power wins when the two disagree.  When neither is clear, the group is
unknown (None), and nothing is guessed.
"""
import collections
import glob
import json
import logging
import os
import re
import threading
import time

import cnv.lib.settings as settings

log = logging.getLogger(__name__)

# a fight: enemies seen within this many seconds of each other
FIGHT_SECONDS = 30
# a power belongs to a group when this share of its uses is that group's ...
POWER_SHARE = 0.85
# ... seen this many times, from at least this many kinds of enemy
POWER_USES = 3
POWER_USERS = 2
# a vote is clear with at least this many other kinds of enemy, this share agreeing
VOTE_MIN = 2
VOTE_SHARE = 0.67

# powers many groups use: never taken as a sign of the group, however your
# logs look so far
COMMON_POWERS = {
    "brawl", "punch", "kick", "explode", "power punch", "flamethrower",
    "flame thrower", "grenade launcher", "missile launcher", "frag grenade",
    "heavy grenade", "pistol", "shotgun", "assault rifle", "sniper rifle",
    "taser", "bite", "claw swipe", "slash", "smash", "haymaker",
}
# a power named after a group is that group's ("Rikti Rifle")
NAMED_POWER_GROUPS = {
    "rikti": "rikti", "nemesis": "nemesis", "jaeger": "nemesis",
    "council": "council", "malta": "maltaendgame", "carnival": "carnival",
}

_HITS_YOU = re.compile(r"^(?P<name>.+?) hits you with their (?P<power>.+?) for [\d.,]+ points")
_MISSES_YOU = re.compile(r"^(?P<name>.+?) MISSES! (?P<power>.+?) power had ")
_YOU_HIT = re.compile(r"^You hit (?P<name>.+?) with your .+? for [\d.,]+ points")
_YOU_MISS = re.compile(r"^You MISSED (?P<name>.+?)!! Your .+? power had ")


def group_key(group):
    """ "CircleOfThorns" and "Circle of Thorns" are the same group."""
    return re.sub(r"[^a-z0-9]", "", (group or "").lower())


def data_group(name, stored=None):
    """The group the game data (or the voices list) files this name under."""
    group = (settings.get_npc_data(name) or {}).get("group_name") or stored \
        or settings.group_from_title(name)
    return group_key(group) or None


def read_line(line):
    """(enemy name, power or None) for a combat log line, or None."""
    for pattern in (_HITS_YOU, _MISSES_YOU):
        match = pattern.match(line)
        if match:
            return match.group("name").strip(), match.group("power").strip()
    for pattern in (_YOU_HIT, _YOU_MISS):
        match = pattern.match(line)
        if match:
            return match.group("name").strip(), None
    return None


class GroupDetector:
    def __init__(self, now=time.monotonic, hero_names=()):
        self.now = now
        self.hero_names = set(hero_names)
        # power -> group -> set of enemy names seen using it
        self.power_users = collections.defaultdict(lambda: collections.defaultdict(set))
        self.power_uses = collections.defaultdict(collections.Counter)
        self.seen = collections.OrderedDict()   # name -> when last seen in a fight
        self.power_seen = {}                    # name -> (when, group) from a power
        self.lock = threading.Lock()

    # -- learning -------------------------------------------------------

    def learn(self, name, power):
        group = data_group(name)
        if not group or not power or name in self.hero_names:
            return
        with self.lock:
            self.power_users[power][group].add(name)
            self.power_uses[power][group] += 1

    def learn_from_logs(self, logdir):
        """Learn powers from the saved chat logs (on the side: it reads files)."""
        def run():
            count = 0
            for path in sorted(glob.glob(os.path.join(logdir, "chatlog*.txt"))):
                try:
                    with open(path, encoding="utf-8", errors="ignore") as handle:
                        for line in handle:
                            parts = line.rstrip("\n").split(None, 2)
                            if len(parts) == 3:
                                found = read_line(parts[2])
                                if found and found[1]:
                                    self.learn(*found)
                                    count += 1
                except OSError:
                    continue
            log.info("Enemy powers learned from the chat logs: %d uses, %d powers tell the group",
                     count, sum(1 for power in list(self.power_uses) if self.power_group(power)))
        threading.Thread(target=run, name="learn powers", daemon=True).start()

    def power_group(self, power):
        """The one group that uses this power, or None when it isn't clear."""
        lowered = power.lower()
        if lowered in COMMON_POWERS:
            return None
        for word, group in NAMED_POWER_GROUPS.items():
            if word in lowered.split():
                return group
        with self.lock:
            uses = self.power_uses.get(power)
            if not uses:
                return None
            group, top = uses.most_common(1)[0]
            total = sum(uses.values())
            users = len(self.power_users[power][group])
        if total >= POWER_USES and top / total >= POWER_SHARE and users >= POWER_USERS:
            return group
        return None

    # -- the fight ------------------------------------------------------

    def observe(self, line):
        """Every combat log line goes through here."""
        found = read_line(line)
        if not found:
            return
        name, power = found
        if name in self.hero_names:
            return
        now = self.now()
        self.seen[name] = now
        self.seen.move_to_end(name)
        while self.seen and now - next(iter(self.seen.values())) > FIGHT_SECONDS * 4:
            self.seen.popitem(last=False)
        if power:
            self.learn(name, power)
            group = self.power_group(power)
            if group:
                self.power_seen[name] = (now, group)

    def group_of(self, name):
        """
        (group, how) for an enemy in the fight now, or (None, why) when it
        isn't clear.  how: "power" or "vote".
        """
        now = self.now()
        when, group = self.power_seen.get(name, (None, None))
        if group and now - when <= FIGHT_SECONDS * 2:
            return group, "power"

        votes = collections.Counter()
        for other, seen_at in list(self.seen.items()):
            if other == name or now - seen_at > FIGHT_SECONDS:
                continue
            p_when, p_group = self.power_seen.get(other, (None, None))
            if p_group and now - p_when <= FIGHT_SECONDS * 2:
                votes[p_group] += 2   # its group is known for sure
            else:
                other_group = data_group(other)
                if other_group:
                    votes[other_group] += 1
        if votes:
            group, top = votes.most_common(1)[0]
            if sum(votes.values()) >= VOTE_MIN and top / sum(votes.values()) >= VOTE_SHARE:
                return group, "vote"
        return None, "unclear"
