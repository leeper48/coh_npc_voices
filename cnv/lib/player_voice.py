"""
The players and NPCs Sidekick most recently made a voice line for, and
switching one of them between a male and a female voice.

Sidekick can't know whether a player's character is a man or a woman, so a new
player gets a voice of either at random.  This is the quick way to put a wrong
guess right.
"""
import glob
import logging
import os
import random
import shutil

from sqlalchemy import select

import cnv.database.models as models
import cnv.lib.settings as settings

log = logging.getLogger(__name__)

PLAYER = models.category_str2int("player")
NPC = models.category_str2int("npc")


def _voices(engine_name):
    """The engine's voices as the cache has them: [{'voice_name':, 'gender':}, ...]"""
    engine_key = models.ENGINE_COSMETIC_TO_ID.get(engine_name)
    if not engine_key:
        return []
    try:
        return [v for v in (models.diskcache(f"{engine_key}_voice_name") or []) if v.get("voice_name")]
    except Exception as err:
        log.warning("No voice list for %s: %s", engine_name, err)
        return []


def recent_players(limit=5, exclude=None):
    """
    The last players a line was generated for, newest first, as a list of
    {'id', 'name', 'voice', 'gender', 'muted'}.  gender is 'Male', 'Female'
    or ''.  Muted players follow the recent ones however long ago they spoke,
    so there is always somewhere to un-mute them.
    """
    out = []
    muted = [m.lower() for m in settings.get_muted()]
    with models.db() as session:
        players = session.scalars(
            select(models.Character)
            .where(models.Character.category == PLAYER, models.Character.last_spoke.is_not(None))
            .order_by(models.Character.last_spoke.desc())
        ).all()
        for player in players:
            if exclude and player.name == exclude:
                continue
            voice = models.get_engine_config(player.id, "primary").get("voice_name") or ""
            gender = ""
            for row in _voices(player.engine):
                if row["voice_name"] == voice:
                    gender = (row.get("gender") or "").title()
                    break
            is_muted = player.name.lower() in muted
            if sum(1 for row in out if not row["muted"]) >= limit and not is_muted:
                continue
            out.append({
                "id": player.id, "name": player.name, "voice": voice,
                "gender": gender, "muted": is_muted,
            })
    # recent first, then the muted ones that have dropped off the recent list
    recent = out[:limit]
    return recent + [row for row in out[limit:] if row["muted"]]


def recent_npcs(limit=5):
    """
    The last NPCs a line was generated for, newest first, as a list of
    {'id', 'name', 'voice', 'gender', 'muted'}.  The zone event narrator
    isn't one of them: its voice is picked for the part.  Muted NPCs follow
    the recent ones however long ago they spoke, so there is always
    somewhere to un-mute them.
    """
    out = []
    muted = [m.lower() for m in settings.get_muted("npc")]
    with models.db() as session:
        npcs = session.scalars(
            select(models.Character)
            .where(models.Character.category == NPC, models.Character.last_spoke.is_not(None))
            .order_by(models.Character.last_spoke.desc())
        ).all()
        for npc in npcs:
            is_muted = npc.name.lower() in muted
            if npc.name in settings.NARRATOR_DIRECTIONS:
                continue
            if sum(1 for row in out if not row["muted"]) >= limit and not is_muted:
                continue
            voice = models.get_engine_config(npc.id, "primary").get("voice_name") or ""
            gender = ""
            for row in _voices(npc.engine):
                if row["voice_name"] == voice:
                    gender = (row.get("gender") or "").title()
                    break
            out.append({
                "id": npc.id, "name": npc.name, "voice": voice,
                "gender": gender, "muted": is_muted,
            })
    recent = out[:limit]
    return recent + [row for row in out[limit:] if row["muted"]]


def set_gender(character_id, gender):
    """
    Give this player or NPC a voice of the other kind, picked at random, and
    set their recorded lines aside so they are spoken again with it.  For an
    NPC the choice also goes into npc_voice_genders.csv.  Returns the new
    voice name, or None when the engine has no voice of that gender.
    """
    with models.db() as session:
        player = session.scalars(
            select(models.Character).where(models.Character.id == character_id)
        ).first()
        if player is None:
            return None
        name, engine_name = player.name, player.engine
        category = models.category_int2str(player.category)
        group_name = player.group_name

    if category == "npc":
        # on record, whatever happens to the voice below
        settings.set_gender_override(name, gender, group_name)

    config = models.get_engine_config(character_id, "primary")
    choices = [
        row["voice_name"] for row in _voices(engine_name)
        if (row.get("gender") or "").title() == gender.title()
    ]
    if not choices:
        log.warning("%s has no %s voices", engine_name, gender)
        return None
    if config.get("voice_name") in choices:
        return config["voice_name"]  # already that gender

    voice = random.choice(choices)
    _use_voice(character_id, name, category, config, voice)
    log.info('%s now speaks with the %s voice "%s"', name, gender, voice)
    return voice


def new_voice(character_id):
    """
    Give this player or NPC a different voice of the same gender, picked at
    random (any other voice when their gender isn't known), and say their
    lines again with it.  Returns the new voice name, or None when the engine
    has no other voice to give.
    """
    with models.db() as session:
        character = session.scalars(
            select(models.Character).where(models.Character.id == character_id)
        ).first()
        if character is None:
            return None
        name, engine_name = character.name, character.engine
        category = models.category_int2str(character.category)

    config = models.get_engine_config(character_id, "primary")
    current = config.get("voice_name")
    voices = _voices(engine_name)
    gender = ""
    for row in voices:
        if row["voice_name"] == current:
            gender = (row.get("gender") or "").title()
            break
    choices = [
        row["voice_name"] for row in voices
        if row["voice_name"] != current
        and (not gender or (row.get("gender") or "").title() == gender)
    ]
    if not choices:
        log.warning("%s has no other %s voice for %s", engine_name, gender or "", name)
        return None

    voice = random.choice(choices)
    _use_voice(character_id, name, category, config, voice)
    log.info('%s now speaks with the voice "%s" (was "%s")', name, voice, current)
    return voice


def _use_voice(character_id, name, category, config, voice):
    """Save the new voice, and set the old recordings aside to be said again."""
    models.set_engine_config(character_id, "primary", dict(config, voice_name=voice))

    # their old lines are in the old voice
    _, clean = settings.clean_customer_name(name)
    folder = os.path.join(settings.clip_library_dir(), category, clean)
    if os.path.isdir(folder) and glob.glob(os.path.join(folder, "*")):
        aside = os.path.join(settings.clip_library_dir(), "_before_voice_change", category, clean)
        os.makedirs(os.path.dirname(aside), exist_ok=True)
        shutil.rmtree(aside, ignore_errors=True)
        try:
            shutil.move(folder, aside)
        except OSError as err:
            log.warning("Could not set aside the old clips of %s: %s", name, err)
        else:
            # say those lines again in the new voice now, not the next time
            # they come up.  The window does them one at a time (see
            # record_next): an engine can only be used from the window's
            # own thread.
            pending.extend(lines_to_record(character_id, aside))


# lines waiting to be recorded again after a change of voice, oldest first:
# (character id, the line)
pending = []


def last_clip(category, name):
    """
    The newest recording this character has, as a path, or None.
    category is 'player' or 'npc'.
    """
    _, clean = settings.clean_customer_name(name)
    clips = glob.glob(os.path.join(settings.clip_library_dir(), category, clean, "*.wav"))
    return max(clips, key=os.path.getmtime) if clips else None


def lines_to_record(character_id, aside):
    """
    This character's lines that have a recording in the folder "aside"
    (where set_gender put the old ones), as [(character id, line), ...].
    """
    had = {os.path.splitext(fn)[0] for fn in os.listdir(aside)} if os.path.isdir(aside) else set()
    out = []
    with models.db() as session:
        character = session.scalars(
            select(models.Character).where(models.Character.id == character_id)
        ).first()
        if character is None:
            return out
        phrases = session.scalars(
            select(models.Phrases).where(models.Phrases.character_id == character_id)
        ).all()
        for phrase in phrases:
            message, _ = models.get_translated(phrase.id)
            if message and any(
                settings.cache_filename(character.name, message, rank) in had
                for rank in ("primary", "secondary")
            ):
                out.append((character_id, message))
    return out


def record_line(character_id, message):
    """Record one line in the voice this character has now.  Nothing is played."""
    # here, not at the top: voice_builder brings in the engines
    from cnv.voices import voice_builder

    with models.db() as session:
        character = session.scalars(
            select(models.Character).where(models.Character.id == character_id)
        ).first()
        if character is None:
            return False
        try:
            voice_builder.create(character, message, session)
        except Exception as err:
            log.warning('Could not record "%s" again for %s: %s', message, character.name, err)
            return False
        log.info('Recorded "%s" again for %s', message, character.name)
    return True


def record_next():
    """Record the next waiting line, if any.  Returns True while more wait."""
    if pending:
        record_line(*pending.pop(0))
    return bool(pending)


def record_again(character_id, aside):
    """Record all of them now; returns how many.  For scripts, not the window."""
    return sum(record_line(*job) for job in lines_to_record(character_id, aside))
