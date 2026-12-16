import glob
import hashlib
import io
import colorsys
import json
import logging
import webcolors
import os
import re
import random
import queue
from better_profanity import profanity
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from rich.console import Console
from rich.panel import Panel

import cnv.lib.settings as settings
from cnv.lib.combat_lines import CombatLines
from cnv.database import db_lock
from cnv.lib import crash_warning, login_binds, ui_thread
import pygame
import pythoncom
from pedalboard.io import AudioFile

import cnv.database.models as models
import cnv.logger
import cnv.voices.voice_builder as voice_builder
from cnv.lib.proc import send_log_lock

from cnv.chatlog import patterns

from cnv import engines


cnv.logger.init()
log = logging.getLogger(__name__)

console = Console()

# so frequently enough to merit this; people will identify themselves in the CAPTION messages.
# like:
# 2024-04-26 18:40:13 [Caption] <scale 1.75><color white><bgcolor DarkGreen>Positron here. I'm monitoring your current progress in the sewers.
# we want to use that voice for captions until we find out otherwise.  This way they can have their own voice.
#                     INFO     cnv.chatlog.npc_chatter: CAPTION: ['[Caption]', '<scale', '175><color', 'white><bgcolor', 'DarkGreen>Positron', 'here', "I'm",            npc_chatter.py:381                             'monitoring', 'your', 'current', 'progress', 'in', 'the', 'sewers']
CAPTION_SPEAKER_INDICATORS = (
    ('Positron here', 'Positron'),
    ('Matthew, is it', 'Dana'),  # Cinderburn mission
    ("Dana you're alive?!", 'Matthew'),
    ("This is Penelope Yin!", 'Penelope Yin'),
    ('This is Robert Alderman', 'Robert Alderman'),
    ('this is Watkins.', 'Agent Watkins'),
)


if settings.get_toggle(settings.taggify("Filter Profanity"), "on"):
    log.info('Loading profanity filter word list...')
    profanity.load_censor_words()
else:
    log.info('Profanity filter is DISABLED')

# True: NPCs and players share one audio channel, so each line waits for the
# one before it to finish.  False: speakers are spread over several channels
# and can talk over each other (system announcements always have their own).
ONE_VOICE_AT_A_TIME = True
# channels for death calls, which play over dialog and over each other
SFX_CHANNELS = 4
# death calls play as loud as the Death Call Volume slider says (60% to
# start: they play over dialog), robots' quieter again
# (settings.playback_volume)
# setting up a death call's first recording can find the window busy: tries
SFX_SETUP_TRIES = 6

# With ONE_VOICE_AT_A_TIME, how much of a line the next one may talk over:
# 0.5 lets the next line start once half of the current one has been heard,
# 0 makes it wait for the end.  Never more than two voices at once.
LINE_OVERLAP = 0.25

# How many lines are got ready at once.  A new line takes ElevenLabs or
# OpenAI a second or two to record; with this, the lines behind the one being
# spoken are recorded meanwhile instead of one after another.
RECORD_AHEAD = 3

# With ONE_VOICE_AT_A_TIME, how many NPC/player lines may wait their turn.
# When more pile up the oldest are skipped, so speech doesn't fall far behind
# what is on screen.  System announcements are never skipped.
MAX_LINES_WAITING = 3


# The same NPC/player line heard again within this many seconds is spoken only
# once, whoever says it (a group of enemies all shouting the same thing, or one
# NPC repeating itself).  0 turns this off.  System announcements always play.
REPEAT_WINDOW_SECONDS = 20


def is_repeat(recent, raw_message, now=None, window=None):
    """
    True when this line's words were already accepted within the window.
    `recent` is a dict of words -> time last accepted; it is updated here.
    """
    if window is None:
        window = REPEAT_WINDOW_SECONDS
    if now is None:
        now = time.time()

    try:
        _, message, category_str = raw_message[:3]
    except (TypeError, ValueError):
        return False

    if window <= 0 or category_str not in ("npc", "player") or not message:
        return False

    # forget lines that are old enough to be said again
    for words in [w for w, when in recent.items() if now - when >= window]:
        del recent[words]

    words = " ".join(str(message).lower().split())
    if words in recent:
        return True

    recent[words] = now
    return False


def trim_waiting(waiting, limit=None):
    """
    Drop the oldest NPC/player lines from the list `waiting` (oldest first)
    until at most `limit` remain.  Returns the lines that were dropped.
    """
    if limit is None:
        limit = MAX_LINES_WAITING

    def can_skip(raw_message):
        try:
            return raw_message[2] in ("npc", "player")
        except (TypeError, IndexError):
            return False

    extra = sum(1 for m in waiting if can_skip(m)) - limit
    skipped = []
    index = 0
    while extra > 0 and index < len(waiting):
        if can_skip(waiting[index]):
            skipped.append(waiting.pop(index))
            extra -= 1
        else:
            index += 1
    return skipped


# A fifth item on a queued line: play it only if it is already recorded,
# and only when nothing else is being said (combat lines, see
# cnv/lib/combat_lines.py).  Never sent to ElevenLabs.
RECORDED_ONLY = "recorded only"


def is_recorded_only(raw_message):
    try:
        return len(raw_message) > 4 and raw_message[4] == RECORDED_ONLY
    except TypeError:
        return False


# A ding before each combat line, so they can be told from chat.
COMBAT_DING = False


def combat_ding():
    import math, struct, wave, winsound
    path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "cache", "combat_ding.wav"))
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rate, count = 44100, int(44100 * 0.25)
        frames = [
            int(8000 * math.exp(-i / (rate * 0.06)) * min(1.0, i / 60)
                * math.sin(2 * math.pi * 1568 * i / rate))
            for i in range(count)
        ]
        with wave.open(path, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            out.writeframes(struct.pack("<%dh" % count, *frames))
    try:
        winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        time.sleep(0.2)
    except Exception as err:
        log.debug('No ding: %s', err)


# How often the game's log is checked for new lines, and the speech queue
# for new lines to say, in seconds.  Both are cheap checks.
LOG_CHECK_SECONDS = 0.05


class TightTTS(threading.Thread):
    def __init__(self, speaking_queue, event_queue):
        threading.Thread.__init__(self)
        self.speaking_queue = speaking_queue
        self.event_queue = event_queue
        self.daemon = True
        self.all_npcs = {}
        self.tk_ready = threading.Event()

        # so we can do this much once.
         
        for category_str in ["npc", "player", "system"]:
            for dir in [
                settings.clip_library_dir(),         
                os.path.join(settings.clip_library_dir(), category_str),
            ]:
                try:
                    os.mkdir(dir)
                except OSError:
                    # the directory already exists.  This is not a problem.
                    pass
        self.start()
        # the log reader starts after this: let this thread claim Tk first
        self.tk_ready.wait(10)


    def get_channel(self, name: str, category: str) -> pygame.mixer.Channel:
        if category == "system":
            channel_index = 0
        elif ONE_VOICE_AT_A_TIME:
            # everyone who isn't the system shares a channel, so nobody
            # talks over anybody else.
            channel_index = 1
        else:
            # okay.. with apologies for the level of fancy here. we
            # don't want characters to be able to talk over
            # themselves, because that is stupid.
            
            # But.. we are also limited to a small number of
            # channels relative to the number of characters.  We
            # can't give _every_ character a unique channel.  Lets
            # try spreading them out randomly across the channels
            # that we have.

            # lets hash our npc names into channels, for the armchair
            # enthusiasts out there:
            
            # we have (lets say) 8 audio channels. 
            # we have (again), lets say 80 characters.  
        
            # We never want a character to talk over themselves, it's
            # just too blatently stupid.  Having some, even most
            # characters able to talk over each other is fine.  Having a
            # few characters that never talk over each other is a little
            # weird, but not all that weird.  Acceptable weird.

            # This takes the characters unique name string, and converts
            # it into a reasonably small number (4 hex characters long,
            # 0-65535 ) this particular name will always give this
            # particular number there are many other names that just
            # might also give this number.  It doesn't matter as long as
            # it's reasonably unlikely.
            
            # Because the next thing we do is use a modulus to map any
            # of the possible 0-65535 possible values for the name
            # evenly across a list of buckets, one per audio channel.

            # we could cache the name->integer call easily, that trades a cache lookup for a sha encoding.

            # we're reserving channel 0 for the system, hence the -1 here.

            # the modulus left us with buckets (0..max channel - 1), but we want 
            # channels (1..max_channel), hence 1 + 
            if name:
                channel_index = 1 + int(hashlib.sha256(name.encode()).hexdigest()[:3], 16) % (len(self.channels) - 1)
            else:
                log.error('Invalid channel: name: %s  category: %s', name, category)
                return random.choice(self.channels)

        return self.channels[channel_index]


    # when the line now being spoken may be talked over (see LINE_OVERLAP)
    overlap_from = 0.0

    def play_overlapping(self, wav_fn, volume):
        """
        Start this line once enough of the one before it has been heard,
        on whichever of the two speech channels is free.
        """
        pair = (self.channels[1], self.channels[2])
        while time.time() < self.overlap_from or all(c.get_busy() for c in pair):
            ui_thread.pump()
            pygame.time.wait(50)  # milliseconds
        channel = pair[0] if not pair[0].get_busy() else pair[1]
        sound = pygame.mixer.Sound(file=wav_fn)
        sound.set_volume(max(0.0, min(1.0, volume * settings.get_volume(settings.MASTER_VOLUME_KEY))))
        channel.play(sound)
        self.overlap_from = time.time() + sound.get_length() * (1.0 - LINE_OVERLAP)

    def play(self, channel, wav_fn, volume=None):
        if volume is None:
            volume = self.line_volume
        if ONE_VOICE_AT_A_TIME and LINE_OVERLAP > 0 and channel is self.channels[1]:
            return self.play_overlapping(wav_fn, volume)

        # is there an audio already queued?
        if channel.get_queue():
            # we have to wait until a spot is available or we're going to drop audio.
            
            # I really don't like polling interfaces like this.  pygame has ways to 
            # do this in an async or callback style.
            while channel.get_queue():
                log.debug(f'[TightTTS.play()] Waiting for channel {channel} queue availability...')
                ui_thread.pump()
                pygame.time.wait(250)  # milliseconds
        
        # play this file on this channel, but if you're already
        # playing something let it finish.  No need to be rude.
        log.debug('[TightTTS.play()] invoking %s.queue(Sound(%s))', channel, wav_fn)
        sound = pygame.mixer.Sound(file=wav_fn)
        if volume is None:
            volume = self.line_volume
        # some lines are quieter than the rest (zone-wide chat, say); all
        # follow the Master Volume slider
        sound.set_volume(max(0.0, min(1.0, volume * settings.get_volume(settings.MASTER_VOLUME_KEY))))
        channel.queue(sound)
        log.debug('[TightTTS.play()] Play Complete')


    # how loud the line being spoken is; 1.0 is normal
    line_volume = 1.0

    def run(self):
        log.info('[TightTTS] !! TightTTS is RUNNING !!')
        # this thread owns Tk in the speech process (cnv/lib/ui_thread.py);
        # claimed before the log reader can touch it
        try:
            ui_thread.own()
        finally:
            self.tk_ready.set()
        
        pygame.mixer.init()
        pygame.mixer.set_num_channels(8 + SFX_CHANNELS)
        # death calls play on channels of their own, over everything else
        self.sfx_channels = [pygame.mixer.Channel(8 + i) for i in range(SFX_CHANNELS)]
        # death calls being recorded: (future, job)
        self.sfx_pending = []
        # death calls to set up again: (when, message with a try count)
        self.sfx_retry = []

        self.channels = [
            pygame.mixer.Channel(0),
            pygame.mixer.Channel(1),
            pygame.mixer.Channel(2),
            pygame.mixer.Channel(3),
            pygame.mixer.Channel(4),
            pygame.mixer.Channel(5),
            pygame.mixer.Channel(6),
            pygame.mixer.Channel(7),
        ]

        pythoncom.CoInitialize()
        self.db_busy_logged = None
        # lines we have taken off speaking_queue but not started on, oldest first
        waiting = []
        # lines being got ready (found on disk, or being recorded on another
        # thread), oldest first.  They are spoken in this order.
        ahead = []
        recorders = ThreadPoolExecutor(max_workers=RECORD_AHEAD, thread_name_prefix="record")
        # what comes in is sorted here: death calls are played at once (on a
        # thread of their own, so a line being said doesn't hold them up),
        # everything else goes to self.lines for this loop
        self.lines = queue.Queue()
        threading.Thread(target=self.sort_incoming, args=(recorders,), daemon=True,
                         name="sfx").start()
        # words of recently spoken lines -> when, for REPEAT_WINDOW_SECONDS
        recent = {}
        
        while True:
            log.debug('[TightTTS] Top of True')
            while self.lines.empty() and not waiting and not ahead:
                ui_thread.pump()
                time.sleep(min(LOG_CHECK_SECONDS, 0.05))
            ui_thread.pump()

            while not self.lines.empty():
                incoming = self.lines.get()
                if is_recorded_only(incoming) and (
                    waiting or ahead or any(c.get_busy() for c in self.channels[1:3])
                ):
                    # a combat line is a filler: never in the way of a real one
                    log.info('[TightTTS] Something else is being said, dropping combat line %s', incoming)
                    continue
                if is_repeat(recent, incoming):
                    log.info('[TightTTS] Said a moment ago, skipping: %s', incoming)
                else:
                    waiting.append(incoming)

            if ONE_VOICE_AT_A_TIME:
                for skipped in trim_waiting(waiting):
                    log.info('[TightTTS] Too many lines waiting, skipping: %s', skipped)

            # another program is writing to the database: start nothing new
            # (getting a line ready writes to it) until it is done
            busy = db_lock.held() if waiting else None
            if busy != self.db_busy_logged:
                if busy:
                    log.info('[TightTTS] Waiting: %s is writing to the database', busy)
                else:
                    log.info('[TightTTS] The database is free again')
                self.db_busy_logged = busy
            if busy:
                ui_thread.pump()
                time.sleep(0.5)

            # start on the next lines while the ones before them are
            # recorded and spoken
            while waiting and not busy and len(ahead) < RECORD_AHEAD:
                try:
                    job = self.get_ready(waiting.pop(0), recorders)
                except Exception as err:
                    log.error('[TightTTS] Could not get a line ready: %s', err)
                    job = None
                if job:
                    ahead.append(job)

            if not ahead:
                continue

            job = ahead[0]
            if job['recording'] is not None and not job['recording'].done():
                ui_thread.pump()
                time.sleep(0.05)
                continue

            ahead.pop(0)
            try:
                self.speak(job)
            except Exception as err:
                log.error('[TightTTS] Could not speak %s: %s', job, err)

    def find_clip(self, job):
        """The recording of this line, if there is one."""
        for rank in ['primary', 'secondary']:
            cachefile = settings.get_cachefile(job['name'], job['message'], job['category'], rank)
            wav_fn = str(cachefile + ".wav")
            if os.path.exists(wav_fn):
                return wav_fn
            if os.path.exists(cachefile + ".mp3"):
                # an older recording kept as an mp3: make the wav from it
                with AudioFile(cachefile + ".mp3", mode="r") as input:
                    with AudioFile(
                        wav_fn,
                        mode="w",
                        samplerate=input.samplerate,
                        num_channels=input.num_channels,
                    ) as output:
                        while input.tell() < input.frames:
                            output.write(input.read(1024))
                return wav_fn
        return None

    def sort_incoming(self, recorders):
        while True:
            try:
                # the speaking queue is a multiprocessing SimpleQueue: no
                # timeout on get(), so look before taking
                if self.speaking_queue.empty():
                    incoming = None
                    time.sleep(0.05)
                else:
                    incoming = self.speaking_queue.get()
            except Exception as err:
                log.warning('[TightTTS] Could not read the speaking queue: %s', err)
                time.sleep(0.5)
                continue
            try:
                if incoming is not None:
                    if self.is_sfx(incoming):
                        # a death call: heard at once, over whatever is being said
                        self.start_sfx(incoming, recorders)
                    else:
                        self.lines.put(incoming)
                self.play_recorded_sfx(recorders)
            except Exception as err:
                log.warning('[TightTTS] Could not handle %s: %s', incoming, err)

    @staticmethod
    def prepare_on_ui(name, category_str, message):
        """
        Set up the recording of a line (voice_builder.prepare) on the
        window's thread: it touches Tk (see cnv/lib/ui_thread.py).  Returns
        the function that records it, for any thread, or None.
        """
        def setup():
            with models.db() as session:
                character = models.Character.get(name, category_str, session)
                return voice_builder.prepare(character, message, session)
        return ui_thread.run(setup)

    @staticmethod
    def is_sfx(raw_message):
        try:
            return settings.is_death_call(raw_message[1])
        except (TypeError, IndexError):
            return False

    def start_sfx(self, raw_message, recorders):
        """Play a death call now, or record it on the side and play it when it's ready."""
        name, message, category_str = raw_message[:3]
        job = {'name': name, 'message': message, 'category': category_str}
        wav_fn = self.find_clip(job)
        if wav_fn:
            self.play_sfx(wav_fn, name)
            return
        if db_lock.held():
            log.info('[TightTTS] Database busy, skipping a new death call: %s', raw_message)
            return
        if any(other['name'] == name for _, other in self.sfx_pending) or any(
            other[0] == name for _, other in self.sfx_retry
        ) and len(raw_message) <= 4:
            # one first recording at a time for a name: four of them going
            # down together must not record four different calls
            return
        # set up here, the way get_ready() does for any line (making a new
        # character's voice settings can't be done from a recording thread);
        # only the recording itself goes to the other thread
        try:
            models.get_or_create_phrase_id(name, category_str, message)  # makes the character if new
            record = self.prepare_on_ui(name, category_str, message)
        except RuntimeError as err:
            # "main thread is not in main loop": the window was busy for a
            # moment.  Try again shortly rather than lose the call.
            tries = raw_message[4] if len(raw_message) > 4 else 0
            if tries < SFX_SETUP_TRIES:
                self.sfx_retry.append((time.monotonic() + 0.5, tuple(raw_message[:4]) + (tries + 1,)))
            else:
                log.warning('[TightTTS] Could not set up death call %s: %s', job, err)
            return
        except Exception as err:
            log.warning('[TightTTS] Could not set up death call %s: %s', job, err)
            return
        if record is None:
            log.info('[TightTTS] Death call for %s needs its engine in the foreground, skipping', name)
            return
        self.sfx_pending.append((recorders.submit(record), job))

    def play_recorded_sfx(self, recorders=None):
        """Death calls whose recording has finished: play them."""
        now = time.monotonic()
        for item in list(self.sfx_retry):
            when, raw_message = item
            if now >= when and recorders is not None:
                self.sfx_retry.remove(item)
                self.start_sfx(raw_message, recorders)
        for item in list(self.sfx_pending):
            future, job = item
            if not future.done():
                continue
            self.sfx_pending.remove(item)
            if future.exception() is not None:
                log.warning('[TightTTS] Could not record death call %s: %r', job, future.exception())
                continue
            wav_fn = self.find_clip(job)
            if wav_fn:
                self.play_sfx(wav_fn, job['name'])

    @staticmethod
    def mark_spoke(name, category_str):
        """Save that this character spoke just now."""
        try:
            with models.db() as session:
                character = models.Character.get(name, category_str, session)
                if character is not None:
                    models.update_character_last_spoke(character.id, session)
                    session.commit()
        except Exception as err:
            log.warning('[TightTTS] Could not save when %s spoke: %s', name, err)

    def play_sfx(self, wav_fn, name=None):
        """On a free effects channel, or the one that has played longest."""
        try:
            sound = pygame.mixer.Sound(file=wav_fn)
            # it is a death call: Master Volume x Death Call Volume (x the
            # robots' and some groups' own)
            volume = settings.get_volume(settings.MASTER_VOLUME_KEY) * settings.get_volume(
                settings.DEATH_CALL_VOLUME_KEY
            ) * settings.death_call_volume_factor(name)
            sound.set_volume(volume)
            channel = next((c for c in self.sfx_channels if not c.get_busy()), None)
            if channel is None:
                channel = self.sfx_channels[self.sfx_next % len(self.sfx_channels)]
                self.sfx_next += 1
            channel.play(sound)
            log.info('[TightTTS] Death call: %s', wav_fn)
            if name:
                self.mark_spoke(name, "npc")
        except Exception as err:
            log.warning('[TightTTS] Could not play death call %s: %s', wav_fn, err)

    sfx_next = 0

    def get_ready(self, raw_message, recorders):
        """
        Take a line off the queue and start on it: if there is no recording
        of it yet and its engine allows, start recording it on another
        thread.  Returns the job for speak(), or None for a line that can't
        be used.
        """
        log.debug('[TightTTS] TTS Message received: %s', raw_message)
        try:
            name, message, category_str = raw_message[:3]
            # an optional fourth item: how loud, where 1.0 is normal
            volume = float(raw_message[3]) if len(raw_message) > 3 else 1.0
        except (ValueError, TypeError):
            log.warning("[TightTTS] Unexpected queue message: %s", raw_message)
            return None

        if category_str not in ["npc", "player", "system"]:
            log.error("[TightTTS] invalid category: %s", category_str)
            return None

        if is_recorded_only(raw_message):
            job = {
                'name': name, 'message': message, 'category': category_str,
                'volume': volume, 'recording': None, 'arrived': time.monotonic(),
                'combat': True,
            }
            if self.find_clip(job) is None:
                log.info('[TightTTS] Combat line not recorded, not saying it: %s', raw_message)
                return None
            log.info('[TightTTS] Combat line: %s: %s', name, message)
            return job

        phrase_id = models.get_or_create_phrase_id(name, category_str, message)
        message, is_translated = models.get_translated(phrase_id)

        if name is None:
            log.info(f"[TightTTS] Speaking thread received {category_str} {name}:{message}")

        job = {
            'name': name, 'message': message, 'category': category_str,
            'volume': volume, 'recording': None,
            # to see in the log how long a line took to be heard
            'arrived': time.monotonic(),
        }
        if self.find_clip(job) is None:
            try:
                record = self.prepare_on_ui(name, category_str, message)
                if record is not None:
                    job['recording'] = recorders.submit(record)
            except Exception as err:
                # speak() will make it the ordinary way
                log.warning('[TightTTS] Could not start recording "%s": %s', message, err)
        return job

    def speak(self, job):
        """Play this line, recording it first if that hasn't been done."""
        name, message, category_str = job['name'], job['message'], job['category']
        self.line_volume = job['volume']
        channel = self.get_channel(name=name, category=category_str)

        recording = job['recording']
        if recording is not None and recording.exception() is not None:
            log.warning(
                '[TightTTS] Recording "%s" on the side failed (%r), making it again here',
                message, recording.exception()
            )

        wav_fn = self.find_clip(job)
        # every line, new or heard before: the lists on the Character tab go
        # by this time
        self.mark_spoke(name, category_str)
        if wav_fn is None or recording is not None:
            if wav_fn is None:
                # set up on the window's thread, recorded here
                try:
                    record = self.prepare_on_ui(name, category_str, message)
                except Exception as err:
                    log.warning('[TightTTS] Could not set up "%s": %s', message, err)
                    record = None
                if record is not None:
                    try:
                        record()
                        job['made_here'] = True
                    except Exception as err:
                        log.warning('[TightTTS] Recording "%s" failed: %s', message, err)
                if self.find_clip(job) is None:
                    # the old way, with the second engine if the first one
                    # fails; on the window's thread, as it touches Tk
                    def make():
                        with models.db() as session:
                            character = models.Character.get(name, category_str, session)
                            voice_builder.create(character, message, session)
                    ui_thread.run(make, timeout=120)
                    job['made_here'] = True
            wav_fn = self.find_clip(job)

        if wav_fn:
            if job.get('combat') and COMBAT_DING:
                # for now: a ding says the next line is a combat line, not chat
                combat_ding()
            self.play(channel=channel, wav_fn=wav_fn)
            log.info(
                '[TightTTS] %s: %.1f s from the log to the speaker (%s)',
                name, time.monotonic() - job.get('arrived', time.monotonic()),
                'new recording' if recording is not None or job.get('made_here') else 'recorded before',
            )
        else:
            log.warning('[TightTTS] No audio could be made for %s: %s', name, message)


def plainstring(dialog):
    """
    Clean up any color codes and give us just the basic text string
    """
    dialog = re.sub(r"<scale [#a-zA-Z0-9]+>", "", dialog).strip()
    dialog = re.sub(r"<color [#a-zA-Z0-9]+>", "", dialog).strip()
    dialog = re.sub(r"<bgcolor [#a-zA-Z0-9]+>", "", dialog).strip()
    dialog = re.sub(r"<bordercolor [#a-zA-Z0-9]+>", "", dialog).strip()
    return dialog


def luminance(rgb_hexstring):
    """
    Returns a value between 0 (black) and 255 (pure white)
    """
    red, green, blue = webcolors.hex_to_rgb(rgb_hexstring)
    return (.299 * red) + (.587 * green) + (.114 * blue)


def adjust_brightness(rgb_hexstring, change=0.1):
    """
    Convert to HSL, increase luminance, convert back to RGB.
    """
    log.debug('Adjusting brightness of %s by %s', rgb_hexstring, change)
    # we want 0-1 floats for each color
    red, green, blue = [x / 255.0 for x in webcolors.hex_to_rgb(rgb_hexstring)]
    hue, luminosity, saturation = colorsys.rgb_to_hls(red, green, blue)
    
    log.debug('Luminosity before: %s', luminosity)
    
    luminosity += change
    luminosity = min(1.0, luminosity)
    luminosity = max(0.0, luminosity)
    
    log.debug('Luminosity after: %s', luminosity)

    # and back to 0-255 values 
    red, green, blue = [int(x * 255) for x in colorsys.hls_to_rgb(hue, luminosity, saturation)]
    log.debug('As 0-255 tuple: (%s, %s, %s)', red, green, blue)

    # and back to a hex string
    hexstr = webcolors.rgb_to_hex((red, green, blue))
    log.debug('Adjustment complete.  New color: %s', hexstr)
    return hexstr


def darken(rgb_hexstring, value=0.1):
    """
    Return the same color but a little darker
    """
    return adjust_brightness(rgb_hexstring, change=-1 * value)


def lighten(rgb_hexstring, value=0.1):
    """
    Return the same color but a little brighter
    """
    return adjust_brightness(rgb_hexstring, change=value)


def color_contrast(fg_luminance, bg_luminance):
    fg_luminance /= 255
    bg_luminance /= 255

    contrast = (
        max((fg_luminance, bg_luminance)) + 0.05
    ) / (
        min((fg_luminance, bg_luminance)) + 0.05
    )    
    return contrast


def expand_contrast(fgcolor, bgcolor, threshold=10):
    fg_luminance = luminance(fgcolor)
    bg_luminance = luminance(bgcolor)
    
    contrast = color_contrast(fg_luminance, bg_luminance)

    while contrast < threshold:   
        # light on dark or dark on light?
        if fg_luminance > bg_luminance:
            # light on dark, pull them further apart
            bgcolor = darken(bgcolor)
            fgcolor = lighten(fgcolor)
        else:
            # dark on light, pull them further apart
            bgcolor = lighten(bgcolor)
            fgcolor = darken(fgcolor)

        fg_luminance = luminance(fgcolor)
        bg_luminance = luminance(bgcolor)

        contrast = color_contrast(fg_luminance, bg_luminance)

    return fgcolor, bgcolor, contrast


def colorstring(dialog):
    """
    dialog might be something like:

    Mr. Delaine: <color #38a7ff><bgcolor #010101>wanted to make sure they stacked before getting it
    Albiorix Albici: <color #010101>It's not, but who knows.
    Lightslinger: <color #0101fb><bgcolor #ffff01>modified enough and it's not a worry
    """
    if dialog is None:
        return ""

    # Impulse: <color #40ff01><bgcolor #010101>speed tinpex lfm, pst 2/8
    for tag, color in [
        ['color', '#FFFFFF'], ['bgcolor', '#000000']
    ]:

        if f"<{tag}" in dialog:
            color_match = re.match(
                r"(?P<before>.*)<" + tag + r" (?P<color>#?[a-zA-F0-9]*)>(?P<after>.*)",
                dialog,
                re.IGNORECASE
            )

            if color_match is not None:
                color = color_match.group('color')
                if "#" not in color:
                    color_rgb = webcolors.name_to_rgb(color)
                    color = webcolors.rgb_to_hex(color_rgb)

                before = color_match.group('before')
                after = color_match.group('after')
                dialog = f"{before}{after}"
            else:
                # our regex failed, but it could be a named color
                color_match = re.match(
                    r"(?P<before>.*)<color (?P<color>[a-zA-Z]*)>(?P<after>.*)",
                    dialog,
                    re.IGNORECASE
                )
                if color_match is not None:
                    # potentially a named color
                    try:
                        color_rgb = webcolors.name_to_rgb(color_match.group('color'))
                        color = webcolors.rgb_to_hex(color_rgb)
                                       
                        before = color_match.group('before')
                        after = color_match.group('after')
                        dialog = f"{before}{after}"
                    except ValueError:
                        pass

        if tag == "color":
            fg_color = color
        elif tag == "bgcolor":
            bg_color = color

    # adjust to meet contrast requirements, so black on black turns into grey on black
    fg_color, bg_color, contrast = expand_contrast(fg_color, bg_color)

    # log.debug(f'fgcolor: {fg_color}  bgcolor: {bg_color}  contrast: {contrast}')
    dialog = f"[{fg_color} on {bg_color}]{dialog}[/]"

    return dialog

DARKEST_SOAK = 5  # for how many seconds after the first darkest night do we want to ignore subsequent messages?

class LogStream:
    """
    This is a streaming processor for the log file.  Its kind of sorely
    deficient in more than one way but seems to be at least barely adequate.
    """
    
    # if we don't get any new lines in this many seconds, double check to make
    # sure we're actually reading the most recent log file.  I think a float
    # would work here too.
    READ_TIMEOUT = 60
    previous_stopwatch = {}
    previous_darkest = 0

    replacements = None

    # what channels are we paying attention to, which self.parser function is
    # going to be called to properly extract the data from that log entry.
    # Each follows its switch on the Configuration tab.  Channels not listed
    # here (General, Looking For Group, Help...) are never spoken.
    channel_guide = {
        'SuperGroup': {
            'enabled': settings.get_toggle(settings.taggify('Speak SuperGroup'), 'on'),
            'toggle': ('Speak SuperGroup', 'on'),
            'name': "player",
            'parser': 'channel_chat_parser'
        },
        'League': {
            'enabled': settings.get_toggle(settings.taggify('Speak League'), 'on'),
            'toggle': ('Speak League', 'on'),
            'name': "player",
            'parser': 'channel_chat_parser'
        },
        'NPC': {
            'enabled': settings.get_toggle(settings.taggify('Speak NPC'), 'on'),
            'toggle': ('Speak NPC', 'on'),
            'name': "npc",
            'parser': 'channel_chat_parser'
        },
        'Team': {
            'enabled': settings.get_toggle(settings.taggify('Speak Team'), 'on'),
            'toggle': ('Speak Team', 'on'),
            'name': "player",
            'parser': 'channel_chat_parser'
        },
        'Tell': {
            'enabled': settings.get_toggle(settings.taggify('Speak Tell'), 'on'),
            'toggle': ('Speak Tell', 'on'),
            'name': "player",
            'parser': 'tell_chat_parser'
        },
        'Caption': {
            'enabled': settings.get_toggle(settings.taggify('Speak Captions'), 'on'),
            'toggle': ('Speak Captions', 'on'),
            'name': "npc",
            'parser': 'caption_parser'
        },
        'Local': {
            'enabled': settings.get_toggle(settings.taggify('Speak Local'), 'on'),
            'toggle': ('Speak Local', 'on'),
            'name': "player",
            'parser': 'channel_chat_parser'
        },
        # zone-wide chat from other players
        'Broadcast': {
            'enabled': settings.get_toggle(settings.taggify('Speak Broadcast'), 'on'),
            'toggle': ('Speak Broadcast', 'on'),
            'name': "player",
            'parser': 'channel_chat_parser'
        },
        # the police band: "Warning: Superadine raid in progress in Skyway City."
        'PPD': {
            'enabled': settings.get_toggle(settings.taggify('Speak Zone Events'), 'on'),
            'toggle': ('Speak Zone Events', 'on'),
            'name': "npc",
            'parser': 'zone_event_parser'
        },
        # Rikti invasions: "WARNING: Rikti ships have been detected heading
        # for Talos Island."
        'Vanguard': {
            'enabled': settings.get_toggle(settings.taggify('Speak Zone Events'), 'on'),
            'toggle': ('Speak Zone Events', 'on'),
            'name': "npc",
            'parser': 'zone_event_parser'
        }
    }

    # Zone events that arrive with no channel in front of them:
    #   Adamastor has appeared in Echo: Dark Astoria.
    #   <player> has unleashed a Winter Lord in Brickstown!
    #   The Seed of Hamidon is infesting First Ward!
    ZONE_EVENT_PATTERN = re.compile(
        r"^(.{1,60} has (appeared|unleashed an? .{1,40}) in .{1,40}"
        r"|.{1,60} is (infesting|invading) .{1,40})[.!]?$"
    )
    # "Alex has unleashed a Winter Lord in Steel Canyon!" is said as "Winter
    # Lord in Steel Canyon!": without the player's name one recording serves
    # every time that giant comes to that zone
    UNLEASHED = re.compile(r"^.{1,60} has unleashed an? (.{1,40} in .{1,40}[.!]?)$")

    @classmethod
    def zone_event_words(cls, line):
        found = cls.UNLEASHED.match(line)
        return found.group(1) if found else line

    def __init__(
        self,
        logdir: str,
        speaking_queue: queue.Queue,
        event_queue: queue.Queue,
        # badges: bool,
        # npc: bool,
        # team: bool,
    ):
        """
        find the most recent logfile in logdir note which file it is, open it,
        do a light scan to find the beginning of the current characters session.
        There is some character data there we need. Then we skip to the end and
        start tailing.
        """
        self.logdir = logdir
        self.hero = None
        self.previous_line = ""
        # enemies you fight now and then say a line they've said before
        self.combat_lines = CombatLines()
        # who is (as far as we know) currently speaking as CAPTION ?
        self.caption_speaker = None
        self.caption_color_to_speaker = {}

        # carry these along for I/O
        self.speaking_queue = speaking_queue
        self.event_queue = event_queue

        self.logfile = None
        self.first_tail = True
        log.debug(f'(init) Setting {self.logfile=}')

    def open_latest_log(self):
        all_files = glob.glob(os.path.join(self.logdir, "*.txt"))
        filename = max(all_files, key=os.path.getctime)
        
        log.info(f'(oll) Setting {self.logfile=} = {filename}')
        self.logfile = filename
        return os.path.join(self.logdir, filename)

    # Where reading the chat log got to, so a restart picks up what was said
    # while Sidekick was stopped.  Only after a stop this short: after a
    # longer one it starts at the end, as it always did.
    POSITION_FILE = "chatlog_position.json"
    RESUME_WITHIN_SECONDS = 180

    def resume_position(self, logfile):
        """Where to start reading logfile after a short stop, or None."""
        try:
            with open(self.POSITION_FILE, encoding="utf-8") as handle:
                saved = json.load(handle)
            if os.path.normcase(saved.get("file", "")) != os.path.normcase(logfile):
                return None
            if time.time() - float(saved.get("time", 0)) > self.RESUME_WITHIN_SECONDS:
                return None
            position = int(saved["position"])
            return position if 0 <= position <= os.path.getsize(logfile) else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def save_position(self, handle):
        """Note how far handle has been read: when it moves on, and every 10 s."""
        now = time.time()
        try:
            position = handle.tell()
            if (position == getattr(self, "_position_saved", None)
                    and now - getattr(self, "_position_saved_at", 0.0) < 10.0):
                return
            self._position_saved, self._position_saved_at = position, now
            scratch = self.POSITION_FILE + ".tmp"
            with open(scratch, "w", encoding="utf-8") as out:
                json.dump({"file": handle.name, "position": position, "time": now}, out)
            os.replace(scratch, self.POSITION_FILE)
        except (OSError, ValueError) as err:
            log.debug('Could not save the chat log position: %s', err)

    # how many log files before the newest are looked through for a login
    LOGIN_FILES_BACK = 2

    # Changing character doesn't always say "Welcome" in the log (not when chat
    # logging is turned on after it), but these lines name you too:
    #   [17:57:32] You have granted a free  GM respec to Alex.
    #       (at each login while the game hands out free respecs)
    #   HIT Alex! Your Hasten power is autohit.
    #   Alex HITS you! Hasten power was autohit.
    #       (a power used on yourself: both lines, one after the other)
    RESPEC_LOGIN = re.compile(r"^(?:\[[\d:]+\] )?You have granted a free\s+GM respec to (.+?)\.$")
    SELF_HIT_FIRST = re.compile(r"^HIT (.+)! Your (.+) power is autohit\.$")
    SELF_HIT_SECOND = re.compile(r"^(.+) HITS you! (.+) power was autohit\.$")

    @classmethod
    def character_named(cls, line_string, previous):
        """Your character's name, when this log line (after previous) gives it."""
        found = cls.RESPEC_LOGIN.match(line_string)
        if found:
            return found.group(1).strip()
        second = cls.SELF_HIT_SECOND.match(line_string)
        first = cls.SELF_HIT_FIRST.match(previous or "")
        if first and second and first.groups() == second.groups():
            return second.group(1).strip()
        return None

    def change_character(self, hero_name):
        """You are now playing hero_name: tell the window, if it's news."""
        if not hero_name or (self.hero and hero_name == self.hero.name):
            return
        log.info('Now playing %s', hero_name)
        self.hero = Hero(hero_name)
        self.event_queue.put(("SET_CHARACTER", self.hero.name))

    @staticmethod
    def last_login_in(filename):
        """
        The most recent login in this log file as (character name, is a
        hero), or None when there isn't one.
        """
        found = None
        previous = ""
        try:
            with open(filename, 'r', encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        datestr, timestr, line_string = line.split(None, 2)
                    except ValueError:
                        continue
                    line_string = re.sub(r"<[^>]*>", "", line_string).strip()
                    named = LogStream.character_named(line_string, previous)
                    previous = line_string
                    if named:
                        # hero or villain isn't said: as the last login was
                        found = (named, found[1] if found else True)
                        continue
                    lstring = line_string.split()
                    if not lstring:
                        continue
                    if lstring[0:5] == ["Welcome", "to", "City", "of", "Heroes,"]:
                        # Welcome to City of Heroes, <HERO NAME>!
                        found = (" ".join(lstring[5:]).strip("!"), True)
                    elif lstring[0:5] == ["Now", "entering", "the", "Rogue", "Isles,"]:
                        # 2024-04-17 17:10:27 Now entering the Rogue Isles, Kim Chee!
                        found = (" ".join(lstring[5:]).strip("!"), False)
        except OSError as err:
            log.warning('Could not read %s: %s', filename, err)
        return found if found and found[0] else None

    def find_character_login(self):
        """0
        Skim through and see if can find the beginning of the current characters
        login.
        """
        hero_name = None
        log.info('find_character_login()')
        # we want the most recent entries of specific strings. This might be
        # better done backwards
        # ,
        #    "r",
        #    encoding="utf-8",
        #)
        latest = self.open_latest_log()
        log.info('Searching for welcome message')
        # The game starts a new log file at midnight, and that file has no
        # login in it if you were already playing.  So when the newest file
        # doesn't say who you are, the ones before it are asked, newest first.
        earlier = sorted(
            (f for f in glob.glob(os.path.join(self.logdir, "*.txt")) if f != latest),
            key=os.path.getctime, reverse=True
        )
        for filename in [latest] + earlier[:self.LOGIN_FILES_BACK]:
            found = self.last_login_in(filename)
            if found:
                hero_name, self.is_hero = found
                if filename != latest:
                    log.info('Login found in an earlier log: %s', os.path.basename(filename))
                break

        log.debug("hero_name: %s", hero_name)
        if hero_name:
            self.hero = Hero(hero_name)
            
            if self.event_queue:
                self.event_queue.put(("SET_CHARACTER", self.hero.name))

            if not settings.REPLAY:
                send_log_lock()
                log.debug('log_lock attached')

        else:
            self.ssay("User name not detected")
            log.warning("Could NOT find hero name.. good luck.")

    def names_not_to_filter(self, dialog):
        """Player and character names in this line ("Alex Hellcat" isn't rude)."""
        names = []
        try:
            names = list(self.combat_lines.player_names())
        except Exception as err:
            log.debug('No player names to keep: %s', err)
        if self.hero and self.hero.name:
            names.append(self.hero.name)
        # a pet follows its owner: "Following <owner>."
        found = re.match(r"^Following (.+?)\.?$", dialog or "")
        if found:
            names.append(found.group(1))
        return sorted({n for n in names if n and n in dialog}, key=len, reverse=True)

    def profanity_filter(self, dialog):
        if settings.get_toggle(settings.taggify("Filter Profanity"), "on"):
            log.debug(f'Applying profanity filter to {dialog}')
            kept = {}
            for i, name in enumerate(self.names_not_to_filter(dialog)):
                mark = f"QQNAME{i}QQ"
                kept[mark] = name
                dialog = dialog.replace(name, mark)
            # a word is always replaced by the same stand-in, so the line is
            # the same each time and its recording is used again, not paid
            # for again
            words = re.findall(r"[\w'-]+", dialog)
            censored = profanity.censor(dialog, "*")
            pick = random.Random(" ".join(
                w for w in words if profanity.contains_profanity(w)
            ).lower())
            dialog = censored
            while "****" in dialog:
                log.info('** Profanity detected **')
                # lets make this a little more fun
                dialog = dialog.replace("****", pick.choice([
                    "barnacles",
                    "blazes",
                    "butt",
                    "cheese and rice",
                    "crud",
                    "darn",
                    "fiddlesticks",
                    "forking",
                    "fudge",
                    "gosh darn it",
                    "great googly moogly",
                    "heck",
                    "holy guacamole",
                    "jeepers creepers",
                    "jiminy cricket",
                    "jumpin' jehosaphat",
                    "mother trucker",
                    "schucks",
                    "shoot",
                    "shut the front door",
                    "snickerdoodles",
                    "son of a biscuit",
                    "sugar honey iced tea",
                    "what the fluff",
                    "witch",
                ]), 1)
            for mark, name in kept.items():
                dialog = dialog.replace(mark, name)
        return dialog

    def gamerspeak_expansion(self, dialog):
        """
        Expand common gamerspeak abbreviations into full words for TTS clarity
        """
        if settings.get_toggle(settings.taggify("Gamerspeak Expansion"), "on"):
            if self.replacements is None:
                if os.path.exists("gamerspeak.json"):
                    log.info('Loading gamerspeak.json replacements')
                    with open("gamerspeak.json", "r", encoding="utf-8") as f:
                        self.replacements = json.load(f)
                else:
                    self.replacements = {
                        # Generic Gamer-slang
                        "afk": "away from keyboard",
                        "bio": "biological",
                        "brb": "be right back",
                        "cg": "Congratulations",
                        "gg": "good game",
                        "gj": "good job",
                        "glhf": "good luck have fun",
                        "idk": "I don't know",
                        "imo": "in my opinion",
                        "irl": "in real life",
                        "jk": "just kidding",
                        "np": "no problem",
                        "omg": "oh my god",
                        "omw": "on my way",
                        "plz": "please",
                        "tc": "take care",
                        "thx": "thanks",
                        "ty": "thank you",
                        "wtf": "what the heck",

                        # More City of Heroes specific            
                        "ae": "Architect Entertainment",
                        "att": "Assemble the team",
                        "av": "Archvillain",
                        "gm": "Giant Monster",
                        "lfg": "looking for group",
                        "lfm": "looking for more",
                        "lft": "looking for team",
                        "ouro": "Ouroboros",
                        "pst": "Please send tell",
                        "tt": "Team Teleport",
                    }

                    with open("gamerspeak.json", "w", encoding="utf-8") as f:
                        json.dump(self.replacements, f, indent=4)

                # team-advert shorthand; an entry in gamerspeak.json wins
                self.replacements = dict(
                    settings.CHAT_EXPANSIONS,
                    **{key.lower(): value for key, value in self.replacements.items()}
                )

            dialog = settings.expand_chat_patterns(dialog)
            pattern = re.compile(r'\b(' + '|'.join(self.replacements.keys()) + r')\b', re.IGNORECASE)

            def expand(match):
                word = match.group(0)
                if word.lower() in settings.CHAT_EXPANSIONS_CAPITALS_ONLY and word != word.upper():
                    return word
                log.info(f'Gamerspeak detected: {word}')
                return self.replacements[word.lower()]

            dialog = pattern.sub(expand, dialog)

        return dialog

    def channel_chat_parser(self, lstring):
        speaker, dialog = " ".join(lstring[1:]).split(":", maxsplit=1)
        dialog = plainstring(dialog)
        # TODO:  these should only be applied to player speech, it is wasted CPU on NPCs.
        dialog = self.gamerspeak_expansion(dialog)
        dialog = self.profanity_filter(dialog)
        return speaker, dialog

    def zone_event_parser(self, lstring):
        """A zone event from the police band; there is no speaker in the line."""
        return settings.ZONE_EVENT_SPEAKER, plainstring(" ".join(lstring[1:]))

    def tell_chat_parser(self, lstring):
        """
        Who is talking, what are they saying?
        """
        # why is there an extra colon for Tell?  IDK.        
        if lstring[1][:3] == "-->":
            # note: target names with spaces are not parsed
            # ["[Tell]", "-->Toxic", "Timber:", "pls"]
            # this is a reply to a tell, or an outbound tell.

            # these are self-tells so we have to catch both of them, but we only
            # need to process one of them.  For no particular reason
            # we're going to use the --> inbound message.

            # [Tell] :Ghlorius: [SIDEKICK] name="Ghlorius" 
            # [Tell] -->Ghlorius: [SIDEKICK] name="Ghlorius"
            dialog = (
                " ".join(lstring[1:]).split(":", maxsplit=1)[-1].strip()
            )
            dialog_list = dialog.split()
            if dialog_list and dialog_list[0] == "[SIDEKICK]":
                log.info('Parsing SIDEKICK')
                # player attribute self-reporting
                # key=value;key2=value2
                _, all_keyvals = dialog.split(None, maxsplit=1)

                for keyvalue in all_keyvals.split(';'):
                    try:
                        key, value = keyvalue.strip().split('=')
                    except ValueError:
                        log.warning(f'Invalid SIDEKICK: {dialog}')
                        return "__self__", None    

                    settings.set_config_key(
                        key, 
                        value.strip('"'),
                        cf='state.json'
                    )

                # don't try and speak it.
                return "__self__", None

            speaker = "__self__"
        else:
            # ["[Tell]", ":Dressy Bessie:", "I", "can", "bump", "you"]
            # ["[Tell]", ":StoneRipper:", "it:s", "underneath"]
            speaker = None
            dialog = None
            try:
                # ["", "Dressy Bessie", "I can bump you"]
                # ['', 'StoneRipper', ' it:s underneath']
                full_string = " ".join(lstring[1:])

                if ':' in full_string:
                    _, speaker, dialog = full_string.split(
                        ":", maxsplit=2
                    )
                    # ignore SIDEKICK self-tells 
                    try:
                        if dialog.split()[0] == "[SIDEKICK]":
                            return "__self__", None
                    except IndexError:
                        pass

            except ValueError:
                # 2024-07-27 17:17:07 [Tell] You are banned from talking for 2 minutes, 0 seconds.
                # logging at info so I can maybe catch it in the future.
                log.info(f'1 ADD DOC: {lstring=}')
                speaker, dialog = " ".join(lstring[1:]).split(":", maxsplit=1)
        
        dialog = plainstring(dialog)
        dialog = self.profanity_filter(dialog)

        return speaker, dialog

    def caption_parser(self, lstring):
        """
        Caption messages are a liitle.. fun.  Usually the first message from a
        given speaker identifies the speaker by name but subsequent messages do
        not.  They do consistently use the same background color for each
        speaker.  So we notice when a named speaker introduces themselves then
        we associate that bgcolor with that speaker so we can use the same
        voice.

        A good test for this is the back and forth dialog between Dana and
        Matthew.

        The key data here are the strings in CAPTION_SPEAKER_INDICATORS linking
        introduction messages to speakers.  It will need to be significantly
        expanded to cover more 'caption' speakers.
        """
        # [Caption] <scalxe 2.75><color red><bgcolor White>My Shadow Simulacrum will destroy Task Force White Sands!
        # [Caption] <scale 1.75><color white><bgcolor DarkGreen>Positron here. I'm monitoring your current progress in the sewers. 
        log.debug(f'CAPTION: {lstring}')
        dialog = plainstring(" ".join(lstring[1:]))
        dialog = dialog.replace('*', '')  # the stupid TTS engine say "asterisk" and it is tediously dumb.

        # make an effort to identify the speaker
        # Positron here. I'm monitoring your current progress in the sewers.
        tags = {keyvalue.split()[0]: keyvalue.split()[1] for keyvalue in re.findall(
            r'<([^<>]*)>',
            " ".join(lstring)
        )}

        color = tags.get('bgcolor')
        if color:
            speaker_name = self.caption_color_to_speaker.get(color)
            if speaker_name is None:
                log.info(f'Color {color} has no associated speaker')
            else:
                self.caption_speaker = speaker_name

        for indicator, speaker in CAPTION_SPEAKER_INDICATORS:
            if indicator in dialog:
                log.info(f'Caption speaker identified: {speaker}')
                self.caption_speaker = speaker
                if color:
                    #INFO     cnv.chatlog.npc_chatter: Caption speaker identified: Positron                                                                             npc_chatter.py:401
                    #INFO     cnv.chatlog.npc_chatter: Assigning speaker Positron to color DarkGreen                      
                    log.info(f'Assigning speaker {speaker} to color {color}')
                    self.caption_color_to_speaker[color] = speaker
            #else:
            #    log.info(f'{indicator} is not in {dialog}')
        
        return self.caption_speaker, dialog

    # what pets say to a pet command: a bind that gives the command over and
    # over has every pet answer every time
    PET_REPLY = re.compile(
        r"^(?:Following .+|Entering \w+ mode|Attacking.*|Going to .+|Staying.*|Defending .+"
        r"|Executing attack order.*|Attack order received|By your command)[.!]?$", re.I
    )
    PET_REPLY_REST_SECONDS = 30
    # an NPC nobody knows takes the group of known villains speaking within
    # this many seconds of them (a fight's first lines come before its
    # combat lines)
    SPEAKERS_WINDOW_SECONDS = 15

    def pet_reply_is_repeat(self, speaker, dialog):
        """
        A pet's answer to a command isn't spoken again until no pet has given
        it for PET_REPLY_REST_SECONDS: one pet answers each command, and a
        bind giving the same command over and over is heard every 30 s at most.
        """
        line = (dialog or "").strip()
        if not self.PET_REPLY.match(line):
            return False
        if not hasattr(self, "pet_said"):
            self.pet_said = {}
        now = time.time()
        if now - self.pet_said.get(line.lower(), -self.PET_REPLY_REST_SECONDS) < self.PET_REPLY_REST_SECONDS:
            return True
        self.pet_said[line.lower()] = now
        return False

    def in_this_fight(self, name):
        """A name several groups share ("Guardian") as the one met: "Guardian (Rikti)"."""
        try:
            if name in settings.SAME_NAME_NPCS:
                return self.combat_lines.same_name(name)
        except Exception as err:
            log.warning('Could not place %s in this fight: %s', name, err)
        return name

    def learn_villain_group(self, speaker, dialog="", enemy=False):
        """
        An NPC the game data has no group for (or only a placeholder rank's)
        takes the group being fought around them.  A defeated enemy is a
        villain whatever they said; a speaker only when they sound like one.
        A placeholder rank ("Lieutenant") follows each fight, a named villain
        keeps the first group found.
        """
        """
        An NPC the game data doesn't know, speaking while you fight one group
        (a mission boss among Circle of Thorns): give them that group, so they
        get its accent and the enemy delivery.  Set once; the Accent and Enemy
        columns of npc_voice_genders.csv still win.
        """
        try:
            if settings.group_is_known(speaker):
                return
            data = settings.get_npc_data(speaker)
            placeholder = data is not None and (
                settings.is_placeholder_group(data.get("group_name"))
                or speaker in settings.learned_groups() and settings._game_npc_data(speaker) is not None
            )
            if data is not None and not placeholder:
                return
            if not enemy and not settings.sounds_like_villain(speaker, dialog):
                return
            group = self.combat_lines.current_group() or self.speakers_group()
            if not group:
                # the first lines of a fight come before its combat lines:
                # the known villains speaking with them may still place them
                now = time.time()
                self.unplaced_speakers = [
                    (t, s, d, e) for t, s, d, e in getattr(self, "unplaced_speakers", [])
                    if now - t <= self.SPEAKERS_WINDOW_SECONDS and s != speaker
                ] + [(now, speaker, dialog, enemy)]
                return
            if data is not None and data.get("group_name") == group:
                return
            settings.learn_group(speaker, group)
            log.info('%s speaks while you fight %s: giving them that group', speaker, group)
        except Exception as err:
            log.warning('Could not learn a group for %s: %s', speaker, err)

    def note_known_speaker(self, speaker):
        """
        A villain the game data places speaking: their group, for
        speakers_group(), and a second look at anyone just before them who
        couldn't be placed.
        """
        try:
            if not settings.group_is_known(speaker):
                return
            group = (settings.get_npc_data(speaker) or {}).get("group_name")
            if not group or group.startswith("(") or settings.FRIENDLY_GROUP_PATTERN.search(group):
                return
            now = time.time()
            self.known_speakers = [
                (t, g) for t, g in getattr(self, "known_speakers", [])
                if now - t <= self.SPEAKERS_WINDOW_SECONDS
            ] + [(now, group)]
            waiting, self.unplaced_speakers = getattr(self, "unplaced_speakers", []), []
            for t, other, dialog, enemy in waiting:
                if now - t <= self.SPEAKERS_WINDOW_SECONDS:
                    self.learn_villain_group(other, dialog, enemy)
        except Exception as err:
            log.warning('Could not note the group of %s: %s', speaker, err)

    def speakers_group(self):
        """The group of the known villains who spoke in the last few seconds, or None."""
        now = time.time()
        recent = [g for t, g in getattr(self, "known_speakers", []) if now - t <= self.SPEAKERS_WINDOW_SECONDS]
        if not recent:
            return None
        group = max(set(recent), key=recent.count)
        return group if recent.count(group) / float(len(recent)) >= 0.6 else None

    def paired_speaker(self, speaker, dialog=None):
        """
        "Dancer" twice in the same second is two dancers: the second line is
        the man's answer, filed as "Male Dancer" (settings.PAIRED_NPCS).
        Each side then has a few voices; the words pick one.
        """
        answer = settings.PAIRED_NPCS.get(speaker)
        if not answer:
            return speaker
        now = getattr(self, "line_time", None)
        first = getattr(self, "pair_opened", {})
        self.pair_opened = first
        if now and first.get(speaker) == now:
            del first[speaker]
            return settings.paired_variant(answer, dialog)
        first[speaker] = now
        return settings.paired_variant(speaker, dialog)

    def channel_messager(self, lstring, line_string: str):
        """
        All we know is that line_string starts with a [
        """
        # channel message
        dialog = line_string.strip()
        if ']' in dialog:
            close_bracket_index = dialog.find(']')
            channel = dialog[1: close_bracket_index]
            dialog = dialog[close_bracket_index + 1:].strip()
        else:
            log.error('Malformed channel message: %s', line_string)
            return       
        
        guide = self.channel_guide.get(channel, None)
        enabled = bool(guide) and guide['enabled']
        if guide and 'toggle' in guide:
            # a switch on the main window: read it each time, so it takes
            # effect at once
            enabled = settings.get_toggle(settings.taggify(guide['toggle'][0]), guide['toggle'][1])
        if guide and not enabled:
            return
        if guide and enabled:
            # log.info('Applying channel guide %s', guide)
            # channel messages are _from_ someone, the parsers extract that.
            parser = getattr(self, guide['parser'])
            said = dialog
            try:
                speaker, dialog = parser(lstring)
            except ValueError:
                # A channel line that nobody said, with no "name:" in it:
                #   [SuperGroup] <supergroup name> Message of the Day --
                # It used to end the log reader, and with it all speech.
                log.info('No speaker in this %s line, not speaking it', channel)
                return
            if channel == 'NPC' and ':' in said:
                # the name as the game wrote it: lstring has lost its full
                # stops, and "Sgt Major" isn't the "Sgt. Major" of the game
                # data (no group, so no accent)
                speaker = said.split(':', 1)[0].strip() or speaker
                speaker = self.in_this_fight(speaker)
                speaker = self.paired_speaker(speaker, dialog)
                if dialog and re.match(r"^Following .+?\.?$", dialog.strip()):
                    # a pet following its owner says "Following you.": one
                    # recording a pet, whichever character it follows
                    dialog = "Following you."
                elif dialog and re.match(r"^Attacking .+?[.!]?$", dialog.strip()):
                    # and not who it's attacking: one recording, not one an enemy
                    dialog = "Attacking."
                elif dialog and re.match(r"^Executing attack order on .+?[.!]?$", dialog.strip()):
                    dialog = "Executing attack order."
            if dialog:
                dialog = self.gamerspeak_expansion(dialog)
            if dialog and guide['name'] == 'player' and settings.get_toggle(
                settings.taggify("Fix Chat Typos"), "on"
            ):
                fixed = settings.fix_chat_typos(dialog)
                if fixed != dialog:
                    log.info('Typos fixed: %r -> %r', dialog, fixed)
                    dialog = fixed
            if (
                dialog and channel in settings.SENTENCE_ONLY_CHANNELS
                and not settings.looks_like_sentence(dialog)
            ):
                # judged after shorthand is spelled out: "DFB LF4M" has
                # become "Death From Below looking for 4 more" by now
                log.info('Nothing to say in it, not speaking: [%s] %s: %s', channel, speaker, dialog)
                return
            if dialog:
                dialog = self.profanity_filter(dialog)
                console.log(f"\\[{channel}] {speaker}: " + colorstring(dialog))
            else:
                log.debug('Invalid lstring has no dialog: %s', lstring)

            # sometimes people don't say anything we can vocalize, like "..." so we drop any
            # non-dialog messages.
            if channel in settings.MUTE_CHANNELS and settings.is_muted(speaker):
                log.info('Muted player, not speaking: %s', speaker)
                return
            if channel in settings.NPC_MUTE_CHANNELS and settings.is_muted(speaker, "npc"):
                log.info('Muted NPC, not speaking: %s', speaker)
                return

            if channel == 'NPC' and speaker and dialog and self.pet_reply_is_repeat(speaker, dialog):
                log.info('Pet reply heard already, not speaking: %s: %s', speaker, dialog)
                return

            if channel == 'NPC' and speaker and dialog:
                self.learn_villain_group(speaker, dialog)
                self.note_known_speaker(speaker)

            if speaker not in ['__self__'] and dialog and dialog.strip():
                # log.info(f"Speaking: [{channel}] {speaker}: {dialog}")
                # speaker name, spoken dialog, channel (npc, system, player)
                log.debug(f"Speaking: {speaker}, {dialog}, {guide['name']}")
                
                if settings.get_toggle(settings.taggify('Announce Speaker')) and speaker not in settings.NARRATOR_DIRECTIONS:
                    # self-announce?  lets try it..
                    dialog = f"{speaker} says, {dialog}"

                volume = settings.CHANNEL_VOLUME.get(channel)
                if volume is None:
                    self.speaking_queue.put((speaker, dialog, guide['name']))
                else:
                    self.speaking_queue.put((speaker, dialog, guide['name'], volume))
            else:
                log.debug('Not speaking: %s', lstring)

        elif guide is None:
            # long lines will wrap
            hints = (
                (
                    ('DFB', 'Death From Below'), 
                    '''DFB: Death From Below
BLUE lvl 1-20
Started by LFG menu option.
Four missions chained together ending in a fight against two Hydra monsters'''
                ),  (
                    ('posi 1', 'POSI1', 'Posi Pt 1', ' pos1 ', 'Positron Part 1'), 
                    '''posi 1: Positron Task Force Part 1
BLUE lvl 10-15
Started by Positron in Steel Canyon.
Five missions, ending in a fight inside city hall'''
                ), (
                    ('posi 2', 'POSI2', 'Posi Pt 2', 'Positron Part 2'), 
                    '''posi 2: Positron Task Force Part 2
BLUE lvl 11-16
Started by Positron in Steel Canyon.
Five missions, ending in a fight near faultline dam'''
                ), (
                    ('YIN', 'PYIN'), 
                    '''yin: Penelope Yin Task Force
BLUE lvl 20-25
Started by Penelope Yin in Independence Port.
Five missions, ending in a fight inside the Terra Volta reactor'''
                ), (
                    ('NUMI', ), 
                    '''NUMI: Numina Task Force
BLUE lvl 35-40
Started by Numina in Founder's Falls.
Includes a set of 14 "Defeat X in Location" tasks
Five missions, ending in a fight against Jurassik deep inside Eden'''
                ), (
                    ('SBB', ), 
                    '''SBB: Summer Blockbuster Double Feature
BLUE lvl 15-?
Started by LFG menu option.
The trial takes the form of a double feature, where characters play roles inside two segments: "The Casino Heist" and "Time Gladiator". The segments are shown in random order, and are accessed through doors to different theaters.'''
                ), (
                    ('AEON', ), 
                    '''AEON: Dr. Aeon Strike Force
RED lvl 35-50
Started by Dr. Aeon in Cap Au Diable
Seven major missions'''
                ), (
                    ('Moonfire', ), 
                    '''MOONFIRE: The Kheldian War
BLUE lvl 23-28
Started by Moonfire on Striga Isle
Seven major missions, ends in fight with Arakhn -- A Nictus AV'''
                ), (
                    ('Market Crash', ), 
                    '''MARKET CRASH: Market Crash Trial
BLUE/RED lvl 40-50
Started by Ada Wellington in Kallisti Wharf
Three missions and a purple recipe reward
Ends with an AV fight against Crimson Prototype Waves of Sky Raiders 
adds at 75%, 50% and 25% health
Destroy the force field generators first
'''
                ), (
                    ('TinPex', ), 
                    '''TINPEX: Tin Mage Mark II Task Force
BLUE/RED lvl 50
Started by Tin Mage Mark II in Rikti War Zone
Three missions, ends in fight against two Goliath War Walkers'''
                ), (
                    ('Manti', 'Manticore'), 
                    '''MANTI: Manticore Task Force
Following Countess Crey
BLUE lvl 30-35
Started by Manticore in Brickstown
Seven missions, ends in fight against AV Hopkins in Creys Folly'''
                ),  (
                    ('Citadel', ), 
                    '''CITADEL: Citadel Task Force
Citadel's Children
BLUE lvl 25-30
Started by Citadel on Talos Island
Ten missions, ends in fight against AV Vandal'''
                )

            )
            found = False
            #console.log(f"\\[{channel}] {speaker}: " + colorstring(dialog))
            # there is no guide enabled, so we aren't giong to _speak_ this
            # but we might as well make the display pretty.
            
            console.log(f"\\[{channel}] " + colorstring(dialog))
            
            for references, helptext in hints:
                if found:
                    break

                for reference in references:
                    if reference.upper() in dialog.upper():
                        narrow_console = Console(width=60)
                        narrow_console.print(Panel(helptext))
                        found = True
                        break
 
        else:
            log.debug(f'{guide=}')

    def ssay(self, msg):
         # as in system-say
         log.info('SPEAKING: %s', msg)
         self.speaking_queue.put((None, msg, "system"))

    def tail(self):
        """
        read any new lines that have arrives since we last read the file and
        process each of them.

        We're in a multiprocessing.Process() while True, so the expectation is
        that we aren't going anywhere.

        self.open_latest_log needs to return an open, read-able file handle.
        """
        log.info('tail() invoked')
        lstring = ""

        # New character selected
        log.info('Log file found')  # not spoken: "Welcome back" says it all
        self.find_character_login()
        
        log.info('Clearing damage data')
        models.clear_damage()

        self.first_tail = True

        catch_up_until = None
        activity_count = 0
        with open(self.open_latest_log(), encoding="utf-8") as handle:
            while True:
                if self.first_tail:
                    self.first_tail = False
                    position = self.resume_position(handle.name)
                    if position is not None:
                        # back after a short stop (a restart): what was
                        # said meanwhile is still spoken, the rest skipped
                        handle.seek(position)
                        catch_up_until = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        log.info('Catching up on chat from before %s', catch_up_until)
                    else:
                        log.info('Seeking to EOF')
                        handle.seek(0, io.SEEK_END)
                else:
                    self.save_position(handle)

                if activity_count > 50:
                    log.debug('primary log evaluation loop')
                    activity_count = 0
                else:
                    activity_count += 1

                for line in handle:
                    # log.debug("line: '%s'", line)

                    if line.strip():
                        log.debug('Top of True')               
                        talking = True
                        
                        # peel off the datestr and timestr, these are only rarely useful to us.
                        try:
                            datestr, timestr, line_string = line.split(None, 2)
                            line_string = line_string.strip()
                        except ValueError:
                            continue

                        if catch_up_until is not None:
                            if f"{datestr} {timestr}" > catch_up_until:
                                catch_up_until = None  # caught up
                            elif not line_string.startswith("["):
                                # from while we were stopped: only what was
                                # said, not fights and buffs gone by
                                continue

                        # log.info('line_string: %s', line_string)
                        try:
                            # removing "." was a bad idea
                            lstring = line_string.replace(".", "").strip().split()
                        except Exception as err:
                            log.error(err)
                            raise

                        named = self.character_named(line_string, self.previous_line)
                        self.previous_line = line_string
                        if named:
                            if self.hero and named != self.hero.name:
                                crash_warning.cancel_all("another character")
                            self.change_character(named)

                        # a power that crashes: a warning just before
                        if catch_up_until is None:
                            crash_warning.observe(line_string, self.ssay)
                            # logged in: load the character's binds
                            login_binds.observe(
                                line_string, login=bool(self.RESPEC_LOGIN.match(line_string))
                            )

                        # if the first word starts with [, it is a channel indicator.  Send this off to channel_messager and move on.
                        if lstring[0][0] == "[":
                            log.debug('Invoking channel_messager()')
                            self.line_time = f"{datestr} {timestr}"
                            self.channel_messager(lstring, line_string)
                            log.debug('Returned from channel_messager()')
                            continue

                        self.combat_lines.track_fight(line_string)
                        if settings.get_toggle(settings.taggify('Speak NPC'), 'on'):
                            # not "continue": the damage tables still want this line
                            found = self.combat_lines.line_for(
                                line_string, self.hero.name if self.hero else None
                            )
                            if found:
                                log.info('Combat line picked: %s: %s', found[0], found[1])
                                self.speaking_queue.put(
                                    (found[0], found[1], "npc", 1.0, RECORDED_ONLY)
                                )
                            death = self.combat_lines.death_call_for(
                                line_string, self.hero.name if self.hero else None
                            )
                            if death:
                                death = (self.in_this_fight(death[0]),) + tuple(death[1:])
                                self.learn_villain_group(death[0], enemy=True)
                                log.info('Death call: %s: %s', death[0], death[1])
                                self.speaking_queue.put((death[0], death[1], "npc", 1.0))

                        if self.ZONE_EVENT_PATTERN.match(line_string) and settings.get_toggle(
                            settings.taggify('Speak Zone Events'), 'on'
                        ):
                            self.speaking_queue.put(
                                (settings.ZONE_EVENT_SPEAKER,
                                 plainstring(self.zone_event_words(line_string)), "npc",
                                 settings.ZONE_EVENT_VOLUME)
                            )
                            continue

                        if lstring[0] == "You":
                            if self.hero and lstring[1] == "gain":
                                # You gain 104 experience and 36 influence.
                                # You gain 15 experience, work off 15 debt, and gain 14 influence.
                                # You gain 26 experience and work off 2,676 debt.
                                # You gain 70 experience.
                                # You gain 2 stacks of Blood Frenzy!
                                log.debug(lstring)
                                # You gain 250 influence.

                                inf_gain = None
                                xp_gain = None

                                for inftype in ["influence", "information"]:
                                    try:
                                        influence_index = lstring.index(inftype) - 1
                                        inf_gain = int(
                                            lstring[influence_index].replace(",", "")
                                        )
                                    except ValueError:
                                        pass

                                try:
                                    if 'experience' in lstring:
                                        xp_gain = lstring[lstring.index('experience') - 1]
                                    elif 'experience,' in lstring:
                                        xp_gain = lstring[lstring.index('experience,') - 1]

                                    if xp_gain:
                                        xp_gain = int(xp_gain.replace(",", ""))
                                except ValueError:
                                    pass                            

                                if inf_gain or xp_gain:
                                    if not settings.REPLAY or settings.XP_IN_REPLAY:
                                        log.debug(f"Awarding xp: {xp_gain} and inf: {inf_gain}")
                                        with models.db() as session:
                                            new_event = models.HeroStatEvent(
                                                hero_id=self.hero.id,
                                                event_time=datetime.strptime(
                                                    f"{datestr} {timestr}", "%Y-%m-%d %H:%M:%S"
                                                ),
                                                xp_gain=xp_gain,
                                                inf_gain=inf_gain,
                                            )
                                            session.add(new_event)
                                            session.commit()

                            if self.hero and lstring[1] == "hit":
                                # You hit Abomination with your Assassin's Psi Blade for 43.22 points of Psionic damage.
                                # You hit Zealot with your Bitter Ice Blast for 13088 points of Cold damage (SCOURGE)
                                # You hit Button Man Buckshot with your Dart Burst for 10.61 points of Lethal damage over time.
                                # You hit Arva with your Freeze Ray for 7.49 points of Cold damage over time (SCOURGE).
                                
                                m = re.fullmatch(
                                    r"You hit (?P<target>.*) with your (?P<power>.*) for (?P<damage>.*) points of (?P<damage_type>.*) damage( |\.)?(?P<DOT>[^\n\(\.A-Z]*)[^\nA-Z\(]*\(?(?P<special>[A-Z]*).*",
                                    " ".join(lstring)
                                )
                                if m:
                                    #target, power, damage, damagetype, special = m.groups()
                                    if m['special'] is None:
                                        special = ""
                                    else:
                                        special = m['special'].strip("() \t\n\r\x0b\x0c").title()

                                    d = models.Damage(
                                        hero_id=self.hero.id,
                                        target=m['target'],
                                        power=m['power'],
                                        damage=int(m['damage']),
                                        damage_type=m['damage_type'],
                                        special=special
                                    )
                                    
                                    with models.db() as session:
                                        session.add(d)
                                        session.commit()
                                else:
                                    # You hit Gravedigger Slammer with your Twilight Grasp reducing their damage and chance to hit and healing you and your allies!
                                    m = re.fullmatch(
                                        r"You hit (?P<target>.*) with your (?P<power>.*) reducing .*",
                                        " ".join(lstring)
                                    )
                                    if m:
                                        # nothing to record
                                        pass
                                    else:
                                        dialog = plainstring(" ".join(lstring))
                                        log.warning(f'hit failed regex: {dialog}')

                        if self.hero and lstring[0] == "MISSED":
                            # MISSED Mamba Blade!! Your Contaminated Strike power had a 95.00% chance to hit, you rolled a 95.29.
                            m = re.fullmatch(
                                r"MISSED (?P<target>.*)!! Your (?P<power>.*) power had a (?P<chance_to_hit>[0-9\.]*)% chance to hit, you rolled a (?P<roll>[0-9\.]*).",
                                " ".join(lstring)
                            )
                            if m:
                                target, power, change_to_hit, roll = m.groups()
                                
                                # Okay to tuck a "miss" in here?
                                d = models.Damage(
                                    hero_id=self.hero.id,
                                    target=target,
                                    power=power,
                                    damage=0,
                                    damage_type="",
                                    special=""
                                )
                                
                                with models.db() as session:
                                    session.add(d)
                                    session.commit()
                            else:
                                log.warning('String failed regex:\n%s' % " ".join(lstring))

                        elif lstring[0] == "Welcome":
                            if self.hero:
                                # we've _changed_ characters.
                            
                                # Welcome to City of Heroes, <HERO NAME>
                                self.change_character(" ".join(lstring[5:]).strip("!"))
                            else:
                                # I don't think this is a possible code path
                                # find_character_login should have already set self.hero()
                                self.hero = Hero(" ".join(lstring[5:]).strip("!"))

                        elif lstring[-2:] == ["is", "recharged"]:

                            log.debug('Adding RECHARGED event to event_queue...')
                            self.event_queue.put(
                                ("RECHARGED", " ".join(lstring[0:lstring.index("is")]))
                            )

                            # how long ago did this power last recharge?
                            power_name = " ".join(lstring[0:-2])
                            if power_name in self.previous_stopwatch:
                                dur_h, dur_m, dur_s = self.previous_stopwatch[power_name].split(':')
                                this_h, this_m, this_s = timestr.split(':')

                                h, m, s = (
                                    int(this_h) - int(dur_h),
                                    int(this_m) - int(dur_m),
                                    int(this_s) - int(dur_s)
                                )

                                total_seconds = (s + (m * 60) + (h * 3600))
                                # if this is a power we don't use very often, it's more likely we're interested in knowing when
                                # it recharges.  Two minutes feels about right to me.

                                if total_seconds >= (2 * 60):  # two minutes
                                    # only speak it if it took more than a minute
                                    if settings.get_toggle(settings.taggify('Speak Recharges')):
                                        dialog = plainstring(
                                            f"{power_name} recharged"
                                        )
                                        self.ssay(dialog)

                            self.previous_stopwatch[power_name] = timestr
                     
                        else:
                            prefix = lstring[0]
                            remainder = " ".join(lstring[1:])
                            done = False
                            if prefix in ['Ember', 'Cold', 'Fiery']:
                                continue

                            log.debug('Looking for prefix: %s', prefix)
                            if prefix in patterns.get_prefixes():
                                all_patterns = patterns.get_patterns(prefix)

                                log.debug('Checking for matches against %s patterns', len(all_patterns))
                                for pattern in all_patterns:
                                    m = pattern['compiled'].match(remainder)
                                    if m:
                                        log.debug('Match Found: %s', m)
                                        if pattern['enabled']:
                                            if settings.get_toggle(settings.taggify(pattern['toggle'])):
                                                if pattern.get('state'):
                                                    # this will update state.json, it's used for things like tracking
                                                    # the character level.
                                                    settings.set_config_key(
                                                        pattern['state'], m.group(1), cf='state.json'
                                                    )

                                                if pattern.get('strip_number', False):
                                                    # Removing the actual number makes the audio cache _many_ times more efficient.
                                                    # You are healed by your Dehydrate for 23.04 health points over time.
                                                    remainder = re.sub(r"for [0-9]+\.?[0-9]+ .*", "", remainder)

                                                talking = True
                                                if pattern.get('soak', 0) > 0:
                                                    soak_key = f"{prefix}_{pattern['regex']}"
                                                    # if we have a soak, we need to
                                                    # make sure at least than many
                                                    # seconds have passed since we
                                                    # last spoke this pattern
                                
                                                    h, m, s = timestr.split(':')
                                                    total_seconds = (int(h) * 3600) + (int(m) * 60) + int(s)

                                                    if (
                                                        soak_key in self.previous_stopwatch and
                                                        total_seconds - self.previous_stopwatch[soak_key] < pattern['soak']
                                                    ):
                                                        log.debug(f'Soaking {soak_key} for {pattern["soak"]} seconds')
                                                        talking = False
                                                    else:
                                                        self.previous_stopwatch[soak_key] = total_seconds

                                                if talking:
                                                    if pattern.get('append'):
                                                        # throw some flavor at the end.
                                                        dialog = plainstring(prefix + " " + remainder + " " + random.choice(pattern['append']))
                                                    else:
                                                        dialog = plainstring(prefix + " " + remainder)

                                                    # log.info('Pattern %s/%s matched.  Speaking %s', prefix, pattern['regex'], dialog)
                                                    self.ssay(dialog)
                                                else:
                                                    log.debug('Talking disabled')
                                            else:
                                                log.info('Toggle %s is not turned on', pattern['toggle'])
                                        else:
                                            log.debug('Pattern disabled')
                                        # we are done with the for pattern loop
                                        done = True
                                        break
                                    else:
                                        log.debug('Match failed: re.match("%s", "%s")', pattern['regex'], remainder)

                                if done:
                                    continue
                                else:
                                    log.debug('No matching patterns found for prefix: %s', prefix)

                            else:
                                # Check for global patterns (empty string)
                                all_patterns = patterns.get_patterns("")

                                log.debug('Checking to match %s against %s global patterns', remainder, len(all_patterns))
                                # TODO refactor to remove this redundancy
                                for pattern in all_patterns:
                                    m = pattern['compiled'].match(remainder)
                                    if m:
                                        log.debug('Match Found: %s', m)
                                        if pattern['enabled']:
                                            if settings.get_toggle(settings.taggify(pattern['toggle'])):
                                                if pattern.get('state'):
                                                    # this will update state.json, it's used for things like tracking
                                                    # the character level.
                                                    settings.set_config_key(
                                                        pattern['state'], m.group(1), cf='state.json'
                                                    )

                                                if pattern.get('strip_number', False):
                                                    # Removing the actual number makes the audio cache _many_ times more efficient.
                                                    # You are healed by your Dehydrate for 23.04 health points over time.
                                                    remainder = re.sub(r"for [0-9]+.*", "", remainder)

                                                talking = True
                                                if pattern.get('soak', 0) > 0:
                                                    soak_key = f"{prefix}_{pattern['regex']}"
                                                    # if we have a soak, we need to
                                                    # make sure at least than many
                                                    # seconds have passed since we
                                                    # last spoke this pattern
                                
                                                    h, m, s = timestr.split(':')
                                                    total_seconds = (int(h) * 3600) + (int(m) * 60) + int(s)

                                                    if (
                                                        soak_key in self.previous_stopwatch and
                                                        total_seconds - self.previous_stopwatch[soak_key] < pattern['soak']
                                                    ):
                                                        log.debug(f'Soaking {soak_key} for {pattern["soak"]} seconds')
                                                        talking = False
                                                    else:
                                                        self.previous_stopwatch[soak_key] = total_seconds

                                                if talking:
                                                    if pattern.get('append'):
                                                        # throw some flavor at the end.
                                                        dialog = plainstring(prefix + " " + remainder + " " + random.choice(pattern['append']))
                                                    else:
                                                        dialog = plainstring(prefix + " " + remainder)

                                                    log.info('Pattern %s/%s matched.  Speaking %s', prefix, pattern['regex'], dialog)
                                                    self.ssay(dialog)
                                                else:
                                                    log.info('Talking disabled')
                                            else:
                                                log.info('Toggle %s is not turned on', pattern['toggle'])
                                        else:
                                            log.info('Pattern disabled')
                                        # we are done with the for pattern loop
                                        done = True
                                        break
                                    else:
                                        log.debug('Global match failed: re.match("%s", "%s")', pattern['regex'], remainder)

                                if done:
                                    continue
                                else:
                                    log.debug('No matching global patterns found for: %s', remainder)

                        #
                        # Team task completed.
                        # A new team task has been chosen.                           
            
                # we've exhausted to EOF.  Look again soon: every pause here
                # is a pause before the line is heard.
                time.sleep(LOG_CHECK_SECONDS)


class LogStream_old:
    """
    This is a streaming processor for the log file.  Its kind of sorely
    deficient in more than one way but seems to be at least barely adequate.
    """
    
    # if we don't get any new lines in this many seconds, double check to make
    # sure we're actually reading the most recent log file.  I think a float
    # would work here too.
    READ_TIMEOUT = 60
    previous_stopwatch = {}
    previous_darkest = 0

    # what channels are we paying attention to, which self.parser function is
    # going to be called to properly extract the data from that log entry.
    channel_guide = {
        'NPC': {
            'enabled': True,
            'name': "npc",
            'parser': 'channel_chat_parser'
        },
        'Team': {
            'enabled': True,
            'name': "player",
            'parser': 'channel_chat_parser'
        },
        'Tell': {
            'enabled': True,
            'name': "player",
            'parser': 'tell_chat_parser'
        },
        'Caption': {
            'enabled': True,
            'name': "npc",
            'parser': 'caption_parser'
        }
    }

    def __init__(
        self,
        logdir: str,
        speaking_queue: queue.Queue,
        event_queue: queue.Queue,
        badges: bool,
        npc: bool,
        team: bool,
    ):
        """
        find the most recent logfile in logdir note which file it is, open it,
        do a light scan to find the beginning of the current characters session.
        There is some character data there we need. Then we skip to the end and
        start tailing.
        """
        self.logdir = logdir
        # self.announce_badges = badges
        # TODO: these should be exposed on the configuration page
        # self.npc_speak = npc
        # self.team_speak = team
        # self.tell_speak = True
        # self.caption_speak = True
        # self.announce_levels = True
        self.hero = None
        # who is (as far as we know) currently speaking as CAPTION ?
        self.caption_speaker = None
        self.caption_color_to_speaker = {}

        # carry these along for I/O
        self.speaking_queue = speaking_queue
        self.event_queue = event_queue

        self.logfile = None
        self.first_tail = True
        log.debug(f'(init) Setting {self.logfile=}')

    def open_latest_log(self):
        all_files = glob.glob(os.path.join(self.logdir, "*.txt"))
        filename = max(all_files, key=os.path.getctime)
        
        log.info(f'(oll) Setting {self.logfile=} = {filename}')
        self.logfile = filename
        return os.path.join(self.logdir, filename)

    def find_character_login(self):
        """0
        Skim through and see if can find the beginning of the current characters
        login.
        """
        hero_name = None
        log.info('find_character_login()')
        # we want the most recent entries of specific strings. This might be
        # better done backwards
        # ,
        #    "r",
        #    encoding="utf-8",
        #)
        with open(self.open_latest_log(), 'r', encoding="utf-8") as handle:
            log.info('Searching for welcome message')
            for line in handle:
                try:
                    datestr, timestr, line_string = line.split(None, 2)
                except ValueError:
                    continue

                lstring = line_string.split()
                
                if lstring[0] == "Welcome":
                    # Welcome to City of Heroes, <HERO NAME>
                    self.is_hero = True
                    hero_name = " ".join(lstring[5:]).strip("!")
                    # we want to notify upstream UI about this.
                elif lstring[0:5] == ["Now", "entering", "the", "Rogue", "Isles,"]:
                    # 2024-04-17 17:10:27 Now entering the Rogue Isles, Kim Chee!
                    self.is_hero = False
                    hero_name = " ".join(lstring[5:]).strip("!")
                
                if hero_name:
                    break
                else:
                    log.info(lstring)

        log.info("hero_name: %s", hero_name)
        if hero_name:
            self.hero = Hero(hero_name)
            
            if self.event_queue:
                self.event_queue.put(("SET_CHARACTER", self.hero.name))

            if not settings.REPLAY:
                send_log_lock()
                log.info('log_lock attached')

        else:
            self.ssay("User name not detected")
            log.warning("Could NOT find hero name.. good luck.")

    def channel_chat_parser(self, lstring):
        speaker, dialog = " ".join(lstring[1:]).split(":", maxsplit=1)
        dialog = plainstring(dialog)
        
        return speaker, dialog

    def tell_chat_parser(self, lstring):
        """
        Who is talking, what are they saying?
        """
        # why is there an extra colon for Tell?  IDK.        
        if lstring[1][:3] == "-->":
            # note: target names with spaces are not parsed
            # ["[Tell]", "-->Toxic", "Timber:", "pls"]
            # this is a reply to a tell, or an outbound tell.

            # these are self-tells so we have to catch both of them, but we only
            # need to process one of them.  For no particular reason
            # we're going to use the --> inbound message.

            # [Tell] :Ghlorius: [SIDEKICK] name="Ghlorius" 
            # [Tell] -->Ghlorius: [SIDEKICK] name="Ghlorius"
            dialog = (
                " ".join(lstring[1:]).split(":", maxsplit=1)[-1].strip()
            )

            if dialog.split()[0] == "[SIDEKICK]":
                log.info('Parsing SIDEKICK')
                # player attribute self-reporting
                # key=value;key2=value2
                _, all_keyvals = dialog.split(None, maxsplit=1)

                for keyvalue in all_keyvals.split(';'):
                    try:
                        key, value = keyvalue.strip().split('=')
                    except ValueError:
                        log.warning(f'Invalid SIDEKICK: {dialog}')
                        return "__self__", None    

                    settings.set_config_key(
                        key, 
                        value.strip('"'),
                        cf='state.json'
                    )

                # don't try and speak it.
                return "__self__", None

            speaker = "__self__"
        else:
            # ["[Tell]", ":Dressy Bessie:", "I", "can", "bump", "you"]
            # ["[Tell]", ":StoneRipper:", "it:s", "underneath"]
            speaker = None
            dialog = None
            try:
                # ["", "Dressy Bessie", "I can bump you"]
                # ['', 'StoneRipper', ' it:s underneath']
                full_string = " ".join(lstring[1:])

                if ':' in full_string:
                    _, speaker, dialog = full_string.split(
                        ":", maxsplit=2
                    )
                    # ignore SIDEKICK self-tells 
                    try:
                        if dialog.split()[0] == "[SIDEKICK]":
                            return "__self__", None
                    except IndexError:
                        pass

            except ValueError:
                # 2024-07-27 17:17:07 [Tell] You are banned from talking for 2 minutes, 0 seconds.
                # logging at info so I can maybe catch it in the future.
                log.info(f'1 ADD DOC: {lstring=}')
                speaker, dialog = " ".join(lstring[1:]).split(":", maxsplit=1)
        
        dialog = plainstring(dialog)
        return speaker, dialog

    def caption_parser(self, lstring):
        """
        Caption messages are a liitle.. fun.  Usually the first message from a
        given speaker identifies the speaker by name but subsequent messages do
        not.  They do consistently use the same background color for each
        speaker.  So we notice when a named speaker introduces themselves then
        we associate that bgcolor with that speaker so we can use the same
        voice.

        A good test for this is the back and forth dialog between Dana and
        Matthew.

        The key data here are the strings in CAPTION_SPEAKER_INDICATORS linking
        introduction messages to speakers.  It will need to be significantly
        expanded to cover more 'caption' speakers.
        """
        # [Caption] <scalxe 2.75><color red><bgcolor White>My Shadow Simulacrum will destroy Task Force White Sands!
        # [Caption] <scale 1.75><color white><bgcolor DarkGreen>Positron here. I'm monitoring your current progress in the sewers. 
        log.debug(f'CAPTION: {lstring}')
        dialog = plainstring(" ".join(lstring[1:]))
        dialog = dialog.replace('*', '')  # the stupid TTS engine say "asterisk" and it is tediously dumb.

        # make an effort to identify the speaker
        # Positron here. I'm monitoring your current progress in the sewers.
        tags = {keyvalue.split()[0]: keyvalue.split()[1] for keyvalue in re.findall(
            r'<([^<>]*)>',
            " ".join(lstring)
        )}

        color = tags.get('bgcolor')
        if color:
            speaker_name = self.caption_color_to_speaker.get(color)
            if speaker_name is None:
                log.info(f'Color {color} has no associated speaker')
            else:
                self.caption_speaker = speaker_name

        for indicator, speaker in CAPTION_SPEAKER_INDICATORS:
            if indicator in dialog:
                log.info(f'Caption speaker identified: {speaker}')
                self.caption_speaker = speaker
                if color:
                    #INFO     cnv.chatlog.npc_chatter: Caption speaker identified: Positron                                                                             npc_chatter.py:401
                    #INFO     cnv.chatlog.npc_chatter: Assigning speaker Positron to color DarkGreen                      
                    log.info(f'Assigning speaker {speaker} to color {color}')
                    self.caption_color_to_speaker[color] = speaker
            #else:
            #    log.info(f'{indicator} is not in {dialog}')
        
        return self.caption_speaker, dialog

    def channel_messager(self, lstring, line_string: str):
        """
        All we know is that line_string starts with a [
        """
        # channel message
        dialog = line_string.strip()
        if ']' in dialog:
            close_bracket_index = dialog.find(']')
            channel = dialog[1: close_bracket_index]
            dialog = dialog[close_bracket_index + 1:].strip()
        else:
            log.error('Malformed channel message: %s', line_string)
            return       
        
        guide = self.channel_guide.get(channel, None)
        if guide and guide['enabled']:
            # log.info('Applying channel guide %s', guide)
            # channel messages are _from_ someone, the parsers extract that.
            parser = getattr(self, guide['parser'])
            speaker, dialog = parser(lstring)
            if dialog:
                console.log(f"\\[{channel}] {speaker}: " + colorstring(dialog))
            else:
                log.debug('Invalid lstring has no dialog: %s', lstring)

            # sometimes people don't say anything we can vocalize, like "..." so we drop any
            # non-dialog messages.
            if speaker not in ['__self__'] and dialog and dialog.strip():
                # log.info(f"Speaking: [{channel}] {speaker}: {dialog}")
                # speaker name, spoken dialog, channel (npc, system, player)
                self.speaking_queue.put((speaker, dialog, guide['name']))
            else:
                log.debug('Not speaking: %s', lstring)

        elif guide is None:
            # long lines will wrap
            hints = (
                (
                    ('DFB', 'Death From Below'), 
                    '''DFB: Death From Below
BLUE lvl 1-20
Started by LFG menu option.
Four missions chained together ending in a fight against two Hydra monsters'''
                ),  (
                    ('posi 1', 'POSI1', 'Posi Pt 1', ' pos1 ', 'Positron Part 1'), 
                    '''posi 1: Positron Task Force Part 1
BLUE lvl 10-15
Started by Positron in Steel Canyon.
Five missions, ending in a fight inside city hall'''
                ), (
                    ('posi 2', 'POSI2', 'Posi Pt 2', 'Positron Part 2'), 
                    '''posi 2: Positron Task Force Part 2
BLUE lvl 11-16
Started by Positron in Steel Canyon.
Five missions, ending in a fight near faultline dam'''
                ), (
                    ('YIN', 'PYIN'), 
                    '''yin: Penelope Yin Task Force
BLUE lvl 20-25
Started by Penelope Yin in Independence Port.
Five missions, ending in a fight inside the Terra Volta reactor'''
                ), (
                    ('NUMI', ), 
                    '''NUMI: Numina Task Force
BLUE lvl 35-40
Started by Numina in Founder's Falls.
Includes a set of 14 "Defeat X in Location" tasks
Five missions, ending in a fight against Jurassik deep inside Eden'''
                ), (
                    ('SBB', ), 
                    '''SBB: Summer Blockbuster Double Feature
BLUE lvl 15-?
Started by LFG menu option.
The trial takes the form of a double feature, where characters play roles inside two segments: "The Casino Heist" and "Time Gladiator". The segments are shown in random order, and are accessed through doors to different theaters.'''
                ), (
                    ('AEON', ), 
                    '''AEON: Dr. Aeon Strike Force
RED lvl 35-50
Started by Dr. Aeon in Cap Au Diable
Seven major missions'''
                ), (
                    ('Moonfire', ), 
                    '''MOONFIRE: The Kheldian War
BLUE lvl 23-28
Started by Moonfire on Striga Isle
Seven major missions, ends in fight with Arakhn -- A Nictus AV'''
                ), (
                    ('Market Crash', ), 
                    '''MARKET CRASH: Market Crash Trial
BLUE/RED lvl 40-50
Started by Ada Wellington in Kallisti Wharf
Three missions and a purple recipe reward
Ends with an AV fight against Crimson Prototype Waves of Sky Raiders 
adds at 75%, 50% and 25% health
Destroy the force field generators first
'''
                ), (
                    ('TinPex', ), 
                    '''TINPEX: Tin Mage Mark II Task Force
BLUE/RED lvl 50
Started by Tin Mage Mark II in Rikti War Zone
Three missions, ends in fight against two Goliath War Walkers'''
                ), (
                    ('Manti', 'Manticore'), 
                    '''MANTI: Manticore Task Force
Following Countess Crey
BLUE lvl 30-35
Started by Manticore in Brickstown
Seven missions, ends in fight against AV Hopkins in Creys Folly'''
                ),  (
                    ('Citadel', ), 
                    '''CITADEL: Citadel Task Force
Citadel's Children
BLUE lvl 25-30
Started by Citadel on Talos Island
Ten missions, ends in fight against AV Vandal'''
                )

            )
            found = False
            #console.log(f"\\[{channel}] {speaker}: " + colorstring(dialog))
            # there is no guide enabled, so we aren't giong to _speak_ this
            # but we might as well make the display pretty.
            
            console.log(f"\\[{channel}] " + colorstring(dialog))
            
            for references, helptext in hints:
                if found:
                    break

                for reference in references:
                    if reference.upper() in dialog.upper():
                        narrow_console = Console(width=60)
                        narrow_console.print(Panel(helptext))
                        found = True
                        break
 
        else:
            log.debug(f'{guide=}')

    def ssay(self, msg):
         # as in system-say
         log.info('SPEAKING: %s', msg)
         self.speaking_queue.put((None, msg, "system"))

    def tail(self):
        """
        read any new lines that have arrives since we last read the file and
        process each of them.

        We're in a multiprocessing.Process() while True, so the expectation is
        that we aren't going anywhere.

        self.open_latest_log needs to return an open, read-able file handle.
        """
        log.info('tail() invoked')
        lstring = ""

        # New character selected
        self.ssay('Log file found')
        self.find_character_login()
        
        log.info('Clearing damage data')
        models.clear_damage()

        self.first_tail = True

        activity_count = 0
        with open(self.open_latest_log(), encoding="utf-8") as handle:
            while True:
                if self.first_tail:
                    log.info('Seeking to EOF')
                    handle.seek(0, io.SEEK_END)
                    self.first_tail = False

                if activity_count > 50:
                    log.debug('primary log evaluation loop')
                    activity_count = 0
                else:
                    activity_count += 1

                for line in handle:
                    # log.debug("line: '%s'", line)

                    if line.strip():
                        log.debug('Top of True')               
                        talking = True
                        
                        try:
                            datestr, timestr, line_string = line.split(None, 2)
                            line_string = line_string.strip()
                        except ValueError:
                            # log.error('Invalid line.split(%s)', line)
                            continue

                        # log.info('line_string: %s', line_string)
                        try:
                            lstring = line_string.replace(".", "").strip().split()
                            # "['Hasten', 'is', 'recharged']" 
                            # log.info("lstring: %s", lstring)
                        except Exception as err:
                            log.error(err)
                            raise

                        if lstring[0][0] == "[":
                            log.debug('Invoking channel_messager()')
                            self.channel_messager(lstring, line_string)
                            log.debug('Returned from channel_messager()')
                            continue

                        elif settings.get_toggle(settings.taggify("Speak Badges")) and lstring[0] == "Congratulations!":
                            self.ssay(" ".join(lstring[4:]))

                        elif lstring[0] == "You":
                            log.debug('"You" path')
                            if lstring[1] in ["stopped", "found", "stole", "begin", "finished", "open", "didn't", "rescued"]:
                                # You stopped the Superadine shipment and arrested Chernobog Petrovic, one of the Skulls' founders!
                                # You found a face mask that is covered in some kind of mold. It appears to be pulsing like it's breathing. You send a short video to Watkins for evidence.
                                # You have cleared the Snakes from the Arachnos base, and learned something interesting.
                                # You stole the money!
                                # You finished searching through the records
                                # You didn't find Percy's Record
                                # You open the records and find it filled with wooden tubes studded with holes. As you pick one up it emits a verbal record of the individual it is about.
                                dialog = plainstring(" ".join(lstring))
                                if talking:
                                    self.ssay(dialog)

                            elif lstring[1] == "have":
                                enabled = False
                                # have is tricky.  lots of things use have.
                                dialog = plainstring(" ".join(lstring))
                                if lstring[2] == "defeated":
                                    enabled = settings.get_toggle(settings.taggify("Acknowledge each win"))

                                    if talking and enabled:
                                        self.ssay(dialog)
                                    else:
                                        log.info(f'Not speaking: {talking=} {enabled=}')

                                elif lstring[2] in ["Insight", "Uncanny"]:
                                    # You have Insight into your enemy's weaknesses and slightly increase your chance To Hit and your Perception.
                                    pass

                                elif lstring[2] == "been":
                                    enabled =False
                                    # buffs and debuffs
                                    if lstring[3] in [
                                        "put", "immobilized!", "exemplared", 
                                        "interrupted.", "held", "temporarily",
                                        "blinded"
                                    ]:
                                        enabled = settings.get_toggle(settings.taggify('Speak Debuffs'))
                                    elif lstring[3] in ["granted", ]:
                                        enabled = settings.get_toggle(settings.taggify('Speak Buffs'))

                                    if talking and enabled:
                                        self.ssay(dialog)

                                elif lstring[3] == "unclaimed":
                                    # respects and tailer sessions
                                    
                                    # You have 3 unclaimed respecs available Type /respec in the chat window to begin respecing your character
                                    # respects is too wordy, takes too long to say and happens on every login.  cut it down.
                                    if lstring[4] == "respecs":
                                        dialog = plainstring(" ".join(lstring[:6]))
                                    
                                    # this one is less annoying.
                                    # You have 3 unclaimed free tailor sessions available.
                                    self.ssay(dialog)

                                elif talking:
                                    self.ssay(dialog)

                            elif lstring[1] == "are":
                                enabled = False
                                if lstring[2] in ['held!', 'unable']:
                                    # 2024-04-01 20:04:17 You are held!
                                    enabled = settings.get_toggle(settings.taggify('Speak Debuffs'))
                                elif lstring[2] in ['healed', 'filled', 'now', 'Robust', 'Enraged', 'hidden', 'Sturdy']:
                                    log.debug(f'You are: {lstring}')
                                    enabled = settings.get_toggle(settings.taggify('Speak Buffs'))
                                    #  You are healed by your Dehydrate for 23.04 health points over time.
                                    if lstring[2] == "healed" and lstring[3:5] == ["by", "your"]:
                                        if lstring[5:7] == ['Defensive', 'Adaptation']:
                                            # Way, way too verbose.
                                            enabled = False
                                            
                                        # don't speak the exact numbers, it destroyed the voice cache
                                        lstring = lstring[:lstring.index('for')]
                                        log.debug(f'Trimming lstring to {lstring}')
                                    else:
                                        log.debug(f'lstring[2]={lstring[2]} and {lstring[3:5]}')

                                if talking and enabled:
                                    dialog = plainstring(" ".join(lstring))
                                    self.ssay(dialog)

                            elif self.hero and lstring[1] == "gain":
                                # You gain 104 experience and 36 influence.
                                # You gain 15 experience, work off 15 debt, and gain 14 influence.
                                # You gain 26 experience and work off 2,676 debt.
                                # You gain 70 experience.
                                # You gain 2 stacks of Blood Frenzy!
                                # I'm just going to make the database carry the burden, so much easier.
                                # is this string stable enough to get away with this?  It's friggin'
                                # cheating.
                                log.debug(lstring)
                                # You gain 250 influence.

                                inf_gain = None
                                xp_gain = None

                                for inftype in ["influence", "information"]:
                                    try:
                                        influence_index = lstring.index(inftype) - 1
                                        inf_gain = int(
                                            lstring[influence_index].replace(",", "")
                                        )
                                    except ValueError:
                                        pass

                                try:
                                    if 'experience' in lstring:
                                        xp_gain = lstring[lstring.index('experience') - 1]
                                    elif 'experience,' in lstring:
                                        xp_gain = lstring[lstring.index('experience,') - 1]

                                    if xp_gain:
                                        xp_gain = int(xp_gain.replace(",", ""))
                                except ValueError:
                                    pass                            

                                # try:
                                #     did_i_defeat_it = previous.index("defeated")
                                #     foe = " ".join(previous[did_i_defeat_it:])
                                # except ValueError:
                                #     # no, someone else did.  you just got some
                                #     # points for it.  Lazybones.
                                #     foe = None
                                
                                # we _could_ visualize the percentage of kills
                                # by each player in the party.
                                if inf_gain or xp_gain:
                                    if not settings.REPLAY or settings.XP_IN_REPLAY:
                                        log.debug(f"Awarding xp: {xp_gain} and inf: {inf_gain}")
                                        with models.db() as session:
                                            new_event = models.HeroStatEvent(
                                                hero_id=self.hero.id,
                                                event_time=datetime.strptime(
                                                    f"{datestr} {timestr}", "%Y-%m-%d %H:%M:%S"
                                                ),
                                                xp_gain=xp_gain,
                                                inf_gain=inf_gain,
                                            )
                                            session.add(new_event)
                                            session.commit()
                            if self.hero and lstring[1] == "hit":
                                # You hit Abomination with your Assassin's Psi Blade for 43.22 points of Psionic damage.
                                # You hit Zealot with your Bitter Ice Blast for 13088 points of Cold damage (SCOURGE)
                                # You hit Button Man Buckshot with your Dart Burst for 10.61 points of Lethal damage over time.
                                # You hit Arva with your Freeze Ray for 7.49 points of Cold damage over time (SCOURGE).
                                
                                m = re.fullmatch(
                                    r"You hit (?P<target>.*) with your (?P<power>.*) for (?P<damage>.*) points of (?P<damage_type>.*) damage( |\.)?(?P<DOT>[^\n\(\.A-Z]*)[^\nA-Z\(]*\(?(?P<special>[A-Z]*).*",
                                    " ".join(lstring)
                                )
                                if m:
                                    #target, power, damage, damagetype, special = m.groups()
                                    if m['special'] is None:
                                        special = ""
                                    else:
                                        special = m['special'].strip("() \t\n\r\x0b\x0c").title()

                                    d = models.Damage(
                                        hero_id=self.hero.id,
                                        target=m['target'],
                                        power=m['power'],
                                        damage=int(m['damage']),
                                        damage_type=m['damage_type'],
                                        special=special
                                    )
                                    
                                    with models.db() as session:
                                        session.add(d)
                                        session.commit()
                                else:
                                    # You hit Gravedigger Slammer with your Twilight Grasp reducing their damage and chance to hit and healing you and your allies!
                                    m = re.fullmatch(
                                        r"You hit (?P<target>.*) with your (?P<power>.*) reducing .*",
                                        " ".join(lstring)
                                    )
                                    if m:
                                        # nothing to record
                                        pass
                                    else:
                                        dialog = plainstring(" ".join(lstring))
                                        log.warning(f'hit failed regex: {dialog}')

                            elif lstring[1] in ["carefully", "look", "find"]:
                                dialog = plainstring(" ".join(lstring))
                                self.speaking_queue.put((None, dialog, "system"))
                            
                            elif lstring[1] in ["activated", "Taunt"]:
                                # skip "You activated ..."
                                continue

                            elif lstring[1] == "received":
                                # You received 6 reward merits.
                                if lstring[-2:0] == ["reward", "merits."]:
                                    if settings.get_toggle(settings.taggify('Speak Merits')):
                                        dialog = plainstring(" ".join(lstring))
                                        self.ssay(dialog)

                                elif lstring[-1] == "(Recipe).":
                                    # You received Cacophony: Confuse/Range (Recipe).
                                    if settings.get_toggle(settings.taggify('Speak Recipes')):
                                        dialog = plainstring(" ".join(lstring))
                                        self.ssay(dialog)

                        elif self.hero and lstring[0] == "MISSED":
                            # MISSED Mamba Blade!! Your Contaminated Strike power had a 95.00% chance to hit, you rolled a 95.29.
                            m = re.fullmatch(
                                r"MISSED (?P<target>.*)!! Your (?P<power>.*) power had a (?P<chance_to_hit>[0-9\.]*)% chance to hit, you rolled a (?P<roll>[0-9\.]*).",
                                " ".join(lstring)
                            )
                            if m:
                                target, power, change_to_hit, roll = m.groups()
                                
                                # Okay to tuck a "miss" in here?
                                d = models.Damage(
                                    hero_id=self.hero.id,
                                    target=target,
                                    power=power,
                                    damage=0,
                                    damage_type="",
                                    special=""
                                )
                                
                                with models.db() as session:
                                    session.add(d)
                                    session.commit()
                            else:
                                log.warning('String failed regex:\n%s' % " ".join(lstring))

                        elif lstring[0] == "Welcome":
                            if self.hero:
                                # we've _changed_ characters.
                            
                                # Welcome to City of Heroes, <HERO NAME>
                                hero_name = " ".join(lstring[5:]).strip("!")
                                if hero_name != self.hero.name:
                                    self.hero = Hero(hero_name)

                                    # we want to notify upstream UI about this.
                                    self.event_queue.put(("SET_CHARACTER", self.hero.name))
                            else:
                                # I don't think this is a possible code path
                                # find_character_login should have already set self.hero()
                                self.hero = Hero(" ".join(lstring[5:]).strip("!"))

                        elif lstring[0] == "Entering" and lstring[-2:] == ["Medical", "Center"]:
                            # Entering Steel Canyon Medical Center.
                            if settings.get_toggle(settings.taggify('Snark')):
                                dialog = "Welcome back to " + plainstring(" ".join(lstring[1:]) + ".  Again.  Maybe you should buy an awaken or six.")
                                self.ssay(dialog)

                        elif lstring[-2:] == ["is", "recharged"]:

                            log.debug('Adding RECHARGED event to event_queue...')
                            self.event_queue.put(
                                ("RECHARGED", " ".join(lstring[0:lstring.index("is")]))
                            )

                            # how long ago did this power last recharge?
                            power_name = " ".join(lstring[0:-2])
                            if power_name in self.previous_stopwatch:
                                dur_h, dur_m, dur_s = self.previous_stopwatch[power_name].split(':')
                                this_h, this_m, this_s = timestr.split(':')

                                h, m, s = (
                                    int(this_h) - int(dur_h),
                                    int(this_m) - int(dur_m),
                                    int(this_s) - int(dur_s)
                                )

                                total_seconds = (s + (m * 60) + (h * 3600))
                                # if this is a power we don't use very often, it's more likely we're interested in knowing when
                                # it recharges.  Two minutes feels about right to me.

                                if total_seconds >= (2 * 60):  # two minutes
                                    # only speak it if it took more than a minute
                                    if settings.get_toggle(settings.taggify('Speak Recharges')):
                                        dialog = plainstring(
                                            f"{power_name} recharged"
                                        )
                                        self.ssay(dialog)

                            self.previous_stopwatch[power_name] = timestr

                        elif lstring[-2:] == ["the", "team"]:
                            name = " ".join(lstring[0:-4])
                            action = lstring[-3]  # joined or quit
                            if settings.get_toggle(settings.taggify('Team Changes')):
                                self.ssay(f"Player {name} has {action} the team")

                        elif lstring[:2] in ["The", "name", "The", "whiteboard"]:
                            # The name <color red>Toothbreaker Jones</color> keeps popping up, and these Skulls were nice enough to tell you where to find him. Time to pay him a visit.
                            dialog = plainstring(" ".join(lstring))
                            self.ssay(dialog)

                        elif lstring[0:2] == ["Your", "combat"]:
                            # 2024-07-26 19:01:05 Your combat improves to level 23! Seek a trainer to further your abilities.
                            level = int(lstring[5].strip('!'))
                            self.ssay(f"Congratulations.  You have reached Level {level}")
                            
                            # this will update the character tab
                            settings.set_config_key(
                            'level', level, cf='state.json'
                            )

                        elif lstring[0:3] == ["Your", "Siphon", "Speed"]:
                            # Your Siphon Speed has slowed the attack and movement speed of Prototype Oscillator while increasing your own!
                            if settings.get_toggle(settings.taggify('Speak Buffs')):
                                dialog = plainstring(" ".join(lstring))
                                self.ssay(dialog)

                        elif lstring[0:3] == ["Your", "Darkest", "Night"]:
                            # Your Darkest Night reduced the damage and chance to hit of Fallen Buckshot and all foes nearby.
                            h, m, s = timestr.split(':')
                            total_seconds = (int(h) * 3600) + (int(m) * 60) + int(s)

                            if total_seconds - self.previous_darkest >= DARKEST_SOAK:
                                if settings.get_toggle(settings.taggify('Speak Buffs')):
                                    dialog = plainstring("Darkest Night attached to " + " ".join(lstring[11:-4]))
                                    self.ssay(dialog)
                                    self.previous_darkest = total_seconds

                        elif lstring[0:4] == ["Shutting", "off", "Darkest", "Night"]:
                            # Shutting off Darkest Night.
                            if settings.get_toggle(settings.taggify('Speak Buffs')):
                                dialog = plainstring("Darkest Night detached")
                                self.ssay(dialog)

                        # single word things to speak, mostly clicky descriptions
                        elif lstring[0] in ["Something's", "In", "Jones", "This", "You've", "Where"]:
                            # Something's not right with this spot on the floor...
                            # This blotch of petroleum on the ground seems fresh, perhaps leaked by a 'zoombie' and a sign that they're near. You take a photo and send it to Watkins.
                            # You've found a photocopy of a highly detailed page from a medical notebook, with wildly complex notes about cybernetics. 
                            dialog = plainstring(" ".join(lstring))
                            if (settings.REPLAY and settings.SPEECH_IN_REPLAY) or not settings.REPLAY:
                                self.ssay(dialog)

                        elif len(lstring) >= 6 and lstring[-6:] == ["boosts", "the", "damage", "of", "your", "attacks!"]:
                            # siphon power
                            # The Just Chillin' boosts the damage of your attacks!
                            if settings.get_toggle(settings.taggify('Speak Buffs')):
                                dialog = plainstring(" ".join(lstring[1:]))  # This one is buggy, adds a "The" to the beginning.
                                self.ssay(dialog)

                        elif lstring[0] == "The":
                            if lstring[1] in ["bottom", "whiteboard", ]:
                                # The bottom of this empty box..
                                # The whiteboard appears to be...
                                dialog = plainstring(" ".join(lstring))
                                self.ssay(dialog)

                        elif len(lstring) >= 6 and lstring[-6:-4] == ['Twilight', 'Grasp']:
                            # Old McFahrty heals you with their Twilight Grasp for 22.02 health points.
                            if settings.get_toggle(settings.taggify('Speak Buffs')):
                                dialog = plainstring(" ".join(lstring[:-4]))
                                self.ssay(dialog)

                        elif len(lstring) >= 9 and lstring[-9:-4] == ['heals', 'you', 'with', 'their', 'Transfusion']:
                            # Just Chillin' heals you with their Transfusion for 92.22 health points.
                            if settings.get_toggle(settings.taggify('Speak Buffs')):
                                dialog = plainstring(" ".join(lstring[:-4]))
                                self.ssay(dialog)                        
                        else:
                            log.debug(f'tag "{lstring}" not classified.')
                            continue
                        #
                        # Team task completed.
                        # A new team task has been chosen.                           
            
                # we've exhausted to EOF
                time.sleep(0.25)


class Hero:
    # keep this update for cheap parlor tricks.
    columns = (
        "id",
        "name",
    )

    def __init__(self, hero_name):
        self.name = hero_name
        self.load_hero(hero_name)

    def load_hero(self, hero_name):
        with models.Session(models.engine) as session:
            hero = session.query(models.Hero).filter_by(name=hero_name).first()

        if hero is None:
            return self.create_hero(hero_name)

        self.id = hero.id
        
        for c in self.columns:
            setattr(self, c, getattr(hero, c))

    def create_hero(self, hero_name):
        with models.Session(models.engine) as session:
            hero = models.Hero(name=hero_name)
            session.add(hero)
            session.commit()

        # this is a disaster waiting to happen.
        return self.load_hero(hero_name)
