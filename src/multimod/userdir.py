# -*- coding: utf-8 -*-
"""Where this player's The Sims 4 folder really is (Mods, Saves, Tray).

fork 2026-11-15 (ticket #4): every path used to be ~/Documents/Electronic Arts/The Sims 4. When
Windows' Documents folder is moved (another drive, OneDrive), the launcher writes the session
config into the REAL Documents, but the mod read a stale config (and wrote its log) under
~/Documents - so a host's game joined an old room ("ERR NO_ROOM") and "Send logs" sent an empty
log. Order: where the game loaded us from > Windows' Documents setting > the old default.
No game imports here - used before anything else loads.
"""
import os

_DEFAULT = os.path.join(os.path.expanduser("~"), "Documents", "Electronic Arts", "The Sims 4")


def from_module_path(path, isdir=os.path.isdir):
    """Pure (tested): '...\\The Sims 4\\Mods\\[sub\\]S4OM.ts4script\\multimod\\x.pyc' -> '...\\The Sims 4'."""
    if not path:
        return None
    parts = path.replace("\\", "/").split("/")
    for i in range(len(parts) - 1, 0, -1):
        if parts[i].lower() == "mods":
            root = "/".join(parts[:i])
            if root.endswith(":"):
                root += "/"
            root = os.path.normpath(root)
            if isdir(os.path.join(root, "Mods")):
                return root
    return None


def _from_registry():
    try:
        import winreg
    except Exception:
        return None
    for key, expand in ((r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders", True),
                        (r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders", False)):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                val, _ = winreg.QueryValueEx(k, "Personal")
            docs = os.path.expandvars(val) if expand else val
            root = os.path.join(docs, "Electronic Arts", "The Sims 4")
            if os.path.isdir(root):
                return root
        except Exception:
            continue
    return None


def _find():
    try:
        found = from_module_path(os.path.abspath(__file__))
        if found:
            return found
    except Exception:
        pass
    return _from_registry() or _DEFAULT


SIMS_DIR = _find()
MODS_DIR = os.path.join(SIMS_DIR, "Mods")


def sims_path(*parts):
    return os.path.join(SIMS_DIR, *parts)


def mods_path(*parts):
    return os.path.join(MODS_DIR, *parts)
