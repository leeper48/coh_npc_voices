import logging

import numpy as np
import voicebox

from cnv.effects.base import (
    registry,
    EffectParameterEditor,
    LScale,
)

log = logging.getLogger(__name__)


def loudness_db(signal):
    """How loud the voice is: the level of the parts that aren't near silence."""
    signal = np.asarray(signal, dtype=np.float64)
    size = 1024
    if len(signal) < size:
        level = np.sqrt(np.mean(signal ** 2)) if len(signal) else 0.0
        return 20 * np.log10(max(level, 1e-9))
    frames = signal[:len(signal) // size * size].reshape(-1, size)
    levels = np.sqrt((frames ** 2).mean(axis=1))
    voiced = levels[levels > levels.max() * 0.1]
    return 20 * np.log10(max(np.sqrt(np.mean(voiced ** 2)), 1e-9))


class MatchLevelEffect(voicebox.effects.Effect):
    """
    Brings the voice back to the loudness it had before the effects (plus
    offset_db).  The loudness to match is set by whoever builds the chain:
    voice_builder gives it the voice as it came from the voice service.
    Without one it changes nothing.
    """

    def __init__(self, offset_db=0.0):
        self.offset_db = offset_db
        self.reference_db = None  # set before the chain runs
        self.source = None        # or: something with a .level_db, read when it runs

    def apply(self, audio):
        reference = self.reference_db
        if reference is None and self.source is not None:
            reference = getattr(self.source, "level_db", None)
        if reference is None:
            return audio
        signal = np.asarray(audio.signal, dtype=np.float32)
        gain = 10 ** ((reference + self.offset_db - loudness_db(signal)) / 20)
        signal = signal * gain
        peak = float(np.max(np.abs(signal))) if len(signal) else 0.0
        if peak > 0.99:
            # never past full scale: a little quieter rather than clipped
            signal = signal * (0.99 / peak)
        return audio.copy(signal=signal)


class MatchLevel(EffectParameterEditor):
    label = "Match Level"
    desc = ("Keeps the voice as loud as it was before the effects, however "
            "much they changed it.  Put it last.")

    def __init__(self, parent, *args, **kwargs):
        super().__init__(parent, *args, **kwargs)

        LScale(
            self,
            pname="offset_db",
            label='Louder or Quieter (dB)',
            desc="",
            default=0.0,
            from_=-12,
            to=12,
            digits=1,
            resolution=0.5
        ).pack(side='top', fill='x', expand=True)

    def get_effect(self):
        return MatchLevelEffect(offset_db=self.tkvars['offset_db'].get())


registry.add_effect('Match Level', MatchLevel)
