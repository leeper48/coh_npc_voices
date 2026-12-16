"""
Keeps Sidekick's own data the same on more than one PC, through a folder
that a cloud drive (Google Drive for desktop, say) keeps in step.

What is shared: the voices picked (voices.db), the recorded lines (the npc,
player and system folders of the clip library, _death_calls and _countdown), the settings (config.json,
apart from the entries that belong to one PC), the service keys, the
shorthand list and the ElevenLabs count.

  send()     copies this PC's data to the shared folder.  Sidekick does it
             when the game closes and when its own window is closed.
  receive()  brings the shared data here when another PC has sent since
             this one last looked.  Sidekick does it as it starts.

The last one to send wins; the two are not merged.  A PC doesn't send when
nothing has changed here, nor over something another PC sent that it hasn't
received yet (it receives that the next time Sidekick starts).  Before
anything here is replaced it is set aside: the voices as
voices.before-sync.db, recordings in the clip library's _before_sync folder.

The shared folder is the "sync_dir" entry of config.json.  Without one, a
folder called "CoH Voices" in a mounted "My Drive" is looked for and a
"Sidekick sync" folder inside it is used.  With neither, nothing happens.

Nothing here uses the database layer or the window: it has to be able to
run before either is up, and on a thread of its own.
"""
import json
import logging
import os
import platform
import shutil
import sqlite3
import string
import tempfile
import threading
import time
import uuid

log = logging.getLogger(__name__)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

CONFIG_FILE = "config.json"
DATABASE = "voices.db"
DATABASE_BEFORE = "voices.before-sync.db"
# what this PC last sent or received; never shared
STATE_FILE = "sync_state.json"
# in the shared folder: who sent last, and when
MANIFEST = "sync.json"

# small files shared as they are
SHARED_FILES = (
    "eleven_labs.key",
    "openai.key",
    "gamerspeak.json",
    "elevenlabs_usage.json",
    "openai_usage.json",
    "npc_groups_learned.json",
)
# entries of config.json that belong to one PC and are never shared
LOCAL_CONFIG_KEYS = ("logdir", "clip_library_dir", "sync_dir", "binds_dir", "hd_textures_toggle")
# the parts of the clip library that are shared: not the set-aside folders,
# but the standard death calls every NPC's are made from (without them a PC
# would record its own), and the crash countdown's numbers
CLIP_FOLDERS = ("npc", "player", "system", "_death_calls", "_countdown")
CLIPS_BEFORE = "_before_sync"

# where to look when config.json doesn't say
DRIVE_FOLDER = os.path.join("My Drive", "CoH Voices")
SYNC_FOLDER = "Sidekick sync"

_lock = threading.Lock()
# what happened, for a caller that ran this before logging was set up
report = []


def _say(level, message, *args):
    log.log(level, message, *args)
    report.append((level, message % args if args else message))


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def _write_json(path, data):
    scratch = path + ".tmp"
    with open(scratch, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=4, sort_keys=True)
    os.replace(scratch, path)


def _local(name):
    return os.path.join(ROOT, name)


def sync_dir():
    """The shared folder, or None when there isn't one on this PC."""
    chosen = _read_json(_local(CONFIG_FILE)).get("sync_dir")
    if chosen:
        return chosen if os.path.isdir(os.path.dirname(chosen.rstrip("\\/")) or chosen) else None
    for letter in string.ascii_uppercase:
        folder = os.path.join(letter + ":\\", DRIVE_FOLDER)
        if os.path.isdir(folder):
            return os.path.join(folder, SYNC_FOLDER)
    return None


def clip_dir():
    return _read_json(_local(CONFIG_FILE)).get("clip_library_dir") or _local("clip_lib")


def _same(source, target):
    """Is target already a copy of source?  Size and time, not content."""
    try:
        a, b = os.stat(source), os.stat(target)
    except OSError:
        return False
    return a.st_size == b.st_size and abs(a.st_mtime - b.st_mtime) < 3


def _same_content(source, target):
    """For the small files, where reading both costs nothing."""
    try:
        with open(source, "rb") as a, open(target, "rb") as b:
            return a.read() == b.read()
    except OSError:
        return False


USAGE_FILE = "elevenlabs_usage.json"
# counts kept by PC, merged rather than replaced
USAGE_FILES = (USAGE_FILE, "openai_usage.json")


def _merge_usage(shared, local, into):
    """
    The ElevenLabs count is kept by PC (cnv/lib/usage.py), so the two copies
    are merged rather than one replacing the other: each PC keeps the lines
    it counted.
    """
    from cnv.lib import usage

    if not os.path.exists(shared) and not os.path.exists(local):
        return
    merged = usage.merge(usage.read(local), usage.read(shared))
    if merged != usage.read(into):
        os.makedirs(os.path.dirname(os.path.abspath(into)), exist_ok=True)
        usage.write(merged, into)


def _copy(source, target):
    """Copy by way of a scratch file, so a half-written copy is never used."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    scratch = target + ".part"
    shutil.copy2(source, scratch)
    os.replace(scratch, target)


def _files_under(folder):
    """Every file under folder, as paths relative to it."""
    out = set()
    for root, _, files in os.walk(folder):
        for name in files:
            if not name.endswith(".part"):
                out.add(os.path.relpath(os.path.join(root, name), folder))
    return out


def _mirror(source, target, aside=None):
    """
    Make target hold what source holds.  A file target has and source
    doesn't is moved under `aside` when that is given, else deleted.
    Returns (copied, removed).
    """
    copied = removed = 0
    wanted = _files_under(source) if os.path.isdir(source) else set()
    for name in sorted(wanted):
        if not _same(os.path.join(source, name), os.path.join(target, name)):
            _copy(os.path.join(source, name), os.path.join(target, name))
            copied += 1
    if os.path.isdir(target):
        for name in sorted(_files_under(target) - wanted):
            try:
                if aside:
                    os.makedirs(os.path.dirname(os.path.join(aside, name)), exist_ok=True)
                    os.replace(os.path.join(target, name), os.path.join(aside, name))
                else:
                    os.remove(os.path.join(target, name))
                removed += 1
            except OSError as err:
                log.warning("Sync could not clear %s: %s", name, err)
    return copied, removed


def _clips(folder):
    """Every shared recording under a clip library, relative to it."""
    out = set()
    for part in CLIP_FOLDERS:
        for name in _files_under(os.path.join(folder, part)):
            out.add(os.path.join(part, name))
    return out


def _fingerprint():
    """
    Changes whenever this PC's shared data does: sizes and times, nothing
    read.  The ElevenLabs count is left out, it changes with every line.
    """
    marks = []
    for name in (DATABASE, CONFIG_FILE) + SHARED_FILES:
        if name in USAGE_FILES:
            continue
        try:
            info = os.stat(_local(name))
            marks.append("%s:%s:%d" % (name, info.st_size, info.st_mtime))
        except OSError:
            marks.append(name + ":none")
    newest = count = 0
    for name in _clips(clip_dir()):
        try:
            newest = max(newest, int(os.stat(os.path.join(clip_dir(), name)).st_mtime))
            count += 1
        except OSError:
            pass
    marks.append("clips:%d:%d" % (count, newest))
    return "|".join(marks)


def _snapshot(database, target):
    """A copy of the database that is whole even while it is in use."""
    source = sqlite3.connect(database, timeout=15)
    try:
        copy = sqlite3.connect(target)
        try:
            source.backup(copy)
        finally:
            copy.close()
    finally:
        source.close()


def send(reason=""):
    """
    Copy this PC's data to the shared folder.  Returns True when it was
    sent, False when there is no shared folder or something went wrong.
    """
    folder = sync_dir()
    if not folder:
        return False
    with _lock:
        try:
            started = time.time()
            state = _read_json(_local(STATE_FILE))
            waiting = _news(folder, state)
            if waiting:
                _say(
                    logging.WARNING,
                    "Sync: not sending, %s sent on %s and that hasn't been received here yet. "
                    "It is received the next time Sidekick starts.",
                    waiting.get("from"), waiting.get("sent"),
                )
                return False
            fingerprint = _fingerprint()
            if state.get("fingerprint") == fingerprint and os.path.exists(os.path.join(folder, MANIFEST)):
                log.info("Sync: nothing has changed here, nothing to send")
                return False
            os.makedirs(folder, exist_ok=True)

            if os.path.exists(_local(DATABASE)):
                with tempfile.TemporaryDirectory() as scratch:
                    snapshot = os.path.join(scratch, DATABASE)
                    _snapshot(_local(DATABASE), snapshot)
                    _copy(snapshot, os.path.join(folder, DATABASE))

            copied = removed = 0
            for part in CLIP_FOLDERS:
                c, r = _mirror(
                    os.path.join(clip_dir(), part),
                    os.path.join(folder, "clip_lib", part),
                )
                copied, removed = copied + c, removed + r

            for name in SHARED_FILES:
                if name in USAGE_FILES:
                    _merge_usage(os.path.join(folder, name), _local(name), into=os.path.join(folder, name))
                    continue
                if os.path.exists(_local(name)) and not _same_content(_local(name), os.path.join(folder, name)):
                    _copy(_local(name), os.path.join(folder, name))

            config = _read_json(_local(CONFIG_FILE))
            _write_json(
                os.path.join(folder, CONFIG_FILE),
                {k: v for k, v in config.items() if k not in LOCAL_CONFIG_KEYS},
            )

            # last of all: this is what tells the other PC there is news
            stamp = {
                "id": uuid.uuid4().hex,
                "sent": time.strftime("%Y-%m-%d %H:%M:%S"),
                "from": platform.node(),
                # for the receiver to tell that everything has arrived
                "recordings": len(_clips(clip_dir())),
            }
            _write_json(os.path.join(folder, MANIFEST), stamp)
            _write_json(
                _local(STATE_FILE),
                {"seen": stamp["id"], "sent": stamp["sent"], "fingerprint": fingerprint},
            )
            _say(
                logging.INFO,
                "Sync: sent to the shared folder%s (%s recordings copied, %s cleared, %.1f s)",
                " (%s)" % reason if reason else "", copied, removed, time.time() - started,
            )
            return True
        except Exception as err:
            _say(logging.WARNING, "Sync: could not send to %s: %s", folder, err)
            return False


def news():
    """The shared folder's stamp when it holds something this PC hasn't seen, else None."""
    folder = sync_dir()
    if not folder:
        return None
    return _news(folder, _read_json(_local(STATE_FILE)))


def _news(folder, state):
    stamp = _read_json(os.path.join(folder, MANIFEST))
    if not stamp.get("id") or stamp["id"] == state.get("seen"):
        return None
    return stamp


def receive(before_database=None):
    """
    Bring the shared data here if another PC has sent since this one last
    looked.  `before_database` is called just before voices.db is replaced
    (to let go of it).  Returns True when something was brought in.
    """
    stamp = news()
    if not stamp:
        return False
    folder = sync_dir()
    with _lock:
        try:
            started = time.time()
            _say(logging.INFO, "Sync: newer data from %s, sent %s", stamp.get("from"), stamp.get("sent"))

            # the drive brings files over in its own time and order
            arrived = len(_clips(os.path.join(folder, "clip_lib")))
            if arrived < int(stamp.get("recordings") or 0):
                _say(
                    logging.WARNING,
                    "Sync: only %s of %s recordings have arrived in the shared folder; "
                    "nothing was changed, it will be tried the next time Sidekick starts",
                    arrived, stamp.get("recordings"),
                )
                return False

            shared_database = os.path.join(folder, DATABASE)
            if os.path.exists(shared_database):
                incoming = _local(DATABASE + ".incoming")
                shutil.copy2(shared_database, incoming)
                check = sqlite3.connect(incoming)
                try:
                    healthy = check.execute("pragma integrity_check").fetchone()[0] == "ok"
                except sqlite3.DatabaseError:
                    healthy = False
                finally:
                    check.close()
                if not healthy:
                    os.remove(incoming)
                    raise ValueError("the shared voices.db is damaged; nothing was changed")
                if before_database:
                    before_database()
                if os.path.exists(_local(DATABASE)):
                    _snapshot(_local(DATABASE), _local(DATABASE_BEFORE))
                os.replace(incoming, _local(DATABASE))

            copied = removed = 0
            for part in CLIP_FOLDERS:
                if not os.path.isdir(os.path.join(folder, "clip_lib", part)):
                    # sent by a PC that doesn't share this part yet: keep ours
                    continue
                c, r = _mirror(
                    os.path.join(folder, "clip_lib", part),
                    os.path.join(clip_dir(), part),
                    aside=os.path.join(clip_dir(), CLIPS_BEFORE, part),
                )
                copied, removed = copied + c, removed + r

            for name in SHARED_FILES:
                shared = os.path.join(folder, name)
                if name in USAGE_FILES:
                    _merge_usage(shared, _local(name), into=_local(name))
                    continue
                if os.path.exists(shared) and not _same_content(shared, _local(name)):
                    _copy(shared, _local(name))

            shared_config = _read_json(os.path.join(folder, CONFIG_FILE))
            if shared_config:
                mine = _read_json(_local(CONFIG_FILE))
                merged = {k: v for k, v in shared_config.items() if k not in LOCAL_CONFIG_KEYS}
                merged.update({k: mine[k] for k in LOCAL_CONFIG_KEYS if k in mine})
                _write_json(_local(CONFIG_FILE), merged)

            _write_json(
                _local(STATE_FILE),
                {"seen": stamp["id"], "received": stamp.get("sent"), "fingerprint": _fingerprint()},
            )
            _say(
                logging.INFO,
                "Sync: received (%s recordings copied, %s set aside, %.1f s)",
                copied, removed, time.time() - started,
            )
            return True
        except Exception as err:
            _say(logging.WARNING, "Sync: could not receive from %s: %s", folder, err)
            return False


def send_in_background(reason=""):
    """send() on a thread of its own, for callers that mustn't wait."""
    worker = threading.Thread(target=send, args=(reason,), daemon=True, name="sync-send")
    worker.start()
    return worker
