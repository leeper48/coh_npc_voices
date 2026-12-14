import tkinter as tk

import customtkinter as ctk

import cnv.lib.settings as settings


class MasterVolume(ctk.CTkFrame):
    """
    Playback volume sliders: everything Sidekick says, and death calls (on
    top of that).  Saved in config.json; the speech side reads them as each
    line plays, so a change is heard on the next line.  On the Character tab.
    """
    SLIDERS = (
        ("Master Volume", settings.MASTER_VOLUME_KEY),
        ("Death Call Volume", settings.DEATH_CALL_VOLUME_KEY),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.values = {}
        self.labels = {}
        self.pending = None
        # one row each, so both fit a narrow window
        self.grid_columnconfigure(1, weight=1)
        for row, (label, key) in enumerate(self.SLIDERS):
            ctk.CTkLabel(self, text=label).grid(column=0, row=row, sticky="w", padx=(10, 6), pady=3)
            value = tk.DoubleVar(value=settings.get_volume(key))
            self.values[key] = value
            ctk.CTkSlider(
                self, from_=0, to=1, number_of_steps=20, variable=value,
                command=lambda _value, key=key: self.changed(key),
            ).grid(column=1, row=row, sticky="ew", pady=3)
            self.labels[key] = ctk.CTkLabel(self, width=44, anchor="w")
            self.labels[key].grid(column=2, row=row, sticky="w", padx=(6, 10))
            self.show(key)

    def show(self, key):
        self.labels[key].configure(text=f"{round(self.values[key].get() * 100)}%")

    def changed(self, key):
        self.show(key)
        # saved once the slider stops moving, not on every step of a drag
        if self.pending is not None:
            self.after_cancel(self.pending)
        self.pending = self.after(300, self.save)

    def save(self):
        self.pending = None
        for key, value in self.values.items():
            if abs(settings.get_volume(key) - value.get()) > 0.001:
                settings.set_volume(key, value.get())
