# -*- coding: utf-8 -*-
"""A fake second player for testing against ONE real game (the box only runs one Sims 4).

It runs the mod's real network code (network.py, game stubbed out) as a peer:

  join  - the real game hosts (console: mp_host 7799); this joins it, records every message
          the game sends, and sends scripted ones (a Sim walking, sitting...).
          python tools/fake_peer.py join 127.0.0.1 7799 60 [script.json]
  host  - this hosts; the real game joins (console: mp_join 127.0.0.1 7798) and receives the
          scripted messages - then screenshots show whether the Sims really did them.
          python tools/fake_peer.py host 7798 60 [script.json]

script.json: [{"at": 5, "msg": {"type": "interaction", "sim_id": ..., "affordance": ..., "target_id": ...}}, ...]
             "at" = seconds after connecting. Writes a summary to tools/fake_peer_out.json.
"""
import collections
import json
import os
import sys
import tempfile
import threading
import time

# The mod reads/writes Documents\Electronic Arts\The Sims 4\Mods (launcher config, mp_cmd.json the
# real game polls, logs). Give this fake player its own Documents so it can never touch the
# real game's files - it used to pick up the real config and write where the real game reads.
_HOME = tempfile.mkdtemp(prefix="s4om_fakepeer_")
os.makedirs(os.path.join(_HOME, "Documents", "Electronic Arts", "The Sims 4", "Mods"), exist_ok=True)
os.environ["USERPROFILE"] = _HOME
os.environ["HOME"] = _HOME

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402


def main(argv):
    role = argv[1]
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    from multimod import network
    log = []
    network._log = lambda m: log.append("{} {}".format(time.strftime("%H:%M:%S"), m))
    network._notify = lambda m: log.append("NOTIFY " + str(m))
    network._ensure_alarm = lambda: None
    network._load_launcher_config = lambda: {"name": "FakePeer", "password": ""}
    network.ALLOW_SELF = True
    if role == "join":
        host, port, secs = argv[2], int(argv[3]), float(argv[4])
        script = argv[5] if len(argv) > 5 else None
        network._is_host = False
        threading.Thread(target=network._client_thread, args=(host, port), daemon=True).start()
    else:
        port, secs = int(argv[2]), float(argv[3])
        script = argv[4] if len(argv) > 4 else None
        network._is_host = True
        network._my_player_id = 0
        threading.Thread(target=network._server_thread, args=(port,), daemon=True).start()
    steps = json.load(open(script, encoding="utf-8")) if script else []

    got = collections.Counter()
    samples = collections.defaultdict(list)
    timeline = []
    answers = []
    q = network._incoming_queue
    real_get = q.get_nowait

    def spy():
        item = real_get()
        msg = item[0] if isinstance(item, tuple) else item
        try:
            d = msg if isinstance(msg, dict) else json.loads(msg)
            subs = d.get("msgs", []) if d.get("type") == "batch" else [d]
            for s in subs:
                ty = s.get("type")
                got[ty] += 1
                if ty == "dialog_fwd" and role == "join":
                    answers.append({"type": "dialog_answer", "to": s.get("origin", 0),
                                    "dialog_id": s.get("dialog_id"), "response": 10001})   # press OK
                if ty in ("interaction", "object_new", "object_del", "object_pos", "inventory"):
                    timeline.append({k: v for k, v in s.items() if k != "ts"})
                if len(samples[ty]) < (300 if ty in ("interaction", "object_new", "object_del") else 8):
                    samples[ty].append({k: v for k, v in s.items() if k not in ("data", "chunk")})
        except Exception:
            pass
        return item
    q.get_nowait = spy

    connected_at = None
    sent = []
    end = time.time() + secs
    while time.time() < end:
        try:
            network._process_incoming()
        except Exception as e:
            log.append("process error: {!r}".format(e))
        connected = (len(network._clients) > 0) if role == "host" else network._client_socket is not None
        if connected and connected_at is None:
            connected_at = time.time()
            log.append("CONNECTED")
        while answers:
            m = answers.pop(0)
            time.sleep(2)
            network._broadcast(m)
            sent.append(m)
            log.append("ANSWERED {}".format(m))
        if connected_at is not None:
            for st in steps:
                if not st.get("_done") and time.time() - connected_at >= st["at"]:
                    st["_done"] = True
                    m = dict(st["msg"], ts=time.time())
                    network._broadcast(m)
                    sent.append(m)
                    log.append("SENT {}".format(m))
        time.sleep(0.05)
    out = {"role": role, "connected": connected_at is not None, "received": dict(got),
           "samples": samples, "timeline": timeline, "sent": sent, "log_tail": log[-40:]}
    json.dump(out, open(os.path.join(HERE, "fake_peer_out.json"), "w", encoding="utf-8"), indent=1, default=str)
    print(json.dumps({"connected": out["connected"], "received": out["received"], "sent": len(sent)}))


if __name__ == "__main__":
    main(sys.argv)
