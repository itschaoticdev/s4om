"""12-11: a downloaded self-update must be installed on a SOLO lot load too (before, only the network tick's
'lot status changed' did it - 0 of 14 solo sessions that downloaded one ever installed it)."""
import os
import sys
import types

import importlib.util

here = os.path.dirname(os.path.abspath(__file__))
pkg = types.ModuleType("multimod")
sys.modules["multimod"] = pkg
logs = []
net = types.ModuleType("multimod.network")
net._is_host = False
net._clients = {}
net._client_socket = None
net._log = logs.append
net._notify = lambda t: ("queued", t)
net._notify_now = lambda t: ("now", t)
net._load_launcher_config = lambda: {}
sys.modules["multimod.network"] = net
pkg.network = net
for name in ("buy_sync",):
    m = types.ModuleType("multimod." + name)
    m.lot_up = m.lot_down = lambda: None
    sys.modules["multimod." + name] = m
    setattr(pkg, name, m)
calls = []
uc = types.ModuleType("multimod.update_check")
uc.on_lot = lambda notify: calls.append(notify)
sys.modules["multimod.update_check"] = uc
pkg.update_check = uc

spec = importlib.util.spec_from_file_location("multimod.world_flow", os.path.join(here, "..", "src", "multimod", "world_flow.py"))
wf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wf)

ok = 0
total = 0


def t(name, cond):
    global ok, total
    total += 1
    ok += bool(cond)
    print(("PASS " if cond else "FAIL ") + name)


wf.on_lot_loaded(123)
t("solo lot load installs the pending update", len(calls) == 1)
t("solo shows the message directly (no network tick to drain the queue)", calls and calls[0] is net._notify_now)

calls.clear()
net._client_socket = object()          # joined a game
net._send = lambda *a, **k: None
try:
    wf.on_lot_loaded(456)
except Exception as e:
    print("note:", e)
t("in a session it still installs, through the queued notify", len(calls) == 1 and calls[0] is net._notify)

calls.clear()
uc.on_lot = lambda notify: (_ for _ in ()).throw(RuntimeError("boom"))
net._client_socket = None
wf.on_lot_loaded(789)
t("an install error is logged, never raised into the game", any("update install failed" in l for l in logs))

print("{}/{} passed".format(ok, total))
sys.exit(0 if ok == total else 1)
