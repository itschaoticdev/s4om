# -*- coding: utf-8 -*-
"""Party games tests.

Part A (logic): progress maths for each game, team win, time limit -> leader wins.
Part B (network, real relay, 4 processes): host starts Skill Race; p2 levels fastest and
must be announced the winner on every PC; p3 joins AFTER the start and still plays (gets
the game in its join snapshot); then a team Good Vibes game completes when everyone's
Sim is Happy; results land in the session recap STAT line.

Run:  python tools/party_test.py
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

RELAY_PORT, STATUS_PORT = 18856, 18857
ROOM = "PARTY1"


def part_a():
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    from multimod import network, party_games as pg
    res = []

    def check(name, ok):
        res.append(ok)
        print("PASS" if ok else "FAIL", name)

    ch = {"ctype": "skills", "n": 3, "moods": []}
    check("skills: gained levels", pg.progress_for(ch, {"skills": 10}, {"skills": 12}, set())[0] == 2)
    check("skills: never negative", pg.progress_for(ch, {"skills": 10}, {"skills": 8}, set())[0] == 0)
    ch = {"ctype": "bingo", "n": 3, "moods": ["Happy", "Flirty", "Focused"]}
    seen = set()
    pg.progress_for(ch, {}, {"mood": "Mood_Happy"}, seen)
    pg.progress_for(ch, {}, {"mood": "Mood_Sad"}, seen)
    v, detail = pg.progress_for(ch, {}, {"mood": "buff_Mood_Flirty"}, seen)
    check("bingo: moods accumulate, others ignored", v == 2 and "Happy" in detail and "Flirty" in detail)
    ch = {"ctype": "friends", "n": 2, "moods": []}
    check("friends: only NEW friends count", pg.progress_for(ch, {"friends": {1, 2}}, {"friends": {1, 2, 3}}, set())[0] == 1)
    ch = {"ctype": "happy", "n": 1, "moods": []}
    check("happy: mood check", pg.progress_for(ch, {}, {"mood": "Mood_Happy"}, set())[0] == 1 and
          pg.progress_for(ch, {}, {"mood": "Mood_Tense"}, set())[0] == 0)

    sent, notes = [], []
    network._broadcast = lambda m, **kw: sent.append(m)
    network._notify = notes.append
    network._log = lambda m: None
    network._is_host = True
    network._clients = {1: (None, None), 2: (None, None)}
    network._member_name = lambda pid: {0: "Kody", 1: "Sam", 2: "Alex"}[pid]
    pg._my_sim_info = lambda: None
    ok, _ = pg.start("happy")
    pg.on_progress(0, {"id": pg._active["id"], "value": 1, "detail": "Happy"})
    pg.on_progress(1, {"id": pg._active["id"], "value": 1, "detail": "Happy"})
    check("team: not won until everyone is Happy", pg._active is not None)
    pg.on_progress(2, {"id": pg._active["id"], "value": 1, "detail": "Happy"})
    check("team: everyone Happy -> win", pg._active is None and sent[-1]["winner"] == "Everyone")
    ok, _ = pg.start("SKILLS", 99)
    check("goal clamped to max, type case-insensitive", ok and pg._active["n"] == 20)
    pg.on_progress(1, {"id": pg._active["id"], "value": 4, "detail": "4/20 levels"})
    pg.on_progress(2, {"id": pg._active["id"], "value": 7, "detail": "7/20 levels"})
    pg._check_winner(now=time.time() + pg.TIME_LIMIT + 1)
    check("time limit -> leader wins", pg._active is None and sent[-1]["winner"] == "Alex")
    check("results kept for the recap", [r["winner"] for r in pg.recap_results()][-2:] == ["Everyone", "Alex"])
    ok, msg = pg.start("nope")
    check("unknown game refused", not ok)
    network._is_host = False
    ok, msg = pg.start("skills")
    check("joiner can't start", not ok)
    return all(res), len(res), sum(res)


def run_peer(role):
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    from multimod import network, lobby, party_games as pg
    log, notes = [], []
    network._log = lambda m: log.append(str(m))
    network._notify = lambda m: notes.append(str(m))
    network._ensure_alarm = lambda: None
    network._load_launcher_config = lambda: {"name": role, "password": "", "relay": "127.0.0.1:%d" % RELAY_PORT}
    lobby.add_chat = lambda who, text: None
    lobby.is_travel_active = lambda: False
    pg.TRACK_EVERY = 0.3
    rate = {"host": 0.25, "p1": 0.4, "p2": 1.2, "p3": 0.5}[role]     # skill levels per second
    t0 = {"v": None}
    happy_at = {"v": None}
    pg._my_sim_info = lambda: object()

    def read_state(si):
        if t0["v"] is None:
            t0["v"] = time.time()
        skills = 10 + int((time.time() - t0["v"]) * rate)
        mood = "Mood_Happy" if happy_at["v"] and time.time() > happy_at["v"] else "Mood_Fine"
        return {"skills": skills, "mood": mood, "friends": set()}
    pg.read_state = read_state
    if role == "host":
        network._is_host = True
        network._my_player_id = 0
        lobby.ROOM_CODE = ROOM
        network._start_relay_host()
        time.sleep(1.5)
    else:
        time.sleep({"p1": 2.0, "p2": 2.0, "p3": 7.0}[role])          # p3 joins late
        network._is_host = False
        ok, desc = network._join_via_relay(ROOM)
        assert ok, desc
    end = time.time() + 26
    started = False
    while time.time() < end:
        network._process_incoming()
        network._desync_tick()
        if role == "host":
            if not started and time.time() > end - 26 + 4.5:
                started = True
                t0["v"] = None
                pg.start("skills", 6)
            if started and pg._active is None and not happy_at["v"]:
                time.sleep(1.0)
                happy_at["v"] = time.time() + 2
                pg.start("happy")
        elif any("Good Vibes" in n for n in notes) and not happy_at["v"]:
            happy_at["v"] = time.time() + 2
        time.sleep(0.03)
    stat = network._session_stat() if role == "host" else None
    print("RESULT " + json.dumps({"role": role, "notes": notes, "stat": stat,
                                  "errors": [l for l in log if "party game" in l][:5]}))


def part_b():
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    relay = subprocess.Popen([sys.executable, t.RELAY_PY, "--open", "--port", str(RELAY_PORT), "--status-port",
                              str(STATUS_PORT), "--bind", "127.0.0.1", "--log", os.devnull],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    while relay.stdout.readline().strip() != b"READY":
        pass
    try:
        procs = {r: subprocess.Popen([sys.executable, __file__, r], stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, env=env) for r in ["host", "p1", "p2", "p3"]}
        results = {}
        for r, p in procs.items():
            out = p.communicate(timeout=90)[0].decode("utf-8", "replace")
            line = [l for l in out.splitlines() if l.startswith("RESULT ")]
            results[r] = json.loads(line[-1][7:]) if line else {"error": out[-1200:]}
    finally:
        relay.kill()
    ok, n = True, 0

    def check(name, good):
        nonlocal ok, n
        n += 1
        ok = ok and bool(good)
        print("PASS" if good else "FAIL", name)

    for r in ["host", "p1", "p2", "p3"]:
        res = results[r]
        if "error" in res:
            check(r + " ran", False)
            print(res["error"])
            continue
        notes = res["notes"]
        check("{} saw Skill Race start".format(r), any("Skill Race!" in x for x in notes))
        wins = [x for x in notes if "wins Skill Race" in x]
        check("{} saw the race winner ({})".format(r, wins[:1]), len(wins) == 1 and "p2 wins" in wins[0])
        check("{} saw team Good Vibes complete".format(r), any("Good Vibes complete" in x for x in notes))
        if res["errors"]:
            print("  errors:", res["errors"])
    stat = json.loads(results["host"]["stat"][5:]) if results["host"].get("stat") else {}
    check("recap STAT carries results {}".format(stat.get("challenges")),
          [c["title"] for c in stat.get("challenges", [])] == ["Skill Race", "Good Vibes"] and stat["challenges"][0]["winner"] == "p2")
    return ok, n


if __name__ == "__main__":
    if len(sys.argv) > 1:
        run_peer(sys.argv[1])
        sys.exit(0)
    a_ok, a_n, a_pass = part_a()
    print("part A: {}/{}".format(a_pass, a_n))
    b_ok, b_n = part_b()
    print("PARTY", "PASS" if a_ok and b_ok else "FAIL")
    sys.exit(0 if a_ok and b_ok else 1)
