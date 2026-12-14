import logging
import os
import random
import tempfile
import tkinter as tk
from dataclasses import dataclass, field
from tkinter import ttk
from typing import Union

import customtkinter as ctk
import elevenlabs
import httpx
from elevenlabs.core.api_error import ApiError
import voicebox
from elevenlabs.client import ElevenLabs as ELABS
from voicebox.audio import Audio
from voicebox.types import StrOrSSML

import cnv.database.models as models
import cnv.lib.audio as audio
import cnv.lib.settings as settings
import cnv.lib.usage as usage

from .base import MarkdownLabel, TTSEngine, registry

log = logging.getLogger(__name__)

class ElevenLabsAuthUI(ctk.CTkFrame):
    label = "ElevenLabs"
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        mdlabel = MarkdownLabel(
            self,
            text="[ElevenLabs](https://elevenlabs.io/) is a leading edge company focused on providing "            
            "top quality text to speech technology.  A free account provides 10,000 characters "
            "of text-to-speech.  When it runs out we can automatically toggle over to your "
            "secondary voice provider.  Don't like the drop in quality?  Elevenlabs "
            "[pricing](https://elevenlabs.io/pricing) is premium but not unreasonable.\n"
            "Supporting using your voice clone as your own playback voice "
            "is surpisingly close to easy.\n"
            "* Create an account\n"
            "* login to it\n"
            "* In the bottom left corner, click yourself\n"
            "* Choose *'Profile + API key'*",
            messages_enabled=False
        )
        mdlabel.pack(side="top", fill="x", expand=False)

        auth_settings = ctk.CTkFrame(self)
        auth_settings.columnconfigure(0, minsize=125, weight=0, uniform="baseconfig")
        auth_settings.columnconfigure(1, weight=2, uniform="baseconfig")

        ctk.CTkLabel(
            auth_settings,
            text="ElevenLabs API Key",
            anchor="e",
            # style='EngineAuth.TLabel'
        ).grid(column=0, row=0, sticky='e')
        
        self.elevenlabs_key = tk.StringVar(value=self.get_elevenlabs_key())
        self.elevenlabs_key.trace_add('write', self.change_elevenlabs_key)
        ctk.CTkEntry(
            auth_settings,
            textvariable=self.elevenlabs_key,
            show="*"
        ).grid(column=1, row=0, sticky='ew')
        auth_settings.pack(side="top", fill="x", expand=True)

    def change_elevenlabs_key(self, a, b, c):
        with open("eleven_labs.key", 'w') as h:
            h.write(self.elevenlabs_key.get())

    def get_elevenlabs_key(self):
        keyfile = 'eleven_labs.key'
        value = None

        if os.path.exists(keyfile):
            with open(keyfile, 'r') as h:
                value = h.read()
        return value


def get_elevenlabs_key():
    if os.path.exists("./eleven_labs.key"):
        with open("./eleven_labs.key") as h:
            return h.read().strip()
    return None


# One connection to ElevenLabs, kept open and shared by every line (it is
# safe to use from several threads).  Opening a new secure connection for
# each line cost about half a second before ElevenLabs even started.
_http = None


def get_http():
    global _http
    if _http is None:
        _http = httpx.Client(
            base_url="https://api.elevenlabs.io",
            timeout=httpx.Timeout(120, connect=15),
            limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=600),
        )
    return _http


def get_elevenlabs_client():
    if os.path.exists("./eleven_labs.key"):
        with open("./eleven_labs.key") as h:
            # umm, I can't do that, can I?
            elvenlabs_api_key = h.read().strip()

        # https://github.com/elevenlabs/elevenlabs-python/blob/main/src/elevenlabs/client.py#L42
        client = ELABS(api_key=elvenlabs_api_key)
        return client
    else:
        log.warning("Elevenlabs Requires valid eleven_labs.key file")


# Used when a voice has no model saved yet, and always offered in the list.
DEFAULT_MODEL = 'eleven_v4'

# Offered when ElevenLabs can't be asked for its model list (no key yet, or
# the request failed).
FALLBACK_MODELS = [
    DEFAULT_MODEL,
    'eleven_v3',
    'eleven_turbo_v2_5',
    'eleven_flash_v2_5',
]

# The model list from ElevenLabs, fetched once per run.
_fetched_models = None

# When Sidekick gives a brand-new character a voice it doesn't ask the engine
# what the choices are; it reads this cache and picks one at random.  It must
# always exist (creation fails without it), and holding only the default means
# new characters start on the default model.
models.diskcache('elevenlabs_model', [{'model': DEFAULT_MODEL}])


class InvalidVoiceException(Exception):
    """
    Raised when the voice requested is not available.
    """
    def __init__(self, message):
        super().__init__(message)
        self.message = message


class ElevenLabs(TTSEngine):
    """
    Elevenlabs detects the incoming language; so in theory every voice works with every language.  I have doubts.
    """
    cosmetic = "Eleven Labs"
    key = "elevenlabs"
    api_key = None
    auth_ui_class = ElevenLabsAuthUI

    # we describe the data, how that translated into widgets is in TTSEngine
    config = (
        ('Voice Name', 'voice_name', "StringVar", "<unconfigured>", {}, "get_voice_names"),
        ('Model', 'model', "StringVar", DEFAULT_MODEL, {}, "get_models"),
        ('Stability', 'stability', "DoubleVar", 0.5, {'min': 0, 'max': 1, 'resolution': 0.025}, None),
        ('Similarity Boost', 'similarity_boost', "DoubleVar", 0, {'min': 0, 'max': 1, 'resolution': 0.025}, None),
        ('Style', 'style', "DoubleVar", 0.0, {'min': 0, 'max': 1, 'resolution': 0.025}, None),
        ('Speaker Boost', 'use_speaker_boost', "BooleanVar", True, {}, None)
    )

    def get_voice_names(self, gender=None):
        """
        PSA, I know there is a lot of gender in this code.  The intention is to
        better guess which voice from an assortment of voices aligns with the
        expections of the person playing the game.  Adding voices in games is a
        great power and it comes with a great responsibility.

        Make lord recluse sound like a little girl? give statesman a heavy lisp?
        all the 5th column a strong german accent? all the street punks an
        enthic voice?
        
        This is a weapon.  To avoid weilding it we set a simple rule. The goal
        is the voice that best presents a realistic interpretation of what each
        character ought to sound like based on the description, appearance and
        dialog. 

        TODO: we need to add a 'cache expire' button on the config for each of
        primary/secondary.
        """
        all_voices = self.get_voices()

        if gender and not hasattr(self, 'gender'):
            self.gender = gender
        
        # log.info(f'ElevenLabs get_voice_name({gender=}) ({self.gender})')
        out = set()
        for voice in all_voices:
            if self._gender_filter(voice):
                out.add(voice['voice_name'])
        
        out = sorted(list(out))

        # chosen_voice = self.config_vars["voice_name"].get()
        
        if out:
            # if chosen_voice not in out:
            #     # our currently selected voice is invalid.  Pick a new one.
            #     log.error(
            #         'Expected voice %s not in available voices %s',
            #         chosen_voice, out
            #     )
            #     new_voice = random.choice(out)
            #     log.error(f'Invoking {self.config_vars["voice_name"]}.set({new_voice})')
            #     self.config_vars["voice_name"].set(new_voice)

            #     log.info('Changed voice to %s', self.config_vars["voice_name"].get())
                # raise InvalidVoiceException('Invalid voice selection: %s' % self.config_vars["voice_name"].get())
            return out
        else:
            return []

    def get_models(self):
        """
        The text-to-speech models this account can use, as model ids.  Asked
        of ElevenLabs once per run; a fixed list when that isn't possible.
        """
        global _fetched_models

        if _fetched_models is None:
            try:
                client = get_elevenlabs_client()
                if client is not None:
                    _fetched_models = [
                        m.model_id for m in client.models.get_all()
                        if m.can_do_text_to_speech
                    ]
            except Exception as err:
                log.warning('Could not get the ElevenLabs model list: %s', err)

        out = list(_fetched_models or FALLBACK_MODELS)
        if DEFAULT_MODEL not in out:
            out.insert(0, DEFAULT_MODEL)
        return out

    def get_voices(self):
        all_voices = models.diskcache(f'{self.key}_voice_name')

        if all_voices is None:
            client = get_elevenlabs_client()
            all_raw_voices = client.voices.get_all()

            all_voices = []
            for voice in all_raw_voices.voices:
                # log.info(f"{voice=}")
                all_voices.append({
                    'id': voice.voice_id,
                    'voice_name': voice.name,
                    # some voices have no gender label; don't lose the whole list over it
                    'gender': ((voice.labels or {}).get('gender') or '').title()
                })
       
            # log.info(all_voices)
            models.diskcache(f'{self.key}_voice_name', all_voices)

        # library voices used without adding them to the account
        known = {voice['voice_name'] for voice in all_voices}
        missing = [v for v in settings.library_voices() if v['voice_name'] not in known]
        if missing:
            all_voices = list(all_voices) + missing
            models.diskcache(f'{self.key}_voice_name', all_voices)

        return all_voices

    def get_tts(self):
        # voice is an elevenlabs.Voice instance,  We need input from the user
        # so we add a choice field the __init__
        # model : :class:`elevenlabs.Model` instance, or a string representing the model ID.

        # settings comments from https://elevenlabs.io/docs/speech-synthesis/voice-settings
        voice_name = self.override.get('voice_name', self.config_vars["voice_name"].get())
        
        # The stability slider determines how stable the voice is and the
        # randomness between each generation. Lowering this slider introduces a
        # broader emotional range for the voice. As mentioned before, this is
        # also influenced heavily by the original voice. Setting the slider too
        # low may result in odd performances that are overly random and cause
        # the character to speak too quickly. On the other hand, setting it too
        # high can lead to a monotonous voice with limited emotion.
        stability = self.override.get('stability', self.config_vars["stability"].get())

        # "similarity_boost" corresponds to"Clarity + Similarity Enhancement" in the web app 
        similarity_boost = self.override.get('similarity_boost', self.config_vars["similarity_boost"].get())

        # With the introduction of the newer models, we also added a style
        # exaggeration setting. This setting attempts to amplify the style of
        # the original speaker. It does consume additional computational
        # resources and might increase latency if set to anything other than 0.
        # It’s important to note that using this setting has shown to make the
        # model slightly less stable, as it strives to emphasize and imitate the
        # style of the original voice. In general, we recommend keeping this
        # setting at 0 at all times.
        style = self.override.get('style', self.config_vars["style"].get())

        # This is another setting that was introduced in the new models. The
        # setting itself is quite self-explanatory – it boosts the similarity to
        # the original speaker. However, using this setting requires a slightly
        # higher computational load, which in turn increases latency. The
        # differences introduced by this setting are generally rather subtle.
        use_speaker_boost = self.override.get('use_speaker_boost', self.config_vars["use_speaker_boost"].get())

        model = self.override.get('model', self.config_vars["model"].get())
        if not model or model == "<unconfigured>":
            model = DEFAULT_MODEL

        # NPCs from some groups speak with an accent, asked for with a tag in
        # front of the line.  Only the newer models act on a tag; the older
        # ones would read it out loud.
        accent_tag = ""
        if self.category in (1, "npc") and model.startswith(("eleven_v3", "eleven_v4")):
            accent_tag = settings.get_accent_tag(self.name, voice_name=voice_name)
        
        # log.info(f'Creating ttsElevenLab(<api_key>, voice={voice_name}, model={model})')
        return ttsElevenLabs(
            api_key=self.api_key, 
            stability=stability,
            similarity_boost=similarity_boost,
            style=style,
            use_speaker_boost=use_speaker_boost,
            voice=voice_name,
            model=model,
            accent_tag=accent_tag
        )


@dataclass
class ttsElevenLabs(voicebox.tts.TTS):
    """
    There was an API update in the elevenlabs client that broke the built in voicebox support.
    """
    api_key: str = None
    voice: Union[str, elevenlabs.Voice] = field(default_factory=lambda: elevenlabs.DEFAULT_VOICE)
    model: Union[str, elevenlabs.Model] = DEFAULT_MODEL
    stability: float = 0.71
    similarity_boost: float = 0.5
    style: float = 0.0
    use_speaker_boost : bool = True
    # a direction such as "[thick, heavy German accent] ", put in front of the text
    accent_tag: str = ""

    def voice_name_to_id(self, voice_name):
        voice_name = voice_name.strip()
        for voice in models.diskcache('elevenlabs_voice_name'):
            if voice['voice_name'] == voice_name:
                return voice['id']
        for voice in settings.library_voices():
            if voice['voice_name'] == voice_name:
                return voice['id']

        log.error('Unknown voice:  %s', voice_name)

    def get_speech(self, text: StrOrSSML) -> Audio:
        # https://github.com/elevenlabs/elevenlabs-python/blob/main/src/elevenlabs/client.py#L118
        # default response is an iterator providing an mp3_44100_128.
        #
        # I tried asking 11labs for a PCM response (wav),so we don't need to decompress an mp3
        # but the PCM wav format returned by 11labs isn't direcly compatible with the 
        # wav format that the python wave library known how to open.
        log.debug(f"self.voice: {self.voice}")
        
        voice_id = self.voice_name_to_id(self.voice)

        # Asked for directly rather than through the library: this version of
        # it can't send what the newer models (eleven_v4) accept, and it
        # throws away the reply's "character-cost", which says what the line
        # cost in credits.
        tag = self.accent_tag
        if settings.is_death_call(text):
            # the accent stays (calmed where it must be); the dying delivery
            # replaces the usual one
            tag = settings.death_accent(tag)
            for usual in (settings.ENEMY_DELIVERY_TAG, settings.NPC_DELIVERY_TAG):
                tag = tag.replace(usual, "")
            tag += settings.DEATH_DELIVERY_TAG
        sent = tag + text
        voice_settings = {
            "stability": self.stability,
            "similarity_boost": self.similarity_boost,
            "style": self.style,
            "use_speaker_boost": self.use_speaker_boost,
        }
        response = get_http().post(
            "/v1/text-to-speech/%s" % voice_id,
            params={"output_format": "mp3_44100_128"},
            headers={"xi-api-key": get_elevenlabs_key() or ""},
            json={
                "text": sent,
                "model_id": self.model,
                "voice_settings": {k: v for k, v in voice_settings.items() if v is not None},
            },
            timeout=120,
        )
        if response.status_code != 200:
            try:
                body = response.json()
            except ValueError:
                body = {"detail": response.text}
            # the same error the library raises, so a used-up quota still
            # switches to the secondary engine
            raise ApiError(status_code=response.status_code, body=body)

        with tempfile.NamedTemporaryFile() as tmp:
            tmp.close()
            # start with an mp3 file
            mp3filename = tmp.name + ".mp3"
            with open(mp3filename, "wb") as handle:
                handle.write(response.content)
            # the request went through: this is what it cost
            try:
                credits = int(response.headers.get("character-cost"))
            except (TypeError, ValueError):
                credits = None
            usage.record(len(sent), credits)

            return audio.mp3file_to_Audio(mp3filename)

# add this class to the the registry of engines
registry.add_engine(ElevenLabs)