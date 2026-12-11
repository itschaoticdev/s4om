# -*- coding: utf-8 -*-
"""Real-game check of "every player builds" (lot_live joiner path) on the box rig.

  python tools/rig_joiner_build.py host     the real game HOSTS. A real lot is saved from it (Library
                                            files), given a tray id the game has never seen, and the
                                            fake player sends it as ITS build (lot_live_up). Pass =
                                            the game places it and the fake gets lot_rebase.
  python tools/rig_joiner_build.py join     the real game JOINS the fake host and sends its lot up
                                            (mp_lot_live as a joiner). Pass = the fake host gets
                                            lot_live_up with the lot files. Needs a fresh game start.
"""
import base64
import json
import os
import random
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import box_rig as rig  # noqa: E402

TRAY = os.path.join(rig.SIMS, "Tray")
OUT = os.path.join(HERE, "fake_peer_out.json")


def grab_lot():
    """Have the game save its lot to the Library; return {name: bytes} of the new lot."""
    sys.path.insert(0, os.path.join(HERE, "..", "src"))
    import re
    pat = re.compile(r"^0x[0-9a-fA-F]{8}!0x([0-9a-fA-F]{16})\.(blueprint|bpi|trayitem)$")
    before = set(os.listdir(TRAY))
    rig.console("mp_lot_live")
    end = time.time() + 25
    while time.time() < end:
        time.sleep(1)
        new = [n for n in set(os.listdir(TRAY)) - before if pat.match(n)]
        if any(n.endswith(".trayitem") for n in new) and any(n.endswith(".blueprint") for n in new):
            time.sleep(1.5)
            new = [n for n in set(os.listdir(TRAY)) - before if pat.match(n)]
            out = {}
            for n in new:
                with open(os.path.join(TRAY, n), "rb") as f:
                    out[n] = f.read()
            return out
    return {}


def host():
    rig.ensure()
    rig.console("mp_host 7799", "mp_sync", "clock.setspeed one")
    files = grab_lot()
    if not files:
        print("FAIL the game didn't save a Library lot")
        return 1
    old = sorted(files)[0].split("!0x")[1].split(".")[0]
    new_id = "%016x" % random.getrandbits(64)
    sent = {n.replace(old, new_id): base64.b64encode(b).decode() for n, b in files.items()}
    print("lot saved: {} files, {} B, sending as tray id {}".format(len(sent), sum(map(len, files.values())), new_id))
    script = os.path.join(HERE, "_rig_joiner_build_script.json")
    json.dump([{"at": 12, "msg": {"type": "lot_live_up", "tray_id": new_id, "files": sent,
                                  "funds": None, "name": "FakePeer"}}], open(script, "w"))
    time.sleep(22)               # lot_live's own Library copy is cleaned up after 20 s
    rig.mark()
    p = rig.fake(["join", "127.0.0.1", "7799", "150", script])
    out = p.communicate()[0]
    print(out.strip().splitlines()[-1] if out.strip() else "(fake printed nothing)")
    got = json.load(open(OUT, encoding="utf-8"))
    lines = [l.rstrip() for l in rig.since_mark() if "lot_live" in l or "resync" in l]
    print("\n".join(lines[-25:]))
    rec = got.get("received", {})
    checks = [
        ("fake connected", got.get("connected")),
        ("game placed the joiner's build", any("placed player" in l for l in lines)),
        ("game passed it on", any("sent lot" in l for l in lines)),
        ("builder got lot_rebase", rec.get("lot_rebase", 0) > 0),
        ("builder NOT sent its own lot back", rec.get("lot_live", 0) == 0),
        ("no refusal", rec.get("lot_live_refused", 0) == 0),
        ("game didn't send it back up as its own build", not any("my build exit" in l for l in lines)),
    ]
    for name, ok in checks:
        print("PASS" if ok else "FAIL", name)
    return 0 if all(ok for _, ok in checks) else 1


def join():
    rig.ensure()
    rig.mark()
    p = rig.fake(["host", "7798", "90"])
    time.sleep(2)
    rig.console("mp_join 127.0.0.1 7798")
    time.sleep(25)
    rig.console("mp_lot_live")
    out = p.communicate()[0]
    print(out.strip().splitlines()[-1] if out.strip() else "(fake printed nothing)")
    got = json.load(open(OUT, encoding="utf-8"))
    up = (got.get("samples") or {}).get("lot_live_up") or []
    lines = [l.rstrip() for l in rig.since_mark() if "lot_live" in l]
    print("\n".join(lines[-15:]))
    checks = [
        ("fake host got lot_live_up", got.get("received", {}).get("lot_live_up", 0) > 0),
        ("with blueprint + trayitem", bool(up) and any(n.endswith(".blueprint") for n in up[0].get("files", {}))
         and any(n.endswith(".trayitem") for n in up[0].get("files", {}))),
        ("game says it went to the host", any("sent my build" in l for l in lines)),
    ]
    for name, ok in checks:
        print("PASS" if ok else "FAIL", name)
    return 0 if all(ok for _, ok in checks) else 1


if __name__ == "__main__":
    sys.exit(host() if sys.argv[1] == "host" else join())
