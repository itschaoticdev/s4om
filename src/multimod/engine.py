# -*- coding: utf-8 -*-
"""Native game functions S4OM calls directly (through ctypes, see native.py).

These are the functions the game's own screens call - Load Game, Place Lot from the
Library - so S4OM can do those steps for the player. They live inside TS4_x64.exe, so
each is listed per game version with its first bytes; if a patch moves or changes one,
the bytes won't match and S4OM falls back to asking the player to click instead of
calling something wrong.

To support a new game version: find each function again (same handlers, see the notes)
and add the version below.
"""
import os
import re

from multimod import network

# name -> (address, first bytes as hex)
#   load_slot        (int slot)                 - LoadSaveSlot handler's core call
#   apply_blueprint  (u64 tray id, u8 flags) ->bool - BBApplyBlueprint core; flags 1=furnished,
#                                                  2=keep venue type
#   bb_ctx           () -> ptr                  - build/buy context BBApplyBlueprint fetches first
#   bb_prepare       (ptr ctx, u8 on) -> bool   - called with on=1 before applying
KNOWN = {
    "1.128.90.1030": {
        "load_slot": (0x14019F2F0, "405355565741564883ec4048c7442430feffffff448bf133ff893da161780240"),
        "apply_blueprint": (0x140A021E0, "4c8bd1488b0dfe4ef5014885c97411488b01440fb6c24533"),
        "bb_ctx": (0x1409D56C0, "488b05c916f801c3cccccccccccccccc"),
        "bb_prepare": (0x1409D5700, "4057415641574883ec5048c7442440feffffff48895c2478"),
    },
}

_cache = {}


def game_version():
    try:
        path = os.path.join(os.path.dirname(os.path.dirname(network.CMD_PATH)), "GameVersion.txt")
        with open(path, "rb") as f:
            m = re.search(rb"\d+\.\d+\.\d+\.\d+", f.read(200))
        return m.group(0).decode() if m else ""
    except OSError:
        return ""


def fn(name, restype, *argtypes):
    """ctypes function for `name`, or (None, reason). Checked once, then cached."""
    key = (name, restype, argtypes)
    if key in _cache:
        return _cache[key]
    version = game_version()
    table = KNOWN.get(version)
    if not table or name not in table:
        res = (None, "game version {} not supported yet".format(version or "?"))
    else:
        addr, sig = table[name]
        from multimod import native
        ctypes, _how = native.load_ctypes()
        got = ctypes.string_at(addr, len(sig) // 2).hex()
        if got != sig:
            res = (None, "{} not where expected (bytes {})".format(name, got[:16]))
        else:
            res = (ctypes.CFUNCTYPE(restype, *argtypes)(addr), "ok")
    _cache[key] = res
    return res


def apply_lot(tray_id, furnished=True, keep_venue=False, prepare=True):
    """Place a Library lot (Tray instance id) on the active lot, like Place Lot in build mode.
    Returns (ok, message)."""
    from multimod import native
    ctypes, _how = native.load_ctypes()
    apply_bp, why = fn("apply_blueprint", ctypes.c_bool, ctypes.c_uint64, ctypes.c_uint8)
    ctx_fn, why2 = fn("bb_ctx", ctypes.c_void_p)
    prep, why3 = fn("bb_prepare", ctypes.c_bool, ctypes.c_void_p, ctypes.c_uint8)
    if not (apply_bp and ctx_fn and prep):
        return False, why if not apply_bp else (why2 if not ctx_fn else why3)
    if prepare:
        ctx = ctx_fn()
        network._log("engine: apply_lot ctx {}".format(hex(ctx or 0)))
        if ctx:
            prep(ctx, 1)
            network._log("engine: apply_lot prepared")
    flags = (1 if furnished else 0) | (2 if keep_venue else 0)
    network._log("engine: apply_lot calling apply {:x} flags {}".format(int(tray_id), flags))
    ok = bool(apply_bp(ctypes.c_uint64(int(tray_id)), flags))
    network._log("engine: apply_lot {:x} flags {} -> {}".format(int(tray_id), flags, ok))
    return ok, "placed" if ok else "the game refused the lot"


# ---------- run on the game's main (window/UI) thread ----------
# Python mods run on the simulation thread; some game functions (Place Lot) expect the UI
# thread and crash elsewhere. The game window's message handler runs on that thread, so we
# hook it and post ourselves a message to run queued jobs there.
WM_S4OM = 0x8000 + 0x534          # WM_APP + 'S4'
_main = {"hwnd": None, "old": None, "proc": None, "jobs": []}


def _game_hwnd(ctypes):
    from ctypes import wintypes
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    me = k32.GetCurrentProcessId()
    found = []
    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _l):
        pid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == me and u32.IsWindowVisible(hwnd) and u32.GetWindowTextLengthW(hwnd) > 0:
            found.append(hwnd)
        return True
    u32.EnumWindows(EnumProc(cb), 0)
    return found[0] if found else None


def _install_main_hook():
    if _main["proc"] is not None:
        return True
    from multimod import native
    ctypes, _how = native.load_ctypes()
    from ctypes import wintypes
    u32 = ctypes.windll.user32
    hwnd = _game_hwnd(ctypes)
    if not hwnd:
        return False
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    u32.SetWindowLongPtrW.restype = ctypes.c_void_p
    u32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
    u32.CallWindowProcW.restype = LRESULT
    u32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

    def proc(h, msg, w, l):
        if msg == WM_S4OM:
            jobs, _main["jobs"] = _main["jobs"], []
            for job in jobs:
                try:
                    job()
                except Exception as e:
                    network._log("engine: main-thread job failed: {}".format(e))
            return 0
        return u32.CallWindowProcW(_main["old"], h, msg, w, l)
    cproc = WNDPROC(proc)
    _main["proc"] = cproc                      # keep alive
    _main["hwnd"] = hwnd
    _main["old"] = u32.SetWindowLongPtrW(hwnd, -4, ctypes.cast(cproc, ctypes.c_void_p))
    network._log("engine: main-thread hook on window {:x}".format(hwnd))
    return True


def on_main_thread(job):
    """Queue job() to run on the game's UI thread. Returns False if that isn't available."""
    if not _install_main_hook():
        return False
    from multimod import native
    ctypes, _how = native.load_ctypes()
    _main["jobs"].append(job)
    ctypes.windll.user32.PostMessageW(_main["hwnd"], WM_S4OM, 0, 0)
    return True


def thread_info():
    from multimod import native
    ctypes, _how = native.load_ctypes()
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    hwnd = _game_hwnd(ctypes)
    return {"python_thread": k32.GetCurrentThreadId(),
            "window_thread": u32.GetWindowThreadProcessId(hwnd, None) if hwnd else None}


# ---------- watch the game's own placement events (Python side of Place Lot) ----------
def _install_event_logs():
    import build_buy
    for name in ("c_api_on_apply_blueprint_lot_begin", "c_api_on_apply_blueprint_lot_end",
                 "c_api_on_lot_clearing_begin", "c_api_on_lot_clearing_end"):
        orig = getattr(build_buy, name, None)
        if orig is None or getattr(orig, "_s4om_patched", False):
            continue

        def make(orig, name):
            def wrapper(*args, **kwargs):
                network._log("engine: game event {}".format(name.replace("c_api_on_", "")))
                return orig(*args, **kwargs)
            wrapper._s4om_patched = True
            return wrapper
        setattr(build_buy, name, make(orig, name))


try:
    _install_event_logs()
except Exception as _e:
    network._log("engine: event logs failed: {}".format(_e))


try:
    import sims4.commands

    @sims4.commands.Command('mp_lot_apply', command_type=sims4.commands.CommandType.Live)
    def mp_lot_apply(tray_id=None, flags="1", _connection=None):
        out = sims4.commands.CheatOutput(_connection)
        if not tray_id:
            out("usage: mp_lot_apply <tray id hex, e.g. 0x0d4c1e2f3a4b5c6d> [flags 1=furnished]")
            return
        f = int(flags)
        network._log("engine: threads {}".format(thread_info()))

        def job():
            ok, msg = apply_lot(int(str(tray_id), 16), furnished=bool(f & 1), keep_venue=bool(f & 2),
                                prepare=not (f & 4))
            network._log("engine: main-thread apply -> {} ({})".format(ok, msg))
        try:
            if f & 8:                      # 8 = run here on the Python thread (old way, for comparison)
                job()
                out("apply ran on the Python thread")
            elif on_main_thread(job):
                out("apply queued on the game's main thread - see mp_debug.log")
            else:
                out("couldn't reach the game window")
        except Exception as e:
            out("apply error: {}".format(e))
            network._log("engine: mp_lot_apply error {}".format(e))
except Exception:
    pass
