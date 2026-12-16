# -*- coding: utf-8 -*-
"""Plugin API (multimod/api.py) + mod-list compare (multimod/modlist.py) + missing-CC notice (buy_sync), 12-16.

Part A: pure helpers. Part B: three real processes (host + 2 joiners) over loopback, each with its own Mods
folder: plugin messages to everyone / to one player arrive once, with the right sender (set by the host),
events fire, a handler that raises doesn't stop anything, and each player gets the right mod-list notice.
Usage:  py -3.7 tools/plugin_test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as tp  # noqa: E402  (private Documents for every process)

ROLES = ("host", "client", "client2")
PORT = 19788
RUN_SECONDS = 9.0
MODS = {   # role -> {relative path: size}
    "host": {"MCCC/mc_cmd_center.ts4script": 900, "CC/sofa_velvet.package": 50, "CC/lamp.package": 20},
    "client": {"MCCC/mc_cmd_center.ts4script": 900, "CC/sofa_velvet.package": 50, "CC/lamp.package": 20},
    "client2": {"MCCC/mc_cmd_center.ts4script": 901, "WickedWhims/ww.ts4script": 10,
                "CC/sofa_velvet.package": 50, "S4OM/S4OM.ts4script": 5},
}


def make_mods(role):
    d = tempfile.mkdtemp(prefix="mods_" + role + "_")
    for rel, size in MODS[role].items():
        p = os.path.join(d, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(b"x" * size)
    return d


def part_a():
    res = []

    def check(name, ok):
        res.append(bool(ok))
        print("PASS" if ok else "FAIL", name)

    tp._install_game_stubs()
    sys.path.insert(0, tp.SRC)
    from multimod import api, modlist, buy_sync
    check("ids", api.valid_id("my_mod") and not api.valid_id("") and not api.valid_id("x" * 65) and not api.valid_id(5))
    check("plain data ok", api.plain({"a": [1, 2.5, "x", None, True, (1, 2)], 3: {"b": {}}}))
    check("objects refused", not api.plain({"a": object()}) and not api.plain({"a": {1, 2}}) and not api.plain(b"x"))
    deep = {}
    cur = deep
    for _ in range(20):
        cur["n"] = {}
        cur = cur["n"]
    check("too deep refused", not api.plain(deep))
    rate = {}
    sent = [api.rate_ok("m", 100.0, rate, 3) for _ in range(5)]
    check("rate cap", sent == [True, True, True, False, False] and api.rate_ok("m", 101.5, rate, 3))
    rx = {}
    per_mod = [api.rx_ok(1, "m", 200.0, rx) for _ in range(api.RX_RATE_PER_MOD + 2)]
    check("host rx: per joiner per mod cap", per_mod.count(True) == api.RX_RATE_PER_MOD and not per_mod[-1])
    check("host rx: other joiner not affected", api.rx_ok(2, "m", 200.0, rx))
    check("host rx: same joiner other mod still ok", api.rx_ok(1, "other", 200.0, rx))
    rx = {}
    many = [api.rx_ok(3, "m%d" % i, 300.0, rx) for i in range(api.RX_RATE_PER_PLAYER + 5)]
    check("host rx: made-up mod ids hit the per-player cap", many.count(True) == api.RX_RATE_PER_PLAYER)
    check("host rx: next second ok again", api.rx_ok(3, "m0", 301.1, rx))
    big = {i: [0.0, 0, False] for i in range(600)}
    api.rx_ok(4, "m", 400.0, big)
    check("host rx: table cleared past 512 keys", len(big) <= 2)
    check("host: to everyone -> here + others", api.route(True, 0, {"to": None}, 1, [1, 2, 3]) == (True, [2, 3], 1))
    check("host: to player 2 -> only 2", api.route(True, 0, {"to": 2}, 1, [1, 2]) == (False, [2], 1))
    check("host: to host -> here only", api.route(True, 0, {"to": 0}, 2, [1, 2]) == (True, [], 2))
    check("host: own sender ignored in 'from'", api.route(True, 0, {"to": None, "from": 9}, 1, [1])[2] == 1)
    check("joiner: for me", api.route(False, 2, {"to": 2, "from": 1}, None, []) == (True, [], 1))
    check("joiner: not for me", api.route(False, 2, {"to": 3, "from": 1}, None, [])[0] is False)
    check("peer changes", api.peer_changes({1: "a", 2: "b"}, {2: "b", 3: "c"}) == ([(3, "c")], [(1, "a")]))
    check("send refused outside a session", api.send("m", "t", {"a": 1}) is False)

    d = make_mods("client2")
    try:
        scripts, hashes = modlist.scan_dir(d)
        check("scan: script mods by name + size, own S4OM left out",
              scripts == {"mc_cmd_center": 901, "ww": 10})
        check("scan: CC hashed", len(hashes) == 1 and hashes[0] == modlist.pkg_hash("sofa_velvet.package", 50))
    finally:
        shutil.rmtree(d, ignore_errors=True)
    os.makedirs(os.path.join(tempfile.gettempdir(), "s4om_loose_t", "LooseMod", "Scripts"), exist_ok=True)
    lp = os.path.join(tempfile.gettempdir(), "s4om_loose_t")
    open(os.path.join(lp, "LooseMod", "Scripts", "main.py"), "w").write("x = 1\n")
    check("scan: loose script folder counts", "loosemod (loose scripts)" in modlist.scan_dir(lp)[0])
    shutil.rmtree(lp, ignore_errors=True)

    a = modlist.summary_of({"mccc": 900, "ww": 10}, [1, 2, 3])
    b = modlist.summary_of({"mccc": 901, "tool": 5}, [2, 3, 4, 5])
    dd = modlist.diff(a, b, [1, 2, 3], [2, 3, 4, 5])
    check("diff", dd["only_me"] == ["ww"] and dd["only_them"] == ["tool"] and dd["versions"] == ["mccc"]
          and dd["cc_me"] == 1 and dd["cc_them"] == 2)
    text = modlist.notice(dd, "Bob")
    check("notice names it all", "only you have ww" in text and "only Bob has tool" in text
          and "different versions of mccc" in text and "1 only you have" in text)
    check("same lists -> no notice", modlist.notice(modlist.diff(a, a, [1], [1]), "Bob") == "")
    check("hash pack round trip", modlist.unpack_hashes(modlist.pack_hashes([1, 2, 4000000000])) == [1, 2, 4000000000])
    check("missing CC notice: first", "1 object the other player placed is custom content" in
          (buy_sync.missing_cc_notice({5: "object_ccSofa"}, 0, 100.0, 0.0) or "")
          and "object_ccSofa" in buy_sync.missing_cc_notice({5: "object_ccSofa"}, 0, 100.0, 0.0))
    check("missing CC notice: not again within a minute",
          buy_sync.missing_cc_notice({5: "a", 6: "b"}, 1, 130.0, 100.0) is None)
    check("missing CC notice: nothing new -> none", buy_sync.missing_cc_notice({5: "a"}, 1, 999.0, 0.0) is None)
    return res


def run_peer(role):
    tp._install_game_stubs()
    sys.path.insert(0, tp.SRC)
    import threading
    from multimod import network, lobby, api, modlist
    log = []
    network._log = lambda msg: log.append(str(msg))
    network._notify = lambda msg: log.append("NOTIFY " + str(msg))
    network._ensure_alarm = lambda: None
    network._load_launcher_config = lambda: {"name": role, "password": ""}
    network.ALLOW_SELF = True
    modlist.MODS_DIR = make_mods(role)
    modlist.install()

    got, events = [], []
    api.register("t", "hello", lambda data, sender: got.append([data.get("role"), sender, data.get("to")]))
    api.register("t", "boom", lambda data, sender: 1 / 0)
    for ev in api.EVENTS:
        api.on(ev, (lambda e: lambda *a: events.append([e] + list(a)))(ev))

    if role == "host":
        network._is_host = True
        network._my_player_id = 0
        threading.Thread(target=network._server_thread, args=(PORT,), daemon=True).start()
    else:
        time.sleep(1.0 if role == "client" else 1.6)
        network._is_host = False
        threading.Thread(target=network._client_thread, args=("127.0.0.1", PORT), daemon=True).start()

    said = False
    snap = []
    deadline = time.time() + RUN_SECONDS
    start = time.time()
    while time.time() < deadline:
        try:
            network._process_incoming()
            api.tick()
        except Exception as e:
            log.append("loop error: {!r}".format(e))
        if not snap and time.time() - start > 5.0:
            snap.append(repr({k: (v.get("name"), v.get("online")) if isinstance(v, dict) else v
                              for k, v in lobby._members.items()}) + " live=" + str(api.in_session())
                        + " players=" + repr(api.players()) + " me=" + repr(network._my_player_id))
        if not said and api.in_session() and time.time() - start > 4.0 and len(api.players()) >= 2:
            said = True
            api.send("t", "hello", {"role": role, "to": "all"})
            api.send("t", "boom", {})
            if role == "client2":
                api.send("t", "hello", {"role": role, "to": "host"}, to=0)
            if role == "host":
                cpid = [p for p, n in api.players().items() if n == "client"]
                if cpid:
                    api.send("t", "hello", {"role": role, "to": "client"}, to=cpid[0])
        time.sleep(0.05)
    try:
        last = json.load(open(os.path.join(modlist.MODS_DIR, modlist.LAST_NAME), encoding="utf-8"))
    except Exception:
        last = {}
    shutil.rmtree(modlist.MODS_DIR, ignore_errors=True)
    print("RESULT " + json.dumps({
        "role": role, "me": api.my_player_id(), "players": api.players(), "said": said, "got": got,
        "events": [e[0] for e in events], "notices": [l for l in log if l.startswith("NOTIFY S4OM: your mods")],
        "boom_logged": sum(1 for l in log if "plugin handler t/boom failed" in l),
        "errors": [l for l in log if "api " in l and "error" in l or "loop error" in l][:5],
        "modlist": [l for l in log if l.startswith("modlist:")][:6], "snap": snap, "last": sorted(last.get("players", {}))}, ensure_ascii=False))


def part_b():
    res = []

    def check(name, ok):
        res.append(bool(ok))
        print("PASS" if ok else "FAIL", name)

    env = dict(os.environ)
    procs = {r: subprocess.Popen([sys.executable, __file__, r], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 env=env) for r in ROLES}
    out = {}
    for r, p in procs.items():
        text = p.communicate(timeout=60)[0].decode("utf-8", "replace")
        line = [l for l in text.splitlines() if l.startswith("RESULT ")]
        out[r] = json.loads(line[-1][7:]) if line else None
        if not line:
            print(text[-3000:])
    h, c, c2 = out["host"], out["client"], out["client2"]
    if not (h and c and c2):
        check("all three ran", False)
        return res
    pid = {r: out[r]["me"] for r in ROLES}
    check("everyone said hello", h["said"] and c["said"] and c2["said"])
    hg = sorted(map(tuple, h["got"]))
    check("host got both joiners' broadcasts + client2's direct one, with host-set senders",
          hg == sorted([("client", pid["client"], "all"), ("client2", pid["client2"], "all"),
                        ("client2", pid["client2"], "host")]))
    cg = sorted(map(tuple, c["got"]))
    check("client got host + client2 broadcasts (relayed, sender kept) + host's direct one",
          cg == sorted([("host", 0, "all"), ("client2", pid["client2"], "all"), ("host", 0, "client")]))
    c2g = sorted(map(tuple, c2["got"]))
    check("client2 got the two broadcasts only (not messages meant for others)",
          c2g == sorted([("host", 0, "all"), ("client", pid["client"], "all")]))
    check("events: session_start + player_joined", all("session_start" in out[r]["events"] and
                                                        out[r]["events"].count("player_joined") >= 2 for r in ROLES))
    check("a handler that raises is logged, nothing stops", all(1 <= out[r]["boom_logged"] <= 3 for r in ROLES))
    check("no API errors", not any(out[r]["errors"] for r in ROLES))
    check("host + client: same mods -> no notice between them, one notice about client2",
          len(h["notices"]) == 1 and "client2" in h["notices"][0] and len(c["notices"]) == 1)
    n2 = " | ".join(c2["notices"])
    check("client2 told twice (host, client): WickedWhims only them, MCCC version, 1 CC file it lacks",
          len(c2["notices"]) == 2 and "only you have ww" in n2 and "different versions of mc_cmd_center" in n2
          and "1 only the host has" in n2 and "1 only client has" in n2)
    check("last comparison saved for the app", sorted(c2["last"]) == sorted(["the host", "client"])
          and len(h["last"]) == 2)
    if not all(res):
        for r in ROLES:
            print(r, json.dumps(out[r], ensure_ascii=False)[:1500])
    return res


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ROLES:
        run_peer(sys.argv[1])
        sys.exit(0)
    os.environ["S4OM_LIVE_LOG"] = "0"
    os.environ["S4OM_CAPTURE"] = "0"
    r = part_a() + part_b()
    print("{}/{} passed".format(sum(r), len(r)))
    sys.exit(0 if all(r) else 1)
