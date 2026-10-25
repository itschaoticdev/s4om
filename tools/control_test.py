# -*- coding: utf-8 -*-
"""Sim control (control.py): the host decides which household Sims each player may control.
Kody's example: Kam -> Tom + Jerry, Ani -> Jerry only.
Run:  python tools/control_test.py   (Python 3.7)"""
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
from multimod import network, control  # noqa: E402

d = tempfile.mkdtemp()
network.CMD_PATH = os.path.join(d, "mp_cmd.json")
notes, sent = [], []
network._log = lambda *a: None
network._notify = notes.append
network._broadcast = sent.append
cfg = {"name": "Ani"}
network._load_launcher_config = lambda: cfg

TOM, JERRY, SPIKE = 101, 102, 103


class SimInfo:
    def __init__(self, sid, name):
        self.sim_id, self.first_name = sid, name


sims = {TOM: SimInfo(TOM, "Tom"), JERRY: SimInfo(JERRY, "Jerry"), SPIKE: SimInfo(SPIKE, "Spike")}


class Client:
    def __init__(self):
        self.selectable_sims = list(sims.values())
        self.active_sim_info = sims[TOM]

    def add_selectable_sim_by_id(self, sid):
        if sims[sid] not in self.selectable_sims:
            self.selectable_sims.append(sims[sid])

    def remove_selectable_sim_info(self, si):
        self.selectable_sims.remove(si)

    def set_active_sim_by_id(self, sid):
        return self.set_active_sim_info(sims[sid])

    def set_active_sim_info(self, si):
        self.active_sim_info = si
        return True


client = Client()
hh = types.SimpleNamespace(sim_info_gen=lambda: iter(sims.values()))
svc = sys.modules.setdefault("services", types.ModuleType("services"))
svc.client_manager = lambda: types.SimpleNamespace(get_first_client=lambda: client)
svc.active_household = lambda: hh
server_mod = types.ModuleType("server"); client_mod = types.ModuleType("server.client")
client_mod.Client = Client
sys.modules["server"], sys.modules["server.client"] = server_mod, client_mod
network._is_host, network._clients, network._client_socket = False, {}, "hostsock"

print("-- pure rules")
rules = control.clean({"Kam": [TOM, JERRY], "Ani": [JERRY], "": [1], "Bob": [], "X": ["bad"]})
check("clean keeps real rules only", rules == {"Kam": [TOM, JERRY], "Ani": [JERRY]})
check("Kam may control Tom + Jerry", control.allowed_for("Kam", [TOM, JERRY, SPIKE], rules) == [TOM, JERRY])
check("Ani may control Jerry only", control.allowed_for("Ani", [TOM, JERRY, SPIKE], rules) == [JERRY])
check("a player with no rule controls everyone", control.allowed_for("Sam", [TOM, JERRY], rules) is None)
check("rule naming nobody still in the household -> no lock-out", control.allowed_for("Ani", [TOM, SPIKE], rules) is None)

print("-- Ani's game gets the rules from the host")
control.on_rules({"rules": {"Kam": [TOM, JERRY], "Ani": [JERRY]}})
check("Ani's portraits: only Jerry", [s.sim_id for s in client.selectable_sims] == [JERRY])
check("Ani was on Tom -> switched to Jerry", client.active_sim_info.sim_id == JERRY)

control._install_guard()
check("guard installed on Client.set_active_sim_info", getattr(Client.set_active_sim_info, "_s4om_control", False))
ok = client.set_active_sim_info(sims[TOM])
check("Ani can't switch to Tom", ok is False and client.active_sim_info.sim_id == JERRY)
check("...and is told why, once", sum("another player" in n for n in notes) == 1)
client.set_active_sim_info(sims[TOM])
check("not told twice", sum("another player" in n for n in notes) == 1)

client.selectable_sims.append(sims[TOM])          # the game re-adds Tom (travel / load)
control.tick(now=10 ** 6)
check("re-apply removes Tom again", [s.sim_id for s in client.selectable_sims] == [JERRY])

print("-- Kam's game")
cfg["name"] = "Kam"
client.selectable_sims = list(sims.values())
client.active_sim_info = sims[SPIKE]
control.apply()
check("Kam's portraits: Tom + Jerry", sorted(s.sim_id for s in client.selectable_sims) == [TOM, JERRY])
check("Kam was on Spike -> moved to one of his", client.active_sim_info.sim_id in (TOM, JERRY))
check("Kam can switch between Tom and Jerry", client.set_active_sim_info(sims[JERRY]) is not False
      and client.active_sim_info.sim_id == JERRY)

print("-- host side")
network._is_host, network._clients, network._client_socket = True, {2: ("s", None)}, None
sent.clear()
control.set_rules({"Kam": [TOM], "Ani": [JERRY]})
check("host sends the rules to everyone", sent and sent[-1] == {"type": "control_rules", "rules": {"Kam": [TOM], "Ani": [JERRY]}})
sent.clear()
import time as _t; control.tick(now=_t.time() + 20)
check("host re-sends for late joiners", sent and sent[-1]["type"] == "control_rules")
check("re-sent rules are the ones set", sent and sent[-1]["rules"] == {"Kam": [TOM], "Ani": [JERRY]})
check("control_rules only accepted from the host", "control_rules" in network.HOST_ONLY_TYPES)
cfg["control_rules"] = {"Kam": [TOM, JERRY]}
control.tick(now=_t.time() + 40)
check("host picks up rules saved by the lobby", control._rules == {"Kam": [TOM, JERRY]})
control.tick(now=_t.time() + 60)
check("unchanged config doesn't re-trigger", control._rules == {"Kam": [TOM, JERRY]})
cfg.pop("control_rules")

control.set_rules({})
cfg["name"] = "Ani"
client.selectable_sims = list(sims.values())
check("rules cleared -> everyone controls everyone again",
      control.apply() == "all" and client.set_active_sim_info(sims[TOM]) is not False)

print("-- audit 10-25: solo games are never limited; Sims come back when the session ends")
control.set_rules({"Ani": [JERRY]})
client.selectable_sims = list(sims.values())
network._is_host, network._clients, network._client_socket = False, {}, "hostsock"
control.apply()
check("in session: Ani limited to Jerry", [s.sim_id for s in client.selectable_sims] == [JERRY])
network._client_socket = None                     # host left / session over
control.tick(now=_t.time() + 100)
check("session over: every household Sim selectable again", sorted(s.sim_id for s in client.selectable_sims) == [TOM, JERRY, SPIKE])
check("solo: apply() doesn't limit", control.apply() == "not in a session" and len(client.selectable_sims) == 3)
check("solo: switching to anyone allowed", client.set_active_sim_info(sims[TOM]) is not False)

print("-- audit: pop-ups for a Sim nobody is on go to a player allowed to control it")
control._rules = {"Kam": [TOM, JERRY], "Ani": [JERRY]}
members = {0: {"name": "Host"}, 1: {"name": "Kam"}, 2: {"name": "Ani"}}
check("players allowed Jerry: Kam + Ani", control.players_allowed(JERRY, members) == [1, 2])
check("players allowed Tom: Kam", control.players_allowed(TOM, members) == [1])
check("no rules -> nobody singled out", control.players_allowed(SPIKE, members) == [])
from multimod import dialog_router as dr
dr._owners.clear()
check("Tom unattended -> Kam (allowed) not the host", dr.route_target(TOM, 0, None, [1]) == 1)
check("host allowed too -> host first", dr.route_target(TOM, 2, None, [0, 1]) == 0)
check("nobody allowed -> host", dr.route_target(SPIKE, 2, None, []) == 0)
dr._owners[TOM] = 2
check("someone actively on it still wins", dr.route_target(TOM, 0, None, [1]) == 2)
dr._owners.clear()

print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
