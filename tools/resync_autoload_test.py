# -*- coding: utf-8 -*-
"""Re-sync auto-load: after the host re-syncs, the joiner's main menu opens the host's save by itself.
Run:  python tools/resync_autoload_test.py   (Python 3.7)"""
import os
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
from multimod import network, autoload, resync  # noqa: E402

d = tempfile.mkdtemp()
network.CMD_PATH = os.path.join(d, "mp_cmd.json")
network._log = lambda *a: None
network._notify = lambda *a: None
cfg = {}
network._load_launcher_config = lambda: cfg
autoload._watch_arrival = lambda slot: None
now = [1000.0]
autoload.time.time = lambda: now[0]
loaded = []
autoload._load_fn = lambda version=None: (loaded.append, "ok")

check("sync slot number is 0xff40", resync._sync_slot_number() == 0xff40)

check("nothing armed, no launcher autoload -> off", autoload.maybe_autoload() == "off" and loaded == [])

autoload.arm(resync._sync_slot_number())
check("armed re-sync loads the host's slot", autoload.maybe_autoload() == "loading" and loaded == [0xff40])
check("armed load is used once", autoload.maybe_autoload() == "off" and loaded == [0xff40])

autoload.arm(0xff40)
autoload.disarm()
check("Later disarms it", autoload.maybe_autoload() == "off" and loaded == [0xff40])

autoload.arm(0xff40)
now[0] += autoload.PENDING_MINUTES * 60 + 1
check("expired re-sync load does nothing", autoload.maybe_autoload() == "off" and loaded == [0xff40])

# launcher autoload still works, and a pending re-sync wins over it
cfg.update({"autoload_slot": 2, "autoload_id": "abc"})
autoload._done_ids.clear()
try:
    os.remove(autoload._state_path())
except OSError:
    pass
autoload.arm(0xff40)
check("re-sync load wins over the launcher's", autoload.maybe_autoload() == "loading" and loaded[-1] == 0xff40)
check("then the launcher autoload still runs once", autoload.maybe_autoload() == "loading" and loaded[-1] == 2)
check("launcher autoload id not reused", autoload.maybe_autoload() == "already used")

autoload._load_fn = lambda version=None: (None, "game version 9.9 not supported yet")
autoload.arm(0xff40)
check("unsupported game version: skipped, not a crash", autoload.maybe_autoload().startswith("skipped"))

# build mode exit -> automatic re-sync (host, default "auto"); not with "library"
import types
calls = []
resync.request = lambda reason="", auto=False: (calls.append((reason, auto)), (True, "ok"))[1]
# fork 2026-10-26: "changed" = funds or lot objects differ from when build mode was entered
# (the old build_buy_zones_changed flag is only set when apartment units change)
def st(value=20000, rooms=((0, ()),), wall_objs=()):
    return {"value": value, "rooms": rooms, "wall_objs": wall_objs}


snap = {"now": (3000, (), st())}
resync._lot_snapshot = lambda: snap["now"]
network._is_host, network._clients = True, {2: ("s", None)}
cfg.clear()
resync._on_build_buy_enter()
snap["now"] = (2950, (), st(value=20050))    # built a wall: cost 50, lot worth 50 more
resync._on_build_buy_exit()
check("auto: host leaving build mode with changes re-syncs", calls and calls[-1][1] is True)
calls.clear()
resync._on_build_buy_enter()
resync._on_build_buy_exit()
check("auto: looked around, changed nothing -> no re-sync", calls == [])
resync._on_build_buy_enter()
snap["now"] = (2500, ((7, 1.0, 0.0, 2.0, 0.0),), st(value=20050))   # bought a sofa
resync._on_build_buy_exit()
check("only furniture bought -> no reload (buy_sync sent it live)", calls == [])
resync._on_build_buy_enter()
snap["now"] = (2500, ((7, 1.0, 0.0, 2.0, 0.0),), st(value=20050, rooms=((0, (((0, 0), (4, 0), (4, 4)),)),)))
resync._on_build_buy_exit()
check("walls moved at no cost (rooms differ) -> re-sync", calls and calls[-1][1] is True)
calls.clear()
resync._on_build_buy_enter()
snap["now"] = (2400, ((7, 1.0, 0.0, 2.0, 0.0), (9, 3.0, 0.0, 1.0, 0.0)),
               st(value=20050, rooms=((0, (((0, 0), (4, 0), (4, 4)),)),), wall_objs=((9, 3.0, 0.0, 1.0),)))
resync._on_build_buy_exit()
check("a window/door put in a wall -> re-sync", calls and calls[-1][1] is True)
calls.clear()
check("structure unreadable + something changed -> re-sync (safe)",
      resync.lot_changed((1, (), {}), (2, (), {})) == "structure")
check("structure unreadable + nothing changed -> nothing", resync.lot_changed((1, (), {}), (1, (), {})) is None)
check("no snapshot from entering -> re-sync", resync.lot_changed(None, (1, (), st())) == "structure")
resync._on_build_buy_enter()
snap["now"] = (2300, (), st(value=19000))
cfg["build_share"] = "library"
resync._on_build_buy_exit()
check("library mode: host doesn't re-sync", calls == [])
cfg.clear()
network._is_host = False
resync._on_build_buy_exit()
check("joiner never triggers a re-sync", calls == [])

names = ["Slot_00000005.save", "Slot_00000005.save.s4om-20261026-100000.bak", "Slot_00000005.save.s4om-20261026-110000.bak",
         "Slot_00000005.save.s4om-20261026-120000.bak", "Slot_00000005.save.s4om-20261026-130000.bak",
         "Slot_00000006.save.s4om-20261026-090000.bak"]
check("keeps the newest 3 backups of a save, only that save's", resync.backups_to_delete(names, "Slot_00000005.save") ==
      ["Slot_00000005.save.s4om-20261026-100000.bak"])
check("backup name carries the time", resync.backup_name("Slot_00000005.save", 0).startswith("Slot_00000005.save.s4om-")
      and resync.backup_name("Slot_00000005.save", 0).endswith(".bak"))
check("usable slot id: a normal slot", resync.usable_slot_id(5) == 5 and resync.usable_slot_id(0xFFFFFFFF) == 0xFFFFFFFF)
check("usable slot id: 64-bit id from the 12-14 log is refused", resync.usable_slot_id(396342753711292424) is None)
check("usable slot id: 0 / None / junk refused", resync.usable_slot_id(0) is None and resync.usable_slot_id(None) is None
      and resync.usable_slot_id("x") is None)
print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
