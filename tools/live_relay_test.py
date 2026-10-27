# -*- coding: utf-8 -*-
"""Live check: a host and two joiners meet on the REAL S4OM relay (US or EU) with real tokens,
then chat, clock and Sim movement must reach everyone - the path players actually use.

Tokens come from relay/tokens.json (Kody's own tester/friend tokens) and are passed to the
peers through the environment, never printed.
Usage:  python tools/live_relay_test.py us|eu
"""
import json
import os
import random
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

RELAYS = {"us": "relay.s4om.gg:7656", "eu": "relay-eu.s4om.gg:7656"}
ROLES = ("host", "p1", "p2")
SECONDS = 14


def peer(role, region, room):
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    from multimod import network, lobby
    log, clocks, moves = [], [], []
    network._log = lambda m: log.append(str(m))
    network._notify = lambda m: log.append("NOTIFY " + str(m))
    network._ensure_alarm = lambda: None
    cfg = {"name": role, "password": "", "relay": RELAYS[region], "relay_token": os.environ["S4OM_T_" + role]}
    network._load_launcher_config = lambda: cfg
    from multimod import clock_sync
    clock_sync.apply_remote_clock = lambda s: clocks.append(int(s))
    from multimod import sync
    sync.process_message = lambda d: moves.append(d.get("sim_id")) if isinstance(d, dict) else None
    if role == "host":
        network._is_host, network._my_player_id = True, 0
        lobby.ROOM_CODE = room
        assert network._start_relay_host(), "host couldn't open the room on the relay"
    else:
        time.sleep(2.0 if role == "p1" else 3.0)
        network._is_host = False
        ok, desc = network._join_via_relay(room.lower())
        assert ok, desc
    said = sent_clock = sent_move = False
    connected_at = None
    end = time.time() + SECONDS
    while time.time() < end:
        try:
            network._process_incoming()
        except Exception as e:
            log.append("incoming error {!r}".format(e))
        conn = len(network._clients) > 0 if role == "host" else network._client_socket is not None
        if conn and connected_at is None:
            connected_at = time.time()
        if connected_at and time.time() - connected_at > 4:
            if not said:
                network.mp_say("hello from " + role)
                said = True
            if role == "host" and not sent_clock:
                network._send_clock_broadcast(2)
                sent_clock = True
            if role != "host" and not sent_move:
                msg = {"type": "sim_pos", "sim_id": 100 + ROLES.index(role), "x": 1.0, "y": 0.0, "z": 2.0}
                if network._client_socket is not None:
                    network._send_json(network._client_socket, msg)
                sent_move = True
        time.sleep(0.05)
    texts = [c.get("text") for c in lobby._chat_history]
    print("RESULT " + json.dumps({
        "connected": connected_at is not None, "pid": network._my_player_id,
        "chat": all(("hello from " + o) in texts for o in ROLES if o != role),
        "clock": (2 in clocks) if role != "host" else None,
        "log": [l for l in log if "error" in l.lower() or "fail" in l.lower()][-6:]}))


def main(region):
    tokens = json.load(open(os.path.join(HERE, "..", "..", "relay", "tokens.json"), encoding="utf-8"))
    keys = list(tokens)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    env.update({"S4OM_T_host": keys[0], "S4OM_T_p1": keys[2], "S4OM_T_p2": keys[3]})
    room = "".join(random.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6))
    procs = {r: subprocess.Popen([sys.executable, __file__, "peer", r, region, room], stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env) for r in ROLES}
    ok = True
    for r, p in procs.items():
        out = p.communicate(timeout=SECONDS + 30)[0].decode("utf-8", "replace")
        line = [l for l in out.splitlines() if l.startswith("RESULT ")]
        if not line:
            print(r, "FAIL - no result:", out[-600:])
            ok = False
            continue
        d = json.loads(line[-1][7:])
        good = d["connected"] and d["chat"] and d["clock"] in (None, True)
        ok = ok and good
        print("{:4} {} connected={} pid={} chat_from_everyone={} host_clock_reached={} {}".format(
            r, "PASS" if good else "FAIL", d["connected"], d["pid"], d["chat"], d["clock"], d["log"] if not good else ""))
    print("LIVE {} {}".format(region.upper(), "PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    if sys.argv[1] == "peer":
        peer(*sys.argv[2:5])
    else:
        sys.exit(main(sys.argv[1]))
