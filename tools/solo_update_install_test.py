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
net._notif_q = []
net._pending_notifs = []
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

# 12-12: a lot that never finished loading (broken mods) is logged with the failed mods
failed_loads = []
mh = types.ModuleType("multimod.mod_health")
mh.on_failed_load = lambda: failed_loads.append(1)
sys.modules["multimod.mod_health"] = mh
pkg.mod_health = mh
uc.on_lot = lambda notify: None
net._client_socket = None
wf._lot_up = False
logs.clear()
wf.on_lot_teardown(5)
t("teardown with no load before it: logged + mod health scanned",
  any("shut down before it finished loading" in l for l in logs) and failed_loads == [1])
logs.clear()
wf.on_lot_loaded(5)
wf.on_lot_teardown(5)
t("normal load then teardown: no failed-load line", not any("before it finished" in l for l in logs)
  and failed_loads == [1])

# 12-12: our lot-loaded code runs even when the game's own call raises
zone_mod = types.ModuleType("zone")


class Zone(object):
    id = 42

    def on_teardown(self, *a):
        return "down"

    def on_loading_screen_animation_finished(self, *a):
        raise ValueError("another mod broke")


zone_mod.Zone = Zone
sys.modules["zone"] = zone_mod
wf._hooked = False
wf.install()
seen = []
real = wf.on_lot_loaded
wf.on_lot_loaded = lambda zid: seen.append(zid)
try:
    Zone().on_loading_screen_animation_finished()
    raised = False
except ValueError:
    raised = True
wf.on_lot_loaded = real
t("game error still raised to the game", raised)
t("our lot-loaded code ran anyway", seen == [42])

# 12-13: lot load start / slow / done / gave up are logged
logs.clear()
wf.on_lot_loading(9, now=1000.0)
t("load start logged", any("lot 9 starts loading" in l for l in logs))
t("no warning before 60 s", wf.loading_watch(now=1059.0) is None)
t("warning at 60 s", wf.loading_watch(now=1061.0) == 61.0 and any("still loading after 61 s" in l for l in logs))
t("not twice for the same step", wf.loading_watch(now=1100.0) is None)
t("next at 180 s", wf.loading_watch(now=1181.0) is not None)
wf._lot_up = False
wf.on_lot_teardown(9)
t("teardown during a load: gave up logged", any("gave up loading" in l for l in logs))
t("watch stops after teardown", wf.loading_watch(now=5000.0) is None)
logs.clear()
wf.on_lot_loading(10)
wf.on_lot_loaded(10)
t("load done: time logged", any("took" in l and "to load" in l for l in logs))
Zone.start_services = lambda self, *a: "started"
wf._hooked = False
wf.install()
logs.clear()
t("start_services hook returns the game's result", Zone().start_services(1, 2) == "started")
t("start_services hook logs the start", any("lot 42 starts loading" in l for l in logs))

print("{}/{} passed".format(ok, total))
sys.exit(0 if ok == total else 1)
