# -*- coding: utf-8 -*-
"""engine.scan_functions: find the native build/load functions in a game build not in KNOWN.

Synthetic code section only (the patterns + relations engine.py relies on) - no game bytes here.
The real check ran on 1.130.84.1020 on 12-11: all 8 found, live building worked (rig_joiner_build.py).
Run:  py -3.7 -X utf8 tools/engine_scan_test.py
"""
import os
import struct
import sys
import tempfile

_HOME = tempfile.mkdtemp(prefix="s4om_test_")
os.makedirs(os.path.join(_HOME, "Documents", "Electronic Arts", "The Sims 4", "Mods"), exist_ok=True)
os.environ["USERPROFILE"] = _HOME
os.environ["HOME"] = _HOME

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402
t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import engine  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("{} {}".format("PASS" if ok else "FAIL", name))


VA = 0x140001000


def fill(hexs, disp=b"\x11\x22\x33\x44"):
    """Pattern text -> bytes, wildcards filled with disp (4 at a time)."""
    out, d = bytearray(), 0
    for tok in hexs.split():
        if tok == "??":
            out.append(disp[d % 4])
            d += 1
        else:
            out += bytes.fromhex(tok)
    return bytes(out)


def call(at, target):
    return b"\xe8" + struct.pack("<i", target - (at + 5))


def build(drop_msg_init_call=False, dup_apply=False, decoy=True, ctx_moved=False):
    text = bytearray(b"\x90" * 0x20000)

    def put(off, data):
        text[off:off + len(data)] = data
    P = engine.PATTERNS
    put(0x1000, fill(P["load_slot"]))
    put(0x2000, fill(P["apply_blueprint"]))
    if dup_apply:
        put(0x2800, fill(P["apply_blueprint"], b"\x99\x88\x77\x66"))
    put(0x3040, fill(P["bb_prepare"]))
    put(0x3000 if not ctx_moved else 0x2F00, fill(P["bb_ctx"]))
    svc = VA + 0x5000
    put(0x5000, fill(P["msg_service"]))
    put(0x6000, fill(P["bp_msg_init"]))            # the real one (called from the UI block)
    put(0x7000, fill(P["bp_msg_init"]))            # same prologue elsewhere, never called there
    conf = 0x8000
    put(conf, bytes.fromhex("4883ec28") + call(VA + conf + 4, svc) + bytes.fromhex("4885c07415"))
    if not drop_msg_init_call:
        put(conf + 0x100, call(VA + conf + 0x100, VA + 0x6000))
    save = conf + engine.CONFIRM_BEFORE_SAVE_UI
    put(save, call(VA + save, svc) + fill(" ".join(P["bp_save_ui"].split()[5:])))
    if decoy:                                       # same bytes, calls something else
        put(0xA000, call(VA + 0xA000, VA + 0xB000) + fill(" ".join(P["bp_save_ui"].split()[5:])))
    return bytes(text)


r = engine.scan_functions(build(), VA)
want = {"load_slot": 0x1000, "apply_blueprint": 0x2000, "bb_prepare": 0x3040, "bb_ctx": 0x3000,
        "msg_service": 0x5000, "bp_msg_init": 0x6000, "lot_confirm_ui": 0x8000,
        "bp_save_ui": 0x8000 + engine.CONFIRM_BEFORE_SAVE_UI}
check("all 8 found at the right places", isinstance(r, dict) and r == {k: VA + v for k, v in want.items()})
check("decoy bp_save_ui (calls elsewhere) ignored", isinstance(r, dict))
r = engine.scan_functions(build(drop_msg_init_call=True), VA)
check("bp_msg_init not called from the UI block -> refused", r == (None, "bp_msg_init called 0 ways"))
r = engine.scan_functions(build(dup_apply=True), VA)
check("apply_blueprint twice -> refused, nothing guessed", r == (None, "apply_blueprint found 2 times"))
r = engine.scan_functions(build(ctx_moved=True), VA)
check("bb_ctx not right before bb_prepare -> refused", r == (None, "bb_ctx not right before bb_prepare"))
r = engine.scan_functions(b"\x90" * 0x1000, VA)
check("nothing there -> refused", r[0] is None)

# fn(): an unknown version uses the scan; a known one still uses KNOWN
engine._cache.clear()
engine._scanned.clear()
engine.game_version = lambda: "9.9.9.9"
engine._scan_game = lambda: (None, "test: no code")
f, why = engine.fn("apply_blueprint", None)
check("unknown version + failed scan -> no function, says why", f is None and "test: no code" in why)
engine._cache.clear()
engine._scanned.clear()
engine.game_version = lambda: "9.9.9.8"
engine._scan_game = lambda: {"apply_blueprint": 0x1234}
import types  # noqa: E402
from multimod import native  # noqa: E402
made = []
native.load_ctypes = lambda: (types.SimpleNamespace(CFUNCTYPE=lambda *a: (lambda addr: made.append(addr) or "FN")), "t")
f, why = engine.fn("apply_blueprint", None)
check("unknown version + scan -> function at the found address", f == "FN" and made == [0x1234] and "found" in why)
f, why = engine.fn("bb_ctx", None)
check("name the scan didn't find -> refused", f is None and "no bb_ctx" in why)

print("\n{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
