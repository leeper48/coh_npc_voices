"""
The players Sidekick most recently made a voice line for, and switching one
of them between a male and a female voice.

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


def set_gender(character_id, gender):
    """
    Give this player a voice of the other kind, picked at random, and set
    their recorded lines aside so they are spoken again with it.  Returns the
    new voice name, or None when the engine has no voice of that gender.
    """
    with models.db() as session:
        player = session.scalars(
            select(models.Character).where(models.Character.id == character_id)
        ).first()
        if player is None:
            return None
        name, engine_name = player.name, player.engine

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
    models.set_engine_config(character_id, "primary", dict(config, voice_name=voice))

    # their old lines are in the old voice
    _, clean = settings.clean_customer_name(name)
    folder = os.path.join(settings.clip_library_dir(), "player", clean)
    if os.path.isdir(folder) and glob.glob(os.path.join(folder, "*")):
        aside = os.path.join(settings.clip_library_dir(), "_before_voice_change", "player", clean)
        os.makedirs(os.path.dirname(aside), exist_ok=True)
        shutil.rmtree(aside, ignore_errors=True)
        try:
            shutil.move(folder, aside)
        except OSError as err:
            log.warning("Could not set aside the old clips of %s: %s", name, err)

    log.info('%s now speaks with the %s voice "%s"', name, gender, voice)
    return voice
