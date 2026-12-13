"""
Make sample clips of the voice effect presets, so you can hear them without
playing the game.

    venv\\Scripts\\python.exe effect_samples.py            every preset with Effects
    venv\\Scripts\\python.exe effect_samples.py Robot Demon  just these

Each run reads presets.json fresh, so the loop is: edit a preset, run this,
listen to effect_samples\\<Preset>.wav.

The plain line is spoken by ElevenLabs once and kept as
effect_samples\\_plain.wav; after that, runs cost nothing.  Delete that file to
have it spoken again (for a different voice or line, change the two settings
below first).
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
sys.path.insert(0, os.path.join(HERE, "cnv"))

SAMPLE_VOICE = "Adam - Dominant, Firm"
SAMPLE_LINE = "You dare intrude here, hero? You will not leave this place alive."
OUT_DIR = os.path.join(HERE, "effect_samples")
PLAIN = os.path.join(OUT_DIR, "_plain.wav")


def main():
    import numpy as np
    from scipy.io import wavfile
    import voicebox
    from voicebox.audio import Audio
    from voicebox.sinks import Distributor, WaveFile

    import cnv.lib.settings  # noqa: F401
    from cnv.database import models  # noqa: F401  (must load before the engines)
    import cnv.engines.elevenlabs as el
    from cnv.effects.base import registry as effect_registry

    os.makedirs(OUT_DIR, exist_ok=True)

    class Spoken(voicebox.tts.TTS):
        """Hands back audio we already have instead of asking a service."""
        def __init__(self, audio):
            self.audio = audio

        def get_speech(self, text):
            return self.audio

    def save(audio, effects, path):
        if os.path.exists(path):
            os.remove(path)
        voicebox.SimpleVoicebox(
            tts=Spoken(audio), effects=effects, sink=Distributor([WaveFile(path)])
        ).say(SAMPLE_LINE)

    if not os.path.exists(PLAIN):
        print("Asking ElevenLabs for the plain line (%d characters)..." % len(SAMPLE_LINE))
        el.ElevenLabs.get_voices(el.ElevenLabs)  # fills the voice name -> id cache
        tts = el.ttsElevenLabs(
            voice=SAMPLE_VOICE, model=el.DEFAULT_MODEL,
            stability=0.5, similarity_boost=0.0, style=0.0, use_speaker_boost=True,
        )
        save(tts.get_speech(SAMPLE_LINE), [], PLAIN)

    rate, data = wavfile.read(PLAIN)
    if data.dtype.kind == "i":
        data = data.astype(np.float32) / np.iinfo(data.dtype).max
    if data.ndim > 1:
        data = data.mean(axis=1)

    wanted = sys.argv[1:]
    import json
    with open(os.path.join(HERE, "presets.json")) as h:
        presets = json.load(h)

    for name, preset in presets.items():
        if not preset.get("Effects") or (wanted and name not in wanted):
            continue
        effects = []
        for fx in preset["Effects"]:
            editor = effect_registry.get_effect(fx["name"])(None)
            for key, value in fx.items():
                if key != "name" and key in editor.tkvars:
                    editor.tkvars[key].set(value)
            effects.append(editor.get_effect())
        path = os.path.join(OUT_DIR, name.replace(" ", "_") + ".wav")
        save(Audio(signal=data.copy(), sample_rate=rate), effects, path)
        print("wrote", path, "(" + ", ".join(fx["name"] for fx in preset["Effects"]) + ")")


if __name__ == "__main__":
    main()
