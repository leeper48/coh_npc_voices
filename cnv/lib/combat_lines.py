"""
Combat lines: when you fight an enemy, now and then play one of the lines
that enemy has already been recorded saying, though they didn't say it in
chat just now.  Only recordings already on disk are used, so this costs no
ElevenLabs credits.

A fight is seen in the combat log:

    You hit Galaxy Adjutant with your Dynamo for 43.2 points of Energy damage.
    Dragoon hits you with their Gatling Gun for 12 points of Lethal damage.

An enemy with nothing recorded borrows a line recorded by another of its
group (a Council Galaxy can use a line a Council Archon said), played in that
one's voice.  As often as possible for now (see the limits below): never over another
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

log = logging.getLogger(__name__)

TOGGLE = "Speak Combat Lines"

# no more than one combat line this often, from anyone
EVERY_SECONDS = 0
# the same enemy waits longer than that before speaking again
SAME_ENEMY_SECONDS = 20
# and when allowed, an enemy speaks only some of the time
CHANCE = 1.0
# a line, whoever says it, isn't heard again for this long
LINE_REST_SECONDS = 20
# what an enemy has recorded is looked up again after this long, to take in
# lines recorded since
LOOKUP_SECONDS = 300

_YOU_HIT = re.compile(
    r"^You hit (?P<name>.+?) with your .+? for [\d.,]+ points of .+ damage"
)
_HITS_YOU = re.compile(
    r"^(?P<name>.+?) hits you with their .+? for [\d.,]+ points of .+ damage"
)


def _group_key(group):
    return re.sub(r"[^a-z0-9]", "", (group or "").lower())


def enemy_in(line):
    """The enemy this combat log line is a fight with, or None."""
    for pattern in (_YOU_HIT, _HITS_YOU):
        match = pattern.match(line)
        if match:
            return match.group("name").strip()
    return None


class CombatLines:
    def __init__(self, now=time.monotonic, chance=random.random):
        self.now = now
        self.chance = chance
        self.last_line = -EVERY_SECONDS
        self.last_by_enemy = {}   # name -> when they last spoke
        self.line_used = {}       # line -> when it was last played
        self.known = {}           # name -> (when looked up, [lines with a recording])

    def _own_lines(self, session, character):
        """(speaker, line) for each line this NPC has a recording of."""
        out = []
        phrases = session.scalars(
            select(models.Phrases).where(models.Phrases.character_id == character.id)
        ).all()
        for phrase in phrases:
            message, _ = models.get_translated(phrase.id)
            if message and any(
                os.path.exists(settings.get_cachefile(character.name, message, "npc", rank) + ".wav")
                for rank in ("primary", "secondary")
            ):
                out.append((character.name, message))
        return out

    def recorded_lines(self, name):
        """
        (speaker, line) pairs this enemy can be heard saying: their own
        recorded lines, or when they have none, lines recorded by others of
        their group (an enemy group: a friendly contact only says their own).
        Each line is played as the one who recorded it.
        """
        looked, lines = self.known.get(name, (None, None))
        if looked is not None and self.now() - looked < LOOKUP_SECONDS:
            return lines
        lines = []
        try:
            with models.db() as session:
                character = models.Character.get(name, "npc", session)
                group = None
                if character is not None:
                    lines = self._own_lines(session, character)
                    group = character.group_name
                if not lines and settings.is_enemy(name, group):
                    group = (settings.get_npc_data(name) or {}).get("group_name") or group \
                        or settings.group_from_title(name)
                    if group:
                        # the game data says "CircleOfThorns", the voices
                        # may say "Circle of Thorns"
                        key = _group_key(group)
                        members = session.scalars(
                            select(models.Character).where(
                                models.Character.category == models.category_str2int("npc"),
                            )
                        ).all()
                        for member in members:
                            if _group_key(member.group_name) != key:
                                continue
                            if member.name not in settings.NARRATOR_DIRECTIONS \
                                    and not settings.is_muted(member.name, "npc"):
                                lines.extend(self._own_lines(session, member))
        except Exception as err:
            log.debug("No recorded lines for %s: %s", name, err)
        self.known[name] = (self.now(), lines)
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

    def line_for(self, log_line, hero_name=None):
        """
        A (speaker, line) for the enemy in this combat log line, or None when
        they shouldn't speak now.  The speaker is whoever recorded the line:
        the enemy, or another of their group.
        """
        name = enemy_in(log_line)
        if not name or name == hero_name:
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
        lines = [
            pair for pair in self.recorded_lines(name)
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
        self.last_line = now
        self.last_by_enemy[name] = now
        self.line_used[line] = now
        return speaker, line
