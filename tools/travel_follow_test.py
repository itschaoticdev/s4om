# -*- coding: utf-8 -*-
"""Ticket #6 fixes 2026-11-28 (ruzyqwerty's host+client logs, online + LAN, mod 0.7.5.1):
  1. joiner auto-follow used the "switch to where this Sim is" op -> loaded the host's new lot
     WITHOUT the joiner's Sim; now real player travel (MSG_TRAVEL_SIMS_TO_ZONE) with its Sim
  2. host: a joiner's own Sim the host's game left on another lot is spawned back on this lot
     (only when the joiner says it is on this same zone)
  3. host's first load pauses for connected players who aren't in yet (no launcher Start list)
  4. an action whose target Sim isn't on this lot is skipped, not pushed + retried
"""
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402
t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import network, lobby, npc_sync, start_hold, interaction_sync  # noqa: E402

log = []
network._log = lambda m: log.append(str(m))
network._notify = lambda m: log.append("NOTIFY " + str(m))
res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


HOME, BAR = 1001, 2002
print("-- 1. auto-follow travel plan")
P = lobby.travel_plan
check("Sim on the lot -> real travel with that Sim", P(55, {55: HOME, 66: HOME}, BAR) == ("travel", 55))
check("no Sim here, one of mine is already there -> switch to it", P(None, {55: HOME, 66: BAR}, BAR) == ("switch", 66))
check("no Sim here, none there -> nothing (player is told)", P(None, {55: HOME}, BAR) == (None, None))
check("zone 0 never matches", P(None, {55: 0}, 0) == (None, None))

sent = []
fake_dist = types.SimpleNamespace(add_event=lambda mid, info: sent.append((mid, info)))
ds = types.ModuleType("distributor.system")
ds.Distributor = types.SimpleNamespace(instance=lambda: fake_dist)
sys.modules.setdefault("distributor", types.ModuleType("distributor"))
sys.modules["distributor.system"] = ds
sys.modules["distributor"].system = ds
pb = sys.modules.get("protocolbuffers") or types.ModuleType("protocolbuffers")
cons = types.SimpleNamespace(MSG_TRAVEL_SIMS_TO_ZONE=1234)


class _Travel(object):
    def __init__(self):
        self.zone_id = 0
        self.sim_ids = []


pb.Consts_pb2 = cons
pb.InteractionOps_pb2 = types.SimpleNamespace(TravelSimsToZone=_Travel)
sys.modules["protocolbuffers"] = pb
lobby._travel_sims_to_zone([55], BAR)
check("travel event is the game's player-travel message with my Sim + zone",
      len(sent) == 1 and sent[0][0] == 1234 and sent[0][1].zone_id == BAR and list(sent[0][1].sim_ids) == [55])

print("-- 2. host spawns a joiner's missing Sim only on the same lot")
H = npc_sync.host_should_spawn
check("same zone, host in, no travel, Sim missing -> spawn", H(BAR, BAR, True, False, False))
check("old joiner (no zone) -> never", not H(None, BAR, True, False, False))
check("joiner on another lot -> never", not H(HOME, BAR, True, False, False))
check("host still loading -> no", not H(BAR, BAR, False, False, False))
check("during travel -> no", not H(BAR, BAR, True, True, False))
check("already here -> no", not H(BAR, BAR, True, False, True))

print("-- 3. first-load hold")
calls = []
start_hold.hold_for = lambda names, why="": calls.append((list(names), why)) or True
network._is_host = True
start_hold._holding = False
start_hold._first_load_used = False
check("first load with a player still loading -> hold", start_hold.first_load_hold(["Ruslan"]) and calls
      and calls[0][0] == ["Ruslan"])
check("only once per game session (not after travel/reloads)", not start_hold.first_load_hold(["Ruslan"])
      and len(calls) == 1)
start_hold._first_load_used = False
network._is_host = False
check("joiner never holds", not start_hold.first_load_hold(["X"]))
network._is_host = True

print("-- 4. action at a Sim not on this lot is skipped")
src = open(os.path.join(t.SRC, "multimod", "interaction_sync.py"), encoding="utf-8").read()
check("skip-with-log path present before the push", "skipped - target Sim" in src
      and src.index("skipped - target Sim") < src.index("push_super_affordance(aff, target, ctx)"))

print("-- launcher: game found from mp_selfcheck.json")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "launcher"))
import tempfile  # noqa: E402
import json  # noqa: E402
import s4om_launcher as L  # noqa: E402
d = tempfile.mkdtemp()
p = os.path.join(d, "mp_selfcheck.json")
exe = r"E:\games\The Sims 4\Game\Bin\TS4_x64.exe"
json.dump({"native": {"stage2": {"ok": True, "exe": exe}}}, open(p, "w"))
check("exe read from selfcheck", L.selfcheck_exe(p, exists=lambda x: x == exe) == exe)
check("missing exe on disk -> None", L.selfcheck_exe(p, exists=lambda x: False) is None)
open(p, "w").write("{bad")
check("broken file -> None", L.selfcheck_exe(p) is None)
check("no file -> None", L.selfcheck_exe(os.path.join(d, "nope.json")) is None)

n = sum(res)
print("{}/{} passed".format(n, len(res)))
sys.exit(0 if n == len(res) else 1)
