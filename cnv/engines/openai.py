import logging
import os
import tkinter as tk
from dataclasses import dataclass
from tkinter import ttk
from typing import Union

import customtkinter as ctk
import numpy as np
import voicebox
from openai import OpenAI, RateLimitError
from voicebox.audio import Audio
from voicebox.types import StrOrSSML

from cnv.lib import settings
from cnv.lib.settings import diskcache

from .base import MarkdownLabel, TTSEngine, registry, USE_SECONDARY

log = logging.getLogger(__name__)

OPENAI_KEY_FILE = "openai.key"

# The model that can be told how to say a line.  The older ones (tts-1,
# tts-1-hd) only read the text.
DEFAULT_MODEL = "gpt-4o-mini-tts"
OLDER_MODELS = ["tts-1", "tts-1-hd"]

class OpenAIAuthUI(ctk.CTkFrame):
    label = "OpenAI"
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        mdlabel = MarkdownLabel(
            self,
            text="[OpenAI](https://openai.com/) The quality of the OpenAI voices "
            "is really excellent.  Costs are on the high end at $0.015 per 1,000 "
            "input characters. ie: $15 per million characters\n"
            "It is easy to put a hard limit on how much you want to spend. "
            "The variety of voices is extremely limited (there are 6).  I think "
            "this is a great choice for the most important snippets of NPC dialog "
            "where having a few high quality unique voices in reserve pays off.",
            messages_enabled=False
        )
        mdlabel.pack(side="top", fill="x", expand=False)

        auth_settings = ctk.CTkFrame(self)
        auth_settings.columnconfigure(0, minsize=125, weight=0, uniform="baseconfig")
        auth_settings.columnconfigure(1, weight=2, uniform="baseconfig")

        ctk.CTkLabel(
            auth_settings,
            text="OpenAI API Key",
            anchor="e",
        ).grid(column=0, row=0, sticky='e')
        
        self.openai_key = tk.StringVar(value=self.get_openai_key())
        self.openai_key.trace_add('write', self.change_openai_key)
        
        ctk.CTkEntry(
            auth_settings,
            textvariable=self.openai_key,
            show="*"
        ).grid(column=1, row=0, sticky='ew')
        auth_settings.pack(side="top", fill="x", expand=True)

    def change_openai_key(self, a, b, c):
        with open(OPENAI_KEY_FILE, 'w') as h:
            h.write(self.openai_key.get())

    def get_openai_key(self):
        value = None

        if os.path.exists(OPENAI_KEY_FILE):
            with open(OPENAI_KEY_FILE, 'r') as h:
                value = h.read()
        return value


# female = ['alloy, 'nova', 'shimmer']
# male = ['echo', 'onyx']
# neutral = ['fable']
class MyOpenAI(TTSEngine):
    """
    OpenAI detects the incoming language; so in theory every voice works with every language.  I have doubts.
    """
    cosmetic = "OpenAI"
    key = "openai"
    auth_ui_class = OpenAIAuthUI

    config = (
        ('Voice Name', 'voice_name', "StringVar", "<unconfigured>", {}, "get_voice_names"),
        ('Voice Model', 'model', "StringVar", "<unconfigured>", {}, "get_models"),
        ('Speed', 'speed', "DoubleVar", 1.0, {'min': 0.25, 'max': 4.0, 'resolution': 0.25}, None),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # force the voice table to be populated
        self.get_voices()


    def get_models(self):
        all_models = diskcache(
            f"{self.key}_model"
        )
        if all_models is None:
            # only the default goes in the saved list: a new character gets
            # its model from that list, and should get this one
            all_models = diskcache(
                f"{self.key}_model", [
                    {'model': DEFAULT_MODEL},
                ]
            )
        names = [k['model'] for k in all_models]
        return names + [m for m in OLDER_MODELS if m not in names]

    def get_voices(self) -> list:
        all_voices = diskcache(
            f"{self.key}_voice_name"
        )

        if all_voices is None:
            all_voices = diskcache(
                f"{self.key}_voice_name", [
            {'voice_name': 'alloy', 'gender': 'Female'},
            {'voice_name': 'ash', 'gender': 'Male'},
            {'voice_name': 'ballad', 'gender': 'Male'},
            {'voice_name': 'coral', 'gender': 'Female'},
            {'voice_name': 'echo', 'gender': 'Male'},
            {'voice_name': 'fable', 'gender': 'Male'},
            {'voice_name': 'nova', 'gender': 'Female'},
            {'voice_name': 'onyx', 'gender': 'Male'},
            {'voice_name': 'sage', 'gender': 'Female'},
            {'voice_name': 'shimmer', 'gender': 'Female'},
            {'voice_name': 'verse', 'gender': 'Male'},
            ])

        return all_voices

    def get_voice_names(self, gender=None):
        all_voices = self.get_voices()

        out = set()
        for voice in all_voices:
            if self._gender_filter(voice):
                out.add(voice['voice_name'])

        out = sorted(list(out))

        if out:
            # voice_name = self.config_vars["voice_name"].get()
            # if voice_name not in out:
            #     # our currently selected voice is invalid.  Pick a new one.
            #     self.config_vars["voice_name"].set(out[0])
            return out
        else:
            return []    
    
    def get_tts(self):
        voice = self.override.get('voice_name', self.config_vars["voice_name"].get())
        model = self.override.get('model', self.config_vars["model"].get())
        if not model or model == "<unconfigured>":
            model = DEFAULT_MODEL

        # How to say it: only the newer model takes this; it goes beside the
        # text, not in it, so nothing is read out loud.
        instructions = ""
        if model.startswith("gpt-4o"):
            if self.category in (2, "player"):
                instructions = settings.PLAYER_DELIVERY
            elif self.category in (1, "npc"):
                instructions = settings.direction_as_sentence(
                    settings.get_accent_tag(self.name)
                )

        return ttsOpenAI(
            # api_key=self.api_key, 
            voice=voice,
            model=model,
            instructions=instructions,
        )


@dataclass
class ttsOpenAI(voicebox.tts.TTS):
    voice: str = "alloy"
    model: str = "tts-1"
    speed: float = 1.0
    # how the line should be said, for the models that can be told
    instructions: str = ""

    def get_openai_client(self):
        if hasattr(self, 'client'):
            return self.client
        
        if os.path.exists(OPENAI_KEY_FILE):
            with open(OPENAI_KEY_FILE) as h:
                openai_api_key = h.read().strip()

            client = OpenAI(api_key=openai_api_key)
            self.client = client
            return client
        else:
            log.warning(f"OpenAI Requires valid {OPENAI_KEY_FILE} file")

    def get_speech(self, text: StrOrSSML) -> Audio:
        client = self.get_openai_client()
        if client is None:
            # no key on this PC: use the second engine instead
            raise USE_SECONDARY

        extra = {}
        if self.instructions:
            # passed this way because the pinned openai package is older
            # than the "instructions" setting
            extra["extra_body"] = {"instructions": self.instructions}

        log.debug(f"self.voice: {self.voice}")      
        # PCM: Similar to WAV but containing the raw samples in 24kHz (16-bit
        # signed, low-endian), without the header.
        try:
            response = client.audio.speech.create(
                model=self.model,
                voice=self.voice,
                response_format="pcm",
                input=text,
                **extra
            )
        except RateLimitError as e:
            log.warning(f"OpenAI API rate limit exceeded: {e}")
            raise USE_SECONDARY

        except Exception as e:
            log.error(f"speech.create(model={self.model}, voice={self.voice}, response_format='pcm', input={text})")
            log.error(f"OpenAI TTS speech.create() error: {e}")
            raise

        try:
            samples = np.frombuffer(
                bytes(response.read()),
                dtype=np.int16
            )
        except Exception as e:
            log.error(f"OpenAI TTS PCM->NP error: {e}")
            raise

        try:
            from cnv.lib import usage
            usage.record_openai(self.model, len(text), len(samples) / 24000.0)
        except Exception as e:
            log.warning(f"Could not count OpenAI usage: {e}")

        try:
            v = voicebox.tts.utils.get_audio_from_samples(
                samples,
                24000
            )
        except Exception as e:
            log.error(f"OpenAI TTS Error converting samples to .wav: {e}")
            raise

        return level_audio(v)


# OpenAI's voices come out at very different levels ("sage" about 16 dB
# quieter than "nova"), so every clip is brought to this loudness (as
# matchlevel.loudness_db measures it): the middle of the player clips.
TARGET_LOUDNESS_DB = -20.0


def level_audio(audio):
    """The audio at TARGET_LOUDNESS_DB, never past full scale."""
    try:
        from cnv.effects.matchlevel import loudness_db
        signal = np.asarray(audio.signal, dtype=np.float32)
        if not len(signal):
            return audio
        signal = signal * 10 ** ((TARGET_LOUDNESS_DB - loudness_db(signal)) / 20)
        peak = float(np.max(np.abs(signal)))
        if peak > 0.99:
            signal = signal * (0.99 / peak)
        return audio.copy(signal=signal)
    except Exception as e:
        log.warning(f"Could not level the OpenAI clip: {e}")
        return audio

# add this class to the the registry of engines
registry.add_engine(MyOpenAI)

# A new character's voice and model are picked from the saved lists, so make
# sure they are there before anyone speaks (they are fixed lists, nothing is
# asked of OpenAI).  Without this the first new character got no voice.
try:
    MyOpenAI.get_voices(MyOpenAI)
    MyOpenAI.get_models(MyOpenAI)
except Exception as err:
    log.warning("Could not save the OpenAI voice and model lists: %s", err)