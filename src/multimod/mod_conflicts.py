"""S4OM: warn when another Sims 4 multiplayer mod is installed next to S4OM.

2026-12-06: a player's game also loaded a second multiplayer mod (a loose "sims4multiplayer"
scripts folder in Mods). Two multiplayer mods hook the same game functions; her host game
ended abruptly twice. The launcher only removes the old Sims4Multiplayer.ts4script, so a
folder (or a renamed copy) was never noticed. On load: look through Mods (two levels deep),
log what was found, and tell the player once in-game.
12-06: the check runs at the main menu, where a pop-up can't be shown (the game has no zone yet), so the
warning never appeared. It is shown when the player is first in a lot (network calls on_lot()).
"""
import os
import re

from multimod import network
from multimod import userdir as _userdir

# Folder / file names (lower case, letters and digits only, extension dropped) of other
# multiplayer mods. Exact names, so a mod that merely contains "mp" is never flagged.
OTHER_MP = ("sims4multiplayer", "sims4mp", "s4mp", "simsmultiplayer", "ts4multiplayer")
MAX_ENTRIES = 20000     # stop looking after this many entries (huge CC folders)
MAX_DEPTH = 2           # Mods\a\b
_found = []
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


def find(mods_dir, max_entries=MAX_ENTRIES, max_depth=MAX_DEPTH):
    """Paths (relative to Mods) of other multiplayer mods; folders are not looked into further."""
    found, seen = [], 0
    root_depth = mods_dir.rstrip("\\/").count(os.sep)
    for here, dirs, files in os.walk(mods_dir):
        depth = here.rstrip("\\/").count(os.sep) - root_depth
        keep = []
        for d in dirs:
            seen += 1
            if is_other_mp(d, True):
                found.append(os.path.relpath(os.path.join(here, d), mods_dir))
            elif depth + 1 < max_depth:
                keep.append(d)
        dirs[:] = keep
        for f in files:
            seen += 1
            if is_other_mp(f):
                found.append(os.path.relpath(os.path.join(here, f), mods_dir))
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
    return found


def message(found):
    return ("S4OM: another multiplayer mod is installed ({}). Two multiplayer mods fight over the same "
            "game functions and can end your game - remove it from your Mods folder.".format("Mods\\" + found[0]))


def on_lot():
    """First time in a lot this game: show the warning (once)."""
    if _found and not _told[0]:
        _told[0] = True
        network._notify(message(_found))


check()
