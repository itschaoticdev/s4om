# -*- coding: utf-8 -*-
"""Desync auto-repair tests.

Part A (logic): feeds desync_repair host state checks against injected local state and
checks exactly what gets repaired (and that moving Sims / purchases in flight are left alone).

Part B (network, real relay, 4 processes): every joiner's Sim positions must reach every
other joiner through the host (forwarding), and the host's state checks must reach all.

Run:  python tools/desync_test.py
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

RELAY_PORT, STATUS_PORT = 18756, 18757
ROOM = "DESYNC"
JOINERS = ["p1", "p2", "p3"]
DURATION = 12.0


def part_a():
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    from multimod import network, desync_repair as d, clock_sync, money_sync, lobby
    logs, sent, calls = [], [], {"speed": [], "funds": [], "follow": [], "snap": [], "moves": []}
    network._log = logs.append
    network._notify = logs.append
    network._is_host = False
    network._client_socket = object()
    network._send_json = lambda sock, msg, **kw: sent.append(msg)
    clock_sync.apply_remote_clock = lambda s: calls["speed"].append(s)
    money_sync.process_message = lambda m: calls["funds"].append(m["funds"])
    lobby.is_travel_active = lambda: False
    lobby.on_travel_follow = lambda m: calls["follow"].append(m["zone_id"])
    d._snap_sim = lambda sid, pos: calls["snap"].append(sid)
    res = []

    def check(name, ok):
        res.append(ok)
        print("PASS" if ok else "FAIL", name)

    def host(seq, zone=1, speed=1, funds=1000, sims=None, objs=(10, 123)):
        return {"type": "state_check", "seq": seq, "zone": zone, "speed": speed, "funds": funds,
                "sims": sims if sims is not None else {"7": [0, 0, 0], "8": [5, 0, 5]}, "objs": list(objs)}

    def local(zone=1, speed=1, funds=1000, sims=None, objs=(10, 123), me="7"):
        return {"zone": zone, "speed": speed, "funds": funds, "me": me,
                "sims": sims if sims is not None else {"7": [0, 0, 0], "8": [5, 0, 5]}, "objs": list(objs)}

    d.reset()
    check("in sync -> nothing repaired", d.on_state_check(host(1), local()) == [] and
          d.on_state_check(host(2), local()) == [])
    d.reset()
    d.on_state_check(host(1, speed=3), local(speed=0))
    check("speed fixed immediately", calls["speed"] == [3])

    d.reset()
    d.on_state_check(host(1, funds=900), local(funds=1000))
    check("money: one disagreement -> wait", calls["funds"] == [])
    d.on_state_check(host(2, funds=900), local(funds=1100))
    check("money: values moving (purchase in flight) -> wait", calls["funds"] == [])
    d.on_state_check(host(3, funds=900), local(funds=1100))
    check("money: same disagreement twice -> fixed", calls["funds"] == [900])
    d.on_state_check(host(4, funds=900), local(funds=920))
    check("money: within 50 -> left alone", calls["funds"] == [900])

    d.reset()
    far = {"7": [0, 0, 0], "8": [5, 0, 5]}
    off = {"7": [0, 0, 0], "8": [9, 0, 9]}
    d.on_state_check(host(1, sims=far), local(sims=off))     # no previous check -> can't know it's still
    d.on_state_check(host(2, sims=far), local(sims=off))     # still at host, off locally: strike 1
    check("sim: one strike -> wait", calls["snap"] == [])
    d.on_state_check(host(3, sims=far), local(sims=off))     # strike 2 -> snap
    check("sim standing still 5.6m off -> snapped once", calls["snap"] == ["8"])
    d.reset()
    calls["snap"].clear()
    for i, x in enumerate([5, 8, 11, 14]):                     # host Sim walking
        d.on_state_check(host(i + 1, sims={"7": [0, 0, 0], "8": [x, 0, 5]}),
                         local(sims={"7": [0, 0, 0], "8": [x - 3, 0, 5]}))
    check("walking sim never snapped", calls["snap"] == [])
    d.reset()
    for i in range(3):
        d.on_state_check(host(i + 1, sims={"7": [0, 0, 0]}), local(sims={"7": [9, 0, 9]}))
    check("my own sim never snapped", calls["snap"] == [])

    d.reset()
    d.on_state_check(host(1, zone=2), local(zone=1))
    d.on_state_check(host(2, zone=2), local(zone=1))
    check("wrong lot twice -> follow host", calls["follow"] == [2])

    d.reset()
    sent.clear()
    d.on_state_check(host(1, objs=(10, 1)), local(objs=(10, 2)))
    d.on_state_check(host(2, objs=(10, 1)), local(objs=(10, 2)))
    check("furniture checksum off twice -> ask host for list", [m["type"] for m in sent] == ["obj_list_req"])
    d.on_state_check(host(3, objs=(10, 1)), local(objs=(10, 2)))
    d.on_state_check(host(4, objs=(10, 1)), local(objs=(10, 2)))
    check("object list requests rate-limited", len(sent) == 1)

    host_objs = [[1, 0.0, 0.0, 0.0, 0.0], [2, 3.0, 0.0, 3.0, 1.57], [3, 1.0, 0.0, 1.0, 0.0], [4, 2.0, 0.0, 2.0, 0.0]]
    mine = [[1, 0.0, 0.0, 0.0, 0.0], [2, 3.5, 0.0, 3.0, 1.57], [3, 1.0, 0.0, 1.0, 0.8], [5, 9.0, 0.0, 9.0, 0.0]]
    moved = d.on_obj_list({"objs": host_objs}, local=mine, apply=lambda m: calls["moves"].append(m["obj_id"]))
    check("object repair moves only drifted shared objects", moved == 2 and sorted(calls["moves"]) == [2, 3])
    check("objects that exist on one side only are reported", any("only at the host" in str(l) for l in logs))
    # 12-09 (Ptitlu): 1 of the host's 349 objects 11 s after the lot loaded = still loading, not a desync
    ld, since = d.still_loading(349, 1, 1000.0, None)
    check("1 of 349 objects right after load -> still loading", ld and since == 1000.0)
    ld, since = d.still_loading(349, 1, 1000.0 + d.LOADING_GRACE + 1, since)
    check("still that few after the grace time -> reported (a lot that really is that empty)", not ld)
    check("0 objects here -> loading", d.still_loading(10, 0, 5.0, None)[0])
    check("normal counts -> not loading", d.still_loading(349, 340, 5.0, None) == (False, None))
    # 12-10 (macho + Judith): objects the host bought have another id here - reported under the host's id
    import types as _types
    fake_bs = _types.ModuleType("multimod.buy_sync")
    class _O:
        def __init__(self, i): self.id = i
    fake_bs._iter_lot_objects = lambda: [_O(111), _O(9001)]
    fake_bs._obj_state = lambda o: (1.0, 0.0, 2.0, 0.5)
    fake_bs._remote_ids = {555: 9001}           # host's 555 is our 9001
    real_bs = sys.modules.get("multimod.buy_sync")
    sys.modules["multimod.buy_sync"] = fake_bs
    import multimod as _mm
    old_attr = getattr(_mm, "buy_sync", None); _mm.buy_sync = fake_bs
    try:
        network._is_host = False
        ids = [o[0] for o in d.collect_objects()]
        check("joiner reports a synced purchase under the host's id", sorted(ids) == [111, 555])
        network._is_host = True
        ids = [o[0] for o in d.collect_objects()]
        check("host reports its own ids", sorted(ids) == [111, 9001])
    finally:
        network._is_host = False
        if real_bs is not None: sys.modules["multimod.buy_sync"] = real_bs
        else: sys.modules.pop("multimod.buy_sync", None)
        if old_attr is not None: _mm.buy_sync = old_attr

    check("host has none -> not loading", d.still_loading(0, 0, 5.0, None) == (False, None))

    d.reset()
    lobby.is_travel_active = lambda: True
    calls["speed"].clear()
    d.on_state_check(host(1, speed=3), local(speed=0))
    check("during travel -> hands off", calls["speed"] == [])
    lobby.is_travel_active = lambda: False

    network._is_host = True
    check("host ignores state checks", d.on_state_check(host(1, speed=3), local(speed=0)) == [])
    return all(res), len(res), sum(res)


def run_peer(role):
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    from multimod import network, lobby, sync, desync_repair
    log, got_pos, checks = [], {}, []
    network._log = lambda m: log.append(str(m))
    network._notify = lambda m: None
    network._ensure_alarm = lambda: None
    network._load_launcher_config = lambda: {"name": role, "password": "", "relay": "127.0.0.1:%d" % RELAY_PORT}
    sync.process_message = lambda d: got_pos.setdefault(str(d.get("sim_id")), []).append(d.get("seq"))
    desync_repair.on_state_check = lambda d: checks.append(d.get("seq"))
    desync_repair.CHECK_EVERY = 1.0
    desync_repair._zone_id = lambda: 42
    desync_repair._speed = lambda: 1
    desync_repair._funds = lambda: 5000
    desync_repair._sims = lambda: {"100": [1.0, 0.0, 1.0]}
    desync_repair.collect_objects = lambda: []
    lobby.is_travel_active = lambda: False
    my_sim = {"host": 100, "p1": 101, "p2": 102, "p3": 103}[role]
    if role == "host":
        network._is_host = True
        network._my_player_id = 0
        lobby.ROOM_CODE = ROOM
        network._start_relay_host()
        time.sleep(2.0)
    else:
        time.sleep(2.5)
        network._is_host = False
        ok, desc = network._join_via_relay(ROOM)
        assert ok, desc
    start = time.time() + 3.0
    seq = 0
    next_send = start
    while time.time() < start + DURATION + 3.0:
        network._process_incoming()
        if role == "host":
            network._desync_tick()
        now = time.time()
        if role != "host" and start <= now < start + DURATION and now >= next_send:
            seq += 1
            msg = {"type": "sim_pos", "sim_id": my_sim, "position": [seq, 0, 0], "ts": now, "seq": seq}
            network._send_json(network._client_socket, msg, prio=2)
            next_send += 0.5
        time.sleep(0.03)
    print("RESULT " + json.dumps({"role": role, "sent": seq, "got": got_pos, "checks": len(checks),
                                  "errors": [l for l in log if "error" in l.lower() or "err:" in l][:5]}))


def part_b():
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    relay = subprocess.Popen([sys.executable, t.RELAY_PY, "--open", "--port", str(RELAY_PORT), "--status-port",
                              str(STATUS_PORT), "--bind", "127.0.0.1", "--log", os.devnull],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    while relay.stdout.readline().strip() != b"READY":
        pass
    try:
        procs = {r: subprocess.Popen([sys.executable, __file__, r], stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, env=env) for r in ["host"] + JOINERS}
        results = {}
        for r, p in procs.items():
            out = p.communicate(timeout=DURATION + 60)[0].decode("utf-8", "replace")
            line = [l for l in out.splitlines() if l.startswith("RESULT ")]
            results[r] = json.loads(line[-1][7:]) if line else {"error": out[-800:]}
    finally:
        relay.kill()
    ok, n = True, 0
    sims = {"p1": "101", "p2": "102", "p3": "103"}
    for r in ["host"] + JOINERS:
        res = results[r]
        if "error" in res:
            print("FAIL", r, "crashed:", res["error"])
            ok = False
            continue
        for other in JOINERS:
            if other == r:
                continue
            n += 1
            want = list(range(1, results[other]["sent"] + 1))
            have = res["got"].get(sims[other], [])
            good = have == want and want
            ok = ok and bool(good)
            print("PASS" if good else "FAIL", "{} sees {}'s Sim: {}/{} positions{}".format(
                r, other, len(have), len(want), "" if have == want else " (got {})".format(have[:8])))
        if r != "host":
            n += 1
            good = res["checks"] >= DURATION * 0.6
            ok = ok and good
            print("PASS" if good else "FAIL", "{} got {} state checks from the host".format(r, res["checks"]))
        if res["errors"]:
            print("  log errors:", res["errors"])
    return ok, n


if __name__ == "__main__":
    if len(sys.argv) > 1:
        run_peer(sys.argv[1])
        sys.exit(0)
    a_ok, a_n, a_pass = part_a()
    print("part A: {}/{}".format(a_pass, a_n))
    b_ok, b_n = part_b()
    print("DESYNC", "PASS" if a_ok and b_ok else "FAIL")
    sys.exit(0 if a_ok and b_ok else 1)
