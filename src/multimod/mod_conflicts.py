"""S4OM: warn when another Sims 4 multiplayer mod is installed next to S4OM.

2026-12-06: a player's game also loaded a second multiplayer mod (a loose "sims4multiplayer"
scripts folder in Mods). Two multiplayer mods hook the same game functions; her host game
ended abruptly twice. The launcher only removes the old Sims4Multiplayer.ts4script, so a
folder (or a renamed copy) was never noticed. On load: look through Mods (two levels deep),
log what was found, and tell the player once in-game.
12-06: the check runs at the main menu, where a pop-up can't be shown (the game has no zone yet), so the
warning never appeared. It is shown when the player is first in a lot (network calls on_lot()).
12-06 (0.7.6.2): four players in one evening still had the folder - they start the game without the
launcher, which is what moves it. The mod now moves it too, to the "S4OM disabled mods" folder next to Mods (the same
place as the launcher; nothing is deleted), so the next start is clean.
12-07: no live log ever showed a "mod check" line, yet 22 sessions (one on 0.7.6.3) had the game import
'sims4multiplayer/lib/...cpython-312' files at start. The folder sits deeper than two levels (loose scripts go
in Mods/<mod>/Scripts/...) or inside a script archive with another name. Folders are now looked for five
levels deep, and .ts4script / .zip files (two levels, where the game loads them) are opened to see whether
their top level is another multiplayer mod's package.
"""
import os
import re

from multimod import network
from multimod import userdir as _userdir

# Folder / file names (lower case, letters and digits only, extension dropped) of other
# multiplayer mods. Exact names, so a mod that merely contains "mp" is never flagged.
OTHER_MP = ("sims4multiplayer", "sims4mp", "s4mp", "simsmultiplayer", "ts4multiplayer")
MAX_ENTRIES = 20000     # stop looking after this many entries (huge CC folders)
MAX_DEPTH = 2           # files: Mods\a\file (where the game loads script archives)
MAX_DIR_DEPTH = 5       # folders: Mods\a\Scripts\sims4multiplayer (12-07)
MAX_ARCHIVES = 400      # script archives opened per start
ARCHIVE_EXT = (".ts4script", ".zip")
DISABLED_DIR = "S4OM disabled mods"   # = launcher's DISABLED_DIR
_found = []
_moved = []
_returned = []   # 12-08: moved out before and back again (the other mod's launcher reinstalls it)
_told = [False]


def _stem(name):
    base = name
    for ext in (".ts4script", ".zip", ".package"):
        if base.lower().endswith(ext):
            base = base[:-len(ext)]
            break
    return re.sub(r"[^a-z0-9]", "", base.lower())


DISABLED_EXT = (".disabled", ".s4om-off", ".off", ".bak")   # the game never loads these


def is_other_mp(name, is_dir=False):
    """Pure (tested): True for a file / folder name that is another multiplayer mod.
    12-06: "Sims4Multiplayer.ts4script.disabled" (the launcher's own rename) was flagged too. Only
    files: the game still loads the scripts inside a renamed folder."""
    if not is_dir and name.lower().endswith(DISABLED_EXT):
        return False
    s = _stem(name)
    if not s or s.startswith("s4om"):
        return False
    return s in OTHER_MP or s.startswith("sims4multiplayer")


def archive_has_other_mp(path):
    """True when a script archive's top level holds another multiplayer mod's package, whatever the
    archive is called (12-07). Only the archive's directory is read."""
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                top = n.replace("\\", "/").split("/", 1)[0]
                if top and is_other_mp(top, True):
                    return True
    except Exception:
        return False
    return False


def find(mods_dir, max_entries=MAX_ENTRIES, max_depth=MAX_DEPTH, max_dir_depth=MAX_DIR_DEPTH):
    """Paths (relative to Mods) of other multiplayer mods; folders are not looked into further.
    Folders are matched down to max_dir_depth, files (by name, or archives by what they hold) down to max_depth."""
    found, seen, archives = [], 0, 0
    root_depth = mods_dir.rstrip("\\/").count(os.sep)
    for here, dirs, files in os.walk(mods_dir):
        depth = here.rstrip("\\/").count(os.sep) - root_depth
        keep = []
        for d in dirs:
            seen += 1
            if is_other_mp(d, True):
                found.append(os.path.relpath(os.path.join(here, d), mods_dir))
            elif depth + 1 < max_dir_depth:
                keep.append(d)
        dirs[:] = keep
        if depth < max_depth:
            for f in files:
                seen += 1
                if is_other_mp(f):
                    found.append(os.path.relpath(os.path.join(here, f), mods_dir))
                elif f.lower().endswith(ARCHIVE_EXT) and not _stem(f).startswith("s4om") and archives < MAX_ARCHIVES:
                    archives += 1
                    if archive_has_other_mp(os.path.join(here, f)):
                        found.append(os.path.relpath(os.path.join(here, f), mods_dir))
        else:
            seen += len(files)
        if seen >= max_entries:
            break
    return found


def check():
    try:
        mods = _userdir.sims_path("Mods")
        if not os.path.isdir(mods):
            return []
        found = find(mods)
    except Exception as e:
        network._log("mod check error: {}".format(e))
        return []
    _found[:] = found
    if found:
        network._log("mod check: another multiplayer mod is installed next to S4OM: {}".format(", ".join(found[:5])))
        dest = _userdir.sims_path(DISABLED_DIR)
        _returned[:] = came_back(found, dest)
        if _returned:
            network._log("mod check: these were moved out before and are back - something reinstalls them "
                         "(the other mod's launcher?): {}".format(", ".join(_returned[:5])))
        _moved[:] = move_out(mods, dest, found)
        if _moved:
            network._log("mod check: moved out of Mods to {} (the game has them loaded until it is restarted): {}".format(
                DISABLED_DIR, ", ".join(_moved[:5])))
    return found


def move_out(mods_dir, dest, found):
    """Move the found entries (paths relative to Mods) into dest; nothing is deleted. A file the game
    holds open stays (the warning still tells the player). Returns the paths moved."""
    moved = []
    for rel in found:
        src = os.path.join(mods_dir, rel)
        try:
            os.makedirs(dest, exist_ok=True)
            name = os.path.basename(rel)
            target, n = os.path.join(dest, name), 1
            while os.path.exists(target):
                n += 1
                target = os.path.join(dest, "{} ({})".format(name, n))
            os.rename(src, target)   # same drive; all or nothing (no half-copied folder)
            moved.append(rel)
        except Exception as e:
            network._log("mod check: could not move {}: {}".format(rel, e))
    return moved


def came_back(found, dest):
    """Pure-ish (tested): the found entries a copy of which is already in the disabled folder."""
    try:
        there = set(n.lower() for n in os.listdir(dest))
    except OSError:
        return []
    return [rel for rel in found if os.path.basename(rel).lower() in there]


def message(found, moved=(), returned=()):
    if returned:
        return ("S4OM: the other multiplayer mod ({}) was back in your Mods folder - S4OM had moved it out before, "
                "so something puts it back, most likely that mod's own launcher. S4OM moved it out again. "
                "To stop this, uninstall the other multiplayer mod or stop starting the game with its launcher, "
                "then restart the game once.".format("Mods\\" + returned[0]))
    if moved and len(moved) == len(found):
        return ("S4OM: another multiplayer mod was installed ({}). Two multiplayer mods fight over the same "
                "game functions and can end your game, so S4OM moved it to the \"{}\" folder next to Mods. "
                "Restart the game once.".format("Mods\\" + found[0], DISABLED_DIR))
    return ("S4OM: another multiplayer mod is installed ({}). Two multiplayer mods fight over the same "
            "game functions and can end your game - remove it from your Mods folder.".format("Mods\\" + found[0]))


def on_lot():
    """First time in a lot this game: show the warning (once)."""
    if _found and not _told[0]:
        _told[0] = True
        network._notify(message(_found, _moved, _returned))


check()
