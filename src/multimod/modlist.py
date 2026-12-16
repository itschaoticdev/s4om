# -*- coding: utf-8 -*-
"""Mod lists compared between players (12-16, Kody: other mods have to work in co-op).

Each player's game runs its own copy of every mod: a script mod (MCCC, WickedWhims, a career mod...) that only
one player has changes that player's game only, and custom content (CC) one player lacks can't be shown on
their PC. Nobody knew - they blamed S4OM for things drifting apart. Now, when another player joins (or you
join), both games send a short summary of their Mods folder: script mods by name (with size, so different
versions show), and CC as a count + a digest. When the summaries differ each player gets ONE notice naming the
script mods only one of you has (or in another version) and how many CC files differ; when only the CC
differs, the full CC list (4-byte name+size hashes) is asked for to count it exactly.

Runs on S4OM's plugin API (multimod/api.py, mod id "s4om") - the first plugin. Scanning runs on its own
thread at start; no game imports.
"""
import base64
import hashlib
import os
import struct
import threading
import time
import zlib

from multimod import api
from multimod import userdir as _userdir

MOD_ID = "s4om"
MAX_SCRIPTS = 400
MAX_PKG_HASHES = 40000           # 160 KB raw: enough for very large CC folders
MAX_DEPTH = 6
MAX_SHOWN = 4
OWN = ("s4om", "multimod")       # our own files never count
SCRIPT_EXT = (".ts4script",)
PKG_EXT = (".package",)

MODS_DIR = _userdir.sims_path("Mods")
LAST_NAME = "mp_modlist_last.json"   # the S4OM app's Mods tab shows the last comparison from this file

_scan = {"done": False, "summary": None, "hashes": None}
_told = set()                    # pids told about this session
_asked = {}                      # pid -> when we asked for their full CC list
ASK_WAIT = 15.0


# ---------- pure (tools/modlist_test.py) ----------
def norm_name(name):
    n = name.lower()
    for ext in SCRIPT_EXT + PKG_EXT + (".zip",):
        if n.endswith(ext):
            n = n[:-len(ext)]
    return n.strip()


def is_own(name):
    n = norm_name(name)
    return n.startswith(OWN) or n.endswith("s4om")


def pkg_hash(name, size):
    return zlib.crc32("{}|{}".format(name.lower(), int(size)).encode("utf-8")) & 0xffffffff


def scan_dir(mods_dir, walk=os.walk, getsize=os.path.getsize):
    """-> (scripts {name: size}, package hashes [int]). Script mods = .ts4script archives and folders holding
    loose .py/.pyc files (their top folder under Mods)."""
    scripts, hashes = {}, []
    base_depth = mods_dir.rstrip("\\/").count(os.sep)
    for here, dirs, files in walk(mods_dir):
        depth = here.rstrip("\\/").count(os.sep) - base_depth
        if depth >= MAX_DEPTH:
            dirs[:] = []
        rel_top = os.path.relpath(here, mods_dir).split(os.sep)[0]
        for f in files:
            low = f.lower()
            try:
                if low.endswith(SCRIPT_EXT):
                    if not is_own(f):
                        scripts[norm_name(f)] = int(getsize(os.path.join(here, f)))
                elif low.endswith(PKG_EXT):
                    hashes.append(pkg_hash(f, getsize(os.path.join(here, f))))
                elif low.endswith((".py", ".pyc")) and rel_top not in (".", "") and not is_own(rel_top) \
                        and "__pycache__" not in here.lower():
                    key = norm_name(rel_top) + " (loose scripts)"
                    scripts[key] = scripts.get(key, 0) + int(getsize(os.path.join(here, f)))
            except OSError:
                continue
    return scripts, sorted(set(hashes))


def digest(hashes):
    return hashlib.sha1(b"".join(struct.pack("<I", h) for h in hashes)).hexdigest()[:16]


def summary_of(scripts, hashes):
    items = sorted(scripts.items())[:MAX_SCRIPTS]
    return {"v": 1, "scripts": [[n, s] for n, s in items], "pkg_count": len(hashes), "pkg_digest": digest(hashes)}


def pack_hashes(hashes):
    return base64.b64encode(zlib.compress(b"".join(struct.pack("<I", h) for h in hashes[:MAX_PKG_HASHES]))).decode()


def unpack_hashes(text):
    raw = zlib.decompress(base64.b64decode(text))
    return [struct.unpack_from("<I", raw, i)[0] for i in range(0, len(raw) - len(raw) % 4, 4)]


def diff(mine, theirs, my_hashes=None, their_hashes=None):
    """-> {"only_me": [...], "only_them": [...], "versions": [...], "cc_me": n|None, "cc_them": n|None,
    "cc_differs": bool}. CC counts exact when both hash lists are known, else None."""
    a = {str(n): s for n, s in mine.get("scripts", [])}
    b = {str(n): s for n, s in theirs.get("scripts", [])}
    out = {"only_me": sorted(set(a) - set(b)), "only_them": sorted(set(b) - set(a)),
           "versions": sorted(n for n in set(a) & set(b) if a[n] != b[n]),
           "cc_differs": mine.get("pkg_digest") != theirs.get("pkg_digest"), "cc_me": None, "cc_them": None}
    if my_hashes is not None and their_hashes is not None:
        sa, sb = set(my_hashes), set(their_hashes)
        out["cc_me"], out["cc_them"] = len(sa - sb), len(sb - sa)
        out["cc_differs"] = bool(out["cc_me"] or out["cc_them"])
    return out


def same(d):
    return not (d["only_me"] or d["only_them"] or d["versions"] or d["cc_differs"])


def _names(lst):
    shown = ", ".join(lst[:MAX_SHOWN])
    return shown + (" and {} more".format(len(lst) - MAX_SHOWN) if len(lst) > MAX_SHOWN else "")


def notice(d, other):
    """The one notice for the player, or "" when nothing differs."""
    if same(d):
        return ""
    parts = []
    if d["only_me"]:
        parts.append("only you have {}".format(_names(d["only_me"])))
    if d["only_them"]:
        parts.append("only {} has {}".format(other, _names(d["only_them"])))
    if d["versions"]:
        parts.append("different versions of {}".format(_names(d["versions"])))
    if d["cc_me"] or d["cc_them"]:
        cc = []
        if d["cc_me"]:
            cc.append("{} only you have".format(d["cc_me"]))
        if d["cc_them"]:
            cc.append("{} only {} has".format(d["cc_them"], other))
        parts.append("custom content files: " + ", ".join(cc))
    elif d["cc_differs"] and d["cc_me"] is None:
        parts.append("your custom content folders differ")
    return ("S4OM: your mods differ from {}'s - {}. Script mods only one of you has change only that game, and "
            "custom content one of you lacks can't show for them: for the smoothest game, use the same mods.".format(other, "; ".join(parts)))


# ---------- runtime ----------
def _log(msg):
    try:
        from multimod import network
        network._log(msg)
    except Exception:
        pass


def _notify(text):
    try:
        from multimod import network
        network._notify(text)
    except Exception:
        pass


def _do_scan():
    try:
        scripts, hashes = scan_dir(MODS_DIR)
        _scan.update(summary=summary_of(scripts, hashes), hashes=hashes, done=True, fresh=True)
        _log("modlist: {} script mod(s), {} custom content file(s) in Mods".format(len(scripts), len(hashes)))
    except Exception as e:
        _scan["done"] = True
        _log("modlist: scan failed: {}".format(e))


def _main_tick():
    """Main thread: the scan just finished - send it to whoever is here, compare lists that came first."""
    if _asked:
        _check_waits()
    if not _scan.get("fresh"):
        return
    _scan["fresh"] = False
    for pid in list(api.players()):
        _send_summary(pid)
    for pid in list(_theirs):
        _compare(pid)


def _check_waits():
    """Main thread: their full CC list never came - tell what we know."""
    now = time.time()
    for pid, when in list(_asked.items()):
        if pid not in _told and now - when > ASK_WAIT:
            _compare(pid, gave_up=True)


def _send_summary(pid):
    if _scan["summary"] is not None:
        api.send(MOD_ID, "modlist", _scan["summary"], to=pid)


_theirs = {}                     # pid -> summary


def _on_joined(pid, name):
    _send_summary(pid)


def _on_left(pid, name):
    _theirs.pop(pid, None)
    _told.discard(pid)
    _asked.pop(pid, None)


def _on_session_end():
    _theirs.clear()
    _told.clear()
    _asked.clear()


def _compare(pid, their_hashes=None, gave_up=False):
    mine, theirs = _scan["summary"], _theirs.get(pid)
    if mine is None or theirs is None or pid in _told:
        return
    d = diff(mine, theirs, _scan["hashes"] if their_hashes is not None else None, their_hashes)
    if d["cc_differs"] and their_hashes is None and not gave_up:
        if pid in _asked:
            return                                   # their full CC list is on its way
        if api.send(MOD_ID, "modlist_req", {"v": 1}, to=pid):
            _asked[pid] = time.time()
            return                                   # the notice comes with their full CC list
    _told.add(pid)
    other = api.players().get(pid, "the other player")
    _log("modlist: vs {} ({}): only me {}, only them {}, versions {}, cc me {} them {} differs {}".format(
        other, pid, d["only_me"][:20], d["only_them"][:20], d["versions"][:20], d["cc_me"], d["cc_them"],
        d["cc_differs"]))
    _write_last(other, d)
    text = notice(d, other)
    if text:
        _notify(text)


def _write_last(other, d):
    """Mods/mp_modlist_last.json: {"players": {name: {diff, "at"}}} - the last comparison with each player."""
    import json
    path = os.path.join(MODS_DIR, LAST_NAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            cur = json.load(f)
        if not isinstance(cur, dict) or not isinstance(cur.get("players"), dict):
            cur = {"players": {}}
    except Exception:
        cur = {"players": {}}
    cur["players"][str(other)[:40]] = dict(d, at=int(time.time()))
    if len(cur["players"]) > 20:
        for k in sorted(cur["players"], key=lambda k: cur["players"][k].get("at", 0))[:-20]:
            cur["players"].pop(k, None)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cur, f, indent=1)
        os.replace(tmp, path)
    except Exception as e:
        _log("modlist: can't write {}: {}".format(LAST_NAME, e))


def _on_modlist(data, sender):
    if not isinstance(data, dict) or not isinstance(data.get("scripts"), list):
        return
    _theirs[sender] = data
    _compare(sender)


def _on_req(data, sender):
    if _scan["hashes"] is None:
        return
    api.send(MOD_ID, "modlist_cc", {"v": 1, "h": pack_hashes(_scan["hashes"])}, to=sender)


def _on_cc(data, sender):
    try:
        hashes = unpack_hashes(data.get("h", ""))
    except Exception:
        return
    _compare(sender, hashes)


def install():
    api._internal_limits[MOD_ID] = 1024 * 1024          # our own CC list may be large (sent once)
    api.register(MOD_ID, "modlist", _on_modlist)
    api.register(MOD_ID, "modlist_req", _on_req)
    api.register(MOD_ID, "modlist_cc", _on_cc)
    api.on("player_joined", _on_joined)
    api.on("player_left", _on_left)
    api.on("session_end", _on_session_end)
    api._tick_hooks.append(_main_tick)
    threading.Thread(target=_do_scan, name="s4om-modlist", daemon=True).start()
