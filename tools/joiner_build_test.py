# -*- coding: utf-8 -*-
"""2026-12-11 every player builds (lot_live joiner path): joiner -> lot_live_up -> host places it ->
host passes its own copy to the others + lot_rebase to the builder; one builder at a time.

Run:  py -3.7 -X utf8 tools/joiner_build_test.py
"""
import base64
import os
import sys
import tempfile
import threading
import time
import types

# Own Documents folder: never touch the real game's Mods (log, config) - same as fake_peer.py
import tempfile as _tf
_HOME = _tf.mkdtemp(prefix="s4om_test_")
os.makedirs(os.path.join(_HOME, "Documents", "Electronic Arts", "The Sims 4", "Mods", ), exist_ok=True)
os.environ["USERPROFILE"] = _HOME
os.environ["HOME"] = _HOME

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402
t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import network, lot_live, resync, engine, buy_sync  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("{} {}".format("PASS" if ok else "FAIL", name))


TID = "0fac17625ffa0022"
FILES = {"0x00000000!0x%s.blueprint" % TID: base64.b64encode(b"BP").decode(),
         "0x00000002!0x%s.trayitem" % TID: base64.b64encode(b"TI").decode(),
         "0x00000003!0x%s.bpi" % TID: base64.b64encode(b"PIC").decode()}
UP = {"type": "lot_live_up", "tray_id": TID, "files": FILES, "funds": 1234, "name": "Ani"}

logs, notes, sent_pid, bcast, to_host = [], [], [], [], []
network._log = logs.append
network._notify = notes.append
network._send_json = lambda sock, msg: (to_host if sock == "HOSTSOCK" else sent_pid).append((sock, msg))
network._broadcast = lambda msg, exclude=None, tags=None: bcast.append((msg, exclude))
network._clients = {5: ("SOCK5", None), 6: ("SOCK6", None), 7: ("SOCK7", None)}
tray = tempfile.mkdtemp()
lot_live._tray_dir = lambda: tray


def reset():
    del logs[:], notes[:], sent_pid[:], bcast[:], to_host[:]
    lot_live._busy, lot_live._pending_up, lot_live._placed_at = False, None, 0.0


# ---------- pure ----------
check("files ok", lot_live.lot_files_ok(UP))
check("bad tray id refused", not lot_live.lot_files_ok(dict(UP, tray_id="../x")))
check("path trick in a file name refused",
      not lot_live.lot_files_ok(dict(UP, files={"..\\Mods\\evil.ts4script": "AA=="})))
check("no files refused", not lot_live.lot_files_ok(dict(UP, files={})))
lot_live._busy, lot_live._placed_at = False, 100.0
check("placing: just placed -> quiet window", lot_live.placing(now=110.0))
check("placing: later -> the player again", not lot_live.placing(now=200.0))

# ---------- host receives a joiner's build ----------
network._is_host = True
started = []
real_place = lot_live._place
lot_live._place = lambda *a, **k: started.append((a, k))
reset()
engine.in_build_mode = lambda: False
lot_live.on_up(UP, 5)
time.sleep(0.2)
check("host idle -> placing starts for player 5", started and started[0][1].get("origin") == 5)
check("files written to the host's Tray", sorted(os.listdir(tray)) == sorted(FILES))
check("host busy flag set", lot_live._busy)

reset()
lot_live._busy = True
lot_live.on_up(UP, 6)
check("host already placing -> builder told to resend",
      sent_pid and sent_pid[-1][0] == "SOCK6" and sent_pid[-1][1]["type"] == "lot_live_refused")

reset()
started[:] = []
engine.in_build_mode = lambda: True
lot_live.on_up(UP, 5)
check("host in build mode -> waits", lot_live._pending_up is not None and not started)
check("host told who's waiting", any("Ani finished building" in n for n in notes))
lot_live.on_up(dict(UP, name="Bo"), 6)
check("second builder replaces the first, first told", lot_live._pending_up[1] == 6
      and any(s == "SOCK5" and m["type"] == "lot_live_refused" for s, m in sent_pid))
check("host also changed walls -> host wins, builder told, host sends as usual",
      lot_live.on_host_build_exit(True) is True and lot_live._pending_up is None
      and any(s == "SOCK6" and m["type"] == "lot_live_refused" for s, m in sent_pid))
engine.in_build_mode = lambda: True
lot_live.on_up(UP, 7)
started[:] = []
check("host only looked -> builder's lot placed, host sends nothing itself",
      lot_live.on_host_build_exit(False) is False and started and started[0][1].get("origin") == 7)
reset()
check("nothing waiting -> host carries on", lot_live.on_host_build_exit(True) is True)
lot_live._place = real_place

# ---------- host places it, then passes it on ----------
reset()
lot_live.time = types.SimpleNamespace(time=time.time, sleep=lambda s: None)
lot_live._cleanup = lambda *a, **k: None
engine.in_build_mode = lambda: True
engine._install_event_logs = lambda: None
engine._events = ["apply_blueprint_lot_end"]
engine.apply_lot = lambda tid: (True, "ok")
engine.confirm_lot = lambda: (engine._events.append("apply_blueprint_lot_end"), (True, "ok"))[1]   # the game raises it on confirm
engine.on_main_thread = lambda job: (job(), True)[1]
sys.modules["build_buy"] = types.SimpleNamespace(build_buy_force_exit=lambda z: None,
                                                 add_object_to_buildbuy_system=lambda o: None)
sys.modules["services"].current_zone_id = lambda: 1
money = []
from multimod import money_sync  # noqa: E402
money_sync.process_message = money.append
rebased, held = [], []
buy_sync.rebaseline = lambda objs: rebased.append(list(objs)) or 0
buy_sync.hold = held.append
passed = []
real_send = lot_live.send


def fake_send(exclude=None, rebase_pid=None):
    passed.append((exclude, rebase_pid, lot_live._busy))
    lot_live._busy = True            # like the real one while it saves
    return True
lot_live.send = fake_send
engine._events.clear()
engine._events.append("apply_blueprint_lot_end")
lot_live._busy = True
lot_live._place(int(TID, 16), dict(UP), tray, sorted(FILES), origin=5)
check("host placed it with the builder's funds", money and money[0]["funds"] == 1234)
check("host takes its own lot as the reference (rebaseline [])", rebased == [[]])
check("passed on to everyone but the builder, builder gets the rebase", passed == [(5, 5, False)])
check("busy stays on while passing on (no second build sneaks in)", lot_live._busy)
check("host sees whose build arrived", any("Ani's build is here" in n for n in notes))
check("quiet window after placing", lot_live.placing(now=time.time()))

reset()
lot_live.send = lambda exclude=None, rebase_pid=None: False
lot_live._busy = True
lot_live._place(int(TID, 16), dict(UP), tray, sorted(FILES), origin=5)
check("pass-on fails -> builder told, busy cleared",
      any(s == "SOCK5" and "pass it on" in m.get("why", "") for s, m in sent_pid) and not lot_live._busy)

reset()
engine.apply_lot = lambda tid: (False, "unknown")
lot_live._swap_in = lambda files, tray: None
lot_live._busy = True
lot_live._place(int(TID, 16), dict(UP), tray, sorted(FILES), origin=5)
check("host can't place it -> builder told why, nothing sent on",
      any(s == "SOCK5" and "couldn't place" in m.get("why", "") for s, m in sent_pid) and not lot_live._busy)
engine.apply_lot = lambda tid: (True, "ok")
lot_live.send = real_send
lot_live.time = time

# ---------- send(): joiner up / host out ----------
def fake_save(name):
    for n, b in FILES.items():
        with open(os.path.join(tray, n.replace(TID, "1111111111111111")), "wb") as f:
            f.write(base64.b64decode(b))
    return True, "saved"
for n in os.listdir(tray):
    os.remove(os.path.join(tray, n))
engine.save_lot = fake_save
lot_live._objs = lambda: [(1, 50, 0.0, 0.0, 0.0)]
sys.modules["services"].active_household = lambda: types.SimpleNamespace(funds=types.SimpleNamespace(money=999))

reset()
network._is_host = False
network._client_socket = "HOSTSOCK"
ok = lot_live.send()
end = time.time() + 6
while lot_live._busy and time.time() < end:
    time.sleep(0.1)
check("joiner: send starts", ok)
up = [m for s, m in to_host if m.get("type") == "lot_live_up"]
check("joiner: lot_live_up to the host with files + funds + name",
      len(up) == 1 and len(up[0]["files"]) == 3 and up[0]["funds"] == 999 and up[0]["name"])
check("joiner: nothing broadcast as host", not bcast)

for n in os.listdir(tray):
    os.remove(os.path.join(tray, n))
reset()
network._is_host = True
ok = lot_live.send(exclude=5, rebase_pid=5)
end = time.time() + 6
while lot_live._busy and time.time() < end:
    time.sleep(0.1)
check("host: lot_live to the others (builder excluded)",
      len(bcast) == 1 and bcast[0][0]["type"] == "lot_live" and bcast[0][1] == 5)
check("host: builder gets lot_rebase with the host's objects",
      any(s == "SOCK5" and m["type"] == "lot_rebase" and m["objs"] == [(1, 50, 0.0, 0.0, 0.0)] for s, m in sent_pid))

# ---------- builder side ----------
reset()
network._is_host = False
rebased[:] = []
lot_live.on_rebase({"type": "lot_rebase", "objs": [[1, 50, 0, 0, 0]]})
check("builder learns the host's ids", rebased == [[[1, 50, 0, 0, 0]]])
lot_live.on_refused({"why": "the host was building"})
check("builder sees the refusal", any("didn't go out" in n for n in notes))

# ---------- resync build-exit trigger ----------
calls = []
lot_live.send = lambda *a, **k: calls.append("send") or True
network._load_launcher_config = lambda: {}
resync._lot_snapshot = lambda: (100, (), {"value": 2, "rooms": 1, "wall_objs": 1})
resync._build_snapshot = (100, (), {"value": 1, "rooms": 1, "wall_objs": 1})
reset()
resync._on_build_buy_exit()
check("joiner left build mode after walls -> sent to the host", calls == ["send"])
calls[:] = []
resync._build_snapshot = (100, (), {"value": 2, "rooms": 1, "wall_objs": 1})
resync._on_build_buy_exit()
check("joiner only looked -> nothing sent", calls == [])
resync._build_snapshot = (100, (), {"value": 1, "rooms": 1, "wall_objs": 1})
lot_live._placed_at = time.time()
resync._on_build_buy_exit()
check("exit right after S4OM placed a lot -> not the player, nothing sent", calls == [])
lot_live._placed_at = 0.0
network._load_launcher_config = lambda: {"live_build": False}
resync._on_build_buy_exit()
check("live_build off -> joiner back on the Library, nothing sent", calls == [])
network._load_launcher_config = lambda: {}
network._client_socket = None
resync._on_build_buy_exit()
check("not connected -> nothing sent", calls == [])

print("\n{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
