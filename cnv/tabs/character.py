
import logging
import multiprocessing
import threading
import time
import webbrowser
import tkinter as tk
from datetime import datetime, timedelta

import cnv.database.models as models
import customtkinter as ctk
import matplotlib.dates as mdates
# import numpy as np
from cnv.chatlog import npc_chatter
from cnv.lib import settings
from cnv.lib import usage
from cnv.lib import player_voice
from cnv.lib import icons
from cnv.lib.tooltip import Tip
from pygame import mixer
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from sqlalchemy import func, select

log = logging.getLogger(__name__)

# when you are level X, how many xp do you need to reach the next level?
xp_table = {
   1: 106,
   2: 337,
   3: 582,
   4: 800,
   5: 1237,
   6: 1575,
   7: 1950,
   8: 2680,
   9: 3125,
   10: 3600,
   11: 4995,
   12: 6405,
   13: 7400,
   14: 9093,
   15: 11184,
   16: 13000,
   17: 15950,
   18: 19200,
   19: 23400,
   20: 28000,
   21: 36000,
   22: 45000,
   23: 56000,
   24: 69300,
   25: 85200,
   26: 108000,
   27: 135000,
   28: 166650,
   29: 203400,
   30: 254000,
   31: 314600,
   32: 386400,
   33: 470600,
   34: 571200,
   35: 701500,
   36: 854700,
   37: 1036600,
   38: 1250200,
   39: 1502550,
   40: 1692900,
   41: 1907550,
   42: 2150550,
   43: 2421900,
   44: 2729700,
   45: 3078000,
   46: 3470850,
   47: 3912300,
   48: 4410450,
   49: 4973400,
   50: 5608000,
}

class ChartFrame(ctk.CTkFrame):
    def get_latest_event(self, hero_id):
        try:
            with models.Session(models.engine) as session:
                latest_event = session.scalars(
                    select(models.HeroStatEvent).where(
                        models.HeroStatEvent.hero_id == hero_id
                    ).order_by(
                        models.HeroStatEvent.event_time.desc()
                    )
                ).first()
        except Exception as err:
            log.error('Unable to determine latest event')
            log.error(err)
            raise

        return latest_event

    def get_raw_samples(self, hero_id, start_time, end_time, session):
        log.debug('Gathering raw samples')
        try:
            raw_samples = session.scalars(
                select(
                    models.HeroStatEvent
                ).where(
                    models.HeroStatEvent.hero_id == hero_id,
                    models.HeroStatEvent.event_time >= start_time,
                    models.HeroStatEvent.event_time <= end_time,
                )
            ).all()
        except Exception as err:
            log.error('Error gathering data samples')
            log.error(err)
            raise

        return raw_samples
    
    def get_binned_samples(self, hero_id, start_time, end_time, session):
        # do some binning in per-minute buckets in the database.
        log.debug('Gathering binned samples')

        try:
            samples = session.execute(
                select(
                    func.STRFTIME('%Y-%m-%d %H:%M:00', models.HeroStatEvent.event_time).label('EventMinute'),
                    func.sum(models.HeroStatEvent.xp_gain).label('xp_gain'),
                    func.sum(models.HeroStatEvent.inf_gain).label('inf_gain')
                ).where(
                    models.HeroStatEvent.hero_id == hero_id,
                    models.HeroStatEvent.event_time >= start_time,
                    models.HeroStatEvent.event_time <= end_time,
                ).group_by(
                    'EventMinute'
                    # func.STRFTIME('%Y-%m-%d %H:%M:00', models.HeroStatEvent.event_time)
                ).order_by(
                    'EventMinute'
                )
            ).all()
        except Exception as err:
            log.error('Error gathering data samples')
            log.error(err)
            raise

        return samples

    def __init__(self, parent, hero, *args, **kwargs):
        super().__init__(parent, *args, **kwargs)
        log.debug('Initializing ChartFrame()')
        if not hero:
            return
        else:
            log.debug(f'Drawing graph for {hero}')
            self.hero = hero

            # the figure that will contain the plot 
            fig = Figure(
                figsize = (5, 2), 
                dpi = 100
            ) 

            fig.tight_layout(pad=0.01)

            # adding the subplot 
            ax = fig.add_subplot(111)
            ax.margins(x=0, y=0)
            ax.tick_params(axis='x', rotation=60)
        
            # find the most recent event to determine the timestamp for the
            # right edge of the graph.
            latest_event = self.get_latest_event(self.hero.id)
            log.debug(f'latest_event: {latest_event}')

            if latest_event:
                end_time = latest_event.event_time
            else:
                log.debug(f'No previous events found for {self.hero.name}')
                end_time = datetime.now()

            # the left edge is two hours before the right edge.
            start_time = end_time - timedelta(minutes=120)
            log.debug(f'Graphing xp gain between {start_time} and {end_time}')

            with models.db() as session:
                raw_samples = self.get_raw_samples(
                    hero.id, start_time, end_time, session
                )
                binned_samples = self.get_binned_samples(
                    hero.id, start_time, end_time, session
                )

            log.debug(f'Found {len(binned_samples)} binned samples, {len(raw_samples)} raw values')

            data_timestamp = []
            data_xp = []
            data_inf = []
            rolling_data_xp = []
            rolling_xp_list = []
            roll_size = 5
            previous_event = None
            sum_xp = 0
            sum_inf = 0

            for row in binned_samples:
                # per bin
                log.debug(f'row: {row}')
                datestring, xp_gain, inf_gain = row

                if xp_gain:
                    sum_xp += xp_gain

                if inf_gain:
                    sum_inf += inf_gain

                event_time = datetime.strptime(datestring, "%Y-%m-%d %H:%M:%S") 
                
                while previous_event and (event_time - previous_event) > timedelta(minutes=1, seconds=30):
                    log.debug('Adding a zero value to fill in a gap')
                    # We have a time gap; fill it with zeroes to keep our calculations truthy
                    new_event_time = previous_event + timedelta(minutes=1)
                    data_timestamp.append(new_event_time)
                    data_xp.append(0)
                    data_inf.append(0)
                    rolling_xp_list.append(0)
                    
                    #rolling_data_xp.append(np.mean(rolling_xp_list[-1 * roll_size:]))
                    rolling_data_xp.append(sum(rolling_xp_list[-1 * roll_size:]) / roll_size)

                    previous_event = new_event_time
                               
                data_timestamp.append(event_time)

                data_xp.append(xp_gain)
                data_inf.append(inf_gain)

                if xp_gain is None:
                    xp_gain = 0

                rolling_xp_list.append(xp_gain)

                log.debug(f'{rolling_xp_list=}')
                if any(rolling_xp_list):
                    #rolling_average_value = np.mean(rolling_xp_list[-1 * roll_size:])
                    rolling_average_value = sum(rolling_xp_list[-1 * roll_size:]) / roll_size
                else:
                    rolling_average_value = 0

                log.debug(f'{rolling_average_value=}')
                rolling_data_xp.append(rolling_average_value)
                log.debug(f'{rolling_data_xp=}')

                previous_event = event_time

            samples_timestamp = []
            samples_xp = []
            samples_inf = []
            for row in raw_samples:
                samples_timestamp.append(row.event_time)
                samples_xp.append(row.xp_gain)
                samples_inf.append(row.inf_gain)
            
            log.debug(f"drawing graph between {start_time} and {end_time}")

            # scatter plot of each actual XP gain event with a blue star
            ax.scatter(samples_timestamp, samples_xp, c="darkblue", marker='*')

            # left axis label
            ax.set_ylabel('Experience')

            # second axis for influence gain
            ax2 = ax.twinx()

            # right axis label
            ax2.set_ylabel('Influence')
            # scatter plot for each INF gain event with a green $
            ax2.scatter(samples_timestamp, samples_inf, c="darkgreen", marker=r'$\$$', s=75)

            log.debug(f'Plotting:\n\n [{len(data_timestamp)}]{data_timestamp=}\n{data_xp=}\n[{len(rolling_data_xp)}]{rolling_data_xp=}\n')
            try:
                # binned averages over per-minute time intervals
                ax.plot(data_timestamp, data_xp, drawstyle="steps", color='blue')  
                
                # blue dotted line with discs for the current rolling average
                # over the last five minutes.
                ax.plot(data_timestamp, rolling_data_xp, 'o--', color='blue')

                # binned averages per minute for influence; this is kinda junk since
                # it very (very) frequently lands right on top of the xp bins.
                ax2.plot(data_timestamp, data_inf, drawstyle="steps", color='green')
            except Exception as err:
                log.error(err)
                log.error("ERROR!!! %s/%s/%s", data_timestamp, data_xp, rolling_data_xp)
        
            # labels on the time axis every ten minutes seems about right
            # without too much clutter.
            ax.xaxis.set_major_formatter(mdates.DateFormatter('%I:%M'))
            ax.xaxis.set_major_locator(mdates.MinuteLocator(interval=10))

            # do we know what level the character is?
            level = settings.get_config_key(
                'level', default=None, cf='state.json'
            )
            if level:
                # subtle color bands
                xp_needed = xp_table[int(level)]
                
                # the higher your level, the longer a level up is reasonably
                # expected to take.  Lets yank a formula out of our keister.
                typical_time = 10 + (2 * int(level))
                
                # you will level up every half hour, anything faster than that
                # is green.
                typical = int(xp_needed / typical_time)

                # it will take two hours to gain a level
                poor = int(xp_needed / (3 * typical_time))
                
                # green_band
                ax.axhspan(ymin=typical, ymax=ax.get_ylim()[1], facecolor='#00FF00', alpha=0.05)
                # yellow_band
                ax.axhspan(ymin=poor, ymax=typical, facecolor='#FFFF00', alpha=0.05)
                # red_band
                ax.axhspan(ymin=0, ymax=poor, facecolor='#FF0000', alpha=0.05)

            # creating the Tkinter canvas 
            # containing the Matplotlib figure 
            canvas = FigureCanvasTkAgg(
                fig, 
                master = self
            )   
            # this is the only widget in ChartFrame
            canvas.draw()         
            canvas.get_tk_widget().pack(fill="both", expand=True)
            log.debug('graph constructed')      


class TypedDamage:
    def __init__(self, damage_type, special='', count=0, total=0):
        self.damage_type = damage_type
        self.special = special
        self.count = count
        self.total = total


class PowerStat:
    def __init__(self, name):
        self.hit = 0
        self.miss = 0
        self.typed = {}
        self.height = None

        if ':' in name:
            self.name = name.split(':')[0] + " (proc)"
        else:
            self.name = name
    
    def record_damage(self, damage_type:str, special:str, damage:float):
        self.hit += 1

        key = (damage_type, special)
        if key not in self.typed:
            self.typed[key] = TypedDamage(damage_type, special)

        self.typed[key].count += 1
        self.typed[key].total += damage

    def row_height(self):
        if self.height:
            return self.height 
        
        self.height = 0
        for damage_type, special in self.typed:
            if damage_type != "":
                self.height += 1

        if self.height == 0:
            self.height = 1

        if self.height > 1:
            # one more for "all"
            self.height += 1
        return self.height

    def calculate_grid(self):
        self.hits = 0
        self.total_damage = 0
        self.tries = 0        
        
        for damage_type, special in self.typed:
            key = (damage_type, special)
            # misses don't have a damage type
            if damage_type:
                self.hits += self.typed[key].count
            self.tries += self.typed[key].count
            self.total_damage += self.typed[key].total
            
        # Hit Rate
        self.perc = 100 * float(self.hits) / float(self.tries)

    def draw_grid_row(self, parent, row_index):
        self.height = self.row_height()
        # Power Name
        ctk.CTkLabel(
            parent,
            text=self.name
        ).grid(
            column=0, 
            row=row_index,
            rowspan=self.height,
            sticky="ew", 
            padx=5
        )        

        # Hit Rate
        ctk.CTkLabel(
            parent, 
            text=f"{self.hits} of {self.tries}: {self.perc:0.2f}%"
        ).grid(
            column=1, 
            row=row_index,
            rowspan=self.height
        )

        # for the the per-damage type, grid-within-grid
        def draw_damage_type_grid(typed_damage, row_index):
            
            # Type
            ctk.CTkLabel(
                parent, text=typed_damage.damage_type, corner_radius=0, padx=0
            ).grid(column=2, row=row_index)

            # Special
            ctk.CTkLabel(
                parent, text=typed_damage.special, corner_radius=0, padx=0
            ).grid(column=3, row=row_index)

            # Average
            ctk.CTkLabel(
                parent, 
                text=f"{typed_damage.total / typed_damage.count:,.2f}",
                corner_radius=0, padx=0
            ).grid(column=4, row=row_index)

            # Total
            ctk.CTkLabel(
                parent, text=f"{typed_damage.total:,}",
                corner_radius=0, padx=0
            ).grid(column=5, row=row_index)

        count = 0
        for damage_type, special in self.typed:
            count += 1

            key = (damage_type, special)
            if damage_type:
                typed_damage = self.typed[key]
                draw_damage_type_grid(typed_damage, row_index)
                row_index += 1
        
        if count > 1:
            # multiple damage types, we add some cosmetics and a 'Total' row to
            # show aggregate stats from all types.
            total_damage = TypedDamage('Total', count=self.hits, total=self.total_damage)
            
            hline = tk.Frame(parent, borderwidth=1, relief="solid", height=1)
            hline.grid(column=2, row=row_index, columnspan=4, sticky="ew")
            row_index += 1

            draw_damage_type_grid(total_damage, row_index)
        
        # the _next_ row available
        return row_index


class DamageFrame(ctk.CTkScrollableFrame):
    """
    Damage is different than XP/Inf.  I'm not interested in rates or projections.
    I want to know how much damage each power is doing and how often I use them.
    We will scope to this session, so we will do this in memory.
    """
    def __init__(self, parent, *args, **kwargs):
        super().__init__(parent, *args, **kwargs)

        self.create_grid_header()
        
    def create_grid_header(self):
        self.grid_rowconfigure(0, weight=0)
        self.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(self, text="Power Name").grid(column=0, row=0, sticky='ew')

        self.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(self, text="Hit Rate").grid(column=1, row=0, sticky='ew')

        self.grid_columnconfigure(2, weight=1)
        ctk.CTkLabel(self, text="Type").grid(column=2, row=0, sticky='ew')
        
        self.grid_columnconfigure(3, weight=1)
        ctk.CTkLabel(self, text="Special").grid(column=3, row=0, sticky='ew')
        
        self.grid_columnconfigure(4, weight=1)
        ctk.CTkLabel(self, text="Average").grid(column=4, row=0, sticky='ew')
        
        self.grid_columnconfigure(5, weight=1)
        ctk.CTkLabel(self, text="Total").grid(column=5, row=0, sticky='ew')

        hline = tk.Frame(self, borderwidth=1, relief="solid", height=2)
        hline.grid(column=0, row=1, columnspan=6, sticky="ew")
        
        # how many grid rows we occupy
        return 2    

    def refresh_damage_panel(self):
        log.debug("refresh_damage_panel")
        # clear any old data
        for widget in self.winfo_children():
            widget.destroy()
        row_index = self.create_grid_header()

        # how much of the math in python vs sqlite?
        with models.db() as session:
            all_damage = session.scalars(
                select(models.Damage)
            ).all()

        powers = {}
        for row in all_damage:
            if row.power not in powers:
                powers[row.power] = PowerStat(name=row.power)

            power = powers[row.power]     
            power.record_damage(row.damage_type, row.special, row.damage)

        for powername in powers:
            power = powers[powername]
            # calcualte the totals for every power so we have something to sort by
            power.calculate_grid()

        for powername in sorted(powers, key=lambda p: powers[p].total_damage, reverse=True):
            power = powers[powername]
            
            # draw the grid to self in grid row `row_index`
            row_index = power.draw_grid_row(self, row_index)

            # horizontal line between each power
            hline = tk.Frame(self, borderwidth=1, relief="groove", height=2)
            hline.grid(column=0, row=row_index + 1, columnspan=6, sticky="ew")

            row_index += 2


def game_is_running():
    """Is the City of Heroes client running right now?"""
    try:
        import subprocess
        listing = subprocess.run(
            ['tasklist', '/FI', 'IMAGENAME eq cityofheroes.exe', '/NH', '/FO', 'CSV'],
            capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        ).stdout
        return 'cityofheroes.exe' in listing.lower()
    except Exception as err:
        log.warning('Could not check whether the game is running: %s', err)
    return False


class ChatterService:
    def start(self, event_queue, speaking_queue):
        log.info('ChatterService.start()')
        
        npc_chatter.TightTTS(speaking_queue, event_queue)
        # attaching is announced only by the "Welcome back <character>" that
        # follows; the step-by-step lines were just noise
        # speaking_queue.put((None, "Attaching to most recent log...", 'system'))

        logdir = settings.log_dir()

        ls = npc_chatter.LogStream(
            logdir, speaking_queue, event_queue
        )
        
        # while True:
        log.info('invoking LogStream.tail()')
        try:
            ls.tail()
        except Exception as err:
            log.error(err)
            raise

        log.error('tail() exited')


class UsageRing(ctk.CTkFrame):
    """
    "ElevenLabs" and a ring that fills as the plan's credits are used: blue,
    then amber from WARN_AT, red from ALERT_AT.  The figures show on hover.
    """
    SIZE = 22
    WIDTH = 4
    WARN_AT = 0.75
    ALERT_AT = 0.90
    TRACK = "#4a4a4a"
    COLORS = ("#3b8ed0", "#e0a030", "#e0483e")

    def __init__(self, parent, name="ElevenLabs"):
        super().__init__(parent, fg_color="transparent")
        ctk.CTkLabel(self, text=name).pack(side="left", padx=(0, 6))
        self.ring = tk.Canvas(self, width=self.SIZE, height=self.SIZE, highlightthickness=0, bd=0,
                              bg=self._background(parent))
        self.ring.pack(side="left")
        self.draw(None)

    @staticmethod
    def _background(widget):
        while widget is not None:
            try:
                color = widget.cget("fg_color")
            except (ValueError, tk.TclError):
                color = None
            if color and color != "transparent":
                return widget._apply_appearance_mode(color)
            widget = widget.master
        return "#2b2b2b"

    def draw(self, share):
        canvas = self.ring
        canvas.delete("all")
        pad = self.WIDTH / 2.0 + 1
        box = (pad, pad, self.SIZE - pad, self.SIZE - pad)
        canvas.create_oval(*box, outline=self.TRACK, width=self.WIDTH)
        if share is None:
            return  # not known: an empty ring
        color = self.COLORS[0] if share < self.WARN_AT else self.COLORS[1] if share < self.ALERT_AT else self.COLORS[2]
        if share >= 0.999:
            canvas.create_oval(*box, outline=color, width=self.WIDTH)
            return
        # from the top, clockwise, as a curved line (Tk's own arcs draw a
        # whole circle when they're very short); at least a dot so it shows
        import math
        centre = self.SIZE / 2.0
        radius = centre - pad
        degrees = max(8.0, 360 * share)
        steps = max(2, int(degrees / 6))
        points = []
        for step in range(steps + 1):
            angle = math.radians(-90 + degrees * step / steps)
            points += [centre + radius * math.cos(angle), centre + radius * math.sin(angle)]
        canvas.create_line(*points, fill=color, width=self.WIDTH, capstyle="round", smooth=True)


class Chatter(ctk.CTkFrame):
    attach_label = 'Attach to Log'
    detach_label = "Detach from Log"

    def __init__(self, parent, event_queue, speaking_queue, *args, **kwargs):
        super().__init__(parent, *args, **kwargs)
        self.event_queue = event_queue
        self.speaking_queue = speaking_queue
        self.button_text = tk.StringVar(value=self.attach_label)
        self.attached = False
        self.hero = None
        
        # expand the entry box
        self.columnconfigure(0, weight=0)
        self.columnconfigure(1, weight=1)
        self.columnconfigure(2, weight=0)

        ctk.CTkButton(
            self, 
            textvariable=self.button_text, 
            command=self.attach_chatter
        ).grid(column=0, row=0)

        self.chatter_service = ChatterService()

        # how much has gone to ElevenLabs
        self.usage_text = tk.StringVar(value=usage.summary())
        self.usage_account = None
        self.usage_account_checked = 0
        rings = ctk.CTkFrame(self, fg_color="transparent")
        rings.grid(column=1, row=0, sticky="e", padx=10)
        self.usage_ring = UsageRing(rings)
        self.usage_ring.pack(side="left", padx=(0, 14))
        Tip(self.usage_ring, self.usage_text.get)
        Tip(self.usage_ring.ring, self.usage_text.get)
        self.openai_text = tk.StringVar(value=usage.openai_summary())
        self.openai_ring = UsageRing(rings, "OpenAI")
        self.openai_ring.pack(side="left")
        Tip(self.openai_ring, self.openai_text.get)
        Tip(self.openai_ring.ring, self.openai_text.get)
        self.after(3000, self.refresh_usage)

        # the players most recently given a voice, each with a male / female
        # switch for when the random pick was wrong
        self.players_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.players_frame.grid(column=0, row=1, columnspan=3, sticky="ew", pady=(6, 0))
        self.players_frame.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            self.players_frame, text="Recent Player Voices", anchor="w",
            font=ctk.CTkFont(weight="bold"),
        ).grid(column=0, row=0, sticky="w", padx=4)
        # zone-wide chat can be a lot: one switch to stop reading it
        self.broadcast_switch = ctk.CTkSwitch(
            self.players_frame, text="Speak Broadcast", onvalue="on", offvalue="off",
            command=lambda: settings.set_toggle(
                settings.taggify('Speak Broadcast'), self.broadcast_switch.get()
            ),
        )
        if settings.get_toggle(settings.taggify('Speak Broadcast'), 'on'):
            self.broadcast_switch.select()
        self.broadcast_switch.grid(column=2, row=0, sticky="e", padx=8)
        # the lists keep themselves current; this redraws both on demand
        ctk.CTkButton(
            self.players_frame, text="Refresh", width=80, command=self.refresh_lists
        ).grid(column=1, row=0, sticky="e", padx=8)
        # the rows scroll, so the list can be longer than what fits
        self.players_rows = ctk.CTkScrollableFrame(
            self.players_frame, height=self.LIST_HEIGHT, fg_color="transparent"
        )
        self.players_rows.grid(column=0, row=1, columnspan=3, sticky="ew")
        self.short_scrollbar(self.players_rows)
        self.players_rows.columnconfigure(5, weight=1)
        self.players_shown = None

        # the same for NPCs, where the rules guessed the gender wrong
        self.npcs_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.npcs_frame.grid(column=0, row=2, columnspan=3, sticky="ew", pady=(6, 0))
        self.npcs_frame.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            self.npcs_frame, text="Recent NPC Voices", anchor="w",
            font=ctk.CTkFont(weight="bold"),
        ).grid(column=0, row=0, sticky="w", padx=4)
        self.npcs_rows = ctk.CTkScrollableFrame(
            self.npcs_frame, height=self.LIST_HEIGHT, fg_color="transparent"
        )
        self.npcs_rows.grid(column=0, row=1, sticky="ew")
        self.short_scrollbar(self.npcs_rows)
        self.npcs_rows.columnconfigure(5, weight=1)
        self.npcs_shown = None
        self.after(1500, self.refresh_players)

        # other City of Heroes tools, a click away
        self.tool_links().grid(column=0, row=3, columnspan=3, sticky="ew", pady=(6, 0))

        # attach without being asked once the game is running; keep looking
        # for it for a while after launch, then give up
        self.auto_attach_started = time.monotonic()
        self.auto_attach_off = False
        self.after(2000, self.auto_attach)

        # share this PC's voices with the others once the game is closed
        self.game_was_running = False
        self.after(self.WATCH_GAME_EVERY_MS, self.watch_game)

    # (what the link says, where it goes)
    TOOL_LINKS = (
        ("Homecoming Wiki", "https://homecoming.wiki/"),
        ("HC Vault", "https://hcvault.cityofheroes.dev/account/characters"),
        ("Sidekick Build Tracker", "https://coh-sidekick.com/"),
    )

    def tool_links(self):
        frame = ctk.CTkFrame(self, fg_color="transparent")
        ctk.CTkLabel(
            frame, text="Other Tools:", font=ctk.CTkFont(weight="bold")
        ).pack(side="left", padx=(4, 10))
        for text, url in self.TOOL_LINKS:
            label = ctk.CTkLabel(
                frame, text=text, text_color="#6cb6ff", cursor="hand2",
                font=ctk.CTkFont(underline=True),
            )
            label.bind("<Button-1>", lambda event, url=url: webbrowser.open(url, new=2))
            label.pack(side="left", padx=10)
        self.lock_button(frame).pack(side="right", padx=4)
        return frame

    def lock_button(self, parent):
        """
        A padlock: closed and blue while the cursor is locked to the main
        screen, open when it's free.  A click switches (Win+Insert or
        Ctrl+Insert free it, RB locks it).
        """
        from cnv.lib import cursor_lock
        button = self.icon_button(parent, "unlocked", lambda: cursor_lock.set_locked(
            not cursor_lock.locked.is_set()
        ))
        shown = [None]

        def show():
            locked = cursor_lock.locked.is_set()
            if locked != shown[0]:
                shown[0] = locked
                button.configure(image=icons.get("locked" if locked else "unlocked"))
            button.after(250, show)

        show()
        return button

    @staticmethod
    def short_scrollbar(frame):
        """
        A scrolling box is never shorter than its scroll bar, and the bar
        starts out 200 tall whatever height the box was asked for.  Let the
        bar shrink so the box can be the height it was given.
        """
        try:
            frame._scrollbar.configure(height=0)
        except Exception as err:
            log.debug('Could not shorten the scroll bar: %s', err)

    PLAYERS_EVERY_MS = 3000
    # how many each list holds, and how tall its scrolling box is (about
    # four rows)
    PLAYERS_SHOWN = 30
    NPCS_SHOWN = 30
    LIST_HEIGHT = 120

    def refresh_players(self):
        """Keep the list of recently voiced players current."""
        try:
            hero = models.get_hero()
            players = player_voice.recent_players(
                self.PLAYERS_SHOWN, exclude=hero.name if hero else None
            )
            if players != self.players_shown:
                self.players_shown = players
                self.draw_players(players)
        except Exception as err:
            log.warning('Could not list recent players: %s', err)
        try:
            npcs = player_voice.recent_npcs(self.NPCS_SHOWN)
            if npcs != self.npcs_shown:
                self.npcs_shown = npcs
                self.draw_npcs(npcs)
        except Exception as err:
            log.warning('Could not list recent NPCs: %s', err)
        self.after(self.PLAYERS_EVERY_MS, self.refresh_players)

    def name_link(self, parent, category, name):
        """A character's name; a click opens them on the Voices tab."""
        label = ctk.CTkLabel(parent, text=name, anchor="w", cursor="hand2")
        normal = label.cget("text_color")
        label.bind("<Enter>", lambda event: label.configure(text_color="#6cb6ff"))
        label.bind("<Leave>", lambda event: label.configure(text_color=normal))
        label.bind(
            "<Button-1>",
            lambda event: self.event_queue.put(("SHOW_VOICE", (category, name))),
        )
        return label

    def icon_button(self, parent, icon, command):
        return ctk.CTkButton(
            parent, text="", image=icons.get(icon), width=30, height=28,
            fg_color="transparent", hover_color=("gray75", "gray30"),
            command=command,
        )

    def play_button(self, parent, category, name):
        """Plays the newest recording of this character; dim when there is none."""
        has_clip = player_voice.last_clip(category, name) is not None
        return self.icon_button(
            parent, "play" if has_clip else "play_none",
            lambda: self.play_last(category, name),
        )

    def dice_button(self, parent, character_id):
        """A new random voice of the same gender."""
        return self.icon_button(parent, "dice", lambda: self.new_voice(character_id))

    def new_voice(self, character_id):
        try:
            player_voice.new_voice(character_id)
        except Exception as err:
            log.warning('Could not change the voice: %s', err)
        # both lists, since either may show this character
        self.refresh_lists()
        self.after(300, self.record_pending)

    def play_last(self, category, name):
        clip = player_voice.last_clip(category, name)
        if not clip:
            log.info('%s has no recording to play', name)
            return
        try:
            if not mixer.get_init():
                mixer.init()
            log.info('Playing %s', clip)
            sound = mixer.Sound(file=clip)
            sound.set_volume(settings.playback_volume(name=name, clip=clip, category=category))
            sound.play()
        except Exception as err:
            log.warning('Could not play %s: %s', clip, err)

    def draw_npcs(self, npcs):
        for widget in self.npcs_rows.winfo_children():
            widget.destroy()
        if not npcs:
            ctk.CTkLabel(
                self.npcs_rows, text="No NPCs have spoken yet.", anchor="w"
            ).grid(column=0, row=0, columnspan=6, sticky="w", padx=4)
            return
        for row, npc in enumerate(npcs):
            self.name_link(self.npcs_rows, "npc", npc["name"]).grid(
                column=0, row=row, sticky="w", padx=(4, 12), pady=1
            )
            # lit while they are heard, dim and crossed out while muted
            self.icon_button(
                self.npcs_rows, "muted" if npc["muted"] else "speaker",
                lambda name=npc["name"]: self.toggle_mute(name, "npc"),
            ).grid(column=1, row=row, pady=1)
            self.play_button(self.npcs_rows, "npc", npc["name"]).grid(
                column=2, row=row, pady=1
            )
            self.dice_button(self.npcs_rows, npc["id"]).grid(
                column=3, row=row, padx=(0, 6), pady=1
            )
            switch = ctk.CTkSegmentedButton(
                self.npcs_rows, values=["Male", "Female"],
                command=lambda gender, character_id=npc["id"]: self.set_npc_gender(character_id, gender),
            )
            if npc["gender"] in ("Male", "Female"):
                switch.set(npc["gender"])
            switch.grid(column=4, row=row, sticky="w", pady=1)
            ctk.CTkLabel(
                self.npcs_rows, text=npc["voice"], anchor="w"
            ).grid(column=5, row=row, sticky="w", padx=12, pady=1)

    def set_npc_gender(self, character_id, gender):
        try:
            player_voice.set_gender(character_id, gender)
        except Exception as err:
            log.warning('Could not change the voice: %s', err)
        npcs = player_voice.recent_npcs(self.NPCS_SHOWN)
        self.npcs_shown = npcs
        self.draw_npcs(npcs)
        self.after(300, self.record_pending)

    def record_pending(self):
        """
        Say a line again in a voice that was just changed.  One line each
        time round, so the window isn't held up for all of them at once.
        """
        try:
            more = player_voice.record_next()
        except Exception as err:
            log.warning('Could not record a line again: %s', err)
            more = bool(player_voice.pending)
        if more:
            self.after(300, self.record_pending)

    def draw_players(self, players):
        for widget in self.players_rows.winfo_children():
            widget.destroy()
        if not players:
            ctk.CTkLabel(
                self.players_rows, text="No players have spoken yet.", anchor="w"
            ).grid(column=0, row=0, columnspan=6, sticky="w", padx=4)
            return
        for row, player in enumerate(players):
            self.name_link(self.players_rows, "player", player["name"]).grid(
                column=0, row=row, sticky="w", padx=(4, 12), pady=1
            )
            # a speaker: lit while they are heard in Local and Broadcast,
            # dim and crossed out while they are muted there
            self.icon_button(
                self.players_rows, "muted" if player["muted"] else "speaker",
                lambda name=player["name"]: self.toggle_mute(name),
            ).grid(column=1, row=row, pady=1)
            self.play_button(self.players_rows, "player", player["name"]).grid(
                column=2, row=row, pady=1
            )
            self.dice_button(self.players_rows, player["id"]).grid(
                column=3, row=row, padx=(0, 6), pady=1
            )
            switch = ctk.CTkSegmentedButton(
                self.players_rows, values=["Male", "Female"],
                command=lambda gender, character_id=player["id"]: self.set_player_gender(character_id, gender),
            )
            if player["gender"] in ("Male", "Female"):
                switch.set(player["gender"])
            switch.grid(column=4, row=row, sticky="w", pady=1)
            ctk.CTkLabel(
                self.players_rows, text=player["voice"], anchor="w"
            ).grid(column=5, row=row, sticky="w", padx=12, pady=1)

    def toggle_mute(self, name, category="player"):
        settings.set_muted(name, not settings.is_muted(name, category), category)
        self.refresh_lists()

    def set_player_gender(self, character_id, gender):
        try:
            player_voice.set_gender(character_id, gender)
        except Exception as err:
            log.warning('Could not change the voice: %s', err)
        self.players_shown = None  # redraw with the new voice
        self.refresh_players_now()
        self.after(300, self.record_pending)

    def refresh_lists(self):
        """The Refresh button: read both lists again and redraw them."""
        try:
            self.refresh_players_now()
            npcs = player_voice.recent_npcs(self.NPCS_SHOWN)
            self.npcs_shown = npcs
            self.draw_npcs(npcs)
            log.info('Lists refreshed: %s players, %s NPCs', len(self.players_shown), len(npcs))
        except Exception as err:
            log.warning('Could not refresh the lists: %s', err)

    def refresh_players_now(self):
        hero = models.get_hero()
        players = player_voice.recent_players(self.PLAYERS_SHOWN, exclude=hero.name if hero else None)
        self.players_shown = players
        self.draw_players(players)

    USAGE_EVERY_MS = 15000
    USAGE_ACCOUNT_EVERY_SECONDS = 300

    def refresh_usage(self):
        """Keep the ElevenLabs count on screen current."""
        try:
            if time.monotonic() - self.usage_account_checked > self.USAGE_ACCOUNT_EVERY_SECONDS or not self.usage_account_checked:
                self.usage_account_checked = time.monotonic()
                threading.Thread(target=self.fetch_usage_account, daemon=True).start()
            self.usage_text.set(usage.summary(self.usage_account))
            self.usage_ring.draw(usage.share_used(self.usage_account))
            self.openai_text.set(usage.openai_summary())
            self.openai_ring.draw(usage.openai_share_used())
        except Exception as err:
            log.warning('Could not refresh ElevenLabs usage: %s', err)
        self.after(self.USAGE_EVERY_MS, self.refresh_usage)

    def fetch_usage_account(self):
        # off the window's thread: this asks ElevenLabs
        try:
            from cnv.engines import elevenlabs as elevenlabs_engine
            self.usage_account = usage.account(elevenlabs_engine.get_elevenlabs_client())
        except Exception as err:
            log.debug('ElevenLabs account figures not available: %s', err)

    # how often to look for the game, and for how long after launch
    AUTO_ATTACH_EVERY_MS = 10000
    AUTO_ATTACH_FOR_SECONDS = 300

    # how often to look whether the game is still running
    WATCH_GAME_EVERY_MS = 20000

    def watch_game(self):
        """When the game goes from running to closed, send to the shared folder."""
        try:
            running = game_is_running()
            if self.game_was_running and not running:
                log.info('City of Heroes has closed')
                from cnv.lib import sync
                sync.send_in_background('the game closed')
            self.game_was_running = running
        finally:
            self.after(self.WATCH_GAME_EVERY_MS, self.watch_game)

    def auto_attach(self):
        if self.attached or self.auto_attach_off:
            # already attached, or the button was used: leave it alone
            return
        if game_is_running():
            log.info('City of Heroes is running: attaching to the log')
            self.attach_chatter()
        elif time.monotonic() - self.auto_attach_started < self.AUTO_ATTACH_FOR_SECONDS:
            self.after(self.AUTO_ATTACH_EVERY_MS, self.auto_attach)
        else:
            log.info('City of Heroes not found after %s seconds: no longer looking', self.AUTO_ATTACH_FOR_SECONDS)

    def attach_if_not(self):
        """Alt+V: attach to the log if that hasn't happened yet."""
        if not self.attached:
            log.info('Alt+V: attaching to the log')
            self.attach_chatter()

    def attach_chatter(self):
        """
        Not sure exactly how I want to do this.  I think the best long term
        option is to just launch a process and be done with it.
        """

        if self.attached:
            # detached by hand: don't attach again behind the user's back
            self.auto_attach_off = True
            # we are already attached, I guess we want to stop.
            log.info('Terminating Chatter')
            self.p.terminate()
            self.button_text.set(self.attach_label)
            self.attached = False
            log.debug('Detached')
        else:
            # we are not attached, lets do that.
            log.info('Constructing chatter_service process')
            self.button_text.set(self.detach_label)
            self.p = multiprocessing.Process(
                target=self.chatter_service.start, 
                args=(
                    self.event_queue,
                    self.speaking_queue,
                )
            )
            self.p.start()
            self.attached = True
            log.debug('Attached')


class CharacterTab(ctk.CTkFrame):
    def __init__(self, parent, event_queue, speaking_queue, *args, **kwargs):
        super().__init__(parent, *args, **kwargs)
        hero = models.get_hero()
        
        #self.update_xpinf()
        
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=0)
        self.rowconfigure(1, weight=0)
        self.rowconfigure(2, weight=1)

        self.name = tk.StringVar()
        self.chatter = Chatter(self, event_queue, speaking_queue)
        self.chatter.grid(column=0, row=0, sticky="nsew")

        from cnv.tabs.volume import MasterVolume
        MasterVolume(self).grid(column=0, row=1, sticky="ew", pady=(4, 0))

        self.total_exp = tk.IntVar(value=0)
        self.total_inf = tk.IntVar(value=0)
        
        buffer = ctk.CTkFrame(self)
        buffer.grid_rowconfigure(0, weight=1)
        buffer.grid_columnconfigure(0, weight=1)
        self.character_subtabs = ctk.CTkTabview(
            buffer, anchor="nw", height=512, command=self.subtab_selected
        )

        self.graph = self.character_subtabs.add('Graph')
        self.graph.grid_columnconfigure(0, weight=1)
        self.graph.grid_rowconfigure(0, weight=1)
        ChartFrame(self.graph, hero).grid(column=0, row=0, sticky="nsew")

        damage = self.character_subtabs.add('Damage')
        damage.grid_columnconfigure(0, weight=1)
        damage.grid_rowconfigure(0, weight=1)

        self.damageframe = DamageFrame(damage)
        self.damageframe.grid(column=0, row=0, sticky="nsew")

        # experience = self.character_subtabs.add('Experience')
        # influence = self.character_subtabs.add('Influence')

        self.character_subtabs.grid(column=0, row=0, sticky="nsew")
        buffer.grid(column=0, row=2, sticky="nsew")

        self.start_time = datetime.now()
        
    def subtab_selected(self, *args, **kwargs):
        selected_tab = self.character_subtabs.get()
        if selected_tab == "Damage":
            self.damageframe.refresh_damage_panel()
            self.damageframe.pack(fill="both", expand=True)
        elif selected_tab == "Graph":
            pass
        else:
            log.warning(f'Unknown tab: {selected_tab}')


    def update_xpinf(self):
        hero_id = settings.get_config_key('hero_id', cf='state.json')

        with models.db() as session:
            try:
                total_exp, total_inf = session.query(
                    func.sum(models.HeroStatEvent.xp_gain),
                    func.sum(models.HeroStatEvent.inf_gain)
                    ).where(
                        models.HeroStatEvent.hero_id == hero_id,
                        models.HeroStatEvent.event_time >= self.start_time
                ).all()[0]  # first (only) row
            except IndexError:
                total_exp = 0
                total_inf = 0
            
            self.total_exp.set(total_exp)
            self.total_inf.set(total_inf)


    def set_progress_chart(self, *args, **kwargs):
        """
        Invoked at init(), but also whenever the character changes (logout to character select)
        and more critically, every N seconds to refresh the graph.
        """
        hero = models.get_hero()

        if hasattr(self, "progress_chart"):
            self.progress_chart.grid_forget()
            #self.total_exp.set(0)
            #self.total_inf.set(0)
        try:
            self.update_xpinf()
        except Exception as err:
            log.error(err)

        try:
            self.damageframe.refresh_damage_panel()
        except Exception as err:
            log.error(err)

        self.progress_chart = ChartFrame(self.graph, hero)
        self.graph.grid_columnconfigure(0, weight=1)
        self.graph.grid_rowconfigure(0, weight=1)
        self.progress_chart.grid(column=0, row=0, sticky="nsew")
