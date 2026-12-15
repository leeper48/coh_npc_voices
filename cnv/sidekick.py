"""
There is more awesome to be had.
"""
import argparse
import ctypes
import logging
import multiprocessing
import os
import time
import random
import sys
from datetime import datetime, timedelta

if __name__ == '__main__':
    # Data another PC has shared is brought in here, before anything below
    # opens voices.db or reads the settings.  (Not in the worker processes,
    # which load this file under another name.)
    from cnv.lib import sync
    sync.receive()

import colorama
import customtkinter as ctk
from tabs import (
    # automation,
    character,
    configuration,
    macros,
    translation,
    patterns,
    voices,
    # logview,
    upgrade
)

import cnv.lib.settings as settings
import cnv.logger
from cnv.database import models
from cnv.lib.proc import send_chatstring

# this unlinks us from python so windows will
# use our icon instead of the python icon in the
# taskbar.
myappid = u'fun.side.projects.sidekick.1.0'
ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(myappid)

log = logging.getLogger(__name__)
EXIT = False

class MainTabView(ctk.CTkTabview):
    def __init__(self, master, event_queue, speaking_queue, log_queue, **kwargs):
        kwargs["height"] = 1024  # this is really more like maxheight
        #kwargs['border_color'] = "darkgrey"
        #kwargs['border_width'] = 2
        kwargs['anchor'] = 'nw'
        super().__init__(master, **kwargs)

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.tabdict = {}

        for tablabel, tabobj, args in (
            # ('Log', logview.LogTab, (event_queue, speaking_queue, log_queue)),
            ('Character', character.CharacterTab, (event_queue, speaking_queue)),
            ('Voices', voices.VoicesTab, (event_queue, speaking_queue)), 
            ('Configuration', configuration.ConfigurationTab, (event_queue, speaking_queue)),
            ('Patterns', patterns.PatternsTab, (event_queue, speaking_queue)),
            ('Translation', translation.TranslationTab, (event_queue, speaking_queue)),
            ('Macros', macros.MacrosTab, (event_queue, speaking_queue)),
            # ('Automation', automation.AutomationTab, (event_queue, speaking_queue)),
            # ('Upgrade', upgrade.UpgradeTab, (event_queue, speaking_queue)),
        ):
            ctkframe = self.add(tablabel)
            ctkframe.grid_columnconfigure(0, weight=1)
            ctkframe.grid_rowconfigure(0, weight=1)
            
            self.tabdict[tablabel] = tabobj(ctkframe, *args)
            self.tabdict[tablabel].grid(column=0, row=0, sticky='nsew')


# Windows groups taskbar buttons by this name: the same as on the Sidekick VO
# shortcut, so the running window joins the pinned button rather than
# showing as Python.
APP_ID = "SidekickVO.CityOfHeroesVoices"


def main():
    log.debug('main() START')
    colorama.init()
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception as err:
        log.debug('No taskbar identity: %s', err)
    root = ctk.CTk()

    event_queue = multiprocessing.SimpleQueue()
    speaking_queue = multiprocessing.SimpleQueue()
    
    log_queue = multiprocessing.Queue()
    log.info('Creating log queue: %s', log_queue)

    for msg in random.choices([
        "Returning to Paragon City",
        "Back so soon?",
        "Go get em' Tiger",
        "and then she said, it's a duck!",
        "quiet, stop talking, he is here.",
    ], weights=(75, 10, 10, 5, 2)):
        speaking_queue.put(
            ('narrator', msg, "system")
        )

    def on_closing():
        global EXIT
        EXIT = True
        log.info('Exiting...')
        # The log-reading worker never ends by itself, and Python waits for
        # it before exiting, which left the window frozen.  End it first.
        for child in multiprocessing.active_children():
            child.terminate()
        # share what changed here with the other PCs; the window goes first
        # so it doesn't sit there looking stuck while files are copied
        try:
            root.withdraw()
            root.update()
            from cnv.lib import sync
            sync.send('Sidekick closed')
        except Exception as err:
            log.warning('Sync: could not send on closing: %s', err)
        event_queue.close()
        speaking_queue.close()
        log_queue.close()
        sys.exit()

    root.protocol("WM_DELETE_WINDOW", on_closing)
    
    root.iconbitmap(
        os.path.join(
            os.path.dirname(__file__),
            "sidekick.ico"
        )
    )

    # tall enough for the Configuration tab's engine panels, but never
    # taller than the screen has room for
    scaling = ctk.ScalingTracker.get_window_scaling(root) or 1
    room = int(root.winfo_screenheight() / scaling) - 110
    root.geometry("720x%d+200+40" % max(640, min(900, room)))
    root.resizable(True, True)
    from cnv.lib.version import VERSION
    root.title("Sidekick VO " + VERSION)
   
    root.grid_columnconfigure(0, weight=1)
    root.grid_rowconfigure(0, weight=1)
    
    buffer = ctk.CTkFrame(root)
    buffer.grid_columnconfigure(0, weight=1)
    buffer.grid_rowconfigure(0, weight=1)
    
    mtv = MainTabView(
        buffer, 
        event_queue=event_queue,
        speaking_queue=speaking_queue,
        log_queue=log_queue
    )
    mtv.grid(
        column=0, row=0, sticky="new"
    )
    buffer.grid(column=0, row=0, sticky="nsew")
    
    # in the mainloop we want to know if event_queue gets a new
    # entry.
    last_character_update = None
    
    # update the graph(s) this often
    update_frequency = timedelta(minutes=1)

    # Alt+V shows and hides the window, from the game too
    from cnv.lib import hotkey
    hotkey.start()
    # RB locks the cursor to the main screen, Win+Insert / Ctrl+Insert free it
    from cnv.lib import cursor_lock, sentinel
    cursor_lock.start()
    sentinel.start()
    # Alt+End turns the camera snap on W off, PageUp back on (config "binds_dir")
    from cnv.lib import camera_snap
    camera_snap.start()

    # The window runs on Tk's own main loop, with this done every TICK_MS.
    # (It used to be a loop of root.update() calls; a thread that needs the
    # window, such as one setting up a new recording, then often failed
    # with "main thread is not in main loop", and the line was lost.)
    TICK_MS = 100
    from cnv.lib import ui_thread

    def tick():
        nonlocal last_character_update
        if EXIT:
            return
        # work the speech threads handed to the window's thread
        ui_thread.pump()
        hotkey.check(root, mtv.tabdict['Character'].chatter.attach_if_not)
        # our primary event loop, these are queue messages that are instructing the UI process to do things.
        try:
            # the event queue is how messages are sent up
            # from children.

            if not event_queue.empty():
                # we got an action (no exception)
                key, value = event_queue.get()
                
                log.info(f'{key}({value}) event received')

                if key == "SET_CHARACTER":
                    speaking_queue.put(
                        ('narrator', f"Welcome back {value}", "system")
                    )
                    models.set_hero(name=value)
                    mtv.tabdict['Character'].set_progress_chart()

                    #log.debug('path set_chraracter')
                    #char.chatter.hero = npc_chatter.Hero(value)
                    #log.debug('Calling set_hero()...')
                    #char.set_hero()
                    last_character_update = datetime.now()
                elif key == "SHOW_VOICE":
                    # a name was clicked on the Character tab
                    category, name = value
                    mtv.set('Voices')
                    if not mtv.tabdict['Voices'].show_character(category, name):
                        log.warning('%s is not in the list of voices', name)
                elif key == "SPOKE":
                    # name, category = value
                    log.debug('Refreshing character list...')
                    mtv.tabdict['Voices'].listside.refresh_character_list()
                elif key == "RECHARGED":
                    log.debug(f'Power {value} has recharged.')
                    if value in ["Hasten", "Domination"]:
                        if settings.get_config_key(f'auto_{value.lower()}'):
                            send_chatstring(f"/powexec_name \"{value}\"\n")
                        else:
                            log.info(f'auto_{value.lower()} is disabled')

        except Exception as err:
            # logged in full; the tick goes on, or nothing more would be handled
            log.exception(f"{err=}")

        try:
            if last_character_update:
                elapsed = datetime.now() - last_character_update
                if elapsed > update_frequency:
                    mtv.tabdict['Character'].set_progress_chart()
                    last_character_update = datetime.now()
        except Exception as err:
            log.exception('Could not update the progress chart: %s', err)

        root.after(TICK_MS, tick)

    root.after(TICK_MS, tick)
    root.mainloop()

    log.debug('main() END')

if __name__ == '__main__':
    if sys.platform.startswith('win'):
        multiprocessing.freeze_support()

    parser = argparse.ArgumentParser(description="Sidekick VO: City of Heroes voices")
    parser.add_argument('-d', '--debug', action='store_true', help='Enable debug mode')
    args = parser.parse_args()

    print('Initializing logger...')
    cnv.logger.init(DEBUG=args.debug)

    # what the sync at the top of this file did, now that it can be logged
    for level, message in sync.report:
        log.log(level, message)

    main()