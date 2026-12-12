# -*- coding: utf-8 -*-
"""Auto-load: the game opens straight into the session's save - no main menu clicks.

The launcher writes "autoload_slot" (the save slot number, e.g. 2 for Slot_00000002.save)
and "autoload_id" (a fresh id per Start) into mp_launcher_config.json before starting the
game. When the game reaches the main menu, this calls the game's own load-save function
(the one the Load Game screen calls) with that slot. Each autoload_id is used once, so going
back to the main menu later doesn't reload anything.

The function is native code inside TS4_x64.exe, called through ctypes (see native.py). Its
address is only trusted after checking its first bytes, so a game patch that moves it just
turns auto-load off (you load the save yourself) instead of crashing.
"""
import json
import os
import time

from multimod import network

# game build -> (address of the load-save-slot function, its first bytes)
KNOWN = {
    "1.128.90.1030": (0x14019F2F0, "405355565741564883ec4048c7442430feffffff448bf133ff893da161780240"),
    "1.129.39.1030": (0x14019F770, "405355565741564883ec4048c7442430feffffff448bf133ff893d216d780240"),
    "1.130.60.1030": (0x14019FD80, "405355565741564883ec4048c7442430feffffff448bf133ff893d1177780240"),
}

_done_ids = set()
_hooked = False
last = {}
_pending = None          # re-sync: {"slot": int, "until": epoch} - load this on the next main menu
PENDING_MINUTES = 20


def _state_path():
    return os.path.join(os.path.dirname(network.CMD_PATH), "mp_autoload_done.json")


def _game_version():
    try:
        path = os.path.join(os.path.dirname(os.path.dirname(network.CMD_PATH)), "GameVersion.txt")
        import re
        with open(path, "rb") as f:
            m = re.search(rb"\d+\.\d+\.\d+\.\d+", f.read(200))
        return m.group(0).decode() if m else ""
    except OSError:
        return ""


# The function's first bytes in every build so far, up to the RIP displacement that changes with each patch.
PROLOGUE = bytes.fromhex("405355565741564883ec4048c7442430feffffff448bf133ff893d")


def find_prologue(text, text_va):
    """Pure (tested). The one address in `text` (mapped at text_va) where PROLOGUE starts, or (None, why)."""
    first = text.find(PROLOGUE)
    if first < 0:
        return None, "load function not found in the game's code"
    if text.find(PROLOGUE, first + 1) >= 0:
        return None, "load function bytes found more than once"
    return text_va + first, "ok"


def _scan_game():
    """12-10 (Sims 4 1.130.84.1020): a patch moved the function and its file is encrypted on disk (EA's .ooa
    protection), so a new KNOWN entry can't be made from the download. The running game is decrypted: look
    for the function's first bytes in its code section. (address, reason)."""
    from multimod import native
    ctypes, _how = native.load_ctypes()
    import struct
    base = ctypes.windll.kernel32.GetModuleHandleW(None)
    if not base:
        return None, "no game module"
    pe = struct.unpack_from("<I", ctypes.string_at(base + 0x3C, 4))[0]
    hdr = ctypes.string_at(base + pe, 0x18 + 0xF0)
    nsec = struct.unpack_from("<H", hdr, 6)[0]
    opt = struct.unpack_from("<H", hdr, 0x14)[0]
    secs = ctypes.string_at(base + pe + 0x18 + opt, 40 * nsec)
    for i in range(nsec):
        name = secs[40 * i:40 * i + 8].rstrip(b"\x00")
        vsize, va = struct.unpack_from("<II", secs, 40 * i + 8)
        if name == b".text":
            return find_prologue(ctypes.string_at(base + va, vsize), base + va)
    return None, "no .text section"


_scanned = {}


def _load_fn(version=None):
    """ctypes function for the game's load-save-slot, or (None, reason)."""
    version = version or _game_version()
    known = KNOWN.get(version)
    if not known:
        if version not in _scanned:
            try:
                _scanned[version] = _scan_game()
            except Exception as e:
                _scanned[version] = (None, "scan failed: {}".format(e))
            network._log("autoload: game {} not in the table - searched its code: {}".format(
                version or "?", "found at 0x{:X}".format(_scanned[version][0]) if _scanned[version][0]
                else _scanned[version][1]))
        addr, why = _scanned[version]
        if addr is None:
            return None, "game version {} not supported yet ({})".format(version or "?", why)
        from multimod import native
        ctypes, _how = native.load_ctypes()
        return ctypes.CFUNCTYPE(None, ctypes.c_int)(addr), "ok"
    addr, sig = known
    from multimod import native
    ctypes, _how = native.load_ctypes()
    got = ctypes.string_at(addr, len(sig) // 2).hex()
    if got != sig:
        return None, "load function not where expected (bytes {})".format(got[:16])
    return ctypes.CFUNCTYPE(None, ctypes.c_int)(addr), "ok"


def _used(aid):
    if aid in _done_ids:
        return True
    try:
        with open(_state_path(), "r", encoding="utf-8") as f:
            return json.load(f).get("id") == aid
    except (OSError, ValueError):
        return False


def _mark(aid):
    _done_ids.add(aid)
    try:
        with open(_state_path(), "w", encoding="utf-8") as f:
            json.dump({"id": aid, "at": int(time.time())}, f)
    except OSError:
        pass


def arm(slot, minutes=PENDING_MINUTES):
    """Re-sync (joiner): open `slot` the next time the main menu shows, within `minutes`.
    The Load host's game button goes to the main menu; this makes the save open by itself."""
    global _pending
    _pending = {"slot": int(slot), "until": time.time() + minutes * 60}
    network._log("autoload: armed slot {} for the next main menu".format(slot))


def disarm():
    global _pending
    _pending = None


def maybe_autoload(cfg=None):
    """Called on reaching the main menu. Returns a short status string."""
    global _pending
    if _pending is not None:
        slot, until = _pending["slot"], _pending["until"]
        _pending = None                      # once, even if the load below fails
        if time.time() <= until:
            return _load(slot, "re-sync")
        network._log("autoload: re-sync load for slot {} expired".format(slot))
    cfg = cfg if cfg is not None else (network._load_launcher_config() or {})
    slot, aid = cfg.get("autoload_slot"), str(cfg.get("autoload_id") or "")
    if slot in (None, "") or not aid:
        return "off"
    if _used(aid):
        return "already used"
    _mark(aid)                       # once per Start, even if the call below fails
    return _load(slot, "id " + aid)


def _load(slot, label):
    global last
    fn, why = _load_fn()
    if fn is None:
        network._log("autoload: skipped - " + why)
        network._notify("S4OM: couldn't open the save automatically ({}). Load it from Load Game.".format(why))
        last = {"slot": slot, "ok": False, "why": why}
        return "skipped: " + why
    network._log("autoload: loading slot {} ({})".format(slot, label))
    fn(int(slot))
    last = {"slot": slot, "ok": True, "at": time.time()}
    _watch_arrival(slot)
    return "loading"


def _watch_arrival(slot):
    """Log whether the save opened in the household. 2026-10-22 the host's save opened on the world
    map instead, and nothing in the log said so - this line is what to look for in Send logs."""
    import threading

    def watch():
        for _ in range(60):                       # up to 5 minutes (software-rendered loads are slow)
            time.sleep(5)
            if network._has_active_sim():
                network._log("autoload: slot {} opened in the household ({:.0f}s)".format(slot, time.time() - last.get("at", 0)))
                return
        network._log("autoload: slot {} - no household Sim 5 min after loading: it probably opened on the world "
                     "map (Manage Worlds). Was the save last saved from there?".format(slot))
    threading.Thread(target=watch, daemon=True).start()


def _on_main_menu(orig):
    def wrapper(*args, **kwargs):
        res = orig(*args, **kwargs)
        try:
            network._log("autoload: main menu -> {}".format(maybe_autoload()))
        except Exception as e:
            network._log("autoload error: {}".format(e))
        try:
            from multimod import update_check
            import multimod
            update_check.on_menu(getattr(multimod, "_BUILD", ""))
        except Exception as e:
            network._log("self-update at the main menu failed: {}".format(e))
        return res
    wrapper._s4om_patched = True
    return wrapper


def install():
    global _hooked
    if _hooked:
        return
    import services
    if not getattr(services.on_enter_main_menu, "_s4om_patched", False):
        services.on_enter_main_menu = _on_main_menu(services.on_enter_main_menu)
    _hooked = True
    network._log("autoload: hooked main menu")


try:
    install()
except Exception as _e:
    network._log("autoload: hook failed: {}".format(_e))

try:
    import sims4.commands

    @sims4.commands.Command('mp_autoload', command_type=sims4.commands.CommandType.Live)
    def mp_autoload(_connection=None):
        fn, why = _load_fn()
        sims4.commands.CheatOutput(_connection)("autoload: function {} | last {}".format(why, last))
except Exception:
    pass
