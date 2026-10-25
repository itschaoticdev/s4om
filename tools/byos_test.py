# -*- coding: utf-8 -*-
"""Bring-your-own-Sim: reading a Library household (byos.py pure helpers).
Run:  python tools/byos_test.py   (Python 3.7)"""
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import byos  # noqa: E402

raw = open(os.path.join(HERE, "fixtures", "tray_french.householdbinary"), "rb").read()

print("-- a real Library household")
check("household name", byos.household_name(raw) == "French")
sims = byos.tray_sims(raw)
check("one Sim, with id + name", len(sims) == 1 and sims[0]["first"] == "jdjdjdjdjdj"
      and sims[0]["last"] == "French" and sims[0]["id"] == 855709555711934488)
check("family bytes found", len(byos.family_bytes(raw)) == 6603)

print("-- junk is refused, not crashed on")
for label, junk in (("empty", b""), ("tiny", b"\x02\x00"), ("random", os.urandom(300)),
                    ("cut short", raw[:2000])):
    try:
        byos.family_bytes(junk)
        bad = byos.tray_sims(junk) is None
    except ValueError:
        bad = True
    except Exception:
        bad = False
    check("{} -> ValueError".format(label), bad)

print("-- the Library listing")
d = tempfile.mkdtemp()
shutil.copy(os.path.join(HERE, "fixtures", "tray_french.householdbinary"), os.path.join(d, "0x0!0x1.householdbinary"))
open(os.path.join(d, "0x0!0x2.householdbinary"), "wb").write(b"broken")
lib = byos.library(d)
check("good household listed, broken one skipped", len(lib) == 1 and lib[0]["household"] == "French")

print("-- host: new player imports + tells everyone; returning player keeps their Sim")
import types  # noqa: E402
from multimod import network, living_world  # noqa: E402
sent, calls = [], []
network._broadcast = sent.append
network._log = lambda *a: None
world = {}
services = sys.modules.setdefault("services", types.ModuleType("services"))
services.sim_info_manager = lambda: types.SimpleNamespace(get=lambda i: world.get(i))
members = {}
living_world.load_members = lambda slot=None, path=None: members
living_world.move_in = lambda sim, name="", key="": (calls.append(("in", sim, key)), (True, "moved in"))[1]
byos.import_sim = lambda raw, index=0, sim_id=None, hh_id=None: (
    calls.append(("import", sim_id, hh_id)),
    world.setdefault(sim_id or 900, types.SimpleNamespace(sim_id=sim_id or 900, household_id=hh_id or 901, first_name="E")),
    (world[sim_id or 900], "imported"))[2]
byos.apply_look = lambda si, raw, index=0: calls.append(("look", si.sim_id)) or True
ok, msg, sid = byos.bring(raw, 0, "Ed", "kEd")
check("new player: imported, then moved in", ok and sid == 900 and [c[0] for c in calls] == ["import", "in"])
check("...every game told to import with the host's ids", sent and sent[-1]["type"] == "byos_import"
      and sent[-1]["sim"] == 900 and sent[-1]["household_id"] == 901 and sent[-1]["look_only"] is False
      and byos.family_bytes(__import__("base64").b64decode(sent[-1]["household"])) == byos.family_bytes(raw))
members["kEd"] = {"name": "Ed", "sim": 900}
calls.clear()
ok, msg, sid = byos.bring(raw, 0, "Ed", "kEd")
check("returning player: same Sim, look refreshed, no second copy", ok and sid == 900
      and [c[0] for c in calls] == ["look", "in"] and sent[-1]["look_only"] is True)
calls.clear()
members["kEd"] = {"name": "Ed", "sim": 12345}          # their Sim was deleted from this world
byos.bring(raw, 0, "Ed", "kEd")
check("member's Sim gone -> imported fresh", calls and calls[0][0] == "import")

print("-- every other game")
network._is_host = False
world.clear()
calls.clear()
byos.on_byos_import({"household": sent[0]["household"], "index": 0, "sim": 777, "household_id": 778, "look_only": False})
check("peer imports with the host's ids", calls == [("import", 777, 778)])
calls.clear()
byos.on_byos_import({"household": sent[0]["household"], "index": 0, "sim": 777, "household_id": 778, "look_only": True})
check("peer already has them -> look only", calls == [("look", 777)])
network._is_host = True
calls.clear()
byos.on_byos_import({"household": sent[0]["household"], "sim": 5})
check("host ignores its own broadcast", calls == [])
print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
