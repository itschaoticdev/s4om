# -*- coding: utf-8 -*-
"""Capture on request (multimod/capture.py + relay/captures.py, 12-15): nobody recorded unless asked, secrets
and chat stay out, a recording goes up in parts (resumable) and the server unpacks it byte-identical,
"capture": false asks nothing and deletes what waits. The mod talks to the real server code in-process."""
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["S4OM_LIVE_LOG"] = "0"
os.environ["S4OM_CAPTURE"] = "0"
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402
t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import capture as C  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "relay"))
import captures as S  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


class Server:
    """Routes the mod's Net calls to relay/captures.py, as account.py does."""

    def __init__(self, root):
        self.root = root
        self.calls = []
        self.fail_posts = 0

    def __call__(self, method, url, body, host, ctype):
        self.calls.append((method, url, host))
        if host is None:                    # pretend the game's Python has no SSL: https fails
            raise OSError("ssl: certificate verify failed")
        path = url.split("relay.s4om.gg", 1)[1]
        q = S.query(path)
        if method == "GET" and path.startswith("/api/capture/want"):
            return 200, json.dumps(S.want(self.root, q, "1.2.3.4")).encode()
        if method == "GET" and path.startswith("/api/capture/status"):
            h = S.have(self.root, q.get("ticket", ""))
            return (404, b"{}") if h is None else (200, json.dumps({"have": h}).encode())
        if method == "POST" and path.startswith("/api/capture?"):
            if self.fail_posts:
                self.fail_posts -= 1
                raise OSError("connection reset")
            st, reply, done = S.part(self.root, q, body)
            if done:
                self.done = done
            return st, json.dumps(reply).encode()
        return 404, b"{}"


root = tempfile.mkdtemp()
mods = tempfile.mkdtemp()
try:
    C.DIR = os.path.join(mods, "s4om_capture")
    C.LOG_PATH = os.path.join(mods, "mp_debug.log")
    C.BLOCK = S.BLOCK = 64 * 1024           # small parts so the test has several
    srv = Server(root)
    net = C.Net(opener=srv)
    cfg = {"name": "Damian", "mode": "host", "room_code": "Q8KT4L", "password": "hunter22"}

    # pure parts
    check("enabled by default", C.enabled({}))
    check("live_log false = off", not C.enabled({"live_log": False}))
    check("capture false = off", not C.enabled({"capture": False}))
    rec = json.loads(C.message_record(1.0, "out", {"type": "obj_move", "obj": 5, "relay_token": "abc-0123456789abcdef",
                                                   "nested": {"hmac_key": "zz", "pos": [1, 2, 3]},
                                                   "blob": b"x" * 9000, "s": "y" * 500}, 77, 2))
    check("message fields kept", rec["type"] == "obj_move" and rec["d"]["obj"] == 5 and rec["d"]["nested"]["pos"] == [1, 2, 3])
    check("token / hmac key removed", rec["d"]["relay_token"] == "<removed>" and rec["d"]["nested"]["hmac_key"] == "<removed>")
    check("bytes and long strings cut", rec["d"]["blob"] == "<bytes 9000>" and len(rec["d"]["s"]) < 200)
    hello = C.message_record(1.0, "out", {"type": "hello", "name": "D", "password": "hunter22"}, 50, 0)
    check("hello: field names only", "hunter22" not in hello and '"keys"' in hello)
    chat = C.message_record(1.0, "in", {"type": "chat", "text": "my phone is 555"}, 50, 1)
    check("chat text not recorded", "555" not in chat)
    check("room code from config removed", "Q8KT4L" not in C.message_record(1.0, "in", {"type": "x", "m": "join Q8KT4L"}, 1, 1, ["Q8KT4L"]))
    big = C.message_record(1.0, "in", {"type": "x", "a": list(range(8)), **{"k%d" % i: "v" * 100 for i in range(32)}}, 1, 1)
    check("one line stays bounded", len(big) <= C.MAX_RECORD)
    check("parts_of", C.parts_of(0) == 1 and C.parts_of(C.BLOCK) == 1 and C.parts_of(C.BLOCK + 1) == 2)
    check("server reads the mod's frame", S.parse_frame(C.frame(1, 3, b"abc"))[:3] == (1, 3, 3))
    check("ticket file", C.parse_ticket_text(C.ticket_text("a" * 32)) == "a" * 32 and C.parse_ticket_text("zz\n") is None)

    # nobody asked -> no ticket, nothing recorded
    check("no rule: not asked", C.ask(net, cfg, "0.7.6.96") is None)
    check("https broken -> http with Host header", net.https_broken and srv.calls[-1][2] == "s4om.gg")
    S.save_rules(root, [{"name": "damian", "role": "any", "until": time.time() + 3600, "left": 1, "note": "pools"}])
    ticket = C.ask(net, cfg, "0.7.6.96")
    check("named player gets a ticket (name case ignored)", C.valid_ticket(ticket))
    check("rule used up", C.ask(net, cfg, "0.7.6.96") is None)
    check("another player not asked", C.ask(net, dict(cfg, name="brook"), "x") is None)

    # record a session
    C._begin(ticket, "0.7.6.96", cfg, "abcd1234")
    check("recording on", C.active and os.path.exists(C._state["path"]))
    stem = C._state["path"][:-6]
    for i in range(3000):
        C.on_msg("out" if i % 2 else "in", {"type": "sim_pos", "sim": i, "x": i * 0.5, "note": "join Q8KT4L"}, 60, 1)
    C._q.append({"t": 1.0, "k": "census", "why": "test", "objects": [{"id": 1, "cls": "SwimmingPool", "pool_cache": True}]})
    deadline = time.time() + 10
    while C._q and time.time() < deadline:
        time.sleep(0.2)
    time.sleep(1.3)
    C.active = False
    time.sleep(1.2)
    raw = open(stem + ".jsonl", "rb").read()
    lines = raw.decode().splitlines()
    check("start line + 3000 messages + census", len(lines) == 3002 and json.loads(lines[0])["k"] == "start")
    check("room code never written", b"Q8KT4L" not in raw)
    check("several parts", C.parts_of(len(raw)) >= 3)

    # waiting recording goes up at the next start; the connection drops once in the middle
    srv.fail_posts = 0
    srv.calls.clear()
    real_call = net.call
    sent = {"n": 0}

    def flaky(method, pq, body=None, ctype=None):
        if method == "POST":
            sent["n"] += 1
            if sent["n"] == 2:
                return 0, {}
        return real_call(method, pq, body, ctype)
    net.call = flaky
    logs = []
    C.send_waiting(net, log=logs.append, sleep=lambda s: None)
    check("cut connection: kept for next time", os.path.exists(stem + ".jsonl") and "not sent yet" in logs[-1])
    check("first part already on the server", S.have(root, ticket) == [0])
    net.call = real_call
    posts_before = sum(1 for c in srv.calls if c[0] == "POST")
    C.send_waiting(net, log=logs.append, sleep=lambda s: None)
    posts = sum(1 for c in srv.calls if c[0] == "POST") - posts_before
    check("resume sends only the missing parts", posts == C.parts_of(len(raw)) - 1)
    check("sent + deleted", not os.path.exists(stem + ".jsonl") and not os.path.exists(stem + ".ticket"))
    out = os.path.join(root, "captures", srv.done["dir"], "capture.jsonl")
    check("server copy byte-identical", open(out, "rb").read() == raw)
    meta = json.load(open(os.path.join(root, "captures", srv.done["dir"], "meta.json")))
    check("meta has no IP", "ip" not in meta and meta["name"] == "Damian" and meta["note"] == "pools")
    check("part files removed after join", not [n for n in os.listdir(os.path.dirname(out)) if n.endswith(".scz")])
    n = S.notice(srv.done)
    check("bot notice", "S4OM capture in" in n["alerts"][0] and n["name"] == "Damian")

    # server refuses junk
    st, _r, _d = S.part(root, {"ticket": "f" * 32, "part": "0", "of": "1", "raw": "3"}, C.frame(0, 1, b"abc"))
    check("unknown ticket -> 404", st == 404)
    st, _r, _d = S.part(root, {"ticket": ticket, "part": "0", "of": "1", "raw": "3"}, b"SCZ1" + b"\0" * 30)
    check("bad frame -> 400", st == 400)
    check("bad ticket text -> no status", S.have(root, "../../x") is None)

    # a ticket the server forgot: the recording is dropped, not retried forever
    os.makedirs(C.DIR, exist_ok=True)
    gone = os.path.join(C.DIR, "s4om_capture_20261201-000000")
    open(gone + ".jsonl", "w").write("{}\n")
    open(gone + ".ticket", "w").write("b" * 32 + "\n")
    C.send_waiting(net, log=logs.append, sleep=lambda s: None)
    check("expired ticket: deleted", not os.path.exists(gone + ".jsonl"))

    # capture turned off: waiting recordings deleted unsent
    open(gone + ".jsonl", "w").write("{}\n")
    open(gone + ".ticket", "w").write("c" * 32 + "\n")
    C.drop_waiting()
    check("capture false: waiting recording deleted", not os.listdir(C.DIR))
    old_dir = os.path.join(root, "captures", srv.done["dir"])
    S.prune(root, time.time() + 29 * 86400)
    check("capture kept 29 days", os.path.isdir(old_dir))
    S.prune(root, time.time() + 31 * 86400)
    check("capture deleted after 30 days", not os.path.isdir(old_dir))
    check("source tree build: never starts", C.start("source tree") is None and not C._started)
finally:
    C.active = False
    shutil.rmtree(root, ignore_errors=True)
    shutil.rmtree(mods, ignore_errors=True)

print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
