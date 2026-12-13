"""
Macros tab: make a /macro_image line with a power icon from the game.

Pick an icon (search by name), fill in the tooltip and the command, and copy
the line.  Pasted into the game's chat box it puts a button with that icon in
the power tray.
"""
import logging
import tkinter as tk

import customtkinter as ctk

from cnv.lib import power_icons

log = logging.getLogger(__name__)

# more than this many matches: only the first ones are shown
MAX_SHOWN = 300
COLUMNS = 14
# the icons are 32 pixels: shown this many times bigger
ICON_ZOOM = 2
SEARCH_DELAY_MS = 250

TEMPLATES = (
    ("Use Power", "powexec_name {power}"),
    ("Place at Me", "powexeclocation me {power}"),
    ("Toggle On", "powexec_toggleon {power}"),
    ("Toggle Off", "powexec_toggleoff {power}"),
)


def add_clear(entry, on_clear=None):
    """
    A small × inside the box at the right, shown only while there's text: a
    click clears the box and keeps the focus, and so does Esc.  The text stops
    short of the ×.
    """
    inner = entry._entry
    inner.grid_configure(padx=(6, 24))
    button = ctk.CTkLabel(entry, text="×", width=18, cursor="hand2",
                          fg_color=entry.cget("fg_color"), font=ctk.CTkFont(size=16))

    def clear(_event=None):
        if not inner.get():
            return None
        inner.delete(0, "end")
        inner.focus_set()
        refresh()
        if on_clear:
            on_clear()
        return "break"  # Esc used here, not also by the window

    def refresh(_event=None):
        if inner.get():
            button.place(relx=1.0, rely=0.5, x=-4, anchor="e")
            button.lift()
        else:
            button.place_forget()

    button.bind("<Button-1>", clear)
    inner.bind("<Escape>", clear, add="+")
    inner.bind("<KeyRelease>", refresh, add="+")
    return refresh


class MacrosTab(ctk.CTkFrame):

    def __init__(self, parent, event_queue, speaking_queue, *args, **kwargs):
        super().__init__(parent, *args, fg_color="transparent", **kwargs)
        self.images = {}
        self.selected = None
        self.search_after = None

        self.grid_columnconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=0)
        self.grid_rowconfigure(1, weight=1)

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.grid(column=0, row=0, columnspan=2, sticky="ew", padx=6, pady=(6, 2))
        ctk.CTkLabel(top, text="Search Icons").pack(side="left", padx=(0, 6))
        self.search = tk.StringVar()
        entry = ctk.CTkEntry(top, textvariable=self.search, width=320)
        entry.pack(side="left")
        self.refresh_clear = add_clear(entry, on_clear=self.show_matches)
        self.search.trace_add("write", lambda *_: self.search_soon())
        self.count = ctk.CTkLabel(top, text="Loading icons from the game…", text_color="gray")
        self.count.pack(side="left", padx=10)

        self.grid_frame = ctk.CTkScrollableFrame(self)
        self.grid_frame.grid(column=0, row=1, sticky="nsew", padx=6, pady=6)

        self.detail = self.make_detail()
        self.detail.grid(column=1, row=1, sticky="nsew", padx=6, pady=6)

        power_icons.start_loading()
        self.wait_for_icons()

    # --- the right side: the chosen icon and its macro ---

    def make_detail(self):
        side = ctk.CTkFrame(self, width=380)
        side.grid_columnconfigure(0, weight=1)

        self.preview = tk.Label(side, bd=0, bg=side._apply_appearance_mode(side.cget("fg_color")))
        self.preview.grid(column=0, row=0, pady=(12, 4))
        self.icon_label = ctk.CTkLabel(side, text="Pick an Icon", font=ctk.CTkFont(size=15, weight="bold"),
                                       wraplength=340)
        self.icon_label.grid(column=0, row=1, padx=10)
        self.icon_name = ctk.CTkLabel(side, text="", text_color="gray")
        self.icon_name.grid(column=0, row=2, padx=10, pady=(0, 10))

        self.tooltip = tk.StringVar()
        self.power = tk.StringVar()
        self.command = tk.StringVar()
        row = 3
        for label, var in (("Tooltip", self.tooltip), ("Power Name", self.power), ("Command", self.command)):
            ctk.CTkLabel(side, text=label, anchor="w").grid(column=0, row=row, sticky="ew", padx=10)
            ctk.CTkEntry(side, textvariable=var).grid(column=0, row=row + 1, sticky="ew", padx=10, pady=(0, 6))
            var.trace_add("write", lambda *_: self.update_macro())
            row += 2

        buttons = ctk.CTkFrame(side, fg_color="transparent")
        buttons.grid(column=0, row=row, sticky="ew", padx=10, pady=(0, 8))
        for index, (label, template) in enumerate(TEMPLATES):
            ctk.CTkButton(buttons, text=label, width=80,
                          command=lambda t=template: self.use_template(t)).grid(
                column=index % 2, row=index // 2, padx=2, pady=2, sticky="ew")
        buttons.grid_columnconfigure((0, 1), weight=1)
        row += 1

        ctk.CTkLabel(side, text="Macro", anchor="w").grid(column=0, row=row, sticky="ew", padx=10)
        self.macro_box = ctk.CTkTextbox(side, height=95, wrap="word")
        self.macro_box.grid(column=0, row=row + 1, sticky="ew", padx=10)
        self.macro_box.configure(state="disabled")
        ctk.CTkButton(side, text="Copy Macro", command=self.copy).grid(column=0, row=row + 2, pady=8)
        self.copied = ctk.CTkLabel(side, text="Paste it into the game's chat box: the button\nappears in your power tray.",
                                   text_color="gray")
        self.copied.grid(column=0, row=row + 3, padx=10, pady=(0, 10))
        return side

    def use_template(self, template):
        power = self.power.get().strip() or "Power Name"
        self.command.set(template.format(power=power))

    def update_macro(self):
        text = power_icons.macro(self.selected, self.tooltip.get(), self.command.get()) if self.selected else ""
        self.macro_box.configure(state="normal")
        self.macro_box.delete("1.0", "end")
        self.macro_box.insert("1.0", text)
        self.macro_box.configure(state="disabled")

    def copy(self):
        if not self.selected:
            self.copied.configure(text="Pick an icon first.")
            return
        text = power_icons.macro(self.selected, self.tooltip.get(), self.command.get())
        self.clipboard_clear()
        self.clipboard_append(text)
        self.copied.configure(text="Copied.  Paste it into the game's chat box:\nthe button appears in your power tray.")

    def pick(self, name):
        self.selected = name
        picture = tk.PhotoImage(file=power_icons.icon_path(name)).zoom(3)
        self.images["_preview"] = picture
        self.preview.configure(image=picture)
        readable = power_icons.readable(name)
        self.icon_label.configure(text=readable)
        self.icon_name.configure(text=name)
        power = readable.split(": ", 1)[-1]
        self.power.set(power)
        if not self.tooltip.get().strip() or self.tooltip.get() == getattr(self, "_auto_tooltip", None):
            self.tooltip.set(power)
            self._auto_tooltip = power
        self.update_macro()

    # --- the left side: the icons ---

    def wait_for_icons(self):
        if power_icons.ready():
            self.show_matches()
        else:
            self.after(300, self.wait_for_icons)

    def search_soon(self):
        # the box takes the new text just after this runs
        self.after_idle(self.refresh_clear)
        if self.search_after:
            self.after_cancel(self.search_after)
        self.search_after = self.after(SEARCH_DELAY_MS, self.show_matches)

    def image(self, name):
        if name not in self.images:
            self.images[name] = tk.PhotoImage(file=power_icons.icon_path(name)).zoom(ICON_ZOOM)
        return self.images[name]

    def show_matches(self):
        self.search_after = None
        if not power_icons.ready():
            return
        names = power_icons.names()
        if not names:
            self.count.configure(text="No icons: the game folder wasn't found.")
            return
        words = self.search.get().lower().split()
        if words:
            names = [n for n in names
                     if all(w in n.lower() or w in power_icons.readable(n).lower() for w in words)]
        for child in self.grid_frame.winfo_children():
            child.destroy()
        shown = names[:MAX_SHOWN]
        if len(names) > MAX_SHOWN:
            self.count.configure(text="Showing %d of %d icons: type more to narrow it down." % (MAX_SHOWN, len(names)))
        else:
            self.count.configure(text="%d icons.  Search by power or set, like voltaic or electrical." % len(names)
                                 if not words else "%d icons" % len(names))
        background = self.grid_frame._apply_appearance_mode(self.grid_frame.cget("fg_color"))
        for index, name in enumerate(shown):
            cell = tk.Label(self.grid_frame, image=self.image(name), cursor="hand2", bg=background, bd=2,
                            relief="flat")
            cell.grid(column=index % COLUMNS, row=index // COLUMNS, padx=2, pady=2)
            cell.bind("<Button-1>", lambda _e, n=name: self.pick(n))
            _Tip(cell, power_icons.readable(name))


class _Tip:
    """The icon's name in a small box while the mouse is over it."""

    def __init__(self, widget, text):
        self.widget, self.text, self.window = widget, text, None
        widget.bind("<Enter>", self.show, add="+")
        widget.bind("<Leave>", self.hide, add="+")

    def show(self, _event=None):
        if self.window:
            return
        x = self.widget.winfo_rootx() + 20
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 2
        self.window = tk.Toplevel(self.widget)
        self.window.wm_overrideredirect(True)
        self.window.wm_geometry("+%d+%d" % (x, y))
        tk.Label(self.window, text=self.text, bg="#ffffe0", fg="black", relief="solid", bd=1,
                 padx=4, pady=1).pack()

    def hide(self, _event=None):
        if self.window:
            self.window.destroy()
            self.window = None
