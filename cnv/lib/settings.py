import csv
import datetime
import hashlib
import inspect
import io
import json
import logging
import os
import re

from cnv.lib import names

LOGLEVEL = logging.INFO
# this is the ultimate fallback engine if there is nothing configured
DEFAULT_ENGINE = "Windows TTS"
DEFAULT_PLAYER_ENGINE = "Windows TTS"
DEFAULT_NORMALIZE = False

PRESETS = "presets.json"
ALIASES = "aliases.json"

# want to include a new language?  
# It needs to be supported by https://mymemory.translated.net/ And whatever TTS
# engine you want to use 
#
#   https://cloud.google.com/text-to-speech/docs/voices
#   https://docs.aws.amazon.com/polly/latest/dg/supported-languages.html
#
#  If it satisfies those two requirements.. add it to this list. that is all it
#  takes.
#
# (translation, (voice)) any voice that has any of the the indicated prefixes
# are considered acceptable
# 
LANGUAGES = {
    "Chinese": ("zh", ("cmn", )),  # simplified
    "English": ("en", ("en", )),
    "French": ("fr", ("fr", )),
    "German": ("de", ("de", )),
    "Japanese": ("ja", ("ja", )),
    "Korean": ("ko", ("ko", )),
    "Spanish": ("es", ("es", ))
}

REPLAY = False
XP_IN_REPLAY = False
SPEECH_IN_REPLAY = False
SESSION_CLEAR_IN_REPLAY = False

log = logging.getLogger(__name__)


def clip_library_dir() -> str:
    return get_config_key('clip_library_dir')


def log_dir() -> str:
    return get_config_key('logdir')


def how_did_i_get_here():
    log.info(
        "| Called by: \n%s", "\n".join([str(frame) for frame in inspect.stack()[1:]])
    )


CACHE_CONFIG = {}
CACHE_CONFIG_MTIME = {}


def get_config(cf="config.json"):
    global CACHE_CONFIG
    global CACHE_CONFIG_MTIME

    if os.path.exists(cf):
        mtime = os.path.getmtime(cf)
        if CACHE_CONFIG_MTIME.get(cf) is None or mtime != CACHE_CONFIG_MTIME[cf]:
            with open(cf) as h:
                log.debug("(re)loading config from %s", cf)
                try:
                    config = json.loads(h.read())
                except json.decoder.JSONDecodeError:
                    log.error("Invalid json in %s", cf)
                    config = {}

                CACHE_CONFIG[cf] = config
                CACHE_CONFIG_MTIME[cf] = mtime

    if cf in CACHE_CONFIG:
        return CACHE_CONFIG[cf]
    else:
        config = {}
    return config


def set_config_key(key, value, cf="config.json"):
    config = get_config(cf=cf)
    config[key] = value
    save_config(config, cf=cf)


def save_config(config, cf="config.json"):
    global CACHE_CONFIG
    global CACHE_CONFIG_MTIME

    CACHE_CONFIG[cf] = config

    with open(cf, "w") as h:
        h.write(json.dumps(config, indent=4, sort_keys=True))   
        CACHE_CONFIG_MTIME[cf] = os.path.getmtime(cf)


def get_config_key(key, default=None, cf="config.json") -> str | dict | None:
    config = get_config(cf=cf)
    return config.get(key, default)


SMALL_WORDS = {"a", "an", "and", "as", "at", "but", "by", "for", "from", "in",
               "into", "nor", "of", "on", "or", "per", "the", "to", "vs", "with"}


def title_case(text):
    """
    "Persist player chat" -> "Persist Player Chat".  Small words stay
    lowercase unless first or last; words that already have a capital
    (NPC, PitchShift, ElevenLabs) are left as they are.
    """
    words = text.split(" ")
    out = []
    for i, word in enumerate(words):
        if word != word.lower() or not word:
            out.append(word)
        elif word in SMALL_WORDS and 0 < i < len(words) - 1:
            out.append(word)
        else:
            out.append(word[0].upper() + word[1:])
    return " ".join(out)


def taggify(instr):
    tag = instr.replace(' ', '')
    return tag[:10] + "_" + hashlib.sha256(tag.encode('utf8')).hexdigest()[:4]


# Playback volumes, set with the sliders on the Configuration tab (0.0 to
# 1.0): everything Sidekick says, and death calls on top of that.
MASTER_VOLUME_KEY = "master_volume"
DEATH_CALL_VOLUME_KEY = "death_call_volume"
VOLUME_DEFAULTS = {MASTER_VOLUME_KEY: 1.0, DEATH_CALL_VOLUME_KEY: 0.6}


def get_volume(key):
    try:
        return max(0.0, min(1.0, float(get_config_key(key, VOLUME_DEFAULTS[key]))))
    except (TypeError, ValueError):
        return VOLUME_DEFAULTS[key]


# robots' death calls (Clockwork included) play this much quieter again:
# the robot effects make them shrill and bring up the quiet tail of the cry
ROBOT_DEATH_CALL_VOLUME = 0.45
# groups whose death calls play at their own level instead (in place of the
# robots' own), e.g.
#   (re.compile(r"^clockwork", re.I), 0.45),
GROUP_DEATH_CALL_VOLUME = ()


def death_call_volume_factor(name, category="npc"):
    """How much quieter this NPC's death calls play than the slider says."""
    if not name or category != "npc":
        return 1.0
    group = (get_npc_data(name) or {}).get("group_name") or ""
    for pattern, factor in GROUP_DEATH_CALL_VOLUME:
        if pattern.search(group):
            return factor
    return ROBOT_DEATH_CALL_VOLUME if is_robot(name) else 1.0


def playback_volume(name=None, text=None, clip=None, category="npc"):
    """
    How loud to play a line, as the sliders say: Master Volume, and for a
    death call (known from its text, or from its clip's file name) Death Call
    Volume on top.  For the window's Play buttons and the speech side alike.
    """
    volume = get_volume(MASTER_VOLUME_KEY)
    death = is_death_call(text) if text else False
    if not death and clip and name:
        base = os.path.splitext(os.path.basename(clip))[0]
        death = any(
            os.path.basename(get_cachefile(name, call, category, "primary")) == base
            for call in DEATH_CALLS
        )
    if death:
        volume *= get_volume(DEATH_CALL_VOLUME_KEY)
        volume *= death_call_volume_factor(name, category)
    return max(0.0, min(1.0, volume))


def set_volume(key, value):
    set_config_key(key, round(max(0.0, min(1.0, float(value))), 2))


def set_toggle(key, value):
    set_config_key(
        key=f'toggle_{key}',
        value=value
    )

def get_toggle(key, default="off"):
    return get_config_key(
        key=f'toggle_{key}',
        default=default
    ) == "on"


# Players whose chat is not read aloud in these channels.  Team, league,
# supergroup and tells are people you chose to be with, so a mute doesn't
# cover those.
MUTE_CHANNELS = ("Local", "Broadcast")
# a muted NPC is not spoken anywhere they talk
NPC_MUTE_CHANNELS = ("NPC", "Caption")

# Channels spoken quieter than everything else; 1.0 is normal.
# zone events (the police band and the lines with no channel) are this loud
ZONE_EVENT_VOLUME = 0.7
CHANNEL_VOLUME = {"Broadcast": 0.6, "PPD": ZONE_EVENT_VOLUME, "Vanguard": ZONE_EVENT_VOLUME}


# Channels where a line is only spoken if there is something in it to say.
# Zone-wide chat has its share of smileys, "o7" and "afgsddadwe" from someone
# who didn't notice they were typing in the chat box.  Anything with a real
# word in it is spoken, short replies and (spelled out) shorthand included.
SENTENCE_ONLY_CHANNELS = ("Broadcast",)
# letters next to each other on the keyboard: a sign of a slip, not a word
KEYBOARD_RUNS = re.compile(r"asd|sdf|dfg|fgh|ghj|hjk|jkl|qwe|zxc|xcv|cvb", re.I)


def is_key_mash(word):
    """True for "afgsddadwe" and "asdf"; False for "okay", "hmm" and "strength"."""
    low = word.lower()
    if KEYBOARD_RUNS.search(low):
        return True
    if len(low) >= 5:
        if not re.search(r"[aeiouy]", low):
            return True
        if re.search(r"[^aeiouy]{5,}", low):
            return True
    return False


def looks_like_sentence(text):
    """
    True when there is something to say in a chat line: at least one word
    that isn't a slip of the keyboard.  "Oh, okay." and "thank you very much"
    are; a smiley, "o7", "^.^", a set of coordinates and "afgsddadwe" are not.
    Judge a line after its shorthand has been spelled out.
    """
    text = re.sub(r"<[^>]*>", " ", text or "")
    for piece in text.split():
        core = piece.strip(".,!?;:\"'()[]*~-")
        if not re.fullmatch(r"[A-Za-z]+(['\u2019-][A-Za-z]+)*", core):
            continue  # numbers, "o7", "^.^", emoji
        if len(core) == 1 and core.lower() not in ("a", "i", "o", "u", "k", "y"):
            continue  # a stray letter
        if core.lower() in ("xd", "xdd", "xp", "uwu", "owo"):
            continue  # smileys made of letters
        if not is_key_mash(core):
            return True
    return False


# Team-advert shorthand spelled out before a line is spoken, on top of the
# everyday ones in gamerspeak.json (an entry there wins over one here).
CHAT_EXPANSIONS = {
    "dfb": "Death From Below",
    "dib": "Drowning in Blood",
    "tf": "task force",
    "tfs": "task forces",
    "sf": "strike force",
    "itf": "Imperious Task Force",
    "stf": "Statesman Task Force",
    "lgtf": "Lady Grey Task Force",
    "lrsf": "Lord Recluse Strike Force",
    "msr": "Mothership Raid",
    "wst": "weekly strike target",
    "posi": "Positron",
    "wl": "Winter Lord",
    "inv": "invite",
    "tinpex": "Tin Mage and Apex",
    "hami": "Hamidon",
    "lvl": "level",
    "lf": "looking for",
    "lfp": "looking for players",
    "tyvm": "thank you very much",
    "pls": "please",
    "mish": "mission",
    "mishes": "missions",
    "lvls": "levels",
    "lv": "level",
    "lfms": "looking for more",
    # everyday gamer shorthand
    "ggs": "good games",
    "ggwp": "good game, well played",
    "wp": "well played",
    "gz": "grats",
    "gratz": "grats",
    "gl": "good luck",
    "hf": "have fun",
    "nvm": "never mind",
    "btw": "by the way",
    "tbh": "to be honest",
    "imho": "in my humble opinion",
    "afaik": "as far as I know",
    "rn": "right now",
    "atm": "at the moment",
    "ofc": "of course",
    "yw": "you're welcome",
    "wb": "welcome back",
    "ttyl": "talk to you later",
    "kk": "okay",
    "rdy": "ready",
    "u": "you",
    "ur": "your",
    "pls": "please",
    "loc": "location",
    "dc": "disconnected",
    "inc": "incoming",
    # City of Heroes
    "km": "kill most",
    "kmitf": "kill most Imperious Task Force",
    "mltf": "Miss Liberty Task Force",
    "baf": "Breakout trial",
    "numi": "Numina",
    "manti": "Manticore",
    "cit": "Citadel",
    "drk": "Doctor Kahn",
    "ape": "Apex",
    "rwz": "Rikti War Zone",
    "pd": "Pocket D",
    "pi": "Peregrine Island",
    "ip": "Independence Port",
    "kr": "Kings Row",
    "kw": "Kallisti Wharf",
    "sc": "Steel Canyon",
    "ff": "fire farm",
    "ah": "auction house",
    "inf": "influence",
    "sg": "supergroup",
    "sgs": "supergroups",
    "eb": "elite boss",
    "ebs": "elite bosses",
    "avs": "archvillains",
    "lt": "lieutenant",
    "lts": "lieutenants",
    "vigi": "vigilante",
    "corr": "corruptor",
    "dom": "dominator",
    "mm": "mastermind",
    "dam": "damage",
}
# short ones that are also everyday words ("Ah, I see"): expanded only
# when written in capitals
CHAT_EXPANSIONS_CAPITALS_ONLY = {"ah", "sc", "pd", "dc"}

# shorthand with a number in it; applied first, in this order
CHAT_EXPANSION_PATTERNS = (
    (re.compile(r"&nbsp;", re.I), " "),
    # LF4M, lf 4 m -> looking for 4 more
    (re.compile(r"\blf\s*(\d+)\s*m\b", re.I), r"looking for \1 more"),
    (re.compile(r"\blf(\d+)\b", re.I), r"looking for \1"),
    # 6/8 -> 6 of 8
    (re.compile(r"\b(\d+)\s*/\s*(\d+)\b"), r"\1 of \2"),
    # lvl50, lv 50 -> level 50
    (re.compile(r"\blvl?\s*(\d+)", re.I), r"level \1"),
    # posi1 -> Positron 1, rwz1 -> Rikti War Zone 1
    (re.compile(r"\bposi\s*(\d)\b", re.I), r"Positron \1"),
    (re.compile(r"\brwz\s*(\d)\b", re.I), r"Rikti War Zone \1"),
)


# Chat typed in a hurry leaves out apostrophes and capitals, and the voice
# then reads "ill join" as "ill", not "I'll".  Only words that can't be
# meant as written are here; the ones that can ("ill", "id", "lets") have
# their own rules below.
CHAT_TYPOS = {
    "i": "I", "im": "I'm", "ive": "I've", "iam": "I am",
    "youre": "you're", "youve": "you've", "youll": "you'll", "youd": "you'd",
    "theyre": "they're", "theyve": "they've", "theyll": "they'll", "theyd": "they'd",
    "weve": "we've", "wouldnt": "wouldn't", "couldnt": "couldn't",
    "shouldnt": "shouldn't", "dont": "don't", "doesnt": "doesn't",
    "didnt": "didn't", "isnt": "isn't", "arent": "aren't", "wasnt": "wasn't",
    "werent": "weren't", "havent": "haven't", "hasnt": "hasn't",
    "hadnt": "hadn't", "cant": "can't", "wont": "won't", "aint": "ain't",
    "thats": "that's", "whats": "what's", "wheres": "where's", "whos": "who's",
    "hows": "how's", "theres": "there's", "heres": "here's", "hes": "he's",
    "shes": "she's", "itll": "it'll", "thatll": "that'll",
    "u": "you", "ur": "your", "pls": "please", "ppl": "people",
    "tnx": "thanks", "thnx": "thanks", "thanx": "thanks", "nvm": "never mind",
    "becuase": "because", "teh": "the", "recieve": "receive", "definately": "definitely",
}
_CHAT_TYPO_PATTERN = re.compile(r"\b(" + "|".join(sorted(CHAT_TYPOS, key=len, reverse=True)) + r")\b", re.I)
# "ill" is "I'll" unless it is about being sick: "I feel ill", "he got ill"
_ILL_PATTERN = re.compile(
    r"(?<![\w'])(?<!feel )(?<!felt )(?<!feeling )(?<!is )(?<!was )(?<!be )(?<!been )"
    r"(?<!get )(?<!got )(?<!getting )(?<!very )(?<!so )(?<!too )(?<!look )(?<!looks )"
    r"(?<!seem )(?<!seems )(?<!an )(?<!fall )(?<!fell )(?<!am )(?<!are )(?<!im )(?<!i'm )"
    r"(?<!thats )(?<!that's )(?<!its )(?<!it's )(?<!hes )(?<!he's )(?<!shes )(?<!she's )(?<!youre )(?<!you're )"
    r"ill\b(?!-)", re.I
)
# "id" is "I'd" before what you'd say next ("id love to"); otherwise an ID
_ID_PATTERN = re.compile(
    r"\bid(?= (?:like|love|rather|be|have|go|say|need|want|do|help|join|guess|think|bet|get)\b)", re.I
)
# "lets" is "let's" at the start or before what's being suggested
_LETS_PATTERN = re.compile(
    r"(?:(?<=^)|(?<=[.!?] ))lets\b|\blets(?= (?:go|do|get|try|see|move|roll|start|run|finish|head|hit|kill|form|team|wait|rock)\b)",
    re.I
)


def fix_chat_typos(text):
    """
    Put back the apostrophes and capitals chat leaves out, before a line is
    voiced: "ill join WL team" -> "I'll join WL team".  Light on purpose:
    only words with one sensible meaning, and a few with rules.
    """
    if not text:
        return text
    text = _ILL_PATTERN.sub("I'll", text)
    text = _ID_PATTERN.sub("I'd", text)
    text = _LETS_PATTERN.sub("let's", text)

    def fix(match):
        word = match.group(0)
        if word == "U" or (word.isupper() and len(word) > 1):
            return word  # shouting or an abbreviation: as typed
        return CHAT_TYPOS[word.lower()]

    return _CHAT_TYPO_PATTERN.sub(fix, text)


# a map location pasted into chat: "[-2614.3 6.0 2647.9]" (or with commas)
COORDINATES_PATTERN = re.compile(
    r"\[\s*-?\d+(?:\.\d+)?(?:[\s,]+-?\d+(?:\.\d+)?){1,2}\s*\]"
)


def expand_chat_patterns(text):
    """
    "DFB LF4M 6/8" -> "DFB looking for 4 more 6 of 8" (the words come after);
    map coordinates in square brackets are read as "here".
    """
    text = COORDINATES_PATTERN.sub("here", text or "")
    for pattern, replacement in CHAT_EXPANSION_PATTERNS:
        text = pattern.sub(replacement, text or "")
    return text


# where each kind of character's mutes are kept in config.json
MUTED_KEYS = {"player": "muted_players", "npc": "muted_npcs"}


def get_muted(category="player"):
    return list(get_config_key(MUTED_KEYS[category], []) or [])


def is_muted(name, category="player"):
    return (name or "").strip().lower() in [m.lower() for m in get_muted(category)]


def set_muted(name, muted=True, category="player"):
    name = (name or "").strip()
    names = [m for m in get_muted(category) if m.lower() != name.lower()]
    if muted and name:
        names.append(name)
    set_config_key(MUTED_KEYS[category], names)


def get_alias(group):
    return get_config_key(key=group, default=group, cf="aliases.json")


def get_preset(group) -> dict:
    return get_config_key(key=group, default={}, cf="presets.json")


def get_language_code():
    """
    Returns the two character language code for feeding the translator
    """
    language = get_config_key('language', default="English")
    if language:
        return LANGUAGES[language][0]
    else:
        return None

def get_language_code_regex():
    code = get_language_code()
    return f"{code}-.*"

def get_voice_language_codes():
    """
    Returns a list of language codes that would be acceptable for allow-list
    filtering voices in any engine.
    """
    language = get_config_key('language', default="English")
    if language:
        return LANGUAGES[language][1]  
    else:
        return None


CACHE_DIR = "cache"


def clean_customer_name(in_name):
    if in_name:
        clean_name = re.sub(r'[^\w]', '', in_name)
    else:
        clean_name = "GREAT_NAMELESS_ONE"

    if in_name is None:
        in_name = "GREAT NAMELESS ONE"

    return in_name, clean_name


def cache_filename(name, message, rank):
    clean_message = re.sub(r'[^\w]', '', message)
    clean_message = hashlib.sha256(message.encode()).hexdigest()[:5] + f"_{clean_message[:10]}"
    clean_message += rank[0]
    return clean_message


def get_cachefile(name, message, category, rank):
    name, clean_name = clean_customer_name(name)
    log.debug(f"{name=} {clean_name=} {message=} {rank=}")

    # ie: abcde_timetodan.mp3
    # this should be unique to this messags, it's only
    # a 5 character hash, collisions are possible.
    filename = cache_filename(name, message, rank)

    # do we already have this NPC/Message rendered to an audio file?
    # first we need the path the file ought to have
    try:
        cachefile = os.path.abspath(
            os.path.join(clip_library_dir(), category, clean_name, filename)
        )
    except Exception:
        log.error(
            f'invalid os.path.join("clip_library", {category}, {clean_name}, {filename})'
        )
        raise

    return cachefile


def diskcache(key, value=None, force=False):
    """
    key must be valid as a base filename, no directories (yet)
    value must be None or a json-able object

    These expire weekly.
    """
    log.debug(f"diskcache({key=}, {value=})")
    os.makedirs(CACHE_DIR, exist_ok=True)
    
    filename = os.path.join(CACHE_DIR, key + ".json")
    #force = true
        # when force is true, the rules are:
        # when value is none, we want to clear any existing entry and return None
        # when value is not none, we make 'value' the new value
    #else:
        # when force is false, the rules are:
        # when value is none, it's a read, so we return the current value or None if there is no current value.
        # when value is not none, it's a write, we store the new value of value.  You don't care about the result.
    if value is None:
        if force:
            # clear umm, so do I, ya, know, kill it?  do I feel good about doing
            # that?  This file might be exactly the problem.  that's what I'm
            # here to do.  Delete it.  I can do it.
            if os.path.exists(filename):
                log.warning(f"I'm doing it.  I'm removing {filename}.  It will be gone forever.  I hope you're happy.")
                os.unlink(filename)

            return None
        
        # read
        if os.path.exists(filename):
            # has it expired?
            last_modified_timestamp = os.path.getmtime(filename)
            last_modified = datetime.datetime.fromtimestamp(last_modified_timestamp)
            content = None
            if last_modified >= datetime.datetime.now() - datetime.timedelta(weeks=1):
                with open(filename, "rb") as h:
                    content = json.loads(h.read())
            return content
    else:
        # write
        with open(filename, "w") as h:
            h.write(json.dumps(value, indent=2))

    return value


ALL_NPC = {}
ALL_NPC_FN = os.path.join(
    os.path.dirname(__file__), 
    "..", '..',
    "all_npcs.json"
)

# NPCs the game data doesn't list, with the group they belong to (seen in
# the chat log fighting beside that group, with its weapons)
NPC_GROUP_EXTRAS = {
    "Tactician": "Nemesis",
    "Dragoon Surgeon": "Nemesis",
    "General Field Marshal": "Nemesis",
    # the townsfolk of Cimerora, in ancient Rome: friendly Romans
    "Cimeroran": "Romans_Good",
}


# Named villains the game data doesn't know ("Orestes") take the group of the
# enemies being fought around them when they first speak: a mission boss
# among Circle of Thorns speaks like the Circle.  Kept by name in this file
# (shared between PCs), and set by cnv/chatlog/npc_chatter.py.
LEARNED_GROUPS_FILE = "npc_groups_learned.json"
_learned = {"mtime": None, "groups": {}}


# Which unknown speakers take that group.  Civilians rescued in the same
# fight speak too ("You're amazing!"), so a lone first name only does when it
# talks like a villain; a rank or title ("Cuirasseur Surgeon") does unless it
# talks like someone being rescued.
VILLAIN_WORDS = re.compile(
    r"\b(revenge|destroy\w*|doom\w*|die|perish|fools?|foolish|crush|kill|suffer|pay for"
    r"|meddl\w*|interfer\w*|insolen\w*|how dare|puny|mortals?|my master|my plans?"
    r"|paragon city|you will never|annihilat\w*|vengeance|tremble|bow before|kneel)\b", re.I)
FRIENDLY_WORDS = re.compile(
    r"\b(thanks?|thank you|grateful|amazing|glad|save[ds]?|rescued?|help|hero(es)?|escape"
    r"|safe|madmen|please|owe you|follow you|lead the way)\b", re.I)


def sounds_like_villain(speaker, line):
    if FRIENDLY_WORDS.search(line or ""):
        return False
    return bool(VILLAIN_WORDS.search(line or "")) or len((speaker or "").split()) >= 2


def learned_groups():
    try:
        mtime = os.path.getmtime(LEARNED_GROUPS_FILE)
    except OSError:
        return {}
    if mtime != _learned["mtime"]:
        try:
            with open(LEARNED_GROUPS_FILE, encoding="utf-8") as handle:
                _learned["groups"] = json.load(handle) or {}
        except (OSError, ValueError):
            _learned["groups"] = {}
        _learned["mtime"] = mtime
    return _learned["groups"]


def learn_group(character_name, group_name):
    groups = dict(learned_groups())
    groups[character_name] = group_name
    scratch = LEARNED_GROUPS_FILE + ".tmp"
    with open(scratch, "w", encoding="utf-8") as handle:
        json.dump(groups, handle, indent=1, sort_keys=True)
    os.replace(scratch, LEARNED_GROUPS_FILE)


# Groups in the game data that say nothing about who someone is: "Lieutenant",
# "Minion", "Boss", "Elite Boss" and "Arch Villain" are the ranks of
# player-made (Architect) villains, and the same names are used by many
# groups.  They take the group being fought around them instead.
PLACEHOLDER_GROUPS = {"customcritter"}


def is_placeholder_group(group_name):
    return (group_name or "").replace(" ", "").lower() in PLACEHOLDER_GROUPS


def group_is_known(character_name):
    """Does the game data (or a setting) say which group this NPC is in?"""
    if character_name in SAME_NAME_NPCS:
        return False  # it says, but it may be one of the others
    found = _game_npc_data(character_name)
    if found is not None:
        return not is_placeholder_group(found.get("group_name"))
    return character_name in NPC_GROUP_EXTRAS


# Names that several groups' NPCs share: "Guardian" is a Rikti, a Devouring
# Earth crystal guardian and (in the game data, the only one it lists) a
# Circle of Thorns follower.  The powers it uses on you tell them apart: it is
# filed as "Guardian (Rikti)", with its own voice, effects and clips.
SAME_NAME_NPCS = {
    "Guardian": {
        "Rikti Pistol": "Rikti",
        "Crystal Shards": "DevouringEarth",
        "Pummel": "DevouringEarth",
    },
}
_SAME_NAME = re.compile(r"^(?P<name>.+) \((?P<group>[^()]+)\)$")


def same_name_in_group(character_name, group_name):
    """ "Guardian", "DevouringEarth" -> "Guardian (Devouring Earth)" """
    label = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", group_name or "").strip()
    return f"{character_name} ({label})" if label else character_name


def _same_name_data(character_name):
    found = _SAME_NAME.match(character_name or "")
    if not found or found.group("name") not in SAME_NAME_NPCS:
        return None
    base = _game_npc_data(found.group("name")) or {}
    return {"group_name": found.group("group").replace(" ", ""),
            "gender": base.get("gender"), "description": ""}


def get_npc_data(character_name):
    split = _same_name_data(character_name)
    if split is not None:
        return split
    found = _game_npc_data(character_name)
    if found is not None and is_placeholder_group(found.get("group_name")):
        group = learned_groups().get(character_name)
        if group:
            return dict(found, group_name=group)
        return found
    if found is None and character_name in NPC_GROUP_EXTRAS:
        return {"group_name": NPC_GROUP_EXTRAS[character_name], "gender": None, "description": ""}
    if found is None:
        group = learned_groups().get(character_name)
        if group:
            return {"group_name": group, "gender": None, "description": ""}
    return found


def _game_npc_data(character_name):
    global ALL_NPC
    log.debug(f"get_npc_data({character_name=})")
    if not ALL_NPC:
        # log.info(os.listdir(
        #     os.path.dirname(ALL_NPC_FN)
        # ))

        with open(ALL_NPC_FN, "r") as h:
            ALL_NPC = json.loads(h.read())
    return ALL_NPC.get(character_name)


# NPCs the game sends as a pair of lines in the same second, under one name: a
# woman says the first, a man answers (Pocket D's dancers: "No one has tried to
# steal my purse ALL NIGHT!" then "Baby, you are all that AND a bag of
# chips!").  The answer is filed under the second name, with its own voice.
PAIRED_NPCS = {"Dancer": "Male Dancer"}
# Each side is spread over this many voices, so the club sounds like more than
# two dancers: a line always goes to the same one ("Dancer", "Dancer 2",
# "Dancer 3"), picked from its words.
PAIRED_VOICES = 3


# Lines that always go to one dancer, whichever comes first in the pair
# (ones not yet heard in a pair, given to the voices with fewest lines).
PAIRED_LINES = {
    "I love DJ Zero, don't you?": "Dancer 3",
    "This club is so great! All my girlfriends try to get in!": "Dancer 3",
    "Oooooh! I love this song!": "Dancer 3",
    "Yeah! DJ Zero! You rock, man!": "Male Dancer 3",
    "Hey, did you see that Arachnos talking to that Crey? This truly IS an interdimensional club!": "Male Dancer 3",
    "I love it here! I see Skulls and I don't have to run away in fear": "Male Dancer 3",
}


def paired_variant(name, dialog):
    """ "Dancer", "Baby, ..." -> "Dancer 2" """
    words = re.sub(r"\s+", " ", dialog or "").strip()
    if words in PAIRED_LINES:
        return PAIRED_LINES[words]
    pick = int(hashlib.sha256(words.encode()).hexdigest()[:6], 16) % PAIRED_VOICES
    return name if pick == 0 else f"{name} {pick + 1}"


def _paired_base(character_name):
    return re.sub(r" \d+$", "", character_name or "")


# An NPC with one of these words in its name is female whatever all_npcs.json
# says ("Girlfriend From Hell" is recorded there as male).
FEMALE_NPC_NAME_WORDS = ('girlfriend', 'succubus')

# When the game data gives an NPC no gender, it is female if its group has one
# of these words in its name (Knives of Artemis, Carnival of Shadows and their
# variants) and male otherwise.
FEMALE_NPC_GROUP_WORDS = ('knives', 'artemis', 'carnival')


# Whole words that make an NPC female whatever the game data says (it lists
# Ghost Widow and Sea Witch as male).
FEMALE_NPC_TITLE_WORDS = (
    'widow', 'witch', 'goddess', 'mistress', 'priestess', 'princess',
    'queen', 'empress', 'duchess', 'baroness', 'countess', 'lady', 'madame',
    'madam', 'mother', 'sister', 'woman', 'girl', 'mrs', 'miss', 'ms',
)


# Player names.  Nothing in the log says whether a player's character is a
# man or a woman, but the name often does: "Ice Queen", "Captain Bob",
# "Firegirl".  Checked when a player is first given a voice.
PLAYER_FEMALE_WORDS = FEMALE_NPC_TITLE_WORDS + (
    'gal', 'lass', 'lassie', 'maiden', 'maid', 'mom', 'mama', 'momma', 'mum', 'mommy',
    'granny', 'grandma', 'nana', 'aunt', 'auntie', 'daughter', 'wife', 'bride', 'belle',
    'diva', 'dame', 'heroine', 'huntress', 'sorceress', 'enchantress', 'temptress',
    'seductress', 'actress', 'waitress', 'vixen', 'siren', 'valkyrie', 'nymph', 'fairy',
    'faerie', 'pixie', 'mermaid', 'nun', 'abbess', 'matron', 'she', 'her', 'chick',
    'babe', 'doll', 'señora', 'senora', 'senorita', 'mademoiselle', 'frau', 'fraulein',
    'femme', 'female', 'woman', 'women', 'girls', 'ladies', 'witches', 'sis', 'gurl', 'grrl',
)
PLAYER_MALE_WORDS = (
    'man', 'boy', 'guy', 'dude', 'bro', 'mr', 'mister', 'sir', 'lord', 'king', 'prince',
    'duke', 'baron', 'count', 'emperor', 'father', 'dad', 'daddy', 'papa', 'pappy',
    'grandpa', 'gramps', 'uncle', 'brother', 'son', 'husband', 'groom', 'gentleman',
    'lad', 'laddie', 'fella', 'monk', 'friar', 'abbot', 'wizard', 'warlock', 'sorcerer',
    'actor', 'waiter', 'hero', 'huntsman', 'he', 'him', 'his', 'señor', 'senor', 'monsieur',
    'herr', 'male', 'men', 'boys', 'guys', 'kings', 'bloke', 'chap', 'boi', 'daddio',
)
# single words ending in "man" / "boy" / "girl"... that aren't about a man or a girl
PLAYER_NOT_COMPOUND = (
    'human', 'german', 'roman', 'shaman', 'talisman', 'ottoman', 'norman', 'caiman',
    'woman', 'superhuman', 'inhuman', 'nonhuman', 'atman', 'yeoman',
)
# only endings that rarely turn up by accident ("Darkness", "Thinking" and
# "Glass" ruled out "ess", "king" and "lass")
PLAYER_FEMALE_ENDINGS = ('girl', 'gurl', 'grrl', 'woman', 'lady', 'queen', 'witch', 'maiden',
                         'ette', 'ella', 'belle')
PLAYER_MALE_ENDINGS = ('man', 'boy', 'guy', 'dude')
PLAYER_MALE_NAMES = set("""
aaron adam adrian alan albert alex alexander alfred andrew andy anthony arthur ben benjamin
bill billy bob bobby brad bradley brandon brian bruce bryan carl carlos charles charlie chris
christopher chuck clark craig dan daniel danny dave david dennis derek dick don donald doug
douglas drew dylan earl ed eddie edward eric ernest ethan eugene evan frank fred frederick gabriel
gary george gerald glenn gordon greg gregory hank harold harry henry howard ian isaac ivan jack
jacob jake james jason jeff jeffrey jeremy jerry jim jimmy joe joel john johnny jon jonathan
jose joseph josh joshua juan justin keith ken kenneth kevin kurt kyle larry lawrence lee leo
leon leonard logan louis lucas luke marcus mark martin marvin matt matthew max michael mike
nathan neil nicholas nick noah norman oliver oscar patrick paul pete peter phil philip ralph
randy ray raymond rich richard rick rob robert roger ron ronald roy russell ryan sam samuel
scott sean seth shane shawn simon stan stanley stephen steve steven ted terry thomas tim
timothy todd tom tommy tony travis trevor troy tyler victor vincent walter warren wayne
will william zach zachary
""".split())


def guess_player_gender(name):
    """
    ('Male' | 'Female', why) when a player's name gives it away, else
    (None, why).  Words are checked before endings, female before male
    ("woman" ends in "man").
    """
    if not name:
        return None, "no name"
    # "FireGirl" and "Fire_Girl" are two words too
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
    words = [w for w in re.findall(r"[a-zñ]+", spaced.lower()) if w]
    if not words:
        return None, "no words in the name"

    for word in words:
        if word in PLAYER_FEMALE_WORDS:
            return "Female", f'"{word}" in the name'
    for word in words:
        if word in PLAYER_MALE_WORDS:
            return "Male", f'"{word}" in the name'

    # a first name: only real name words, and not little ones like "The"
    for word in words:
        if word in names.TITLES:
            continue
        if word in names.FEMALE_NAMES:
            return "Female", f'"{word}" is a girl\'s name'
        if word in PLAYER_MALE_NAMES:
            return "Male", f'"{word}" is a boy\'s name'

    for word in words:
        if word in PLAYER_NOT_COMPOUND or len(word) < 5:
            continue
        for ending in PLAYER_FEMALE_ENDINGS:
            if word.endswith(ending) and len(word) > len(ending) + 1:
                return "Female", f'"{word}" ends in "{ending}"'
        for ending in PLAYER_MALE_ENDINGS:
            if word.endswith(ending) and len(word) > len(ending) + 1:
                return "Male", f'"{word}" ends in "{ending}"'

    return None, "nothing in the name says"


def has_female_title(character_name):
    words = re.findall(r"[a-z]+", (character_name or '').lower())
    return any(word in FEMALE_NPC_TITLE_WORDS for word in words)


def _has_word(text, words):
    text = (text or '').lower()
    return any(word in text for word in words)


# Your own corrections: a spreadsheet of NPC names where anything typed in the
# "Change to" column (Male or Female) wins over every other rule.  Rows can be
# added for NPCs that aren't listed.  Read once, when Sidekick starts.
NPC_GENDER_CSV = os.path.join(
    os.path.dirname(__file__),
    "..", "..",
    "npc_voice_genders.csv"
)
_gender_overrides = None
_robot_overrides = {}
_demon_overrides = {}
_accent_overrides = {}
_rikti_overrides = {}
_enemy_overrides = {}
_kind_overrides = {"Ghost": {}, "Zombie": {}, "Beast": {}}
# every name in the spreadsheet as it is written there, by its lower case
_override_spelling = {}


def _override(table, character_name):
    """
    What the spreadsheet says about this NPC in one of the tables above, or
    None.  Names are matched as written.  A row whose name differs only in
    its capitals also counts (a typing slip), unless that row is an NPC of
    its own in the game data: the robot "IVy" is not "Ivy" in the street.
    """
    name = (character_name or "").strip()
    if name in table:
        return table[name]
    for spelling in _override_spelling.get(name.lower(), ()):
        if spelling != name and spelling in table and not get_npc_data(spelling):
            return table[spelling]
    return None


def get_gender_override(character_name):
    global _gender_overrides
    if _gender_overrides is None:
        _gender_overrides = {}
        try:
            with open(NPC_GENDER_CSV, "r", encoding="utf-8-sig", newline="") as h:
                for row in csv.DictReader(h):
                    name = (row.get("Name") or "").strip()
                    if name and name not in _override_spelling.setdefault(name.lower(), []):
                        _override_spelling[name.lower()].append(name)
                    robot = (row.get("Robot effect") or "").strip().lower()
                    if name and robot[:1] in ("y", "n"):
                        _robot_overrides[name] = robot[0] == "y"
                    for kind, table in _kind_overrides.items():
                        flag = (row.get(kind + " effect") or "").strip().lower()
                        if name and flag[:1] in ("y", "n"):
                            table[name] = flag[0] == "y"
                    enemy = (row.get("Enemy") or "").strip().lower()
                    if name and enemy[:1] in ("y", "n"):
                        _enemy_overrides[name] = enemy[0] == "y"
                    rikti = (row.get("Rikti effect") or "").strip().lower()
                    if name and rikti[:1] in ("y", "n"):
                        _rikti_overrides[name] = rikti[0] == "y"
                    accent = (row.get("Accent") or "").strip()
                    if name and accent:
                        _accent_overrides[name] = accent
                    demon = (row.get("Demon effect") or "").strip().lower()
                    if name and demon[:1] in ("y", "n"):
                        _demon_overrides[name] = demon[0] == "y"
                    change = (row.get("Change to") or "").strip().lower()
                    if not change and (row.get("Group") or "").startswith("(wiki"):
                        # a name taken from the Homecoming wiki: the game
                        # data doesn't have it, so the spreadsheet's own
                        # answer is the only record of its gender.
                        change = (row.get("Sidekick voice") or "").strip().lower()
                    if name and change[:1] in ("m", "f"):
                        _gender_overrides[name] = (
                            "Male" if change[0] == "m" else "Female"
                        )
        except FileNotFoundError:
            pass
        except Exception as err:
            log.warning("Could not read %s: %s", NPC_GENDER_CSV, err)

    return _override(_gender_overrides, character_name)


def set_gender_override(character_name, gender, group_name=None):
    """
    Write a correction made in Sidekick into the "Change to" column of
    npc_voice_genders.csv, so it is on record and still holds if this NPC's
    voice is ever made again.  Only that NPC's line is touched; an NPC that
    isn't listed gets a line of its own at the end.  Returns True if written.
    """
    name = (character_name or "").strip()
    gender = (gender or "").strip().title()
    if not name or gender not in ("Male", "Female"):
        return False

    def to_line(fields, ending):
        out = io.StringIO()
        csv.writer(out, lineterminator="").writerow(fields)
        return out.getvalue() + ending

    try:
        with open(NPC_GENDER_CSV, "r", encoding="utf-8-sig", newline="") as h:
            lines = h.read().splitlines(keepends=True)
        if not lines:
            return False
        header = next(csv.reader([lines[0]]))
        name_at, change_at = header.index("Name"), header.index("Change to")
        ending = "\r\n" if lines[0].endswith("\r\n") else "\n"

        found = False
        for index, line in enumerate(lines[1:], start=1):
            # cheap check first: most lines aren't the one
            if name not in line:
                continue
            fields = next(csv.reader([line]), [])
            if len(fields) != len(header) or fields[name_at].strip() != name:
                continue
            found = True
            if fields[change_at].strip().title() != gender:
                fields[change_at] = gender
                lines[index] = to_line(fields, ending)
        if not found:
            fields = [""] * len(header)
            fields[name_at] = name
            fields[change_at] = gender
            for column, value in (
                ("Group", group_name or "(set in Sidekick)"),
                ("Game data gender", "Unknown"),
                ("Why", "set in Sidekick"),
            ):
                if column in header:
                    fields[header.index(column)] = value
            if not lines[-1].endswith(("\n", "\r")):
                lines[-1] += ending
            lines.append(to_line(fields, ending))

        temp = NPC_GENDER_CSV + ".tmp"
        with open(temp, "w", encoding="utf-8-sig", newline="") as h:
            h.write("".join(lines))
        os.replace(temp, NPC_GENDER_CSV)
    except Exception as err:
        # open in a spreadsheet program, most likely
        log.warning("Could not write %s to %s: %s", name, NPC_GENDER_CSV, err)
        return False

    if _gender_overrides is not None:
        _gender_overrides[name] = gender
        if name not in _override_spelling.setdefault(name.lower(), []):
            _override_spelling[name.lower()].append(name)
    return True


# NPCs that get the "Robot" voice effects from presets.json.
# Whole groups that are machines:
ROBOT_GROUP_PATTERN = re.compile(
    r"clockwork|automaton|robot|turret|drone|warworks", re.I
)
ROBOT_GROUPS = ("Positron", "Paragon Patrol")
# Machines inside groups that are mostly people (Nemesis, Council, Malta...):
ROBOT_NAME_PATTERN = re.compile(
    r"(\bbots?\b|\w*(?:hover|arachno|robo|nano|war|battle|jump)bots?\b|\brobots?\b|\bdroids?\b|\bdrones?\b|\bmechs?\b|\bmek\b"
    r"|\bjaeger\b|\bwar ?hulk\b|\bautomatons?\b|\bandroids?\b|\bturrets?\b"
    r"|\bclockwork\b|\bclass titan\b|\bkronos\b|\bbattle orb\b"
    r"|\boscillator\b|\bzenith\b|\bfake nemesis\b|\bcataphract\b|\bsteel valkyries?\b"
    r"|\b\d*[A9]CU\b|\bcolossus\b"
    r"|\bcrey (?:\w+ )*tanks?\b)", re.I
)
# Praetorian machines whose names don't say so; their descriptions do.
ROBOT_DESCRIPTION_PATTERN = re.compile(
    r"\b(robots?|robotic|automatons?|androids?)\b", re.I
)
ROBOT_NAMES = (
    "Citadel", "Luminary", "Mechannie", "Flat Nemesis", "Nemesis?",
    "Prototype_Fake Nemesis",
)


def is_robot(character_name, group_name=None):
    """
    Should this NPC's voice get the robot effects?  The "Robot effect"
    column of npc_voice_genders.csv (Yes / No) wins over these rules.
    """
    get_gender_override(character_name)  # makes sure the spreadsheet is read
    override = _override(_robot_overrides, character_name)
    if override is not None:
        return override

    npc_data = get_npc_data(character_name) or {}
    group_name = npc_data.get("group_name") or group_name or ""
    if group_name.startswith("(wiki"):
        # a named person from the wiki ("Kristof Jaeger"): only an
        # unmistakable name counts
        return bool(re.search(r"\b(robot|clockwork|automaton|android)\b", character_name or "", re.I))

    if ROBOT_GROUP_PATTERN.search(group_name) or group_name in ROBOT_GROUPS:
        return True
    if ROBOT_NAME_PATTERN.search(character_name or ""):
        return True
    if character_name in ROBOT_NAMES:
        return True
    if group_name == "Praetorians" and ROBOT_DESCRIPTION_PATTERN.search(
        npc_data.get("description") or ""
    ):
        return True
    return False


# Accents.  The newer ElevenLabs models (eleven_v3, eleven_v4) follow a
# direction in square brackets at the start of a line instead of reading it
# out, so an accent is just a tag put in front of what the NPC says.
# Groups whose members speak with an accent:
ACCENT_GROUPS = (
    (re.compile(r"^(5th ?column|council)", re.I), "German"),
    (re.compile(r"^(romans|cimeroran)", re.I), "Greek"),
    (re.compile(r"^malta", re.I), "Russian"),
    (re.compile(r"^carnival", re.I), "French"),
    (re.compile(r"^tsoo", re.I), "Japanese"),
    (re.compile(r"^spetsnaz", re.I), "Russian"),
    (re.compile(r"^(red ?caps|tuatha|fir bolg|cabal)", re.I), "Irish"),
    (re.compile(r"^(midnight_squad|midnighter|ex-midnighter|legacy ?chain)", re.I), "British"),
    # A value in square brackets is used as the whole direction, for a way of
    # speaking that isn't simply "a thick <somewhere> accent".
    (re.compile(r"^nemesis", re.I), "[old-fashioned, aristocratic German accent]"),
    (re.compile(r"^(the ?family|family|mooks)$", re.I), "[thick New York Italian mobster accent]"),
    (re.compile(r"^spectralpirates", re.I), "[classic growling pirate accent]"),
    (re.compile(r"^circle ?of ?thorns", re.I), "[archaic, theatrical, ominous]"),
    (re.compile(r"^banished ?pantheon", re.I), "[thick African tribal accent, archaic, ancient, ominous]"),
    (re.compile(r"^(arachnos|rogue ?arachnos)", re.I), "[cold, clipped, militaristic, sinister]"),
    (re.compile(r"^crey", re.I), "[cold, clinical, corporate security]"),
    (re.compile(r"^devouring ?earth", re.I), "[deep, earthy, rumbling, primal]"),
    (re.compile(r"^vahzilok", re.I), "[raspy, hollow, ghoulish]"),
    (re.compile(r"^(praetorians$|praetorian ?(police|guard|seers)|new ?praetorians)", re.I),
     "[stern, authoritarian, like propaganda]"),
    (re.compile(r"^the ?lost$", re.I), "[feverish, muttering, half-mad street prophet]"),
    (re.compile(r"^sky ?raiders", re.I), "[brash, swaggering mercenary]"),
    (re.compile(r"^gold ?brickers", re.I), "[gruff, blue-collar union thug]"),
    (re.compile(r"^winter ?horde", re.I), "[icy, whispering, Nordic accent]"),
    (re.compile(r"^rularuu", re.I), "[alien, echoing, otherworldly]"),
    (re.compile(r"^talons ?of ?vengeance", re.I), "[zealous, hissing cultist]"),
    (re.compile(r"^animus ?arcana", re.I), "[mystical, cackling witch]"),
    (re.compile(r"^(hydra|coralax)", re.I), "[wet, gurgling, monstrous]"),
    (re.compile(r"^trolls", re.I), "[slow, slurred, dim-witted]"),
    (re.compile(r"^(freakshow|freaklok)", re.I), "[manic, unhinged, cackling]"),
    (re.compile(r"^(skulls|hellions|outcasts|warriors)", re.I), "[street-tough, sneering gang member]"),
)
# Groups whose new members pick their voice from these (ElevenLabs voice names,
# the part before " - "), within their gender; a voice that isn't available
# is skipped.
GROUP_VOICES = (
    # deep, older voices that carry an ancient, ominous accent
    (re.compile(r"^banished ?pantheon", re.I), ("Brian", "Bill", "Adam", "Sarah", "Lily")),
    # voices with a native Asian accent (LIBRARY_VOICES), for variety
    (re.compile(r"^tsoo", re.I), ("Oolong - ", "Taro - ", "Kei - ", "Peter- ")),
    # native German accents (LIBRARY_VOICES); full names, as the account has
    # another "George"
    (re.compile(r"^(5th ?column|council|nemesis)", re.I), (
        "Klaus - English with German accent", "Otto - German Accent",
        "Ralf Eisend - Deep and Gravely", "George - Seasoned, Calm & Resonant",
        "Petra - Expressive, Rich and Dramatic",
    )),
)


# NPCs whose name says which voice suits them, before their group's list:
# (pattern on the name, voice names as in GROUP_VOICES).
NAME_VOICES = (
    # the Carnival's Strongmen: deep and gruff, asked for a French accent
    # (LaRauque, their first voice, left the voice library)
    (re.compile(r"\bstrongm[ae]n\b", re.I), ("Mossbeard",)),
)

# Voices from ElevenLabs' voice library that are used without being added to
# the account: (voice name, voice id, gender).  They are offered with the
# account's own voices.
LIBRARY_VOICES = (
    ("Mossbeard - The God of the Wild", "bFrjFL4nlpeYNwNRhXxq", "Male"),
    ("Oolong - Chinese Accented English", "Qc0X0JnOfc5XzetLVusF", "Male"),
    ("Taro - Upbeat, Youthful and Friendly", "UznIBkKIQe3ZG2tGydre", "Male"),
    ("Kei - Calm, Raspy and Youthful", "qjx83Y0UcERgVPICvVpl", "Male"),
    ("Peter- Deep, Steady and Natural", "Gwf9mOMZG8bkPbhsbOVc", "Male"),
    ("Klaus - English with German accent", "Jvf6TAXwMUVTSR20U0f9", "Male"),
    ("Otto - German Accent", "vIERrrzU4FdRcAQVRMYE", "Male"),
    ("Ralf Eisend - Deep and Gravely", "A9evEp8yGjv4c3WsIKuY", "Male"),
    ("George - Seasoned, Calm & Resonant", "oylComjHJMHCmqidJk2u", "Male"),
    ("Petra - Expressive, Rich and Dramatic", "ztyYYqlYMny7nllhThgo", "Female"),
)

# Voices whose own accent differs from their group's: an NPC with an accent
# is asked for this one instead when it has this voice (the start of its
# name).  The Tsoo are asked for Japanese, but Oolong's accent is Chinese.
VOICE_ACCENTS = (
    ("Oolong - ", "Chinese"),
)


def voice_accent(voice_name, accent):
    """The accent to ask an NPC with this voice for, from its usual one."""
    if not accent:
        return accent
    for start, own in VOICE_ACCENTS:
        if (voice_name or "").startswith(start):
            return own
    return accent


def library_voices():
    """LIBRARY_VOICES as entries of the ElevenLabs voice list."""
    return [{"id": voice_id, "voice_name": name, "gender": gender}
            for name, voice_id, gender in LIBRARY_VOICES]


def group_voices(group_name, character_name=None):
    for pattern, voices in NAME_VOICES:
        if character_name and pattern.search(character_name):
            return voices
    for pattern, voices in GROUP_VOICES:
        if pattern.search(group_name or ""):
            return voices
    return None


# The wording that worked best by ear; {accent} is the name above (or whatever
# is typed in the "Accent" column of npc_voice_genders.csv).
ACCENT_TAG = "[thick, heavy {accent} accent] "
# The accent comes through more strongly when the voice is allowed to act;
# new accented NPCs start at this Stability.
ACCENT_STABILITY = 0.2


# Named mission bosses ("Archon Roget") aren't in the game data, but their
# rank says whose side they're on.
TITLE_GROUPS = (
    (re.compile(r"^(archon|adjutant|vampyr|nightwolf|warwolf)\b", re.I), "Council"),
    (re.compile(r"^(oberst|unteroffizier|kommandant)\b", re.I), "5thColumn"),
    (re.compile(r"^(sapper|gunslinger|tac ops|operation engineer|operation officer)\b", re.I), "Malta"),
    (re.compile(r"^(seneschal|ring mistress|harlequin|attendant|strongman)\b", re.I), "Carnival"),
    (re.compile(r"^(centurion|legionary|immunes)\b", re.I), "Romans"),
)


def group_from_title(character_name):
    """The group a rank at the start of a name implies, or ''."""
    for pattern, group in TITLE_GROUPS:
        if pattern.search(character_name or ""):
            return group
    return ""


def get_accent(character_name, group_name=None):
    """
    The accent this NPC speaks with ("German"), or None.  The "Accent" column
    of npc_voice_genders.csv wins: an accent name there sets it, "None"
    removes it.  Robots don't get one.
    """
    get_gender_override(character_name)  # makes sure the spreadsheet is read
    override = _override(_accent_overrides, character_name)
    if override is not None:
        return None if override.lower() in ("none", "no", "-") else override

    npc_data = get_npc_data(character_name) or {}
    group_name = npc_data.get("group_name") or group_name or group_from_title(character_name)
    for pattern, accent in ACCENT_GROUPS:
        if pattern.search(group_name):
            return None if is_robot(character_name, group_name) else accent
    return None


# How NPCs deliver their lines.  Like an accent, this is a direction in
# square brackets that the newer ElevenLabs models act out.  Set it to "" to
# go back to a neutral read.
NPC_DELIVERY_TAG = "[excited, intense, energetic] "
# A steadier voice is a flatter voice.  New NPCs get a Stability somewhere in
# this range instead of anywhere from 0 to 1.
NPC_STABILITY_RANGE = (0.25, 0.45)


# Enemies sound angry.  An NPC the game data files under a group is an enemy
# unless the group is one of these friendly ones; an NPC the game data doesn't
# know (people in the street, contacts) is not.  The "Enemy" column of
# npc_voice_genders.csv (Yes / No) wins.
ENEMY_DELIVERY_TAG = "[angry, aggressive, intense] "

# Death calls: what a defeated enemy cries out (cnv/lib/combat_lines.py), read
# with this delivery in place of the usual one, then faded out to nothing
# (cnv/voices/voice_builder.py).
DEATH_CALLS = ("Aaarrrgghhhhh...", "Uuugghhhhhh...", "Dooohhhhhh...", "Grrrrrrrrr...")
DEATH_DELIVERY_TAG = "[dying, anguished final cry, trailing off] "
# Accents that suit what an NPC says but not how it dies: on a death call the
# first is asked for as the second (a Freakshow cackles while talking, but
# laughing all the way down was too much).
DEATH_ACCENTS = {
    "[manic, unhinged, cackling]": "[unhinged, frenzied]",
}


# Effects for a group's death calls only, before the fade: a preset in
# presets.json, e.g.
#   (re.compile(r"^freakshow", re.I), "Freakshow Death Call"),
# (the Freakshow's deeper, rougher sound is now their whole voice, the
# "Freakshow" preset)
DEATH_EFFECT_PRESETS = ()


def death_effect_preset(character_name):
    """The presets.json entry for this NPC's death calls' own effects, or None."""
    group = (get_npc_data(character_name) or {}).get("group_name") or ""
    for pattern, preset in DEATH_EFFECT_PRESETS:
        if pattern.search(group):
            return preset
    return None


# Standard death calls: every NPC's death calls are made from one recording
# of each cry per gender (with the NPC's own effects on top) instead of being
# recorded for each NPC.  They live in clip_lib/_death_calls/<Male|Female>/,
# named call1.wav to call4.wav in DEATH_CALLS order; "<file>.faded" next to
# one says it already has the death-call fade.
STANDARD_DEATH_CALL_FOLDER = "_death_calls"


def standard_death_call(gender, text):
    """(path, already faded) of the standard recording of this cry, or None."""
    if not is_death_call(text):
        return None
    folder = "Female" if gender == "Female" else "Male"  # no gender: Male
    path = os.path.join(
        clip_library_dir(), STANDARD_DEATH_CALL_FOLDER, folder,
        "call%d.wav" % (DEATH_CALLS.index(text.strip()) + 1),
    )
    if not os.path.exists(path):
        return None
    return path, os.path.exists(path + ".faded")


def death_accent(tag):
    """The directions for a death call, from the usual ones."""
    for usual, dying in DEATH_ACCENTS.items():
        tag = tag.replace(usual, dying)
    return tag


def is_death_call(text):
    return (text or "").strip() in DEATH_CALLS
FRIENDLY_GROUP_PATTERN = re.compile(
    r"civilian|citizen|hapless|business|^actor|^actress|^ally$|adventurer|asylum staff|^bank$"
    r"|scientist|^store$|tailor|trainer|hero|freedom|longbow|paragon ?police|^ppd$|^vanguard"
    r"|romans_good|^magi$|midnight_squad|midnighter|legacy ?chain|^pets?$|npc_|companion"
    r"|diplomat|doctor|teacher|professor|curator|employee|assistant|representative"
    r"|shining stars|dawn patrol|the protectors|vindicators|ouroboros|dj zero|dockworkers"
    r"|prisoner$|victim|returning human|^soldier$|u\.n\.|fbsa|wspdr|v\.i\.p|singer|crooner"
    r"|entrepreneur|real estate|cryptographer|dept\.|peacebringers|hammers of justice"
    r"|^unknown$|\?\?\?|container|objective|^event$|^test$|group description|miscellaneous"
    r"|customcritter|civic squad|sentinels|^independent$|^medical$|^research$|woodsman"
    r"|dream doctor|mastermindpets|colleague|^store$|barrels|technician\?|^relic$|artifact", re.I
)


def is_enemy(character_name, group_name=None):
    get_gender_override(character_name)  # makes sure the spreadsheet is read
    override = _override(_enemy_overrides, character_name)
    if override is not None:
        return override
    npc_data = get_npc_data(character_name) or {}
    group_name = npc_data.get("group_name") or group_name or group_from_title(character_name)
    if not group_name or group_name.startswith("("):
        return False  # not in the game data: someone in the street, a contact
    return not FRIENDLY_GROUP_PATTERN.search(group_name)


def accent_direction(accent):
    """ "German" -> "[thick, heavy German accent] "; "[a whole direction]" as it is."""
    if not accent:
        return ""
    if accent.startswith("["):
        return accent.rstrip() + " "
    return ACCENT_TAG.format(accent=accent)


# Voices that aren't anyone in the game: the name Sidekick files their lines
# under, and the direction they are read with.
ZONE_EVENT_SPEAKER = "Zone Events"
NARRATOR_DIRECTIONS = {
    ZONE_EVENT_SPEAKER: "[epic movie trailer narrator, deep, booming, dramatic] ",
}


# NPCs read their own way, whatever group the game files them under (the
# game puts Sam the Bartender with Crey, which made him a hard-nosed guard).
CHARACTER_DIRECTIONS = {
    "Sam the Bartender": "[warm, friendly, cheerful neighborhood bartender] ",
}


def get_accent_tag(character_name, group_name=None, voice_name=None):
    """The directions put in front of an NPC's line: accent, then delivery."""
    if character_name in NARRATOR_DIRECTIONS:
        return NARRATOR_DIRECTIONS[character_name]
    if character_name in CHARACTER_DIRECTIONS:
        return CHARACTER_DIRECTIONS[character_name]
    accent = voice_accent(voice_name, get_accent(character_name, group_name))
    delivery = ENEMY_DELIVERY_TAG if is_enemy(character_name, group_name) else NPC_DELIVERY_TAG
    return accent_direction(accent) + delivery


# How players' chat is read by an engine that can be told (OpenAI's
# gpt-4o-mini-tts).  Plain words, not square brackets.  Set it to "" for a
# neutral read.
# player voices are sped up this much, keeping their pitch (1.4 = 40% faster)
PLAYER_SPEED = 1.4

PLAYER_DELIVERY = (
    "Speak like a confident comic-book superhero chatting with teammates: "
    "lively, expressive and upbeat, at a natural pace."
)


def direction_as_sentence(tags):
    """
    "[thick, heavy German accent] [angry, aggressive, intense] " ->
    "Speak with: thick, heavy German accent; angry, aggressive, intense."
    For engines that take the direction beside the text instead of in it.
    """
    parts = [p.strip() for p in re.findall(r"\[([^\]]*)\]", tags or "") if p.strip()]
    if not parts:
        return ""
    return "Speak with: " + "; ".join(parts) + "."


# NPCs that get the "Rikti" (alien) voice effects from presets.json.
RIKTI_GROUP_PATTERN = re.compile(r"^rikti", re.I)
RIKTI_NAME_PATTERN = re.compile(r"\brikti\b", re.I)
RIKTI_NOT_PATTERN = re.compile(r"\bfreak\b|\bcrate\b|\bmonkey\b", re.I)
# The game files file some Rikti ranks (Chief Mentalist, Chief Soldier,
# Conscript, Headman Gunman) under "Shadow Shard Reflections", beside the
# Penumbra, who aren't Rikti.
RIKTI_ALSO_GROUP_PATTERN = re.compile(r"^shadow ?shard ?reflections$", re.I)
RIKTI_ALSO_NOT_PATTERN = re.compile(r"\bpenumbra\b", re.I)


def is_rikti(character_name, group_name=None):
    """
    Should this NPC's voice get the Rikti effects?  The "Rikti effect" column
    of npc_voice_genders.csv (Yes / No) wins.  Rikti machines are robots.
    """
    get_gender_override(character_name)  # makes sure the spreadsheet is read
    override = _override(_rikti_overrides, character_name)
    if override is not None:
        return override
    npc_data = get_npc_data(character_name) or {}
    group_name = npc_data.get("group_name") or group_name or ""
    if RIKTI_NOT_PATTERN.search(character_name or "") or is_robot(character_name, group_name):
        return False
    if RIKTI_ALSO_GROUP_PATTERN.search(group_name) and not RIKTI_ALSO_NOT_PATTERN.search(character_name or ""):
        return True
    return bool(RIKTI_GROUP_PATTERN.search(group_name) or RIKTI_NAME_PATTERN.search(character_name or ""))


# Ghosts and zombies: more kinds of NPC with a voice effect preset of their
# own in presets.json.  Each has a "<Kind> effect" column (Yes / No) in
# npc_voice_genders.csv that wins over these rules.
KIND_RULES = {
    "Ghost": {
        "groups": re.compile(
            r"^(apparitions$|croatoaghosts|ghosts|spectralpirates|phantoms essence"
            r"|sirenscallphantom|transparent terrors|timeechoes|tormented victim|the dead)", re.I),
        "names": re.compile(
            r"\b(ghosts?|spirits?|spectres?|specters?|spectral|phantoms?|apparitions?|wraiths?"
            r"|banshees?|poltergeists?|souls?|echo of)\b", re.I),
        # names that are ghosts only in one group: (group, name)
        "in_group": (
            # the Banished Pantheon's totems hold the spirits of the dead
            (re.compile(r"^banished ?pantheon", re.I), re.compile(r"\btotems?\b", re.I)),
        ),
        "not": re.compile(
            r"\bppd\b|wolf spider|p\.e\.a\.c\.e|\b(tree|ship|portal|panther|ink|guide|master|mage"
            r"|decoy|beast|soulless|fire spirit)\b", re.I),
    },
    "Zombie": {
        "groups": re.compile(
            r"^(zombies|abominations|decayingeidolons|dr\. kane's horrors|freaklok|ghouls)", re.I),
        "names": re.compile(
            r"\b(zombies?|'zoombie'|cadavers?|abominations?|eidolons?|husks?|corpses?|reanimated"
            r"|undead|mummy|mummified|ghouls?|ghoulish|lich|shambler|shambling)\b", re.I),
        "not": re.compile(r"\bbomb\b|\bchamber\b|lichen", re.I),
    },
    # the Council's and 5th Column's wolf-men, and any werewolf: monstrous
    "Beast": {
        "groups": re.compile(r"^werewolves", re.I),
        "names": re.compile(r"\b(nightwol(f|ves)|darkwol(f|ves)|warwol(f|ves)|werewol(f|ves)|lycanthropes?)\b", re.I),
        "not": re.compile(r"\bwolf spider\b", re.I),
    },
}


def is_kind(kind, character_name, group_name=None):
    """Is this NPC a "Ghost" / "Zombie"?  Demons and robots are neither."""
    get_gender_override(character_name)  # makes sure the spreadsheet is read
    override = _override(_kind_overrides[kind], character_name)
    if override is not None:
        return override
    rules = KIND_RULES[kind]
    npc_data = get_npc_data(character_name) or {}
    group_name = npc_data.get("group_name") or group_name or ""
    name = character_name or ""
    if rules["not"].search(name) or is_robot(name, group_name) or is_demon(name, group_name):
        return False
    if group_name.startswith("(wiki"):
        return False  # named people from the wiki: set these by hand
    for group_pattern, name_pattern in rules.get("in_group", ()):
        if group_pattern.search(group_name) and name_pattern.search(name):
            return True
    return bool(rules["groups"].search(group_name) or rules["names"].search(name))


def get_kind(character_name, group_name=None):
    """The first of KIND_RULES this NPC belongs to, or None."""
    for kind in KIND_RULES:
        if is_kind(kind, character_name, group_name):
            return kind
    return None


# NPCs that get the "Demon" voice effects from presets.json.
DEMON_GROUP_PATTERN = re.compile(r"demons\b|demonic|demon summoning|batzul|dark fiends", re.I)
DEMON_NAME_PATTERN = re.compile(
    r"\b(demons?|demonlings?|daemons?|behemoth|hellfrost|hellfire|hordelings?"
    r"|succubus|fiends?|imps?|bat'?zul|baphomet|caleb|lilitu|gargoyles?"
    r"|infernal|possessed|envoy of shadow)\b", re.I
)


def is_demon(character_name, group_name=None):
    """
    Should this NPC's voice get the demon effects?  The "Demon effect"
    column of npc_voice_genders.csv (Yes / No) wins over these rules.
    """
    get_gender_override(character_name)  # makes sure the spreadsheet is read
    override = _override(_demon_overrides, character_name)
    if override is not None:
        return override

    npc_data = get_npc_data(character_name) or {}
    group_name = npc_data.get("group_name") or group_name or ""
    if group_name.startswith("(wiki"):
        # a named person from the wiki: only an unmistakable name counts
        return bool(re.search(r"\b(demon|daemon|succubus)\b", character_name or "", re.I))

    if DEMON_GROUP_PATTERN.search(group_name):
        return True
    return bool(DEMON_NAME_PATTERN.search(character_name or ""))


def guess_npc_gender(character_name, group_name=None):
    """
    The gender to voice an NPC with when all_npcs.json doesn't know it or
    lists it as neuter: male, apart from the exceptions above.  Returns
    (gender, reason).
    """
    override = get_gender_override(character_name)
    if override:
        return override, "your correction"
    if _paired_base(character_name) in PAIRED_NPCS:
        return "Female", "first of a pair"
    if _paired_base(character_name) in PAIRED_NPCS.values():
        return "Male", "answer in a pair"
    if _has_word(character_name, FEMALE_NPC_NAME_WORDS):
        return "Female", "name contains girlfriend/succubus"
    if _has_word(group_name, FEMALE_NPC_GROUP_WORDS):
        return "Female", "Knives/Carnival group"
    # a background NPC (not in the game data) with a girl's name
    if not get_npc_data(character_name) and names.looks_like_girls_name(character_name):
        return "Female", "girl's name"
    return "Male", "default"


def get_npc_gender(character_name):
    # what is this characters gender (if it has one)?
    override = get_gender_override(character_name)
    if override:
        return override
    if _paired_base(character_name) in PAIRED_NPCS:
        return "Female"
    if _paired_base(character_name) in PAIRED_NPCS.values():
        return "Male"

    if _has_word(character_name, FEMALE_NPC_NAME_WORDS):
        return "Female"
    if has_female_title(character_name):
        return "Female"

    npc_data = get_npc_data(character_name)
    gender = None
    if npc_data:
        if npc_data["gender"] == "GENDER_MALE":
            gender = "Male"
        elif npc_data["gender"] == "GENDER_FEMALE":
            gender = "Female"

    # Neuter == None
    return gender
