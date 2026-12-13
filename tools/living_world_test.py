# -*- coding: utf-8 -*-
"""Living world (living_world.py): Sims move in on join, out on leave - never deleted.
Kody's story: Kam (Tom) hosts; Ani joins as Jerry, leaves; Chaotic joins as Bob, leaves.
Run:  python tools/living_world_test.py   (Python 3.7)"""
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import network, living_world as lw  # noqa: E402

d = tempfile.mkdtemp()
network.CMD_PATH = os.path.join(d, "mp_cmd.json")
network._log = lambda *a: None
sent = []
network._broadcast = sent.append
network._is_host = True

print("-- pure rules")
check("room in the household -> ok", lw.can_move_in(3, False)[0])
check("8 Sims -> full (game limit)", lw.can_move_in(8, False) == (False, "the household is full (8 Sims)"))
check("already a member -> fine even when full", lw.can_move_in(8, True)[0])
members = {"keyAni": {"name": "Ani", "sim": 102}, "keyBob": {"name": "Chaotic", "sim": 103}}
check("session start: absent players' Sims in the household move out",
      lw.to_move_out(members, {101, 102, 103}, {"keyBob"}) == [102])
check("...members already outside are left alone", lw.to_move_out(members, {101}, set()) == [])
check("find member by Sim", lw.member_for_sim(members, 103)[0] == "keyBob")

print("-- membership file per save")
p = os.path.join(d, "mp_world_members.json")
lw.save_members({"keyAni": {"name": "Ani", "sim": 102}}, slot="5", path=p)
lw.save_members({"keyX": {"name": "X", "sim": 9}}, slot="6", path=p)
check("each save keeps its own members", lw.load_members("5", p) == {"keyAni": {"name": "Ani", "sim": 102}}
      and lw.load_members("6", p)["keyX"]["sim"] == 9)
check("unknown save -> no members", lw.load_members("7", p) == {})

print("-- the story, with a fake game")


class Household:
    def __init__(self, hid, name):
        self.id, self.name, self.sims, self.played = hid, name, [], False

    def sim_info_gen(self):
        return iter(list(self.sims))

    def set_played_household(self, v):
        self.played = v

    account = "acct"


class SimInfo:
    def __init__(self, sid, name, hh):
        self.sim_id, self.first_name, self.household = sid, name, hh
        self.instance = None
        self.friends = set()
        hh.sims.append(self)

    def get_sim_instance(self):
        return self.instance


class Inst:
    def __init__(self):
        self.destroyed = False

    def schedule_destroy_asap(self, **kw):
        self.destroyed = True


kam_hh = Household(1, "Kam's")
town = Household(2, "Townies")
tom = SimInfo(101, "Tom", kam_hh)
jerry = SimInfo(102, "Jerry", town)
bob = SimInfo(103, "Bob", town)
all_hh = {1: kam_hh, 2: town}


class HM:
    next_id = 10

    def create_household(self, account):
        HM.next_id += 1
        h = Household(HM.next_id, "")
        all_hh[h.id] = h
        return h

    def get(self, hid):
        return all_hh.get(hid)

    def switch_sim_from_household_to_target_household(self, si, start, dest, destroy_if_empty_household=True):
        start.sims.remove(si)
        dest.sims.append(si)
        si.household = dest


infos = {s.sim_id: s for s in (tom, jerry, bob)}
svc = sys.modules["services"]
svc.active_household = lambda: kam_hh
svc.household_manager = lambda: HM()
svc.sim_info_manager = lambda: types.SimpleNamespace(get=lambda i: infos.get(i), objects=list(infos.values()))
svc.get_persistence_service = lambda: types.SimpleNamespace(
    get_save_slot_proto_buff=lambda: types.SimpleNamespace(slot_id=5))
spawned = []
spawner = types.ModuleType("sims.sim_spawner")
spawner.SimSpawner = types.SimpleNamespace(spawn_sim=lambda si, **kw: (spawned.append(si.sim_id), setattr(si, "instance", Inst())))
sys.modules["sims.sim_spawner"] = spawner
network.CMD_PATH = os.path.join(d, "s", "mp_cmd.json")
os.makedirs(os.path.dirname(network.CMD_PATH))

ok, _ = lw.move_in(102, "Ani", "keyAni")
check("Ani joins: Jerry moves into Kam's household", ok and jerry.household is kam_hh)
check("...and appears on the lot", 102 in spawned and jerry.instance is not None)
check("...and every player's game is told", sent and sent[-1] == {"type": "world_move", "dir": "in", "sim": 102})
check("...and Ani is a member of this world (by token)", lw.load_members()["keyAni"]["sim"] == 102)
tom.friends.add(102); jerry.friends.add(101)               # Tom and Jerry become friends

inst = jerry.instance
lw.player_left("Ani", grace=0)
lw.tick()
check("Ani leaves: Jerry moves OUT of the household", jerry.household is not kam_hh)
check("...into his own household, kept in the save (protected from clean-up)", jerry.household.played is True
      and jerry.household.name == "Jerry's place")
check("...and off the lot", inst.destroyed)
check("...NOT deleted: Tom and Jerry are still friends", 102 in tom.friends and 101 in jerry.friends)
check("...everyone's game moves him out too", sent[-1] == {"type": "world_move", "dir": "out", "sim": 102})

lw.move_in(103, "Chaotic", "keyBob")
tom.friends.add(103)
lw.player_left("Chaotic", grace=0); lw.tick()
check("Chaotic joins as Bob and leaves the same way", bob.household is not kam_hh and bob.household.played)
check("The save still has Tom friends with Jerry and Bob", tom.friends == {102, 103} and jerry.sim_id in infos and bob.sim_id in infos)

ok, _ = lw.move_in(102, "Ani", "keyAni")
check("Ani comes back: the SAME Jerry moves back in", ok and jerry.household is kam_hh and 101 in jerry.friends)
home_before = lw.load_members()["keyAni"].get("home")
lw._moved_out_home.clear()                                   # new session: memory gone
n_hh = len(all_hh)
lw.player_left("Ani", grace=0); lw.tick()
check("next session: Jerry goes back to the SAME place, no new household",
      jerry.household.id == home_before and len(all_hh) == n_hh)

print("-- held seat (12-12)")
import time as _time
out, wait, back = lw.due_departures([["Ani", 100.0], ["Bob", 300.0], ["Cy", 50.0]], 200.0, {"Cy"})
check("held seat: due name moves out, early one waits, one back in the room is dropped",
      out == ["Ani"] and wait == [["Bob", 300.0]] and back == ["Cy"])
lw.move_in(102, "Ani", "keyAni")
lw.player_left("Ani")                                        # dropped: default 120 s grace
check("dropped player: entry waits LEAVE_GRACE", lw._left and lw._left[-1][0] == "Ani"
      and lw._left[-1][1] >= _time.time() + lw.LEAVE_GRACE - 1)
lw.tick()
check("...nothing moved during the grace", jerry.household is kam_hh)
lw._left[-1][1] = _time.time() - 1                           # grace over, not back
lw.tick()
check("...after the grace Jerry moves out", jerry.household is not kam_hh and not lw._left)
lw.move_in(102, "Ani", "keyAni")
lw.player_left("Ani")
lobby_mod = types.ModuleType("multimod.lobby")
lobby_mod._members = {0: {"name": "Kam"}, 1: {"name": "Ani"}}  # she reconnected
sys.modules["multimod.lobby"] = lobby_mod
import multimod as _mm
_had = getattr(_mm, "lobby", None)
_mm.lobby = lobby_mod
lw._left[-1][1] = _time.time() - 1
lw.tick()
check("reconnected within the grace: Jerry stayed in", jerry.household is kam_hh and not lw._left)
if _had is not None:
    _mm.lobby = _had
else:
    del _mm.lobby
del sys.modules["multimod.lobby"]

print("-- edge cases")
solo = Household(50, "Solo")
lone = SimInfo(400, "Lone", solo); infos[400] = lone
svc.active_household = lambda: solo
check("the last Sim in a household can't leave", lw.do_move_out(400) == (False, "the household's last Sim can't leave"))
svc.active_household = lambda: kam_hh
for i in range(8 - len(kam_hh.sims)):
    infos[200 + i] = SimInfo(200 + i, "Filler", kam_hh)
x = SimInfo(300, "Late", town); infos[300] = x
check("household full at 8 -> joiner refused", len(kam_hh.sims) == 8 and lw.do_move_in(300) == (False, "the household is full (8 Sims)"))
network._is_host = False
sent.clear()
lw.on_world_move({"dir": "out", "sim": 102})
check("joiner's game follows the host's move", jerry.household is not kam_hh and not sent)
network._is_host = True
lw._cleaned_slot = None
lw.save_members({"keyAni": {"name": "Ani", "sim": 205}}, slot="5")
out = lw.session_cleanup(present_keys=set())
check("session start after a crash: absent member's Sim moved out", out == [205])
check("...only once per session", lw.session_cleanup(present_keys=set()) == [])

print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
