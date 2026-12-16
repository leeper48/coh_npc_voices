"""
The "Upscaled Textures" switch: turns a set of sharper game textures on or off
by running that project's own toggle script (config.json "hd_textures_toggle",
the path of its toggle.py).  Sidekick never touches the texture files itself.

The script's interface:
    toggle.py status | on | off   [--game <Homecoming folder>]
    last line of what it prints: on / off / missing
    exit 0 done; 1 the game is running, nothing changed; 2 no built textures

The switch is hidden on a PC without the script or without built textures.
"""
import logging
import os
import subprocess
import sys

from cnv.lib import settings

log = logging.getLogger(__name__)

CONFIG_KEY = "hd_textures_toggle"
LABEL = "Upscaled Textures"
TIP = ("Sharper building, tree and street textures. "
       "Takes effect the next time the game starts.")
GAME_RUNNING = "Close City of Heroes to switch textures"
TIMEOUT = 120


def script():
    path = settings.get_config_key(CONFIG_KEY)
    return path if path and os.path.isfile(path) else None


def _python():
    # the script needs only the standard library: Sidekick's own Python does
    if getattr(sys, "frozen", False):
        return "python"
    exe = sys.executable
    # pythonw has no console to flash, but python with CREATE_NO_WINDOW is
    # just as quiet and gives us its output
    return exe


def run(action):
    """
    ("on" | "off" | "missing" | None, exit code, message).  None when the
    script isn't there or couldn't be run.
    """
    path = script()
    if not path:
        return None, None, "no toggle script"
    try:
        done = subprocess.run(
            [_python(), path, action],
            capture_output=True, text=True, timeout=TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        log.warning("Upscaled textures %s: %s", action, err)
        return None, None, str(err)
    lines = [line.strip() for line in (done.stdout or "").splitlines() if line.strip()]
    state = lines[-1] if lines and lines[-1] in ("on", "off", "missing") else None
    message = (done.stderr or "").strip()
    if done.returncode == 1:
        message = GAME_RUNNING
    log.info("Upscaled textures %s: %s (exit %s) %s", action, state, done.returncode, message)
    return state, done.returncode, message
