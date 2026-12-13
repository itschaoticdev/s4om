"""world_flow solo notice pump + first-lot notices (12-12): they only ran from the network tick, never solo."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import two_process_test as t  # noqa: E402

t._install_game_stubs()
sys.path.insert(0, t.SRC)

from multimod import network, world_flow as wf  # noqa: E402

res = []


def check(name, cond):
    res.append(bool(cond))
    if not cond:
        print("FAIL", name)


shown, logs = [], []
active = [False]
network._log = logs.append


def fake_now(text):           # the real _notify_now: holds the text back while no Sim is active
    if not active[0]:
        network._queue_notify(text)
        return
    shown.append(text)


network._notify_now = fake_now
network._has_active_sim = lambda: active[0]
network._clients.clear() if hasattr(network._clients, "clear") else None
network._client_socket = None


def reset():
    del network._notif_q[:]
    del network._pending_notifs[:]
    network._notif_recent.clear()
    network._notif_last = 0.0
    shown.clear()
    wf._pump["handle"] = None


# 1. First-lot notices go through the queue (network._notify), each module once.
calls = []
for name in ("mod_conflicts", "mod_health", "howto_tip"):
    mod = __import__("multimod." + name, fromlist=[name])
    mod.on_lot = (lambda n: (lambda notify=None: calls.append((n, notify))))(name)
wf.first_lot_notices()
check("all three first-lot notices called with the queue", [c[0] for c in calls] ==
      ["mod_conflicts", "mod_health", "howto_tip"] and all(c[1] is network._notify for c in calls))
from multimod import mod_health  # noqa: E402
mod_health.on_lot = lambda notify=None: 1 / 0
calls.clear()
wf.first_lot_notices()
check("one failing notice doesn't stop the others", [c[0] for c in calls] == ["mod_conflicts", "howto_tip"]
      and any("mod_health notice failed" in l for l in logs))

# 2. Pump: nothing waiting -> no alarm.
reset()
added = []
check("nothing waiting: no alarm", not wf.start_solo_notice_pump(add_alarm=lambda cb: added.append(cb) or "H")
      and not added)

# 3. Three notices, Sim not active yet for the first ticks, then shown one per NOTIF_GAP.
reset()
for txt in ("update", "mods", "tip"):
    network._notify(txt)
check("alarm started", wf.start_solo_notice_pump(add_alarm=lambda cb: added.append(cb) or "H")
      and wf._pump["handle"] == "H")
now = 1000.0
wf._pump["until"] = now + wf.PUMP_SECS
real_time = wf.time.time
orig_net_time = network.time.time
clock = [now]
network.time.time = lambda: clock[0]
try:
    keep = wf.pump_step(clock[0])                   # no Sim: first text held back
    check("no active Sim: held, pump keeps going", keep and not shown and len(network._pending_notifs) == 1)
    active[0] = True
    steps = 0
    while steps < 30:
        clock[0] += 1.0
        steps += 1
        if not wf.pump_step(clock[0]):
            break
    check("all three shown once the Sim is active", sorted(shown) == ["mods", "tip", "update"])
    check("pump stops when nothing is left", not network._notif_q and not network._pending_notifs and steps < 30)
    # 4. Time is up: stops even with something waiting.
    reset()
    active[0] = False
    network._notify("late")
    wf._pump["until"] = clock[0] - 1
    check("time up: stop", wf.pump_step(clock[0]) is False)
finally:
    network.time.time = orig_net_time

# 5. Stop cancels once; the callback stops in a session.
cancelled = []
wf._pump["handle"] = "H2"
wf.stop_solo_notice_pump(cancel=cancelled.append)
wf.stop_solo_notice_pump(cancel=cancelled.append)
check("cancel once", cancelled == ["H2"] and wf._pump["handle"] is None)
reset()
network._notify("x")
wf._pump["until"] = real_time() + 60
wf._pump["handle"] = "H3"
orig_in = wf._in_session
wf._in_session = lambda: True
import types  # noqa: E402
alarms = sys.modules.get("alarms") or types.ModuleType("alarms")
sys.modules["alarms"] = alarms
orig_cancel = getattr(alarms, "cancel_alarm", None)
alarms.cancel_alarm = cancelled.append
try:
    wf._pump_cb(None)
    check("in a session the pump hands over to the network tick", wf._pump["handle"] is None and "H3" in cancelled)
finally:
    wf._in_session = orig_in
    if orig_cancel is not None:
        alarms.cancel_alarm = orig_cancel

print("notice_pump_test: {}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
