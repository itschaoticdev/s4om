# -*- coding: utf-8 -*-
"""S4OM full sync audit on the box: every feature, both directions, one command.

  python tools/rig_suite.py send     real game HOSTS, does everything (cheats/test commands), the
                                     fake player records -> checks each message type went out
  python tools/rig_suite.py apply    real game JOINS the fake host, which replays recorded
                                     messages -> checks the game applied each one (its log)
  python tools/rig_suite.py all      both (two game starts)

Prints a PASS/FAIL table. Uses box_rig (commands via mp_cmd.json - no keypresses).
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, r"C:\simlink\tools")
import box_rig  # noqa: E402

SUMMER = 367068995001597388
WALKER = 15788304237986213          # standing in this save (Summer sleeps - seated Sims are left alone)
OUT = os.path.join(HERE, "fake_peer_out.json")


def table(rows):
    w = max(len(r[0]) for r in rows)
    ok = sum(1 for r in rows if r[1])
    for name, good, why in rows:
        print("{}  {}  {}".format("PASS" if good else "FAIL", name.ljust(w), why))
    print("{}/{} passed".format(ok, len(rows)))
    return ok == len(rows)


# ---------------- send ----------------
SEND_CMDS = ["testingcheats true", "money 7777", "sims.fill_all_commodities",
             "stats.set_skill_level Major_Painting 4", "mp_buy_test copy 30", "mp_buy_test move 28",
             "mp_inv_test auto", "mp_look_test 2", "mp_state_test", "mp_cook_test",
             "mp_event_test houseparty", "relationships.introduce_sim_to_all_others",
             "mp_lot_live"]          # last: the fake player can't place it, so the host falls back to a re-sync


def run_send():
    box_rig.start()
    box_rig.mark()
    box_rig.console("mp_host 7799", "mp_sync", "clock.setspeed one")
    p = box_rig.fake(["join", "127.0.0.1", "7799", "150"])
    time.sleep(10)
    box_rig.console(*SEND_CMDS, gap=5.0)
    p.communicate()
    d = json.load(open(OUT))
    got, tl, samples = d["received"], d.get("timeline", []), d["samples"]
    states = samples.get("sim_state", [])
    pos = samples.get("sim_pos", [])
    rels = samples.get("relationship", [])
    rows = [
        ("positions for several Sims", len({s["sim_id"] for s in pos}) >= 2, "{} Sims".format(len({s['sim_id'] for s in pos}))),
        ("actions", got.get("interaction", 0) > 0, "{} sent".format(got.get("interaction", 0))),
        ("cooking: recipe start", any(m.get("craft_recipe") for m in tl), ""),
        ("needs (motives)", any(s.get("motives") for s in states), ""),
        ("skills/stats", any(s.get("stats") for s in states), ""),
        ("age in state", any(isinstance(s.get("age"), int) for s in states), ""),
        ("moodlets in state", any("buffs" in s for s in states), ""),
        ("money", got.get("money_sync", 0) > 0, ""),
        ("buy mode: new object", got.get("object_new", 0) > 0, ""),
        ("buy mode: moved object", got.get("object_pos", 0) > 0, ""),
        ("inventory", got.get("inventory", 0) > 0, ""),
        ("look / outfit", got.get("sim_look", 0) > 0, ""),
        ("object state (dirty/broken)", got.get("object_state", 0) > 0, ""),
        ("social event", got.get("event_start", 0) > 0, ""),
        ("relationships (tracks)", any(r.get("tracks") for r in rels), ""),
        ("world state", got.get("world_state", 0) > 0, ""),
        ("clock", got.get("clock", 0) > 0, ""),
        ("live build: lot sent", got.get("lot_live", 0) > 0, ""),
        ("activity snapshots", got.get("activity", 0) > 0, "{} sent".format(got.get("activity", 0))),
    ]
    json.dump(d, open(os.path.join(HERE, "rig_send_out.json"), "w"), indent=1, default=str)
    return table(rows)


# ---------------- apply ----------------
def build_apply_script():
    d = json.load(open(os.path.join(HERE, "rig_send_out.json")))
    s = d["samples"]

    def first(t, pred=lambda m: True):
        for m in s.get(t, []):
            if pred(m):
                return {k: v for k, v in m.items() if k != "ts"}
        return None
    steps = [{"type": "clock", "speed": 1},
             # activity first, while Summer still sleeps in this save: owner says she's awake
             # (twice -> her sleep is cancelled here), then watching TV (-> started here)
             {"type": "activity", "sim_id": SUMMER, "acts": {}},
             {"type": "activity", "sim_id": SUMMER, "acts": {}},
             {"type": "activity", "sim_id": SUMMER, "acts": {"31564": 367068995036537335}}]
    st = first("sim_state", lambda m: m["sim_id"] == SUMMER)
    if st:
        steps.append(dict(st, motives={k: -60 for k in st.get("motives", {})}, age=st.get("age")))
    steps.append({"type": "money_sync", "funds": 41234})
    steps.append({"type": "sim_pos", "sim_id": WALKER, "position": [236.5, 158.5, 188.9], "dest": [232.0, 158.5, 186.0], "seq": 0, "still": False})
    for t in ("object_new", "object_pos", "object_state", "inventory", "event_start"):
        m = first(t)
        if m:
            if t == "inventory":
                m["sim_id"] = SUMMER
            steps.append(m)
    look = first("sim_look")
    if look:
        steps.append(dict(look, sim_id=SUMMER))
    rel = first("relationship", lambda m: m.get("tracks"))
    if rel:
        steps.append(dict(rel, tracks={k: 12.0 for k in rel["tracks"]}))
    steps.append({"type": "interaction", "sim_id": SUMMER, "affordance": 13983, "target_id": 0})   # stand
    for m in d.get("timeline", []):
        if m.get("craft_recipe"):
            steps.append(dict(m, sim_id=SUMMER))
            break
    steps.append({"type": "control_rules", "rules": {"Claude": [SUMMER]}})
    npc = os.path.join(HERE, "npc_capture.json")
    if os.path.exists(npc):               # a brand-new Sim the host made during play (npc_sync.py)
        c = json.load(open(npc))
        nd = {k: v for k, v in c["npc"].items() if k != "ts"}
        pos = {"type": "sim_pos", "sim_id": c["sim_id"], "position": [234.0, 158.5, 186.0], "dest": None, "seq": 0, "still": False}
        steps.extend([pos, nd, pos])
    live = first("lot_live")
    if live:
        steps.append(live)                 # last: places a whole lot (build mode, ~10 s)
    script = [{"at": 1 + 3 * i, "msg": m} for i, m in enumerate(steps)]
    path = os.path.join(HERE, "fake_script_suite.json")
    json.dump(script, open(path, "w"), indent=1)
    return path, 3 * len(steps) + 40


APPLY_CHECKS = [
    ("money applied", "money sync: "),
    ("needs/state applied", "sim_state: sim {}".format(SUMMER)),
    ("walk (Go Here)", "walk: sim {}".format(WALKER)),
    ("buy: object placed", "buy_sync: placed"),
    ("buy: object moved", "buy_sync: moved"),
    ("object state applied", "object_state: applied"),
    ("inventory applied", "inventory_sync: sim {}".format(SUMMER)),
    ("social event joined", "started an even"),
    ("look applied", "look_sync: applied"),
    ("relationship applied", "relationship_sync: "),
    ("action applied", "interaction_sync: applied"),
    ("cooking started", "cooks recipe_"),
    ("control rule applied", "control: limited to"),
    ("activity: wrong action cancelled", "cancel [1"),
    ("activity: missing action started", "start [31564]"),
    ("live build: lot placed", "lot_live: placed the host's lot"),
    ("new NPC: asked the host for them", "isn't in this save yet"),
    ("new NPC: loaded from the host", "npc_sync: loaded new Sim"),
    ("new NPC: spawned like on the host", "npc_sync: spawned"),
    ("joiner's own walk-bys kept off the lot", "spawn guard installed"),
]


def run_apply():
    path, secs = build_apply_script()
    box_rig.start()
    import ctypes
    import re_ui                           # the game must be in front or it can't enter build mode
    for _ in range(3):
        re_ui.focus()
        time.sleep(3)
        if not ctypes.windll.user32.IsIconic(re_ui.game_hwnd()):
            break
    box_rig.apply(path, secs)
    lines = "".join(box_rig.since_mark())
    rows = [(name, needle in lines, "") for name, needle in APPLY_CHECKS]
    errs = [l.strip() for l in box_rig.since_mark() if "error" in l.lower() and "PING" not in l][:8]
    ok = table(rows)
    if errs:
        print("\nerrors in the game log:")
        print("\n".join(errs))
    return ok


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else "all"
    good = True
    if what in ("send", "all"):
        print("== SEND (game hosts) ==")
        good &= run_send()
    if what in ("apply", "all"):
        print("\n== APPLY (game joins) ==")
        good &= run_apply()
    sys.exit(0 if good else 1)
