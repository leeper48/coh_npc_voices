
import logging
import tkinter as tk
from tkinter import ttk
import customtkinter as ctk
import hashlib
import threading
import cnv.lib.settings as settings
from cnv.lib import hd_textures
from cnv.lib.tooltip import Tip
from cnv.engines.base import registry as engine_registry

log = logging.getLogger(__name__)


# (name, default).  The default is what the speech side does while nothing
# is saved for it, so the box shows what is really in effect.
# Shown in groups, each box with a short label and the detail on hover:
# (saved name, default, label, what it does).  The saved name is what the
# rest of Sidekick reads, so it stays as it is when the label changes.
TOGGLE_GROUPS = [
    ("Voices", [
        ("Speak NPC", "on", "NPCs", "Voice what NPCs say in the NPC channel."),
        ("Speak Combat Lines", "on", "Combat Lines",
         "Enemies call out lines in a fight (the same enemy at most every 45 seconds)."),
        ("Speak Captions", "on", "Captions", "Voice the story captions shown on screen in missions."),
        ("Speak Zone Events", "on", "Zone Events", "Voice zone event announcements from the police band."),
        ("Speak Local", "on", "Local", "Voice the Local chat channel."),
        ("Speak Team", "on", "Team", "Voice the Team chat channel."),
        ("Speak SuperGroup", "on", "Supergroup", "Voice the Supergroup chat channel."),
        ("Speak League", "on", "League", "Voice the League chat channel."),
        ("Speak Tell", "on", "Tells", "Voice private tells to you."),
        ("Speak Broadcast", "on", "Broadcast", "Voice the Broadcast chat channel."),
        ("Announce Speaker", "off", "Say Who's Speaking",
         'Start each line with the speaker\'s name: "Alex says, ...".'),
        ("Fix Chat Typos", "on", "Fix Chat Typos", "Correct common typos in player chat before it is spoken."),
        ("Gamerspeak Expansion", "on", "Spell Out Shorthand",
         'Read shorthand in full: "DFB LF4M" becomes "Death From Below looking for 4 more".'),
        ("Filter Profanity", "on", "Filter Profanity", "Bleep out swear words in chat before it is spoken."),
        ("Persist player chat", "on", "Keep Player Clips",
         "Keep recordings of player chat. (Has no effect at the moment.)"),
        ("Acknowledge each win", "off", "Defeats", 'Say "You have defeated ..." for each enemy.'),
        ("Speak Buffs", "off", "Buffs", "Say the buffs you are given."),
        ("Speak Debuffs", "off", "Debuffs", "Say the debuffs put on you."),
        ("Speak Recharges", "off", "Recharges", "Say when a power has recharged."),
        ("Speak Levelup", "off", "Level Ups", "Say when you level up."),
        ("Speak Clues", "off", "Clues", "Say the clues you find in missions."),
        ("Speak Merits", "off", "Merits", "Say the merits you earn."),
        ("Speak Recipes", "off", "Recipes", "Say the recipes you get."),
        ("Speak Badges", "off", "Badges", "Say the badges you earn."),
        ("Team Changes", "off", "Team Changes", "Say when someone joins or leaves the team."),
        ("Snark", "off", "Snark", "Teasing remarks when you wake up in a hospital after a defeat."),
        ("Crash Countdown", "on", "Crash Countdown",
         "A spoken countdown before a power with a crash (such as Power Surge) wears off."),
    ]),
    ("Controller", [
        ("Lock Cursor With RB", "on", "RB Locks Cursor",
         "RB keeps the cursor on the main screen, so mouse look can't click into another program. "
         "Win+Insert or Ctrl+Insert frees it."),
        ("RB Brings Game to Front", "on", "RB Brings Game Forward", "RB brings City of Heroes to the front."),
        ("RB Moves Cursor to Top", "on", "RB Centers Cursor", "RB moves the cursor to the top middle of the screen, out of the way."),
        ("RB Snaps Camera Behind", "on", "RB Tap Snaps Camera",
         "A quick RB tap (under half a second, stick not moved) swings the camera behind your character."),
        ("Right Stick Release Moves Cursor to Top", "on", "Stick Release Centers Cursor",
         "Letting go of the right stick after a camera pan moves the cursor to the top middle (not while LT is held)."),
        ("Hold Cursor Still While Panning", "on", "Steady Cursor While Panning",
         "While the right stick pans, the cursor stays in a small square, so it never reaches a screen edge."),
        ("RB Pan Turns Off W Camera Snap", "on", "RB Pan Stops W Snap",
         "Holding RB and moving the right stick turns off the camera snap on W, once, until PageUp turns it back on."),
        ("Alt+End Turns Off W Camera Snap", "on", "Alt+End Stops W Snap",
         "Adds Alt+End to your key files: it turns off the camera snap on W until PageUp."),
        ("PageUp Snaps Camera Behind", "on", "PageUp Snaps Camera",
         "PageUp (the controller's Start) also swings the camera behind your character."),
        ("Load Binds With Ctrl+F at Login", "off", "Load Binds at Login",
         "Presses Ctrl+F a few seconds after a character logs in, to load its key file."),
        ("Smart Sentinel Button", "on", "Smart Sentinel",
         "Y (or Ctrl+F11) summons Voltaic Sentinel, and summons it again if a press switched it off."),
    ]),
]
# (name, default), as everything else reads them
TOGGLES = [(name, default) for _, group in TOGGLE_GROUPS for name, default, _, _ in group]


class EngineAuthentication(ctk.CTkTabview):
    """
    Collects tabs for configuring authentication for each of the TTS engines.  The 
    actual tab contents are provided by the engine(s).
    """

    def __init__(self, parent, *args, **kwargs):
        super().__init__(parent, *args, **kwargs)

        for _, engine_ui in engine_registry.engine_list():
            if engine_ui.auth_ui_class:
                                
                tab = self.add(name=engine_ui.auth_ui_class.label)
                # an engine's panel can be taller than the room left in
                # the window, so it scrolls rather than being cut off
                scroller = ctk.CTkScrollableFrame(tab, fg_color="transparent")
                scroller.pack(fill="both", expand=True)
                panel = engine_ui.auth_ui_class(scroller)
                panel.pack(fill="both", expand=True)
                

class ChannelToEngineMap(ctk.CTkFrame):
    """
    Allows the user to choose a primary and secondary for each channel.  _Current_ channels are
    npc, player and system.
    """
    tkdict = {}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        
        self.engine_priorities_header().pack(side="top", fill="x")
        for channel in ['npc', 'player', 'system']:
            self.engine_priorities_frame(channel).pack(side="top", fill="x")
              
    def engine_priorities_header(self):
        frame = ctk.CTkFrame(self)
        frame.columnconfigure(0, minsize=125, uniform="enginemap")
        frame.columnconfigure(1, weight=2, uniform="enginemap")
        frame.columnconfigure(2, weight=2, uniform="enginemap")
        frame.columnconfigure(3, weight=2, uniform="enginemap")

        for index, label in enumerate([
            '',
            'Primary Engine',
            'Secondary Engine',
            'Normalize Voices',
        ]):
            ctk.CTkLabel(
                frame,
                text=label,
                anchor="n",
            ).grid(column=index, row=0, sticky='n')
        
        return frame      

    def engine_priorities_frame(self, category):
        """
        the whole config frame for a particular category of entity within the game.
        npc/player/system
        """
        frame = ctk.CTkFrame(self)

        frame.columnconfigure(0, minsize=125, uniform="enginemap")
        frame.columnconfigure(1, weight=2, uniform="enginemap")
        frame.columnconfigure(2, weight=2, uniform="enginemap")
        frame.columnconfigure(3, weight=2, uniform="enginemap")

        ctk.CTkLabel(
            frame,
            text=f"{category}",
            anchor="e",
        ).grid(column=0, row=0, sticky='e')

        primary_engine = self.choose_engine(
            frame,
            self.get_tkvar(tk.StringVar, category, 'engine', 'primary', default='Disabled')
        )
        primary_engine.grid(column=1, row=0, sticky='n')

        secondary_engine = self.choose_engine(
            frame,
            self.get_tkvar(tk.StringVar, category, 'engine', 'secondary', default='Disabled')
        )
        secondary_engine.grid(column=2, row=0, sticky='n')

        self.normalize_prompt_frame(
            frame, category
        ).grid(column=3, row=0, sticky='n')

        return frame

    def polymorph(self, a, b, c):
        """
        Given a config change through the UI, persist it.  Easy.
        """
        for key in self.tkdict:
            value = self.tkdict[key].get()
            # settings is smart enough to only write to disk when there is
            # a change so this is much better than worst case.
            settings.set_config_key(key, value)
        return

    def get_tkvar(self, tkvarClass, category, system, tag, default: str | bool = False):
        """
        There is a tkvarClass instance located at category/system/tag.
        Instantiate it, give it the right value, hand it back.
        """
        key = f'{category}_{system}_{tag}'
        tkvar = self.tkdict.get(key)
        if tkvar is None:
            tkvar = tkvarClass(
                value=settings.get_config_key(key, default)  # False is sus.
            )
            tkvar.trace_add(
                'write', self.polymorph
            )
            self.tkdict[key] = tkvar

        return tkvar
        
    def choose_engine(self, parent, engine_var):
        frame = ctk.CTkFrame(parent)

        default_engine_combo = ctk.CTkComboBox(
            frame, 
            variable=engine_var,
            state='readonly',
            values=[e.cosmetic for (_, e) in engine_registry.engine_list()]
        )
        default_engine_combo.grid(column=1, row=0)

        return frame

    # WTF do you think you are doing!?!  What is this shit?
    def change_default_engine(self, a, b, c):
        settings.set_config_key(
            'DEFAULT_ENGINE',
            self.default_engine.get()
        )

    def change_default_engine_normalize(self, a, b, c):
        settings.set_config_key(
            'DEFAULT_ENGINE_NORMALIZE',
            self.default_engine_normalize.get()
        )

    def change_default_player_engine(self, a, b, c):
        settings.set_config_key(
            'DEFAULT_PLAYER_ENGINE',
            self.default_player_engine.get()
        )        

    def change_default_player_engine_normalize(self, a, b, c):
        settings.set_config_key(
            'DEFAULT_PLAYER_ENGINE_NORMALIZE',
            self.default_player_engine_normalize.get()
        )

    def normalize_prompt_frame(self, parent, category):
        """
        frame with ui for per-channel configuration of the normalize feature
        """
        frame = ctk.CTkFrame(parent)

        ctk.CTkCheckBox(
            frame,
            text='',
            variable=self.get_tkvar(tk.BooleanVar, category, 'engine', 'normalize')
        ).grid(column=0, row=0, sticky='n')
        return frame


class SpeakingToggles(ctk.CTkFrame):
    """The switches, a heading over each group; the detail is on hover."""

    COLUMN_COUNT = 4

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.toggles = {}
        for col in range(self.COLUMN_COUNT):
            self.grid_columnconfigure(col, weight=1)

        row = 0
        for heading, group in TOGGLE_GROUPS:
            ctk.CTkLabel(
                self, text=heading, font=ctk.CTkFont(weight="bold"), anchor="w"
            ).grid(column=0, row=row, columnspan=self.COLUMN_COUNT, sticky="w", pady=(8, 2))
            row += 1
            for index, (toggle_name, default, label, tip) in enumerate(group):
                tag = settings.taggify(toggle_name)
                self.toggles[tag] = tk.StringVar(
                    value="on" if settings.get_toggle(tag, default) else "off"
                )
                box = ctk.CTkCheckBox(
                    self,
                    # a click saves this box only: saving them all would also
                    # save boxes never touched, as shown
                    command=lambda tag=tag: self.toggle(tag),
                    text=settings.title_case(label),
                    variable=self.toggles[tag],
                    onvalue="on",
                    offvalue="off",
                )
                box.grid(column=index % self.COLUMN_COUNT, row=row, sticky="w", pady=1)
                Tip(box, tip)
                if index % self.COLUMN_COUNT == self.COLUMN_COUNT - 1:
                    row += 1
            if len(group) % self.COLUMN_COUNT:
                row += 1

    def toggle(self, tag):
        settings.set_toggle(tag, self.toggles[tag].get())


class UpscaledTextures(ctk.CTkFrame):
    """
    One switch, shown only on a PC with the textures built: on/off runs the
    texture project's toggle script, which refuses while the game runs.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.state = tk.StringVar(value="off")
        self.heading = ctk.CTkLabel(self, text="Textures", font=ctk.CTkFont(weight="bold"), anchor="w")
        self.heading.grid(column=0, row=0, columnspan=2, sticky="w", pady=(8, 2))
        self.box = ctk.CTkCheckBox(
            self, text=hd_textures.LABEL, variable=self.state,
            onvalue="on", offvalue="off", command=self.switch,
        )
        self.box.grid(column=0, row=1, sticky="w")
        Tip(self.box, hd_textures.TIP)
        self.note = ctk.CTkLabel(self, text="")
        self.note.grid(column=1, row=1, sticky="w", padx=10)
        # hidden until the script says this PC has the textures
        self.heading.grid_remove()
        self.box.grid_remove()
        self.note.grid_remove()
        self.ask("status")

    def ask(self, action):
        self.box.configure(state="disabled")
        self.result = None
        # the script runs on its own thread; the window picks up its answer
        # (tk can't be called from another thread, nor before its main loop
        # runs, which the first answer can beat)
        def work():
            self.result = hd_textures.run(action)
        threading.Thread(target=work, daemon=True).start()
        self.after(200, self.collect)

    def collect(self):
        if self.result is None:
            self.after(200, self.collect)
            return
        self.show(*self.result)

    def show(self, state, code, message):
        if state not in ("on", "off"):
            # no script or no textures on this PC: no switch
            self.heading.grid_remove()
            self.box.grid_remove()
            self.note.grid_remove()
            return
        self.heading.grid()
        self.box.grid()
        self.note.grid()
        self.state.set(state)
        self.box.configure(state="normal")
        if code == 1:
            self.note.configure(text=message)
        elif code == 0 and message == "":
            self.note.configure(text="")

    def switch(self):
        wanted = self.state.get()
        self.note.configure(text="")
        self.ask(wanted)


class DirectoryChoices(ctk.CTkFrame):

    def save_config(self, *args):
        logdir = self.logdir.get()
        clip_library_dir = self.clip_library_dir.get()
        
        log.debug(f'Persisting setting {logdir=};{clip_library_dir=}')
        settings.set_config_key('logdir', logdir)
        settings.set_config_key('clip_library_dir', clip_library_dir)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.logdir = tk.StringVar(
            value=settings.get_config_key('logdir', default='')
        )
        # too much magic?  when you change the stringvar, it saves the new value to the config file.
        self.logdir.trace_add(
            'write', 
            lambda var_name, index, mode: settings.set_config_key('logdir', self.logdir.get())
        )

        self.clip_library_dir = tk.StringVar(
            value=settings.get_config_key('clip_library_dir', default='')
        )
        # self.clip_library_dir.trace_add('write', self.save_config)
        self.clip_library_dir.trace_add(
            'write', 
            lambda var_name, index, mode: settings.set_config_key('clip_library_dir', self.clip_library_dir.get())
        )
        
        # wide directory name display
        self.columnconfigure(1, weight=4)
        
        # short button
        self.columnconfigure(2, weight=1)

        ctk.CTkEntry(
            self, 
            textvariable=self.logdir
        ).grid(column=1, row=0, sticky="ew")
         
        ctk.CTkButton(
            self,
            text="COH Log Dir",
            command=lambda: self.logdir.set(tk.filedialog.askdirectory())
        ).grid(column=2, row=0, sticky="w")

        ctk.CTkEntry(
            self, 
            textvariable=self.clip_library_dir
        ).grid(column=1, row=1, sticky="ew")
         
        ctk.CTkButton(
            self,
            text="Set Clip Library Dir",
            command=lambda: self.clip_library_dir.set(tk.filedialog.askdirectory())
        ).grid(column=2, row=1, sticky="w")


class ConfigurationTab(tk.Frame):
  
    def __init__(self, parent, event_queue, speaking_queue, *args, **kwargs):
        super().__init__(parent, *args, **kwargs)
        # a plain tk frame is light by default; match the rest of the app
        light, dark = ctk.ThemeManager.theme["CTkFrame"]["fg_color"]
        self.configure(bg=dark if ctk.get_appearance_mode() == "Dark" else light)
        
        DirectoryChoices(self).pack(side="top", fill="x")

        ChannelToEngineMap(self).pack(side="top", fill="x")
        SpeakingToggles(self).pack(side="top", fill="x")
        UpscaledTextures(self).pack(side="top", fill="x")
        EngineAuthentication(
            self,
        ).pack(side="top", fill="both", expand=True)
        