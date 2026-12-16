"""Script mods that failed to load when the game started.

12-12: 168 of 431 S4OM live logs had them: mods that need Sims 4 Community Library without it
installed, MC Command Center or WickedWhims parts out of date for the game patch, mods unpacked
one folder too deep... The game only writes them to lastException.txt, so players never knew,
and blamed the multiplayer mod for what those mods (do not) do; a mod that works for one player
and not the other can also make a co-op game drift apart. At the first lot, S4OM reads this run's
reports and tells the player once which mods failed and what to do.

The parsing and wording are pure (tested in tools/mod_health_test.py); only scan()/on_lot() touch
files and the game.
"""
import os
import re
import time

from multimod import network
from multimod import userdir as _userdir

LOADED_AT = time.time()
WINDOW_S = 900            # files changed this long before S4OM loaded still count (the import pass)
MAX_FILES = 6
MAX_BYTES = 2 * 1024 * 1024
MAX_NAMES = 4

# One report per line in lastException*.txt; the game's importer writes
#   <sessionid>ID</sessionid> ... <desyncdata>  Failure: 'pkg/sub/mod' (pkg.sub.mod) &#13;&#10;
#        <message> (ExcType: <message>)&#13;&#10;Traceback ...
_SESSION = re.compile(r"<sessionid>([^<]+)</sessionid>")
_FAIL = re.compile(r"Failure: '([^']+)' \(([^)]*)\)(?:\s|&#13;|&#10;)*(.*?) \((\w+): ")
_NO_MODULE = re.compile(r"No module named '([^']+)'")

NEEDS = "needs"            # detail = the missing mod's package
MISSING = "missing"        # its own files are missing or one folder too deep
OUTDATED = "outdated"      # made for another game patch
BROKEN = "broken"          # anything else
SOURCE = "source"          # 12-16: a mod's source code (loose .py, a Scripts folder) put in Mods

FRIENDLY = {
    "sims4communitylib": "Sims 4 Community Library",
    "wickedwhims": "WickedWhims",
    "turbolib": "TURBODRIVER's TurboLib",
    "lot51_core": "Lot 51 Core Library",
    "xmlinjector": "XML Injector",
}

_OTHER_MP = ("sims4multiplayer", "s4mp", "simsync", "ts4together", "ts4_together")
# S4OM's own archive ships these (older builds also ctypes/_aix, ctypes/macholib, which never
# import in the game): never blamed on the player's other mods.
_OWN = ("multimod", "ctypes")


# Mods that ship several top-level packages: one name for all of them.
FAMILIES = (("mc_", "MC Command Center"), ("wickedwhims", "WickedWhims"), ("turbolib", "TurboLib"),
            ("wonderfulwhims", "WonderfulWhims"), ("sims4communitylib", "Sims 4 Community Library"))


def mod_name(top):
    """Pure (tested). The name to show for a mod's top folder or package."""
    low = top.lower()
    for prefix, name in FAMILIES:
        if low.startswith(prefix):
            return name
    return top


_ABS = re.compile(r"^(?:[A-Za-z]:)?/")


def loose_path(norm):
    """Pure (tested). (path from the Mods folder, loose) for a failure path with / separators. The game
    names a script inside a .ts4script by its path in the archive ('mymod/core') but a loose .py file
    by its full path ('C:/Users/x/Documents/Electronic Arts/The Sims 4/Mods/S4CL-3.23/Scripts/x'):
    12-15 mod health then called the mod "C:"."""
    if not _ABS.match(norm):
        return norm, False
    low = norm.lower()
    i = low.rfind("/mods/")
    if i >= 0:
        return norm[i + 6:], True
    parts = [p for p in norm.split("/") if p]
    return "/".join(parts[-2:]), True


def is_source(rest):
    """Pure (tested). A loose path that looks like a mod's source code download, not the mod."""
    parts = [p.lower() for p in rest.split("/")]
    return "scripts" in parts[1:-1] or parts[0].endswith(("-master", "-main", "-source", "_source"))


def failures(lines):
    """Pure (tested). [(sessionid, path, message, exc_type)] for each import failure report."""
    out = []
    for line in lines:
        if "Failure: '" not in line:
            continue
        m = _FAIL.search(line)
        if not m:
            continue
        s = _SESSION.search(line)
        out.append((s.group(1) if s else "", m.group(1), m.group(3).strip(), m.group(4)))
    return out


def classify(path, message, exc_type):
    """Pure (tested). (kind, detail) for one failure."""
    top = path.replace("\\", "/").split("/")[0].lower()
    m = _NO_MODULE.search(message)
    if m:
        missing_top = m.group(1).split(".")[0].lower()
        if missing_top != top:
            return NEEDS, m.group(1).split(".")[0]
        return MISSING, ""
    if exc_type in ("ImportError", "AttributeError") or "cannot import name" in message:
        return OUTDATED, ""
    return BROKEN, ""


def summarize(fails, session=None):
    """Pure (tested). {mod: (kind, detail)} in first-seen order, one entry per mod (its top folder or
    archive package). session: only that game run's reports. Skips compiled-cache junk and other
    multiplayer mods (mod_conflicts handles those)."""
    out = {}
    for sid, path, message, exc_type in fails:
        if session is not None and sid != session:
            continue
        norm, loose = loose_path(path.replace("\\", "/"))
        if "__pycache__" in norm or norm.lower().startswith("__macosx") or "/__macosx/" in norm.lower():
            continue    # 12-16: __MACOSX = Mac unzip leftovers (._ copies), nothing real failed
        top = norm.split("/")[0]
        low = top.lower()
        if not top or low in _OWN or any(k in low for k in _OTHER_MP):
            continue
        kind, detail = classify(norm, message, exc_type)
        if loose and is_source(norm):
            kind, detail = SOURCE, ""
        top = mod_name(top)
        if kind == NEEDS and mod_name(detail) == top:   # a WickedWhims part missing another one
            kind, detail = MISSING, ""
        prev = out.get(top)
        # One line per mod: "needs X" says the most, then outdated, missing, broken.
        rank = {SOURCE: -1, NEEDS: 0, OUTDATED: 1, MISSING: 2, BROKEN: 3}
        if prev is None or rank[kind] < rank[prev[0]]:
            out[top] = (kind, detail)
    return out


def current_session(fails):
    """Pure (tested). The sessionid of the last report (this game run's), or None."""
    for sid, _p, _m, _e in reversed(fails):
        if sid:
            return sid
    return None


def _why(kind, detail):
    if kind == NEEDS:
        return "needs {} (not installed or out of date)".format(FRIENDLY.get(detail.lower(), detail))
    if kind == OUTDATED:
        return "made for another game patch - update it"
    if kind == MISSING:
        return "files missing or one folder too deep - reinstall it"
    if kind == SOURCE:
        return "that folder is the mod's source code, not the mod - delete it from Mods and install the mod's release instead"
    return "error while loading - update or remove it"


def message(summary):
    """Pure (tested). The notice for the player, or "" when nothing failed."""
    if not summary:
        return ""
    items = list(summary.items())
    # Mods that need the same library: one line for all of them.
    lines, by_need = [], {}
    for mod, (kind, detail) in items:
        if kind == NEEDS:
            by_need.setdefault(detail.lower(), (detail, []))[1].append(mod)
    done = set()
    for mod, (kind, detail) in items:
        if mod in done:
            continue
        if kind == NEEDS:
            name, mods = by_need[detail.lower()]
            done.update(mods)
            shown = ", ".join(mods[:3]) + (" and {} more".format(len(mods) - 3) if len(mods) > 3 else "")
            lines.append("{}: {}".format(shown, _why(kind, name)))
        else:
            done.add(mod)
            lines.append("{}: {}".format(mod, _why(kind, detail)))
    more = len(lines) - MAX_NAMES
    text = "; ".join(lines[:MAX_NAMES]) + ("; and {} more".format(more) if more > 0 else "")
    return ("S4OM: {} script mod{} did not load when the game started (not S4OM's doing, but in co-op a "
            "mod that works for only one of you can make your games drift apart) - {}.".format(
                len(items), "" if len(items) == 1 else "s", text))


def _read_lines(path):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > MAX_BYTES:
                f.seek(size - MAX_BYTES)
            data = f.read(MAX_BYTES)
        return data.decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def scan(sims_dir=None, now=None):
    """This game run's import failures: {mod: (kind, detail)}."""
    sims_dir = sims_dir if sims_dir is not None else _userdir.SIMS_DIR
    since = LOADED_AT - WINDOW_S
    try:
        names = os.listdir(sims_dir)
    except OSError:
        return {}
    files = []
    for n in names:
        low = n.lower()
        if not (low.startswith("lastexception") and low.endswith(".txt")):
            continue
        p = os.path.join(sims_dir, n)
        try:
            m = os.path.getmtime(p)
        except OSError:
            continue
        if m >= since:
            files.append((m, p))
    files.sort()
    fails = []
    for _m, p in files[-MAX_FILES:]:
        fails += failures(_read_lines(p))
    return summarize(fails, current_session(fails))


_told = [False]
_found = [None]


def _scan_once():
    """Scan + log once per game start; later calls reuse the result."""
    if _found[0] is not None:
        return _found[0]
    t0 = time.time()
    found = scan()
    _found[0] = found
    if not found:
        network._log("mod health: no script mod failed to load ({:.0f} ms)".format((time.time() - t0) * 1000))
        return found
    network._log("mod health: {} script mod(s) failed to load ({:.0f} ms): {}".format(
        len(found), (time.time() - t0) * 1000,
        ", ".join("{} ({}{})".format(k, v[0], " " + v[1] if v[1] else "") for k, v in list(found.items())[:12])))
    return found


def on_lot(notify=None):
    """First time in a lot this game: log and show the failed mods (once)."""
    if _told[0]:
        return
    _told[0] = True
    found = _scan_once()
    if found:
        (notify or network._notify)(message(found))


def on_failed_load():
    """12-12: a lot shut down before it finished loading (broken mods often stop the load: 0 lots loaded in 9
    sessions of one player). No UI exists there, so the failed mods only go to the log, for support."""
    _scan_once()
