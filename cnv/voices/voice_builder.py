import logging
import os
import shutil
import re

import pyfiglet
from sqlalchemy import select
import voicebox
from voicebox.sinks import Distributor, WaveFile

import cnv.database.models as models
import cnv.lib.settings as settings
from cnv.effects.base import registry as effect_registry
from cnv.engines.base import registry as engine_registry
from cnv.engines.base import USE_SECONDARY



log = logging.getLogger(__name__)

PLAYER_CATEGORY = models.category_str2int("player")

# I'm actually a little curious to see exactly how this will behave.  From npcChatter this is being called in
# a subprocess, but when the editor triggers it we are in a thread.  The thread dies, the new thread doesn't know
# ENGINE_OVERRIDE has been triggered and we keep smacking elevenlabs even though we've run out of credits.

ENGINE_OVERRIDE = {}


# Engines that fetch speech over the network.  A line takes them a second or
# two, and the waiting can be done on another thread while earlier lines play.
BACKGROUND_ENGINES = ("Eleven Labs", "OpenAI")


class Speed(voicebox.effects.Effect):
    """Faster (or slower) without changing the pitch: 1.1 is 10% faster."""

    def __init__(self, factor):
        self.factor = factor

    def apply(self, audio):
        import numpy as np
        import pedalboard
        signal = np.asarray(audio.signal, dtype=np.float32)
        faster = pedalboard.time_stretch(signal[np.newaxis, :], audio.sample_rate,
                                         stretch_factor=self.factor)
        return audio.copy(signal=faster[0])


class FadeOut(voicebox.effects.Effect):
    """
    Full strength at the start, dying away to nothing by the end: a death
    call.  The first HOLD of it stays full, then the level falls on a curve.
    """
    HOLD = 0.15

    def apply(self, audio):
        import numpy as np
        signal = np.asarray(audio.signal, dtype=np.float32)
        count = len(signal)
        if count < 2:
            return audio
        where = np.linspace(0.0, 1.0, count, dtype=np.float32)
        falling = np.clip((where - self.HOLD) / (1.0 - self.HOLD), 0.0, 1.0)
        gain = (1.0 - falling) ** 2
        return audio.copy(signal=signal * gain)


# Every new recording is also kept as it came from the voice service, before
# any effect, in clip_lib/_dry: the Effects tab's Play button tries the
# effects on it without paying for a new recording.
DRY_FOLDER = "_dry"


def dry_path(cachefile):
    """Where the clean copy of the clip cachefile (no extension) is kept."""
    library = settings.clip_library_dir()
    return os.path.join(library, DRY_FOLDER, os.path.relpath(cachefile, library)) + ".wav"


class KeepDry(voicebox.effects.Effect):
    """First in line: saves the audio as it is, and passes it on unchanged."""

    def __init__(self, path):
        self.path = path
        self.level_db = None  # how loud the clean voice is, for Match Level

    def apply(self, audio):
        try:
            from cnv.effects.matchlevel import loudness_db
            self.level_db = loudness_db(audio.signal)
        except Exception as err:
            log.warning('Could not measure %s: %s', self.path, err)
        try:
            from voicebox.sinks.wavefile import write_audio_to_wav
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            write_audio_to_wav(audio, self.path)
        except Exception as err:
            log.warning('Could not keep a clean copy of %s: %s', self.path, err)
        return audio


def link_match_level(effect_list, source=None, reference_db=None):
    """Tell any Match Level in the chain how loud the clean voice is (or where to read it)."""
    from cnv.effects.matchlevel import MatchLevelEffect
    for effect in effect_list:
        if isinstance(effect, MatchLevelEffect):
            effect.source = source
            effect.reference_db = reference_db
    return effect_list


def newest_dry(category_str, name):
    """The newest clean copy kept for this character, as a path, or None."""
    import glob
    _, clean = settings.clean_customer_name(name)
    found = glob.glob(os.path.join(settings.clip_library_dir(), DRY_FOLDER, category_str, clean, "*.wav"))
    return max(found, key=os.path.getmtime) if found else None


def try_effects(dry_wav, effects, message=None, name=None):
    """
    The clean copy dry_wav of the line message with these voicebox effects on
    it (and the death-call fade if it is one), as a voicebox Audio.  Nothing
    is recorded.
    """
    import wave
    import numpy as np
    with wave.open(dry_wav) as handle:
        rate, width, channels = handle.getframerate(), handle.getsampwidth(), handle.getnchannels()
        raw = handle.readframes(handle.getnframes())
    kinds = {1: (np.uint8, 128.0, 128.0), 2: (np.int16, 0.0, 32768.0), 4: (np.int32, 0.0, 2147483648.0)}
    kind, middle, scale = kinds[width]
    signal = (np.frombuffer(raw, dtype=kind).astype(np.float32) - middle) / scale
    if channels > 1:
        signal = signal.reshape(-1, channels).mean(axis=1)
    audio = voicebox.audio.Audio(signal=signal, sample_rate=rate)
    from cnv.effects.matchlevel import loudness_db
    after = line_effects(message or "", name)
    if os.path.exists(dry_wav + ".faded"):
        # a clip kept as the clean copy after the fact (it had no effects of
        # its own) may already have its line's fade: "<copy>.wav.faded" says so
        after = [effect for effect in after if not isinstance(effect, FadeOut)]
    link_match_level(list(effects) + after, reference_db=loudness_db(signal))
    for effect in list(effects) + after:
        audio = effect.apply(audio)
    return audio


def redo_from_dry(character, message, session):
    """
    Make this line's clip again from its clean copy with the character's
    effects as they are now: no new recording, no credits.  Returns False
    when there is no clean copy.
    """
    from voicebox.sinks.wavefile import write_audio_to_wav
    cachefile = settings.get_cachefile(character.name, message, character.cat_str(), 'primary')
    dry = dry_path(cachefile)
    if not os.path.exists(dry):
        return False
    effect_list = speed_effects(character)
    for effect in session.scalars(
        select(models.Effects).where(models.Effects.character_id == character.id)
    ).all():
        effect_instance = effect_registry.get_effect(effect.effect_name)(None)
        effect_instance.effect_id.set(effect.id)
        effect_instance.load()
        effect_list.append(effect_instance.get_effect())
    # the character's first clip: its folder isn't there yet
    os.makedirs(os.path.dirname(cachefile), exist_ok=True)
    write_audio_to_wav(try_effects(dry, effect_list, message, character.name), cachefile + '.wav')
    return True


def preset_effects(preset_name):
    """The effects of a presets.json entry, ready to use."""
    out = []
    for spec in (settings.get_preset(preset_name) or {}).get("Effects", []):
        effect = effect_registry.get_effect(spec["name"])(None)
        for key, value in spec.items():
            if key == "name" or key not in effect.tkvars:
                continue
            var = effect.tkvars[key]
            try:
                var.set(type(var.get())(value) if not isinstance(var.get(), str) else value)
            except (ValueError, TypeError):
                var.set(value)
        out.append(effect.get_effect())
    return out


def borrow_death_call(character, message, session):
    """
    This death call made from the standard recording of the cry for the
    character's gender (settings.standard_death_call), with this character's
    effects.  Nothing is recorded.  True when done.
    """
    try:
        if not settings.is_death_call(message) or character.cat_str() != 'npc':
            return False
        standard = settings.standard_death_call(settings.get_npc_gender(character.name), message)
        if standard is None:
            return False
        source, faded = standard
        cachefile = settings.get_cachefile(character.name, message, character.cat_str(), 'primary')
        dry = dry_path(cachefile)
        os.makedirs(os.path.dirname(dry), exist_ok=True)
        shutil.copy(source, dry)
        if faded:
            open(dry + ".faded", "w").close()
        elif os.path.exists(dry + ".faded"):
            os.remove(dry + ".faded")
        log.info('%s: %s copied from %s', character.name, message, source)
        return redo_from_dry(character, message, session)
    except Exception as err:
        log.warning('Could not copy a death call for %s: %s', character.name, err)
        return False


def line_effects(message, name=None):
    """Effects for this line in particular, after the character's own."""
    if not settings.is_death_call(message):
        return []
    extra = []
    preset = settings.death_effect_preset(name) if name else None
    if preset:
        try:
            extra = preset_effects(preset)
        except Exception as err:
            log.warning('Could not make the %s effects: %s', preset, err)
    return extra + [FadeOut()]


def speed_effects(character):
    """Player voices are a little faster (settings.PLAYER_SPEED); first in line."""
    if character.category == PLAYER_CATEGORY and settings.PLAYER_SPEED != 1:
        return [Speed(settings.PLAYER_SPEED)]
    return []


def prepare(character, message, session):
    """
    Get everything ready to record this line with the character's own engine,
    and return a function that does the recording (into the same file
    create() would make).  That function touches nothing but the engine's
    service and the file, so it can run on another thread.

    Returns None when the line has to be made with create() instead: an
    engine that isn't in BACKGROUND_ENGINES, or one that has been given up on
    for this session.
    """
    if character.engine not in BACKGROUND_ENGINES or ENGINE_OVERRIDE.get(character.engine, False):
        return None

    if borrow_death_call(character, message, session):
        # copied from another group's recording, not recorded: done already
        return lambda: None

    effect_list = speed_effects(character)
    for effect in session.scalars(
        select(models.Effects).where(models.Effects.character_id == character.id)
    ).all():
        effect_instance = effect_registry.get_effect(effect.effect_name)(None)
        effect_instance.effect_id.set(effect.id)
        effect_instance.load()
        effect_list.append(effect_instance.get_effect())
    effect_list += line_effects(message, character.name)

    cachefile = settings.get_cachefile(character.name, message, character.cat_str(), 'primary')
    os.makedirs(os.path.dirname(cachefile), exist_ok=True)
    keep_dry = KeepDry(dry_path(cachefile))
    effect_list.insert(0, keep_dry)
    link_match_level(effect_list, source=keep_dry)

    engine = engine_registry.get_engine(character.engine)
    box = voicebox.SimpleVoicebox(
        tts=engine(None, 'primary', character.name, character.category).get_tts(),
        effects=effect_list,
        sink=Distributor([WaveFile(cachefile + '.wav')]),
    )

    def record():
        box.say(message)

    return record


def create(character, message, session):
    """
    This NPC exists in our database but we don't
    have this particular message rendered.

    This is how npc_chatter talks.  editor has its own seperate-but=equal
    version of this, they should really be merged. (WIP)

    1. Get vocal characteristics from sqlite using 
       the npc_id
    2. Render message based on that data
    3. persist as an mp3 in cachefile
    """
    global ENGINE_OVERRIDE
    log.debug(f'voice_builder.create({character=}, {message=})')

    if borrow_death_call(character, message, session):
        return
    
    voice_effects = session.scalars(
        select(models.Effects).where(
            models.Effects.character_id == character.id
        )
    ).all()
    
    effect_list = speed_effects(character)
    for effect in voice_effects:
        log.debug(f'Adding effect {effect} found in the database')
        effect_class = effect_registry.get_effect(effect.effect_name)
        effect_instance = effect_class(None)

        effect_instance.effect_id.set(effect.id)
        effect_instance.load()  # load the DB config for this effect

        effect_list.append(effect_instance.get_effect())
    effect_list += line_effects(message, character.name)

    rank = 'primary'
    if ENGINE_OVERRIDE.get(character.engine, False):
        rank = 'secondary'

    # have we seen this particular phrase before?
    #if character.category != PLAYER_CATEGORY or settings.get_toggle(settings.taggify("Persist player chat")):
        # phrase_id = models.get_or_create_phrase_id(
        #     name=character.name,
        #     category=character.category,
        #     message=message
        # )
        
    # message = models.get_translated(phrase_id)


    try:
        clean_name = re.sub(r'[^\w]', '',character.name)
        os.mkdir(os.path.join(settings.clip_library_dir(), character.cat_str(), clean_name))
    except OSError:
        # the directory already exists.  This is not a problem.
        pass

    #     save = True
    # else:
    #     # play it without saving it.
    #     # sink = Distributor([
    #     #     SimpleAudioDevice()
    #     # ])
    #     save = False 
    
    name = character.name
    category = character.category
    
    # character.engine may already have a value.  It probably does.  We're over-writing it
    # with anything we have in the dict ENGINE_OVERRIDE.  But if we don't have anything, you can keep
    # your previous value and carry on.

    try:
        if rank == 'secondary':
            raise USE_SECONDARY
        
        cachefile = settings.get_cachefile(
            character.name, 
            message, 
            character.cat_str(),
            rank
        )

        #if save:
        sink = Distributor([
            #SimpleAudioDevice(),
            WaveFile(cachefile + '.wav')
        ])
        # else:
        #     sink = Distributor([
        #         SimpleAudioDevice()
        #     ])
        keep_dry = KeepDry(dry_path(cachefile))
        effect_list = [keep_dry] + effect_list
        link_match_level(effect_list, source=keep_dry)

        log.debug(f'Using engine: {character.engine}')
        
        # every character gets a primary engine config, even if it's os TTS.
        engine = engine_registry.get_engine(character.engine)

        #TTSEngine.__init__(self, parent, rank, name, category, *args, **kwargs):
        engine(
            None, 
            'primary', 
            name, 
            category
        ).say(
            message, 
            effect_list, 
            sink=sink
        )

    except USE_SECONDARY:
        rank = 'secondary'
        # our chosen engine for this character isn't working.  So we're going to switch
        # to the secondary and use that for the rest of this session.
        ENGINE_OVERRIDE[character.engine] = True
        log.debug("\n" + pyfiglet.figlet_format(
                "Engaging\nSecondary\nEngine", 
                font="3d_diagonal", width=120
            )
        )
        
        # new rank, new cachefile
        cachefile = settings.get_cachefile(
            character.name, 
            message, 
            character.cat_str(),
            rank
        )

        # new cachefile, new sink.
        #if save:
        sink = Distributor([
            #SimpleAudioDevice(),
            WaveFile(cachefile + '.wav')
        ])
        # else:
        #     sink = Distributor([
        #         SimpleAudioDevice()
        #     ])

        if character.engine_secondary:
            # use the secondary engine config defined for this character
            engine_instance = engine_registry.get_engine(character.engine_secondary)
            engine_instance(None, 'secondary', name, category).say(message, effect_list, sink=sink)
        else:
            # use the global default secondary engine
            engine_name = settings.get_config_key(f"{character.category}_engine_secondary")
            engine_instance = engine_registry.get_engine(engine_name)
            engine_instance(None, 'secondary', name, category).say(message, effect_list, sink=sink)
     
        # End result: cachefile + ".wav" exists, for at least one of primary/secondary.

