# -*- coding: utf-8 -*-
"""Lot-loading gate (network.py, 12-06): while the lot is not running, world updates that need it wait
(one-off changes) or are skipped (repeating streams) instead of failing ('NoneType' ... 'sim_info_manager'),
and the held ones run once the lot is up. Also: a pop-up asked for at the main menu is kept, not lost."""
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["S4OM_LIVE_LOG"] = "0"
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402
t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import network as N  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


svc = sys.modules["services"]
zone = {"z": None}


class Zone:
    def __init__(self, running):
        self.is_zone_running = running


old_cz = getattr(svc, "current_zone", None)
svc.current_zone = lambda: zone["z"]

check("no zone = not ready", N.zone_ready() is False)
zone["z"] = Zone(False)
check("zone spinning up = not ready", N.zone_ready() is False)
zone["z"] = Zone(True)
check("zone running = ready", N.zone_ready() is True)


def boom():
    raise AttributeError("'NoneType' object has no attribute 'current_zone'")


svc.current_zone = boom
check("current_zone raising = not ready", N.zone_ready() is False)
svc.current_zone = Zone(True)
check("a non-callable fake counts as ready", N.zone_ready() is True)
del svc.current_zone
check("no current_zone API counts as ready", N.zone_ready() is True)
svc.current_zone = lambda: zone["z"]

# pure hold
held, stats = [], [0, 0]
first = N.hold_message(held, stats, ({"type": "sim_look"}, None), "sim_look")
N.hold_message(held, stats, ({"type": "sim_pos"}, None), "sim_pos")
check("one-off held, stream skipped, first flagged", first and len(held) == 1 and stats == [1, 1])
check("second is not first", N.hold_message(held, stats, ({"type": "inventory"}, None), "inventory") is False)
h2, s2 = [], [0, 0]
for i in range(10):
    N.hold_message(h2, s2, ({"type": "object_state", "i": i}, None), "object_state", max_held=4)
check("held list capped (oldest go)", len(h2) == 4 and h2[0][0]["i"] == 6 and s2[1] == 6)

# end to end through _process_incoming
calls = []
fake_look = types.ModuleType("multimod.look_sync")
fake_look.process_message = lambda d: calls.append(("look", d.get("n")))
fake_sync = types.ModuleType("multimod.sync")
fake_sync.process_message = lambda d: calls.append(("pos", d.get("n")))
sys.modules["multimod.look_sync"] = fake_look
sys.modules["multimod.sync"] = fake_sync
import multimod  # noqa: E402
multimod.look_sync = fake_look
multimod.sync = fake_sync
N._lot_held[:] = []
N._lot_held_stats[:] = [0, 0]
logs = []
N._log = logs.append
zone["z"] = None
N._incoming_queue.put(({"type": "sim_look", "n": 1}, None))
N._incoming_queue.put(({"type": "sim_pos", "n": 2}, None))
N._incoming_queue.put(({"type": "chat", "text": "hi", "name": "a"}, None))
N._process_incoming()
check("while loading: nothing applied", not calls and len(N._lot_held) == 1)
check("loading noted once", sum("lot not loaded yet" in l for l in logs) == 1)
zone["z"] = Zone(True)
N._process_incoming()
check("lot up: the held look applied, the old position not", calls == [("look", 1)])
check("lot loaded line", any("lot loaded: 1 world updates" in l and "1 position" in l for l in logs))
N._incoming_queue.put(({"type": "sim_pos", "n": 3}, None))
N._process_incoming()
check("in the lot: applied at once", calls[-1] == ("pos", 3))

# npc_sync.tick on a joiner between lots: no error, and the grace period starts again after the load
from multimod import npc_sync  # noqa: E402
was_host, was_sock = N._is_host, N._client_socket
N._is_host, N._client_socket = False, object()
npc_sync._joined_at, npc_sync._last_tick = 123.0, 0.0
zone["z"] = None
del logs[:]
npc_sync.tick()
check("npc tick between lots: nothing done, grace reset", npc_sync._joined_at is None
      and not any("npc_sync tick error" in l for l in logs))
N._is_host, N._client_socket = was_host, was_sock
zone["z"] = Zone(True)

# a pop-up asked for at the main menu is kept for later, not lost
cm_old = getattr(svc, "client_manager", None)


def no_zone_cm():
    raise AttributeError("'NoneType' object has no attribute 'client_manager'")


svc.client_manager = no_zone_cm
N._pending_notifs[:] = []
N._notify_now("S4OM: test message")
check("main menu pop-up kept for the lot", any(t == "S4OM: test message" for _, t in N._pending_notifs)
      and not any("notify failed" in l for l in logs))
if cm_old is not None:
    svc.client_manager = cm_old
if old_cz is not None:
    svc.current_zone = old_cz

print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
