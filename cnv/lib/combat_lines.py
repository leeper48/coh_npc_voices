"""
Combat lines: when you fight an enemy, now and then play one of the lines
that enemy has already been recorded saying, though they didn't say it in
chat just now.  Only recordings already on disk are used, so this costs no
ElevenLabs credits.

A fight is seen in the combat log:

    You hit Galaxy Adjutant with your Dynamo for 43.2 points of Energy damage.
    Dragoon hits you with their Gatling Gun for 12 points of Lethal damage.

An enemy's own recorded lines come first.  One with none borrows a line
recorded by another of its group, in that one's voice, but only when the
group is clear from the fight (cnv/lib/group_detect.py): a Rikti Guardian
gets a Rikti line, never a Circle of Thorns one.  When the group isn't
clear, it stays quiet.

As often as possible for now (see the limits below): never over another
line, and no enemy or line again within 20 seconds.
"""
import logging
import os
import random
import re
import time

from sqlalchemy import select

import cnv.database.models as models
import cnv.lib.settings as settings
from cnv.lib.group_detect import GroupDetector, group_key

log = logging.getLogger(__name__)

TOGGLE = "Speak Combat Lines"

# no more than one combat line this often, from anyone
EVERY_SECONDS = 0
# the same enemy waits longer than that before speaking again
SAME_ENEMY_SECONDS = 45
# and when allowed, an enemy speaks only some of the time
CHANCE = 1.0
# a line, whoever says it, isn't heard again for this long
LINE_REST_SECONDS = 120
# the start of the line the Voices tab previews a voice with
SAMPLE_LINE = "I have no record of what"
# what an enemy has recorded is looked up again after this long, to take in
# lines recorded since
LOOKUP_SECONDS = 300

# things in a fight that aren't anyone: they never speak
# An enemy with no recorded lines of its own may say another member of its
# group's line.  Off: a borrowed line is the other character's recording, in
# their voice (a husk would speak as Elder of Death), so each enemy only says
# what it has said itself.
BORROW_FROM_GROUP = False

# Death calls: now and then a defeated enemy lets out one of these, with its
# own effects.  They are made from the standard recordings
# (settings.standard_death_call), so they cost nothing: every name gets all
# of them.
DEATH_CALLS = settings.DEATH_CALLS
DEATH_CALLS_PER_NAME = len(DEATH_CALLS)
DEATH_CALL_CHANCE = 1.0
_DEFEATED = re.compile(r"^You have defeated (.+?)\.?$")

NOT_SPEAKERS = re.compile(
    r"\b(gas|machine|turret|pylon|generator|bomb|pod|portal|drone|flames?|"
    r"mine|trap|totem|anchor|beacon|reactor|stabilizer|growth|spore|seeker|"
    r"caltrops|tar patch|ice patch|crystal|bonfire|"
    # Banished Pantheon: the coffins husks come out of, and the husks
    # themselves (mindless mummies)
    r"chamber|husk)\b", re.IGNORECASE
)

_YOU_HIT = re.compile(
    r"^You hit (?P<name>.+?) with your .+? for [\d.,]+ points of .+ damage"
)
_HITS_YOU = re.compile(
    r"^(?P<name>.+?) hits you with their .+? for [\d.,]+ points of .+ damage"
)


def enemy_in(line):
    """The enemy this combat log line is a fight with, or None."""
    for pattern in (_YOU_HIT, _HITS_YOU):
        match = pattern.match(line)
        if match:
            return match.group("name").strip()
    return None


# which group you're fighting: enemies hit, hitting you or defeated lately
# "Guardian HITS you! Rikti Pistol power had..." / "Guardian hits you with
# their Crystal Shards for 46.97 points..."
_POWER_USED = re.compile(
    r"^(?P<name>[A-Z].+?) (?:(?:HITS you|MISSES)! (?P<a>.+?) power (?:had|was)|hits you with their (?P<b>.+?) for )"
)
_FIGHTING = re.compile(
    r"^(?:You hit (?P<a>.+?) with |(?P<b>[A-Z].+?) (?:HITS you|hits you|MISSES)|You have defeated (?P<c>.+?)\.?$)"
)
FIGHT_WINDOW_SECONDS = 180
FIGHT_MIN_SEEN = 3
FIGHT_MIN_SHARE = 0.6


class CombatLines:
    def __init__(self, now=time.monotonic, chance=random.random):
        self.now = now
        self.chance = chance
        self.last_line = -EVERY_SECONDS
        self.last_by_enemy = {}   # name -> when they last spoke
        self.line_used = {}       # line -> when it was last played
        self.known = {}           # name -> (when looked up, [lines with a recording])
        self.groups = {}          # group -> (when looked up, [lines with a recording])
        self.detector = GroupDetector(now=now)
        try:
            self.detector.hero_names = set(self.player_names())
            logdir = settings.get_config_key("logdir")
            if logdir:
                self.detector.learn_from_logs(logdir)
        except Exception as err:
            log.debug("Not learning enemy powers: %s", err)

    def _own_lines(self, session, character):
        """(speaker, line) for each line this NPC has a recording of."""
        out = []
        phrases = session.scalars(
            select(models.Phrases).where(models.Phrases.character_id == character.id)
        ).all()
        for phrase in phrases:
            message, _ = models.get_translated(phrase.id)
            if message and message.startswith(SAMPLE_LINE):
                continue  # the Voices tab's preview line, not something they said
            if message in DEATH_CALLS:
                continue  # only heard when they go down
            if message and any(
                os.path.exists(settings.get_cachefile(character.name, message, "npc", rank) + ".wav")
                for rank in ("primary", "secondary")
            ):
                out.append((character.name, message))
        return out

    def recorded_lines(self, name):
        """
        (speaker, line) pairs this enemy can be heard saying: only lines
        recorded for this very name.  (Borrowing from others of their group
        went wrong where a name is used by more than one group: a Rikti
        Guardian spoke a Circle of Thorns line.)
        """
        looked, lines = self.known.get(name, (None, None))
        if looked is not None and self.now() - looked < LOOKUP_SECONDS:
            return lines
        lines = []
        try:
            with models.db() as session:
                character = models.Character.get(name, "npc", session)
                if character is not None:
                    lines = self._own_lines(session, character)
        except Exception as err:
            log.debug("No recorded lines for %s: %s", name, err)
        self.known[name] = (self.now(), lines)
        return lines

    def group_lines(self, group):
        """(speaker, line) recorded by any NPC filed under this group."""
        looked, lines = self.groups.get(group, (None, None))
        if looked is not None and self.now() - looked < LOOKUP_SECONDS:
            return lines
        lines = []
        try:
            from cnv.lib.group_detect import data_group
            with models.db() as session:
                members = session.scalars(
                    select(models.Character).where(
                        models.Character.category == models.category_str2int("npc")
                    )
                ).all()
                for member in members:
                    if member.name in settings.NARRATOR_DIRECTIONS or settings.is_muted(member.name, "npc"):
                        continue
                    if data_group(member.name, member.group_name) == group:
                        lines.extend(self._own_lines(session, member))
        except Exception as err:
            log.debug("No lines for group %s: %s", group, err)
        self.groups[group] = (self.now(), lines)
        return lines

    def player_names(self):
        looked, names = self.known.get(None, (None, None))
        if looked is not None and self.now() - looked < LOOKUP_SECONDS:
            return names
        names = []
        try:
            with models.db() as session:
                names = list(session.scalars(
                    select(models.Character.name).where(
                        models.Character.category == models.category_str2int("player")
                    )
                ).all())
        except Exception as err:
            log.debug("No player names: %s", err)
        self.known[None] = (self.now(), names)
        return names

    def same_name(self, name):
        """
        A name several groups share, as the one whose power it used on you
        last ("Guardian (Rikti)"); the name as it is when none has been seen.
        """
        group = getattr(self, "power_group", {}).get(name)
        return settings.same_name_in_group(name, group) if group else name

    def track_fight(self, log_line):
        """Note the group of an enemy in this combat line, for current_group()."""
        used = _POWER_USED.match(log_line.strip())
        if used and used.group("name") in settings.SAME_NAME_NPCS:
            group = settings.SAME_NAME_NPCS[used.group("name")].get(
                (used.group("a") or used.group("b") or "").strip()
            )
            if group:
                if not hasattr(self, "power_group"):
                    self.power_group = {}
                self.power_group[used.group("name")] = group
        found = _FIGHTING.match(log_line.strip())
        if not found:
            return
        name = (found.group("a") or found.group("b") or found.group("c") or "").strip()
        # only groups the game data is sure of: not a placeholder rank's, and
        # not one learned from an earlier fight
        data = settings.get_npc_data(name) if name and settings.group_is_known(name) else None
        group = (data or {}).get("group_name")
        if not group or group.startswith("("):
            return
        if not hasattr(self, "fight"):
            self.fight = []
        now = self.now()
        self.fight.append((now, group))
        self.fight = [(t, g) for t, g in self.fight if now - t <= FIGHT_WINDOW_SECONDS]

    def current_group(self):
        """The group you've mostly been fighting the last few minutes, or None."""
        now = self.now()
        recent = [g for t, g in getattr(self, "fight", []) if now - t <= FIGHT_WINDOW_SECONDS]
        if len(recent) < FIGHT_MIN_SEEN:
            return None
        group = max(set(recent), key=recent.count)
        return group if recent.count(group) / float(len(recent)) >= FIGHT_MIN_SHARE else None

    def death_call_for(self, log_line, hero_name=None):
        """
        A (name, call) when this line is a defeat and this one gets a death
        call (every defeat, at DEATH_CALL_CHANCE 1.0), or None.  The call may still need
        recording: it is queued like anything else the NPC says.
        """
        found = _DEFEATED.match(log_line.strip())
        if not found:
            return None
        name = found.group(1).strip()
        if " and their " in name or "Mission Accomplished" in name:
            # "You have defeated Orestes and their Circle Of Thorns crew.
            # Mission Accomplished": the mission's end, not someone falling
            return None
        if not name or name == hero_name or NOT_SPEAKERS.search(name):
            return None
        if not settings.get_toggle(settings.taggify(TOGGLE), "on"):
            return None
        if settings.is_muted(name, "npc") or name in settings.NARRATOR_DIRECTIONS:
            return None
        if name in self.player_names():
            return None
        if self.chance() >= DEATH_CALL_CHANCE:
            return None
        recorded = [
            call for call in DEATH_CALLS
            if os.path.exists(settings.get_cachefile(name, call, "npc", "primary") + ".wav")
        ]
        pool = recorded if len(recorded) >= DEATH_CALLS_PER_NAME else DEATH_CALLS
        return name, random.choice(pool)

    def line_for(self, log_line, hero_name=None):
        """
        A (speaker, line) for the enemy in this combat log line, or None when
        they shouldn't speak now.  The speaker is whoever recorded the line:
        the enemy itself.
        """
        self.detector.observe(log_line)
        name = enemy_in(log_line)
        if name in settings.SAME_NAME_NPCS:
            # "Guardian" with a Rikti Pistol speaks as "Guardian (Rikti)"
            name = self.same_name(name)
        if not name or name == hero_name or NOT_SPEAKERS.search(name):
            return None
        if not settings.get_toggle(settings.taggify(TOGGLE), "on"):
            return None
        if settings.is_muted(name, "npc") or name in settings.NARRATOR_DIRECTIONS:
            return None

        now = self.now()
        if now - self.last_line < EVERY_SECONDS:
            return None
        if now - self.last_by_enemy.get(name, -SAME_ENEMY_SECONDS) < SAME_ENEMY_SECONDS:
            return None

        heroes = self.player_names()
        own = self.recorded_lines(name)
        how = "own"
        if not own and BORROW_FROM_GROUP:
            group, how = self.detector.group_of(name)
            if not group:
                return None
            own = self.group_lines(group)
        lines = [
            pair for pair in own
            if now - self.line_used.get(pair[1], -LINE_REST_SECONDS) >= LINE_REST_SECONDS
            # a line naming a hero ("Alex? Here?") is only heard
            # when the enemy really says it in chat, never as a combat line
            and not any(hero in pair[1] for hero in heroes)
        ]
        if not lines:
            return None
        if self.chance() >= CHANCE:
            # not this time; give them a moment before trying again
            self.last_by_enemy[name] = now - SAME_ENEMY_SECONDS + EVERY_SECONDS
            return None

        speaker, line = random.choice(lines)
        if how != "own":
            log.info("Combat line for %s borrowed from %s (group known by %s)", name, speaker, how)
        self.last_line = now
        self.last_by_enemy[name] = now
        self.line_used[line] = now
        return speaker, line
