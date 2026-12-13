"""A small box with some text, shown while the mouse is over a widget."""
import tkinter as tk


class Tip:

    def __init__(self, widget, text):
        """text: a string, or a function that returns the text when shown."""
        self.widget, self.text, self.window = widget, text, None
        widget.bind("<Enter>", self.show, add="+")
        widget.bind("<Leave>", self.hide, add="+")

    def show(self, _event=None):
        if self.window:
            return
        text = self.text() if callable(self.text) else self.text
        if not text:
            return
        self.window = tk.Toplevel(self.widget)
        self.window.wm_overrideredirect(True)
        tk.Label(self.window, text=text, bg="#ffffe0", fg="black", relief="solid", bd=1,
                 padx=6, pady=2, justify="left").pack()
        self.window.update_idletasks()
        # below the widget, kept on the screen
        x = self.widget.winfo_rootx()
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 2
        x = min(x, self.widget.winfo_screenwidth() - self.window.winfo_width() - 4)
        self.window.wm_geometry("+%d+%d" % (max(0, x), y))

    def hide(self, _event=None):
        if self.window:
            self.window.destroy()
            self.window = None
