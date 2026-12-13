# -*- coding: utf-8 -*-
"""Seeing each other: walking (walk.py), who reports actions (interaction_sync.owns),
no double load on reconnect (resync.needs_resync), host sends positions (sync loop).
Run:  python tools/walk_sync_test.py   (Python 3.7)"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import walk, interaction_sync as isync, resync  # noqa: E402

print("-- walking instead of sliding")
here = (0.0, 0.0, 0.0)
check("half a metre off -> slide the last bit", walk.decide(here, (0.5, 0, 0), None, 100) == "slide")
check("4 m away -> walk there (Go Here)", walk.decide(here, (4, 0, 0), None, 100) == "walk")
check("other side of the world -> jump", walk.decide(here, (80, 0, 0), None, 100) == "teleport")
check("already walking to that spot -> leave them be", walk.decide(here, (4, 0, 0), ((4.2, 0, 0), 99), 100) == "walking")
check("target moved 3 m but we just sent them -> wait a moment", walk.decide(here, (7, 0, 0), ((4, 0, 0), 99.5), 100) == "walking")
check("target moved 3 m, a second later -> new Go Here", walk.decide(here, (7, 0, 0), ((4, 0, 0), 98), 100) == "walk")
check("walking 10 s and still not there -> slide instead", walk.decide(here, (4, 0, 0), ((4, 0, 0), 90), 100) == "slide")

mk = lambda n: type("T", (), {}) if False else type(n.replace("-", "_"), (), {})
check("picks the plain Go Here", walk.pick_go_here([mk("terrain-GoHere_Toddler"), mk("terrain-GoHere"),
                                                     mk("terrain-GoHere_Bike")]).__name__ == "terrain_GoHere")
check("...or the shortest plain one if named differently", walk.pick_go_here([mk("terrain_GoHereRally"), mk("GoHere_Adult"),
                                                                              mk("GoHere_Adult_Long")]).__name__ == "GoHere_Adult")
check("none -> None (Sims slide like before)", walk.pick_go_here([]) is None)

print("-- walking the owner's own route (no lag, no restarts)")
from multimod import sync  # noqa: E402
o = (0.0, 0.0, 0.0)
check("owner starts walking to the fridge -> walk there now", walk.route_action(None, [6, 0, 2], True, 100, o, (0.2, 0, 0)) == "go")
check("in-between positions while on that walk are ignored", walk.route_action(((6, 0, 2), 100), [6, 0, 2], True, 101, (1, 0, 0), (3, 0, 1)) == "follow")
check("...also delta updates with no route info", walk.route_action(((6, 0, 2), 100), None, False, 101, (1, 0, 0), (3, 0, 1)) == "follow")
check("owner changes their mind mid-walk -> new walk", walk.route_action(((6, 0, 2), 100), [-4, 0, 0], True, 101, (1, 0, 0), (1, 0, 0)) == "go")
check("owner stopped walking -> forget the route", walk.route_action(((6, 0, 2), 100), None, True, 104, (6, 0, 2), (6, 0, 2)) == "stop")
check("no route info at all -> old behaviour", walk.route_action(None, None, False, 100, o, (4, 0, 0)) is None)
check("sender: a new walk counts as a change", sync.dest_changed(None, [1, 0, 1]) and sync.dest_changed([1, 0, 1], None)
      and sync.dest_changed([1, 0, 1], [3, 0, 1]) and not sync.dest_changed([1, 0, 1], [1.2, 0, 1]) and not sync.dest_changed(None, None))

print("-- the host reports ALL its Sims, not just the selected one")
L = {}
sims = [(1, [0, 0, 0], None), (2, [5, 0, 5], [9, 0, 9]), (3, [1, 0, 1], None), (4, [2, 0, 2], None)]
out = sync.others_to_send(sims, {3: 1}, 1, L, 100)
check("household Sims + visitors reported, not my selected one, not a joiner's", [x[0] for x in out] == [2, 4])
L = {2: ([5, 0, 5], [9, 0, 9], 99), 4: ([2, 0, 2], None, 99)}
check("nothing changed -> nothing sent", sync.others_to_send(sims, {3: 1}, 1, L, 100) == [])
check("moved 1 m -> sent", [x[0] for x in sync.others_to_send([(4, [3, 0, 2], None)], {}, 1, L, 100)] == [4])
check("started a new walk -> sent at once", [x[0] for x in sync.others_to_send([(4, [2, 0, 2], [8, 0, 8])], {}, 1, L, 100)] == [4])
check("keyframe every 5 s even standing still", [x[0] for x in sync.others_to_send([(4, [2, 0, 2], None)], {}, 1, L, 105)] == [4])

print("-- only the player controlling a Sim reports what it does")
owners = {101: 0, 102: 1}
check("host reports its own Sim", isync.owns(101, True, owners, None))
check("host reports a Sim nobody is playing", isync.owns(103, True, owners, None))
check("host does NOT echo Ani's Sim back", not isync.owns(102, True, owners, None))
check("joiner reports the Sim they're playing", isync.owns(102, False, owners, 102))
check("joiner does NOT report the host's Sims", not isync.owns(101, False, owners, 102))
check("joiner with no Sim selected reports nothing", not isync.owns(102, False, owners, None))

print("-- sitting: a Sim told to sit isn't routed away")
import time  # noqa: E402
isync._applied_ts[555] = time.time()
check("just told to sit -> busy", isync.recently_applied(555))
isync._applied_ts[556] = time.time() - 60
check("a minute ago -> free to walk again", not isync.recently_applied(556))

print("-- no second load when a player's Sim moves back in")
check("first look: nothing to compare", resync.needs_resync(None, {1, 2}, set()) == set())
check("player reconnects, their Sim moved back in -> no re-sync", resync.needs_resync({1, 2}, {1, 2, 3}, {3}) == set())
check("a baby is born -> re-sync", resync.needs_resync({1, 2}, {1, 2, 9}, set()) == {9})
check("baby + reconnect at once -> re-sync for the baby only", resync.needs_resync({1}, {1, 3, 9}, {3}) == {9})
check("a Sim dies (removed from the household) -> re-sync", resync.lost_sims({1, 2, 3}, {1, 3}, set()) == {2})
check("a player leaves, their Sim moves out (everyone got that) -> no re-sync", resync.lost_sims({1, 2, 3}, {1, 3}, {2}) == set())
check("death + a move-out at once -> re-sync for the death only", resync.lost_sims({1, 2, 3}, {1}, {2}) == {3})
check("first look: nothing lost", resync.lost_sims(None, {1}, set()) == set())
resync._expected_out.clear()
resync.expect_out(7)
check("expect_out remembers the move-out", 7 in resync._expected_out)
resync._expected.clear()
resync.expect(77)
check("living_world.move_in marks the Sim expected", 77 in resync._expected)

print("-- the host sends its Sims' positions")
src = open(os.path.join(t.SRC, "multimod", "sync.py"), encoding="utf-8").read()
check("send loop no longer needs a client socket on the host",
      "(network._is_host or network._client_socket is not None)" in src)
lw = open(os.path.join(t.SRC, "multimod", "living_world.py"), encoding="utf-8").read()
check("living_world.move_in tells resync to expect the Sim", "resync.expect(sim_id)" in lw)

src_i = open(os.path.join(t.SRC, "multimod", "interaction_sync.py"), encoding="utf-8").read()
check("received actions use a priority that exists (Priority.High, not PRIORITY_MEDIUM)",
      "Priority.High" in src_i and "InteractionContext.PRIORITY_" not in src_i)
print("-- needs, skills, money")
from multimod import sim_state_sync as sss, money_sync as ms  # noqa: E402
base = {"traits": [], "careers": [], "sat": None, "stats": {}, "motives": {"1": 50, "2": 20}}
p = sss.plan(base, dict(base, motives={"1": 50, "2": -40}, stats={"9": 300}))
check("hunger dropped on the owner's PC -> set here; unchanged need left alone", p["motives"] == {"2": -40})
check("a skill level change is applied", p["stats"] == {"9": 300})
check("tiny need drift (<5) isn't sent back and forth", sss.plan(base, dict(base, motives={"1": 52, "2": 20}))["motives"] == {})
check("skills are read now (keyword list)", "skill" in sss.STAT_KEYWORDS)
check("money: host has 9999 more -> add 9999", ms.money_delta(4158, 14157) == 9999)
check("money: spent 300 -> take 300", ms.money_delta(4158, 3858) == -300)
check("money: same -> nothing", ms.money_delta(4158, 4158) == 0)
print("-- inventory")
from multimod import inventory_sync as inv  # noqa: E402
add, rem = inv.inventory_plan({"5": 1, "7": 2}, {"5": 3, "9": 1})
check("owner picked up 2 more apples and a book; dropped both pens", add == {5: 2, 9: 1} and rem == {7: 2})
check("same bag -> nothing", inv.inventory_plan({5: 1}, {"5": 1}) == ({}, {}))
check("a single item difference is applied (old code ignored <3)", inv.inventory_plan({}, {5: 1}) == ({5: 1}, {}))
check("no item storms: at most 10 of one item per update", inv.inventory_plan({}, {5: 500})[0] == {5: 10})
print("-- relationships")
from multimod import relationship_sync as rs  # noqa: E402
t, add_b, rem_b = rs.rel_plan({"1": 10.0, "2": 0.0}, ("a", "b"), {"1": 10.4, "2": 35.0, "3": 5.0}, ["a", "c"])
check("romance went up on the host -> set here; tiny friendship drift left alone; new track added", t == {"2": 35.0, "3": 5.0})
check("bits: new one added, one the host no longer has removed (break-up)", add_b == ["c"] and rem_b == ["b"])
p = sss.plan(dict(base, buffs=[1, 2]), dict(base, buffs=[2, 3]))
check("moodlets: new one on the owner's PC added, one that ended removed", p["add_buffs"] == [3] and p["remove_buffs"] == [1])
check("an old-version peer that sends no moodlets doesn't wipe ours", sss.plan(dict(base, buffs=[1]), base)["remove_buffs"] == [])
print("-- visitors / walk-bys follow the host")
from multimod import npc_sync as ns  # noqa: E402
rep_ = {10: 95, 11: 60}
check("joiner removes an NPC the host stopped reporting; keeps household, own Sim, reported ones",
      ns.to_remove({1, 2, 10, 11, 12}, {1}, 2, rep_, 100, 0) == [11, 12])
check("nothing removed in the first 20 s after joining", ns.to_remove({12}, set(), 0, {}, 100, 90) == [])
check("spawn retried at most every 10 s", ns.should_spawn(5, 100, {5: 95}) is False and ns.should_spawn(5, 100, {5: 85}))
print("-- build mode: did the lot change?")
check("built a wall (cost money) -> changed", resync.lot_changed((3000, ((1, 0, 0, 0, 0),)), (2950, ((1, 0, 0, 0, 0),))))
check("moved the sofa -> changed", resync.lot_changed((3000, ((1, 0, 0, 0, 0),)), (3000, ((1, 1, 0, 0, 0),))))
check("just looked around -> unchanged", not resync.lot_changed((3000, ((1, 0, 0, 0, 0),)), (3000, ((1, 0, 0, 0, 0),))))
check("no snapshot from entering -> treat as changed (safe side)", resync.lot_changed(None, (3000, ())))
print("-- aging")
check("owner's Sim aged up -> age up here", sss.plan(dict(base, age=4), dict(base, age=8))["age_up"] is True)
check("same age -> nothing", sss.plan(dict(base, age=8), dict(base, age=8))["age_up"] is False)
check("old peer sends no age -> nothing", sss.plan(dict(base, age=8), base)["age_up"] is False)
print("-- looks")
from multimod import look_sync as lk  # noqa: E402
L1 = {"facial": b"ab", "physique": "1,1", "skin": 5, "skin_shift": 0.0, "outfits": b"xyz", "current": [0, 0]}
check("same look -> same fingerprint", lk.fingerprint(L1) == lk.fingerprint(dict(L1)))
check("changed outfit -> new fingerprint", lk.fingerprint(L1) != lk.fingerprint(dict(L1, current=[1, 0])))
check("CAS edit (face) -> new fingerprint", lk.fingerprint(L1) != lk.fingerprint(dict(L1, facial=b"ac")))
print("-- object states")
from multimod import object_state_sync as oss  # noqa: E402
check("broken / dirty / burnt states are synced", all(oss.interesting(n) for n in ("objectState_Broken", "Dirtiness_Dirty", "FoodState_Burnt", "Spoiled")))
check("internal states are not", not oss.interesting("objectState_LightOnOff_Auto"))
print("-- drop-in players control their own Sim even without a launcher rule")
from multimod import control as ctl_  # noqa: E402
mem = {"k1": {"name": "Claude", "sim": 99}, "k2": {"name": "Ani", "sim": 5}}
check("connected member gets their Sim", ctl_.with_members({"chaotic": [1, 2]}, mem, {"chaotic", "Claude"}) == {"chaotic": [1, 2], "Claude": [99]})
check("host's own rule for them wins", ctl_.with_members({"Claude": [7]}, mem, {"Claude"}) == {"Claude": [7]})
check("member not connected -> no rule", ctl_.with_members({}, mem, {"chaotic"}) == {})
print("-- activity snapshots (self-healing)")
from multimod import activity_sync as act  # noqa: E402
P, X = {}, {}
st, ca = act.reconcile({10: 5, 11: 0}, {11: 0, 12: 7}, P, X, 1, 100)
check("owner sleeps (10), we don't -> start it", st == [(10, 5)])
check("we watch TV (12), owner doesn't -> not cancelled on the first snapshot", ca == [])
# (we started 10 in that same first snapshot, t=100 - 12 was already running before it)
st, ca = act.reconcile({10: 5, 11: 0}, {11: 0, 12: 7}, {(1, 10): 100}, X, 1, 101)
check("...second snapshot in a row -> cancel it; don't re-start what we just started", ca == [12] and st == [])
# fork 2026-11-27: the action we start runs here under another name (bed_sleep for generic_Bed_Sleep)
FS, PU, X2, P2 = {}, {}, {}, {}
st, ca = act.reconcile({20: 5}, {}, P2, X2, 2, 200, first_seen=FS, pushes=PU)
check("owner sleeps -> we start it", st == [(20, 5)])
P2[(2, 20)] = 200
st, ca = act.reconcile({20: 5}, {21: 5}, P2, X2, 2, 201, first_seen=FS, pushes=PU)
st2, ca2 = act.reconcile({20: 5}, {21: 5}, P2, X2, 2, 202, first_seen=FS, pushes=PU)
check("what started after our push isn't cancelled while the owner still sleeps", ca == [] and ca2 == [])
st, ca = act.reconcile({20: 5}, {21: 5}, P2, X2, 2, 207, first_seen=FS, pushes=PU)
P2[(2, 20)] = 207
st2, ca = act.reconcile({20: 5}, {21: 5}, P2, X2, 2, 214, first_seen=FS, pushes=PU)
st3, ca = act.reconcile({20: 5}, {21: 5}, P2, X2, 2, 230, first_seen=FS, pushes=PU)
check("started at most twice, not every 6 s forever", st == [(20, 5)] and st2 == [] and st3 == [])
st, ca = act.reconcile({}, {21: 5}, P2, X2, 2, 231, first_seen=FS, pushes=PU)
st, ca = act.reconcile({}, {21: 5}, P2, X2, 2, 232, first_seen=FS, pushes=PU)
check("owner woke up -> ours is cancelled", ca == [21])
st, ca = act.reconcile({20: 5}, {}, P2, X2, 2, 400, first_seen=FS, pushes=PU)
check("owner sleeps again later -> started again", st == [(20, 5)])
check("idle/standing is never reconciled", act.ignorable("sim-stand") and act.ignorable("stand_Passive") and not act.ignorable("bed_sleep"))
print("-- joiners don't spawn their own NPCs")
check("joiner in a session: a walk-by is refused", ns.should_block(False, True, False, False, False, False))
check("host spawns normally", not ns.should_block(True, True, False, False, False, False))
check("loading the save spawns normally", not ns.should_block(False, True, True, False, False, False))
check("household / selectable Sims spawn", not ns.should_block(False, True, False, True, False, False) and not ns.should_block(False, True, False, False, True, False))
check("a Sim the host reported (npc_sync) spawns", not ns.should_block(False, True, False, False, False, True))
check("solo play untouched", not ns.should_block(False, False, False, False, False, False))
print("-- refused actions are retried")
isync._retry[:] = []
seen_ = []
real = isync.process_message
isync.process_message = lambda m: seen_.append(m)
isync._retry.append((50, {"type": "interaction", "_tries": 1}))
isync._retry.append((200, {"type": "interaction", "_tries": 1}))
isync.tick(100)
check("due retry runs, later one waits", len(seen_) == 1 and len(isync._retry) == 1)
isync.process_message = real
print("-- Go Here isn't collapsed away by a queued action (12-13)")
QB = walk.queued_blocker
check("nothing queued -> push", QB([]) is None)
check("invisible / finishing / not collapsible queued -> push",
      QB([("a", False, False, True, True), ("b", True, True, True, True), ("c", True, False, True, False)]) is None)
check("mirrored action queued -> it blocks", QB([("sit_Chair", True, False, True, True)]) == ("sit_Chair", False))
check("older Go Here queued -> replace it", QB([("terrain-gohere", True, False, True, True)]) == ("terrain-gohere", True))
class _SI(object):
    def __init__(self, name):
        self.affordance = type(name, (), {})
        self.affordance.__name__ = name
        self.visible, self.is_finishing, self.is_super, self.collapsible = True, False, True, True
        self.cancelled = False
    def cancel(self, *a, **k):
        self.cancelled = True
class _Q(object):
    def __init__(self, sis):
        self.sis = sis
    def queued_super_interactions_gen(self):
        return iter(self.sis)
class _Sim(object):
    def __init__(self, sis):
        self.queue = _Q(sis)
import types as _types
_fin = _types.ModuleType("interactions.interaction_finisher")
_fin.FinishingType = type("FinishingType", (), {"INTERACTION_QUEUE": 5})
sys.modules.setdefault("interactions", _types.ModuleType("interactions"))
_saved_fin = sys.modules.get("interactions.interaction_finisher")
sys.modules["interactions.interaction_finisher"] = _fin
old_si = _SI("terrain-gohere")
walk._queued_told.clear()
r1 = walk.queued_action(_Sim([old_si]), 7, 1000.0)
check("older Go Here is cancelled and the new one may go", r1 is None and old_si.cancelled)
if _saved_fin is not None:
    sys.modules["interactions.interaction_finisher"] = _saved_fin
chair = _SI("sit_Chair")
check("queued mirrored action -> no Go Here", walk.queued_action(_Sim([chair]), 8, 1000.0) == "sit_Chair" and not chair.cancelled)
check("logged once a minute", walk._queued_told.get(8) == 1000.0 and walk.queued_action(_Sim([chair]), 8, 1010.0) == "sit_Chair"
      and walk._queued_told.get(8) == 1000.0)
check("a sim without a queue is fine", walk.queued_action(object(), 9, 1000.0) is None)
print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
