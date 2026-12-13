# -*- coding: utf-8 -*-
"""Drop-in (join_request.py + start_hold.hold_for + living_world tick).
Run:  python tools/dropin_test.py   (Python 3.7)"""
import json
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
from multimod import network, join_request as jr, start_hold as sh, living_world as lw, lobby, resync  # noqa: E402

d = tempfile.mkdtemp()
network.CMD_PATH = os.path.join(d, "mp_cmd.json")
notes, sent, order = [], [], []
network._log = lambda *a: None
network._notify = notes.append
network._broadcast = sent.append
network._send_clock_broadcast = lambda s: order.append(("clock", s))
network._is_host = True
cfg = {}
network._load_launcher_config = lambda: cfg

print("-- the question")
txt = jr.text_for("Ani", "Jerry")
check("host is asked: Ani wants to join as Jerry", txt.startswith("Ani wants to join your game as Jerry."))
check("...and told the game saves + pauses", "saves and stays paused" in txt)
check("CC / pack warning shows in the question",
      "custom content" in jr.text_for("Ani", "Jerry", ["Ani uses custom content this server doesn't have - some items may not appear."]))

print("-- Let in: Sim moves in BEFORE the save, then hold")
lw.move_in = lambda sim, name="", key="": (order.append(("move_in", sim, name)), (True, "moved in"))[1]
resync._current_slot = lambda: (5, "Kam's world")
resync._start_save = lambda sid, name: order.append(("save", sid))
held = []
sh.hold_for = lambda names, why="": held.append(list(names)) or True
ok = jr.let_in("rid1", "Ani", 102)
check("let in succeeds", ok)
check("order: Jerry moves in, THEN the game saves", [o[0] for o in order if o[0] in ("move_in", "save")] == ["move_in", "save"])
check("host held until Ani loads in", held == [["Ani"]])
ans = json.load(open(jr._answer_path()))
check("answer for the launcher: allowed + which save", ans["rid"] == "rid1" and ans["allow"] is True and ans["save"] == "Slot_00000005.save")

print("-- bring your own Sim: imported, THEN moved in, THEN saved")
from multimod import byos  # noqa: E402
check("host is asked about their own Sim", jr.text_for("Ed", "Edna", own=True).startswith("Ed wants to join your game with their own Sim Edna."))
order.clear()
os.makedirs(os.path.join(d, "mp_byos"), exist_ok=True)
hf = os.path.join(d, "mp_byos", "ed.householdbinary")
open(hf, "wb").write(b"HH")
byos.bring = lambda raw, index=0, name="", key="": (order.append(("bring", raw, index, name)), (True, "moved in", 555))[1]
check("let in with own Sim", jr.let_in("rid9", "Ed", None, hf, 0))
check("answer tells the launcher the new Sim's id", json.load(open(jr._answer_path()))["sim"] == 555)
check("their household was imported before the save", [o[0] for o in order if o[0] in ("bring", "save")] == ["bring", "save"]
      and order[0][1] == b"HH")
open(os.path.join(d, "elsewhere.householdbinary"), "wb").write(b"HH")
order.clear()
check("a file outside Mods\mp_byos is never read", jr.let_in("rid11", "Ed", None, os.path.join(d, "elsewhere.householdbinary"), 0) is False
      and not order)
os.remove(hf)
check("household file gone -> not let in", jr.let_in("rid10", "Ed", None, hf, 0) is False
      and json.load(open(jr._answer_path()))["allow"] is False)

print("-- No / problems")
lw.move_in = lambda sim, name="", key="": (False, "the household is full (8 Sims)")
order.clear()
check("household full -> not let in, launcher told no", jr.let_in("rid2", "Bob", 103) is False
      and json.load(open(jr._answer_path()))["allow"] is False and not any(o[0] == "save" for o in order))
check("...host is told why", any("full" in n for n in notes))
network._is_host = False
jr.on_request({"rid": "rid3", "name": "X", "sim": 1})
check("a joiner's game ignores join requests", "rid3" not in jr._asked)
network._is_host = True

print("-- a request while the host's lot still loads is asked once it's up (12-13)")
asked = []
real_ask, real_ready = jr._ask, jr._game_ready
jr._ask = lambda data: asked.append(data.get("rid"))
jr._game_ready = lambda: False
del jr._deferred[:]
jr.on_request({"rid": "ridL", "name": "Prim", "sim": 7, "sim_name": "Lauren"})
check("loading: not asked yet, kept", asked == [] and len(jr._deferred) == 1 and "ridL" in jr._asked)
jr.on_request({"rid": "ridL", "name": "Prim", "sim": 7})
check("same request again is not kept twice", len(jr._deferred) == 1)
jr._game_ready = lambda: True
check("lot loaded: asked now", jr.on_lot_loaded() == 1 and asked == ["ridL"] and not jr._deferred)
check("nothing kept: nothing asked", jr.on_lot_loaded() == 0 and asked == ["ridL"])
jr.on_request({"rid": "ridR", "name": "Ann", "sim": 8})
check("lot already up: asked straight away", asked == ["ridL", "ridR"] and not jr._deferred)
jr._deferred.append(({"rid": "ridOld", "name": "Old"}, 0.0))
check("waited over 15 min: dropped, not asked", jr.on_lot_loaded(now=1000.0) == 0 and "ridOld" not in asked)
ask_, old_ = jr.due_deferred([({"rid": "a"}, 100.0), ({"rid": "b"}, 990.0), ({"rid": "a"}, 995.0)], 1000.0)
check("due_deferred: newest per request, in order", [x["rid"] for x in ask_] == ["b", "a"] and old_ == [])
jr._ask, jr._game_ready = real_ask, real_ready
print("-- mid-session hold expects everyone + the newcomer")
import importlib
importlib.reload(sh)
sh.network._is_host = True
lobby._members.clear()
lobby._members.update({0: {"name": "Kam", "is_host": True, "in_lot": True}, 1: {"name": "Chaotic", "in_lot": True}})
sh._pause = lambda: None
sh._announce = notes.append
check("hold_for pauses", sh.hold_for(["Ani"]) and sh.holding())
sh.check()
check("not released while Ani is still loading", sh.holding())
lobby._members[2] = {"name": "Ani", "in_lot": True}
sh.check()
check("released once Ani's Sim is in the lot", not sh.holding())

print("-- living world tick: members back on rejoin, absent ones out at session start")
importlib.reload(lw)
lw.network._is_host = True
moves = []
lw.move_in = lambda sim, name="", key="": moves.append(("in", sim)) or (True, "")
lw.move_out = lambda sim, reason="": moves.append(("out", sim)) or (True, "")
lw._slot = lambda: "5"
hh = {101, 102}
lw._household_ids = lambda: list(hh)
lw.save_members({"kA": {"name": "Ani", "sim": 102}, "kB": {"name": "Chaotic", "sim": 103}}, slot="5")
lw._present_names = lambda: {"Kam"}
lw.tick()
check("session start: Ani's Jerry (she isn't here) moves out", ("out", 102) in moves)
check("...only once per save per session", (lw.tick() or True) and moves.count(("out", 102)) == 1)
hh = {101}
lw.player_joined("Chaotic")
lw.tick()
check("Chaotic connects -> his Bob moves back in", ("in", 103) in moves)
check("pure: absent member out, present one stays", lw.to_move_out_by_name(
    {"a": {"name": "Ani", "sim": 1}, "b": {"name": "Bob", "sim": 2}}, {1, 2}, {"Bob"}) == [1])

print("-- identity: the token key decides, never the typed name")
mem = {"kA": {"name": "Ani", "sim": 102}, "kB": {"name": "Chaotic", "sim": 103}}
check("roster says kA is Ani -> her Sim", lw.member_for_name(mem, "Ani", {"Ani": "kA"})[0] == "kA")
k, m, why = lw.member_for_name(mem, "Ani", {"Ani": "kZ"})
check("someone else typing 'Ani' (other key) -> NOT her Sim", k is None and m is None and "isn't the player" in why)
check("a stranger with a new name -> nothing", lw.member_for_name(mem, "Zed", {"Zed": "kZ"})[0] is None)
check("no roster (LAN) -> by name, as before", lw.member_for_name(mem, "Ani", None)[0] == "kA")
import json as _j, os as _o, tempfile as _t, time as _tm
rp = _o.path.join(_t.mkdtemp(), "mp_roster.json")
check("no roster file -> None", lw.load_roster(rp) is None)
_j.dump({"at": _tm.time(), "players": {"Ani": "kA"}}, open(rp, "w"))
check("fresh roster loads", lw.load_roster(rp) == {"Ani": "kA"})
_j.dump({"at": _tm.time() - 500, "players": {"Ani": "kA"}}, open(rp, "w"))
check("stale roster (launcher not refreshing) -> None", lw.load_roster(rp) is None)
importlib.reload(lw)
lw.network._is_host = True
moves = []
notes = []
lw.network._notify = lambda t: notes.append(t)
lw.move_in = lambda sim, name="", key="": moves.append(("in", sim, key)) or (True, "")
lw.move_out = lambda sim, reason="": moves.append(("out", sim)) or (True, "")
lw._slot = lambda: "6"
lw._household_ids = lambda: [101]
lw.save_members(mem, slot="6")
lw._present_names = lambda: {"Kam"}
lw._cleaned_slot = "6"
lw.load_roster = lambda *a, **k: {"Ani": "kZ"}
lw.player_joined("Ani")
lw.tick()
check("impostor 'Ani' joins -> Jerry stays out + host told", moves == [] and notes and "aren't the Ani" in notes[0])
lw.load_roster = lambda *a, **k: {"Ani": "kA"}
lw.player_joined("Ani")
lw.tick()
check("the real Ani joins -> Jerry moves in, keyed by her token", moves == [("in", 102, "kA")])
lw.load_roster = lambda *a, **k: {}
lw.player_joined("Chaotic")
lw.tick()
check("roster doesn't list them yet -> waits (no move, no give-up)", moves == [("in", 102, "kA")] and len(lw._joined) == 1)
lw.load_roster = lambda *a, **k: {"Chaotic": "kB"}
lw.tick()
check("roster catches up -> Bob moves in", ("in", 103, "kB") in moves and lw._joined == [])

check("verified_present: right key -> here", lw.verified_present(mem, {"Ani"}, {"Ani": "kA"}) == {"Ani"})
check("verified_present: someone else called Ani -> NOT here (no Sim, no control rule)", lw.verified_present(mem, {"Ani"}, {"Ani": "kZ"}) == set())
check("verified_present: no roster (LAN) -> by name", lw.verified_present(mem, {"Ani"}, None) == {"Ani"})
print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
