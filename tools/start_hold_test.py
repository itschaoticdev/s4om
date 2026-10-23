# -*- coding: utf-8 -*-
"""Start hold (start_hold.py): the host stays paused until everyone from the lobby loads in.
Run:  python tools/start_hold_test.py   (Python 3.7)"""
import json
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import network, lobby, clock_sync, start_hold as sh  # noqa: E402

d = tempfile.mkdtemp()
network.CMD_PATH = os.path.join(d, "mp_cmd.json")
notes, sent, speeds = [], [], []
network._log = lambda *a: None
network._notify = notes.append
network._broadcast = sent.append
network._send_clock_broadcast = speeds.append
cfg = {}
network._load_launcher_config = lambda: cfg


class Clock:
    clock_speed = 1

    def set_clock_speed(self, mode):
        self.clock_speed = int(mode)
        speeds.append(int(mode))


clock = Clock()
clock_sync._get_game_clock = lambda: clock
sys.modules.setdefault("clock", types.ModuleType("clock"))
if not hasattr(sys.modules["clock"], "ClockSpeedMode"):
    sys.modules["clock"].ClockSpeedMode = type("ClockSpeedMode", (), {"PAUSED": 0})
network._is_host = True
now = [1000.0]
sh.time.time = lambda: now[0]


def members(*in_lot):
    lobby._members.clear()
    lobby._members[0] = {"name": "Kody", "is_host": True, "in_lot": True}
    for i, (name, inside) in enumerate(in_lot, 1):
        lobby._members[i] = {"name": name, "is_host": False, "in_lot": inside}


# no expected players (solo / LAN) -> no hold
members()
check("no expect list -> no hold", sh.on_host_in_lot() is False and not sh.holding())

# Ani expected, not in yet -> hold + paused + everyone told
cfg.update(expect_players=["Ani"], expect_id="s1")
members(("Ani", False))
speeds.clear()
check("expected player missing -> hold starts", sh.on_host_in_lot() is True and sh.holding())
check("hold pauses the game", clock.clock_speed == 0 and 0 in speeds)
check("joiners get the waiting notice", any(m.get("type") == "start_hold" and "Ani" in m["text"] for m in sent))

# the game's own unpause right after load is swallowed silently
now[0] += 2
check("unpause in the first seconds is blocked", sh.block_unpause(1) is True)
# host presses play -> blocked with a hint; pausing is always allowed
now[0] += 10
notes.clear()
check("host play press is blocked", sh.block_unpause(1) is True and any("press play again" in n.lower() for n in notes))
check("pause is never blocked", sh.block_unpause(0) is False)

# Ani loads in -> released, everyone told
sent.clear()
members(("Ani", True))
sh.check()
check("everyone in -> hold lifts", not sh.holding())
check("'Everyone has joined' broadcast", any("Everyone has joined" in m.get("text", "") for m in sent))
check("after release play works", sh.block_unpause(1) is False)
check("same Start isn't held again (travel / reload)", sh.on_host_in_lot() is False)

# start anyway: second play press within 20s
cfg.update(expect_players=["Ani", "Sam"], expect_id="s2")
members(("Ani", True))
now[0] += 100
check("2 expected, 1 in -> hold", sh.on_host_in_lot() is True)
now[0] += 10
sh.block_unpause(1)
now[0] += 3
sent.clear()
check("second press starts without them", sh.block_unpause(1) is False and not sh.holding())
check("start-anyway notice names Sam", any("Sam" in m.get("text", "") for m in sent))

# names differ between launcher and game -> count still decides
cfg.update(expect_players=["Ani <3"], expect_id="s3")
members(("Ani", False))
now[0] += 100
sh.on_host_in_lot()
members(("Ani", True))
sh.check()
check("name mismatch: count decides", not sh.holding())

# timeout lifts it
cfg.update(expect_players=["Ghost"], expect_id="s4")
members()
now[0] += 100
sh.on_host_in_lot()
sh._timer.cancel()
sh._timeout(sh._since)
check("10 min timeout lifts the hold", not sh.holding())

# joiners never hold
cfg.update(expect_players=["X"], expect_id="s5")
network._is_host = False
check("joiner never holds", sh.on_host_in_lot() is False)
notes.clear()
sh.on_message({"type": "start_hold", "text": "hello"})
check("joiner shows host notice", notes == ["hello"])

# clock hook integration: host can't unpause while holding
network._is_host = True
cfg.update(expect_players=["Ani"], expect_id="s6")
members(("Ani", False))
now[0] += 100
sh.on_host_in_lot()
now[0] += 10
clock_sync._is_host = True
clock_sync._clock_sync_enabled = True
orig = []


class GameClock:
    def set_clock_speed(self, speed, *a, **k):
        orig.append(int(speed))
        return True


sys.modules["clock"].GameClock = GameClock
clock_sync._orig_set_clock_speed = None
clock_sync._install_clock_hook()
r = GameClock.set_clock_speed(GameClock(), 1)
check("clock hook: host play blocked while holding", r is False and 1 not in orig)
sh._release("x")
GameClock.set_clock_speed(GameClock(), 1)
check("clock hook: play goes through after release", 1 in orig)

print("START HOLD {} ({}/{})".format("PASS" if all(res) else "FAIL", sum(res), len(res)))
sys.exit(0 if all(res) else 1)
