# -*- coding: utf-8 -*-
"""Tests for: buy-mode object sync, Sim state sync (traits/careers/satisfaction), auto-solve
needs, unpaused menus, pop-up routing, Quick Save Re-sync, in-game online setup.

Part A: logic with game stubs.  Part B: real relay, host + 2 joiners - a pop-up raised on
p1 about p2's Sim must reach p2 (through the host) and p2's answer must come back to p1;
an object bought on p1 and Sim state from p2 must reach everyone.
Run:  python tools/features_test.py
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

RELAY_PORT, STATUS_PORT = 18956, 18957
ROOM = "FEATS1"
res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


def part_a():
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    from multimod import network, buy_sync, sim_state_sync as ss, menus, dialog_router as dr, resync, online_setup
    logs = []
    network._log = logs.append
    network._notify = logs.append

    # --- buy mode diff
    prev = {1: (0, 0, 0, 0, 0, 10), 2: (1, 0, 1, 0, 0, 11)}
    cur = {1: (0, 0, 0, 1.0, 0, 10), 3: (5, 0, 5, 0, 0, 12)}
    ev = sorted((k, o) for k, o, _ in buy_sync.diff(prev, cur))
    check("buy: rotate / new / deleted detected", ev == [("del", 2), ("new", 3), ("pos", 1)])
    check("buy: first poll is baseline, not purchases", buy_sync.diff({}, cur, baseline_done=False) == [])

    # object_new from another player -> created, id mapped, later move finds it
    made = []

    class Obj:
        def __init__(self, oid):
            self.id, self.location, self.destroyed = oid, None, False

        def destroy(self, **kw):
            self.destroyed = True
    store = {}

    def create_object(def_id):
        o = Obj(9000 + len(made))
        made.append((def_id, o))
        store[o.id] = o
        return o
    sys.modules["objects"] = types.ModuleType("objects")
    sys.modules["objects.system"] = types.SimpleNamespace(create_object=create_object)
    sys.modules["build_buy"] = types.SimpleNamespace(add_object_to_buildbuy_system=lambda oid: None)
    sys.modules["services"].object_manager = lambda: types.SimpleNamespace(get=store.get)
    buy_sync._location = lambda *a: ("loc",) + a
    buy_sync._obj_state = lambda o: (0, 0, 0, 0, 0, 0)
    buy_sync.process_message({"type": "object_new", "obj_id": 555, "def_id": 77, "x": 1, "y": 0, "z": 2, "rot": 0.5, "level": 1})
    check("buy: bought object created here", made and made[0][0] == 77 and buy_sync._remote_ids.get(555) == 9000)
    buy_sync.process_message({"type": "object_pos", "obj_id": 555, "x": 3, "y": 0, "z": 4, "rot": 0, "level": 0})
    check("buy: later move of that object maps to our copy", store[9000].location[1:3] == (3.0, 0.0))
    check("buy: our copy reported under the sender's id", buy_sync._wire_id(9000) == 555)
    buy_sync.process_message({"type": "object_del", "obj_id": 555})
    check("buy: sold object removed here", store[9000].destroyed and 555 not in buy_sync._remote_ids)

    # --- ticket #4: a lot unloading / reloading must never look like selling + buying everything
    lot = {i: (i, 0, i, 0, 0, 100 + i) for i in range(60)}
    dels = buy_sync.diff(lot, {})
    check("buy: whole lot vanishing = mass delete", buy_sync.is_mass_delete(lot, dels))
    check("buy: selling 3 things isn't a mass delete",
          not buy_sync.is_mass_delete(lot, buy_sync.diff(lot, {k: v for k, v in lot.items() if k > 2})))
    sent = []
    real_send, real_iter, real_state = buy_sync._send, buy_sync._iter_lot_objects, buy_sync._obj_state
    buy_sync._send = sent.append
    live = {"objs": dict(lot)}
    buy_sync._iter_lot_objects = lambda: [types.SimpleNamespace(id=k) for k in live["objs"]]
    buy_sync._obj_state = lambda o: live["objs"][o.id]
    buy_sync._zone_running = lambda: True
    buy_sync.lot_up()
    buy_sync.poll_once()
    check("buy: freshly loaded lot is the baseline (nothing sent)", sent == [])
    buy_sync.lot_down()
    live["objs"] = {}
    buy_sync.poll_once()
    check("buy: lot teardown sends no deletes", sent == [])
    live["objs"] = {i + 1000: v for i, v in lot.items()}
    buy_sync.lot_up()
    buy_sync.poll_once()
    check("buy: next lot's objects aren't sent as purchases", sent == [])
    buy_sync.lot_up()
    live["objs"] = dict(lot)
    buy_sync.poll_once()
    live["objs"] = {}
    buy_sync.poll_once()             # teardown hook missed: the mass-delete guard still catches it
    check("buy: mass delete without the hook still not sent", sent == [])
    live["objs"] = dict(lot)
    buy_sync.poll_once()
    live["objs"][999] = (9, 0, 9, 0, 0, 55)
    buy_sync.poll_once()
    check("buy: a real purchase after all that still syncs",
          [m["type"] for m in sent] == ["object_new"] and sent[0]["obj_id"] == 999)
    # 12-14 (brook): an object in limbo (out of an inventory) reads (0, 0): nothing is sent for it
    check("buy: at_origin", buy_sync.at_origin(0, 0) and buy_sync.at_origin(0.004, -0.003) and not buy_sync.at_origin(0, 5)
          and not buy_sync.at_origin(0, 0, slotted=True))
    del sent[:]
    live["objs"][999] = (0.0, 0, 0.0, 0, 0, 55)
    buy_sync.poll_once()
    check("buy: known object at the origin for a moment -> no move sent", sent == [])
    live["objs"][999] = (9, 0, 9, 0, 0, 55)
    buy_sync.poll_once()
    check("buy: back where it was -> still nothing sent", sent == [])
    live["objs"][998] = (0.0, 0, 0.0, 0, 0, 56)
    buy_sync.poll_once()
    check("buy: a new object at the origin waits", sent == [])
    live["objs"][998] = (4, 0, 5, 0, 0, 56)
    buy_sync.poll_once()
    check("buy: ...and is sent once it stands somewhere", [m["type"] for m in sent] == ["object_new"]
          and sent[0]["obj_id"] == 998 and sent[0]["x"] == 4)
    # review 12-14: still at the origin after LIMBO_HOLD_S -> removed for the others (no ghost at its old place)
    del sent[:]
    real_hold = buy_sync.LIMBO_HOLD_S
    buy_sync.LIMBO_HOLD_S = 0.0
    live["objs"][998] = (0.0, 0, 0.0, 0, 0, 56)
    buy_sync.poll_once()
    check("buy: stuck at the origin past the hold -> removed for the others",
          [(m["type"], m["obj_id"]) for m in sent] == [("object_del", 998)])
    del sent[:]
    live["objs"][998] = (6, 0, 7, 0, 0, 56)
    buy_sync.poll_once()
    check("buy: ...and sent again as new once it stands somewhere", [m["type"] for m in sent] == ["object_new"])
    buy_sync.LIMBO_HOLD_S = real_hold
    buy_sync._send, buy_sync._iter_lot_objects, buy_sync._obj_state = real_send, real_iter, real_state
    n_made = len(made)
    buy_sync.process_message({"type": "object_new", "obj_id": 556, "def_id": 78, "x": 0.0, "y": 0, "z": 0.0, "rot": 0, "level": 0})
    check("buy: an object sent at the world origin is not placed here", len(made) == n_made and 556 not in buy_sync._remote_ids)

    # --- 12-15 (Damian + brook): pools are build mode's water pieces, never furniture
    class FakePool(Obj):
        def __init__(self, oid, provided=None, on_water=False, block=None):
            Obj.__init__(self, oid)
            self._provided_routing_surface, self.position, self.on_water, self.block = provided, (1, 0, 1), on_water, block
            self.definition = types.SimpleNamespace(id=4242)

        @property
        def provided_routing_surface(self):
            return self._provided_routing_surface

        @property
        def block_id(self):
            return self.block if self._provided_routing_surface is not None else None

        def _build_routing_surfaces(self):
            self._provided_routing_surface = "pool-surface"

        def _create_bounding_polygon(self):
            pass
    buy_sync._WATER_KINDS = (FakePool,)
    check("pool: a pool is a water piece, a chair isn't", buy_sync.is_water_piece(FakePool(1)) and not buy_sync.is_water_piece(Obj(2))
          and buy_sync.is_water_piece(FakePool) and not buy_sync.is_water_piece(None))
    real_om = sys.modules["services"].object_manager

    class Lot:
        def __init__(self, o):
            self.o = o

        def get_valid_objects_gen(self):
            return iter(self.o)
    pool_o, chair_o = FakePool(31), Obj(32)
    for o in (pool_o, chair_o):
        o.is_on_active_lot = lambda: True
    sys.modules["services"].object_manager = lambda: Lot([pool_o, chair_o])
    check("pool: never listed as lot furniture", buy_sync._iter_lot_objects() == [chair_o])
    sys.modules["services"].object_manager = real_om
    sys.modules["services"].definition_manager = lambda: types.SimpleNamespace(
        get=lambda d: types.SimpleNamespace(cls=FakePool) if int(d) == 4242 else types.SimpleNamespace(cls=Obj))
    n_made = len(made)
    buy_sync.process_message({"type": "object_new", "obj_id": 557, "def_id": 4242, "x": 5.0, "y": 0, "z": 5.0, "rot": 0, "level": 0})
    check("pool: a pool sent by an older build is not made here", len(made) == n_made and 557 not in buy_sync._remote_ids)
    real_pool = FakePool(9500, provided="pool-surface")
    store[9500] = real_pool
    buy_sync.process_message({"type": "object_del", "obj_id": 9500})
    buy_sync.process_message({"type": "object_pos", "obj_id": 9500, "x": 7, "y": 0, "z": 7, "rot": 0, "level": 0})
    check("pool: a delete/move of our real pool is refused", not real_pool.destroyed and real_pool.location is None)
    check("pool: dry pool actions", buy_sync.dry_pool_action(False, False, False) == "remove"
          and buy_sync.dry_pool_action(False, True, False) == "rebuild"
          and buy_sync.dry_pool_action(True, False, False) == "rebuild"
          and buy_sync.dry_pool_action(False, True, True) == "remove")
    junk = FakePool(9501)
    buy_sync._dry_since.clear()
    buy_sync._last_scrub[0] = 0
    n = buy_sync.scrub_dry_pools(now=1000.0, pools=[real_pool, junk])
    check("pool: a dry pool waits out its grace first", n == 0 and not junk.destroyed)
    n = buy_sync.scrub_dry_pools(now=1011.0, pools=[real_pool, junk])
    check("pool: a dry copy off pool water is removed, the real pool kept", n == 1 and junk.destroyed and not real_pool.destroyed)
    real_bb = sys.modules["build_buy"]
    sys.modules["build_buy"] = types.SimpleNamespace(is_location_pool=lambda pos, level: True)
    lone = FakePool(9502, block=7)
    n = buy_sync.scrub_dry_pools(now=2000.0, force=True, pools=[lone])
    check("pool: the only pool object for real water is rebuilt, not removed", n == 1 and not lone.destroyed
          and lone.provided_routing_surface == "pool-surface")
    healthy, twin = FakePool(9503, provided="pool-surface", block=8), FakePool(9504, block=8)
    n = buy_sync.scrub_dry_pools(now=3000.0, force=True, pools=[healthy, twin])
    check("pool: a second object for water that has its pool is removed", n == 1 and twin.destroyed and not healthy.destroyed)
    n = buy_sync.scrub_dry_pools(now=3001.0, pools=[healthy])
    check("pool: no check sooner than every 10 s", n == 0 and buy_sync._last_scrub[0] == 3000.0)
    sys.modules["build_buy"] = real_bb
    buy_sync._WATER_KINDS = None

    # --- ticket #4: Documents moved to another drive / OneDrive -> use the folder the game loaded us from
    from multimod import userdir
    real = {os.path.normpath(p) for p in ("D:/Docs/Electronic Arts/The Sims 4/Mods",
                                          "C:/Users/a/OneDrive/Documents/Electronic Arts/The Sims 4/Mods")}
    isdir = lambda p: os.path.normpath(p) in real
    check("paths: moved Documents found from the mod's own path",
          userdir.from_module_path(r"D:\Docs\Electronic Arts\The Sims 4\Mods\S4OM.ts4script\multimod\network.pyc",
                                   isdir) == os.path.normpath("D:/Docs/Electronic Arts/The Sims 4"))
    check("paths: mod in a Mods subfolder, OneDrive",
          userdir.from_module_path("C:/Users/a/OneDrive/Documents/Electronic Arts/The Sims 4/Mods/S4OM/S4OM.ts4script/"
                                   "multimod/x.pyc", isdir) == os.path.normpath(
                                       "C:/Users/a/OneDrive/Documents/Electronic Arts/The Sims 4"))
    check("paths: not loaded from a Mods folder -> no guess",
          userdir.from_module_path(r"C:\Users\a\AppData\Local\S4OM\mod\S4OM.ts4script\multimod\x.pyc", isdir) is None)

    # --- ticket #4: an NPC that won't stay isn't re-spawned every 10 s forever
    from multimod import npc_sync
    check("npc: retry backs off 10/20/40.. capped at 300s",
          [npc_sync.retry_after(n) for n in (0, 1, 2, 3, 6, 20)] == [10.0, 10.0, 20.0, 40.0, 300.0, 300.0])
    check("npc: 3rd failed try waits 40s", not npc_sync.should_spawn(7, 130, {7: 100}, attempts={7: 3})
          and npc_sync.should_spawn(7, 141, {7: 100}, attempts={7: 3}))

    # --- sim state plan
    local = {"traits": [1, 2, 3], "careers": [[100, 2]], "sat": 500}
    remote = {"traits": [2, 3, 4], "careers": [[100, 4], [200, 1]], "sat": 1500}
    p = ss.plan(local, remote)
    check("traits: add new, remove dropped", p["add_traits"] == [4] and p["remove_traits"] == [1])
    check("careers: join new, promote existing", p["join"] == [(200, 1)] and p["level"] == [(100, 2)] and p["quit"] == [])
    check("satisfaction: delta", p["sat_delta"] == 1000)
    p = ss.plan(local, {"traits": [1, 2, 3], "careers": [], "sat": 500})
    check("careers: quit", p["quit"] == [100] and not p["add_traits"])

    class Stat:
        def __init__(self, v):
            self.v = v

        def get_value(self):
            return self.v

        def set_value(self, v):
            self.v = v
    motive_hunger = type("motive_Hunger", (Stat,), {})(-80)
    motive_fun = type("motive_Fun", (Stat,), {})(10)
    skill = type("statistic_Skill_Cooking", (Stat,), {})(-90)
    si = types.SimpleNamespace(commodity_tracker=[motive_hunger, motive_fun, skill])
    check("auto needs: only low motives topped up", ss.top_up(si) == 1 and motive_hunger.v == ss.NEED_REFILL
          and motive_fun.v == 10 and skill.v == -90)

    # --- unpaused menus
    network._is_host, network._clients = True, {1: (None, None)}
    network._load_launcher_config = lambda: {}
    check("menus: menu pause skipped in a session", menus.should_skip(0, 1, "Layout Manager Set Modal Visible"))
    check("menus: dialog pause skipped", menus.should_skip(0, 1, "Dialog Manager Set Dialog Visible"))
    check("menus: build mode doesn't pause in a session", menus.should_skip(0, 1, "Build Buy"))
    network._load_launcher_config = lambda: {"unpaused_build": False}
    check("menus: unpaused_build off -> build mode pauses", not menus.should_skip(0, 1, "Build Buy"))
    network._load_launcher_config = lambda: {}
    # the real hook: entering build mode is skipped, and leaving it must not pop the player's own pause
    _clock = sys.modules.get("clock") or types.ModuleType("clock")
    sys.modules["clock"] = _clock
    popped, pushed = [], []

    class FakeClock:
        def push_speed(self, speed, source=None, validity_check=None, reason="", **kw):
            pushed.append(reason)
            return reason

        def pop_speed(self, speed=None, source=None, reason="", **kw):
            popped.append(reason)
            return reason
    real_gc = getattr(_clock, "GameClock", None)
    _clock.GameClock = FakeClock
    if not hasattr(_clock, "SpeedRequest"):
        _clock.SpeedRequest = lambda speed, reason="": reason
    menus._installed = False
    menus.install()
    fc = FakeClock()
    fc.push_speed(0, source=1, reason="Build Buy")
    fc.pop_speed(0, source=1, reason="Build Buy")
    fc.pop_speed(0, source=1, reason="Player pause")
    check("menus: build pause + its unpause both skipped, other pauses untouched",
          pushed == [] and popped == ["Player pause"])
    if real_gc is not None:
        _clock.GameClock = real_gc
    menus._installed = False
    check("menus: player's own pause button works", not menus.should_skip(0, 2, "From Command"))
    network._clients = {}
    check("menus: alone -> normal pausing", not menus.should_skip(0, 1, "Layout Manager Set Modal Visible"))
    network._clients = {1: (None, None)}
    network._load_launcher_config = lambda: {"unpaused_menus": False}
    check("menus: option off -> normal pausing", not menus.should_skip(0, 1, "Layout Manager Set Modal Visible"))
    network._load_launcher_config = lambda: {}

    # --- online setup
    d = tempfile.mkdtemp()
    network.LAUNCHER_CONFIG_PATH = os.path.join(d, "cfg.json")
    network._load_launcher_config = lambda: json.load(open(network.LAUNCHER_CONFIG_PATH)) if os.path.exists(network.LAUNCHER_CONFIG_PATH) else None
    ok, msg = online_setup.host_online()
    check("online: hosting without token refused", not ok and "mp_online" in msg)
    ok, msg = online_setup.set_token("abc", "us")
    check("online: short token refused", not ok)
    ok, msg = online_setup.set_token("kody-1234567890", "eu")
    cfg = json.load(open(network.LAUNCHER_CONFIG_PATH))
    check("online: token + EU relay saved", ok and cfg["relay"] == "relay-eu.s4om.gg:7656" and cfg["relay_token"] == "kody-1234567890")
    network._apply_launcher_config = lambda: (True, "ok")
    ok, msg = online_setup.host_online()
    cfg = json.load(open(network.LAUNCHER_CONFIG_PATH))
    check("online: host writes host mode + room code", ok and cfg["mode"] == "host" and len(cfg["room_code"]) == 6 and cfg["room_code"] in msg)
    online_setup.find_region = lambda code: "us"
    ok, msg = online_setup.join_online("abc123")
    cfg = json.load(open(network.LAUNCHER_CONFIG_PATH))
    check("online: join finds the room's server", ok and cfg["mode"] == "join" and cfg["room_code"] == "ABC123" and cfg["region"] == "us")
    network._load_launcher_config = lambda: {}

    # --- re-sync
    sent, saves = [], []
    network._broadcast = lambda m, **kw: sent.append(m)
    saves_dir = tempfile.mkdtemp()
    from multimod import lobby
    lobby.SAVES_DIR = saves_dir
    path = os.path.join(saves_dir, "Slot_00000003.save")
    open(path, "wb").write(b"old")
    resync._current_slot = lambda: (3, "Willow Creek")
    resync._start_save = lambda sid, name: saves.append((sid, name))
    shared = []
    lobby.host_send_save_file = lambda fn, save_as=None: (shared.append((fn, save_as)) or True, "ok")
    network._clients = {}
    ok, msg = resync.request()
    check("resync: nobody connected -> nothing to do", not ok)
    network._clients = {1: (None, None)}
    ok, msg = resync.request()
    check("resync: saves the host's slot", ok and saves == [(3, "Willow Creek")] and resync._phase == "saving")
    resync.tick()
    check("resync: waits for the save to be written", resync._phase == "saving")
    time.sleep(0.05)
    open(path, "wb").write(b"new save data")
    resync.tick()
    resync.tick()
    for _ in range(50):
        if resync._phase is None:
            break
        time.sleep(0.02)
    check("resync: sent to joiners in the S4OM sync slot", shared == [("Slot_00000003.save", resync.SYNC_SLOT)])
    check("resync: joiners told what to load", any(m.get("type") == "resync_ready" and m.get("name") == "Willow Creek" for m in sent))
    ok, msg = resync.request(auto=True)
    check("resync: automatic triggers rate-limited", not ok)

    # --- lot share (Library route for build mode)
    from multimod import lot_share as ls
    import tempfile as _tf
    tray = _tf.mkdtemp()
    t0 = time.time()
    check("lot: nothing in Library -> not saved", not ls.library_saved_since(t0, tray))
    open(os.path.join(tray, "0x00000003!0x0000000000000abc.blueprint"), "wb").close()
    check("lot: new .blueprint after build start -> saved", ls.library_saved_since(t0, tray))
    old = os.path.join(tray, "0x00000003!0x0000000000000def.blueprint")
    open(old, "wb").close()
    os.utime(old, (t0 - 3600, t0 - 3600))
    os.remove(os.path.join(tray, "0x00000003!0x0000000000000abc.blueprint"))
    check("lot: only an old Library lot -> not saved", not ls.library_saved_since(t0, tray))
    check("lot: default share mode = auto", ls.share_mode() == "auto")
    was_host = network._is_host
    network._is_host = True
    check("lot: auto - host re-syncs instead of the Library", not ls.uses_library())
    network._is_host = False
    check("lot: auto - joiner builds live too (12-11)", not ls.uses_library())
    cfg_was = network._load_launcher_config
    network._load_launcher_config = lambda: {"live_build": False}
    check("lot: auto + live_build off - joiner uses the Library", ls.uses_library())
    network._load_launcher_config = cfg_was
    network._is_host = was_host
    network._load_launcher_config = lambda: {"build_share": "save"}
    check("lot: build_share save -> old resync way", ls.share_mode() == "save")
    network._load_launcher_config = lambda: {"build_share": "library"}
    network._is_host = True
    check("lot: library mode - host uses the Library too", ls.uses_library())
    network._is_host = was_host
    network._load_launcher_config = lambda: {"build_share": "nonsense"}
    check("lot: unknown setting falls back to auto", ls.share_mode() == "auto")
    network._load_launcher_config = lambda: {}
    logs.clear()
    ls.on_lock({"on": True, "name": "Sam", "zone": 5})
    check("lot: someone else building -> warned", any("Sam is building" in str(m) for m in logs))
    check("lot: lock text while held", "Sam" in (ls.lock_text(ls._lock) or ""))
    check("lot: stale lock ignored", ls.lock_text(ls._lock, now=time.time() + ls.LOCK_STALE + 1) is None)
    ls.on_lock({"on": False, "name": "Sam"})
    check("lot: lock released", ls._lock is None)
    logs.clear()
    ls.on_lot_ready({"cmd": "mp_lot_ready", "by": "Sam", "name": "Beach House"})
    check("lot: arrival tells you how to place it", any("Place Lot" in str(m) and "Sam" in str(m) for m in logs))
    check("lot: build_lock is forwarded between joiners", "build_lock" in network.PEER_RELAY_TYPES)

    # --- leaving the lot: Manage Worlds / main menu (world_flow.py)
    from multimod import world_flow as wf, clock_sync
    speeds, sent = [], []
    clock_sync.apply_remote_clock = speeds.append
    old_b, old_s, old_c, old_cl, old_h = network._broadcast, network._send_json, network._client_socket, network._clients, network._is_host
    network._broadcast = lambda m, **kw: sent.append(("all", m))
    network._send_json = lambda sock, m, **kw: sent.append(("host", m))
    network._is_host, network._clients = True, {2: ("s", None)}
    wf.on_lot_teardown(77)
    check("flow: host leaving the lot tells everyone", sent and sent[-1][1]["type"] == "host_left")
    wf.on_lot_loaded(77)
    check("flow: host back sends its lot + speed", sent[-1][1]["type"] == "host_back" and sent[-1][1]["zone"] == 77)
    network._is_host, network._clients, network._client_socket = False, {}, "sock"
    logs.clear()
    wf.on_host_left({"zone": 77})
    check("flow: joiner paused while the host is away", speeds[-1] == 0 and any("left the lot" in str(m) for m in logs))
    wf._zone_id = lambda: 77
    wf.on_host_back({"zone": 77, "speed": 2})
    check("flow: host back on the same lot -> joiner resumes at host speed", speeds[-1] == 2)
    wf.on_host_back({"zone": 99, "speed": 1})
    check("flow: host on another lot -> joiner marked as following", wf._following)
    sent.clear()
    wf.on_lot_teardown(77)
    check("flow: following the host isn't reported as leaving", sent == [])
    wf._following = False
    wf.on_lot_teardown(77)
    check("flow: joiner leaving on their own is reported", sent and sent[-1][1]["type"] == "player_left_lot")
    check("flow: host-only + relayed message types registered", "host_left" in network.HOST_ONLY_TYPES
          and "player_left_lot" in network.PEER_RELAY_TYPES)
    network._broadcast, network._send_json, network._client_socket, network._clients, network._is_host = old_b, old_s, old_c, old_cl, old_h

    # --- pop-up routing (single process: host forwards about p2's Sim)
    network._is_host, network._my_player_id = True, 0
    out = []
    network._clients = {2: ("sock2", None)}
    network._send_json = lambda sock, m, **kw: out.append((sock, m))
    dr._owners.clear()
    dr.note_owner(222, 2)

    class UiDialogMessage:      # the name dialog_router.plain_dialog checks
        def SerializeToString(self):
            return b"PROTO"

    class Dialog:
        dialog_id, DIALOG_MSG_TYPE = 4321, 99
        owner = types.SimpleNamespace(sim_id=222)

        def has_responses(self):
            return True

        def build_msg(self, **kw):
            return UiDialogMessage()
    svc = types.SimpleNamespace(_active_dialogs={})
    check("popups: dialog about p2's Sim not shown on host", dr.maybe_forward(svc, Dialog(), {}))
    check("popups: still answerable on host", 4321 in svc._active_dialogs)
    fwd = out[-1][1] if out else {}
    check("popups: sent to p2", out and out[-1][0] == "sock2" and fwd["to"] == 2 and base64.b64decode(fwd["proto"]) == b"PROTO")
    mine = Dialog()
    mine.owner = types.SimpleNamespace(sim_id=111)
    dr.note_owner(111, 0)
    check("popups: host's own Sim -> shown on host", not dr.maybe_forward(svc, mine, {}))
    answered = []
    sys.modules["services"].ui_dialog_service = lambda: types.SimpleNamespace(
        dialog_respond=lambda did, r: answered.append((did, r)))
    dr.handle({"type": "dialog_answer", "to": 0, "dialog_id": 4321, "response": 1})
    check("popups: p2's answer applied on host", answered == [(4321, 1)])
    dr._shown_remote[7] = (1, 55)
    out.clear()
    network._clients = {1: ("sock1", None)}
    check("popups: answering a forwarded pop-up sends it back", dr.on_respond(7, 2) and out[-1][1]["to"] == 1
          and out[-1][1]["dialog_id"] == 55 and out[-1][1]["response"] == 2)
    # 12-06 (0.7.6.2): an incomplete pop-up message poisoned the joiner's send queue
    class Bad(UiDialogMessage):
        def IsInitialized(self):
            return False

        def FindInitializationErrors(self):
            return ["dialog_type"]
    bad = Dialog()
    bad.build_msg = lambda **kw: Bad()
    out.clear()
    network._clients = {2: ("sock2", None)}
    dr.note_owner(222, 2)
    check("popups: incomplete message -> shown here, not sent", not dr.maybe_forward(svc, bad, {}) and not out)
    shown_here = []
    check("popups: forwarded with a show-here fallback",
          dr.maybe_forward(svc, Dialog(), {}, lambda: shown_here.append(1)) and 4321 in dr._sent)
    dr.handle({"type": "dialog_back", "to": 0, "dialog_id": 4321})
    check("popups: came back -> shown on the host once", shown_here == [1] and 4321 not in dr._sent)
    added = []
    pb = types.ModuleType("protocolbuffers"); dpb = types.ModuleType("protocolbuffers.Dialog_pb2")

    class Parsed(Bad):
        dialog_id = 0

        def ParseFromString(self, b):
            pass
    dpb.UiDialogMessage = Parsed; pb.Dialog_pb2 = dpb
    dsys = types.ModuleType("distributor.system")
    dsys.Distributor = types.SimpleNamespace(instance=lambda: types.SimpleNamespace(add_event=lambda t, p: added.append(p)))
    old_mods = {k: sys.modules.get(k) for k in ("protocolbuffers", "protocolbuffers.Dialog_pb2", "distributor", "distributor.system")}
    sys.modules.update({"protocolbuffers": pb, "protocolbuffers.Dialog_pb2": dpb,
                        "distributor": types.ModuleType("distributor"), "distributor.system": dsys})
    out.clear()
    network._clients = {1: ("sock1", None)}
    dr._show_forwarded({"type": "dialog_fwd", "to": 0, "origin": 1, "dialog_id": 77, "msg_type": 5,
                        "proto": base64.b64encode(b"x").decode()})
    check("popups: incomplete forwarded message is not given to the game, sent back",
          not added and out and out[-1][1] == {"type": "dialog_back", "to": 1, "dialog_id": 77})
    for k, v in old_mods.items():
        if v is None:
            sys.modules.pop(k, None)
        else:
            sys.modules[k] = v
    network._load_launcher_config = lambda: {"route_popups": False}
    check("popups: option off -> shown where raised", not dr.maybe_forward(svc, Dialog(), {}))
    network._load_launcher_config = lambda: {}

    # 2026-10-25 (Kody): other players' prompts showed up on his screen. Rule now: a prompt goes
    # only to whoever is ACTIVELY controlling that Sim; nobody controlling it -> the host.
    dr._owners.clear()
    dr.note_owner(222, 2)
    dr.note_owner(333, 2)
    check("popups: one active Sim per player (switching releases the old one)", dr._owners == {333: 2})
    check("popups: rule - my active Sim -> me", dr.route_target(555, 1, 555) == 1)
    check("popups: rule - another player's active Sim -> them", dr.route_target(333, 1, 555) == 2)
    check("popups: rule - nobody controls it -> host", dr.route_target(222, 1, 555) == 0)
    check("popups: rule - no Sim (household pop-up) -> shown where raised", dr.route_target(None, 1, 555) == 1)
    dr._owners[555] = 2                   # stale map says p2, but I'm the one controlling 555 now
    check("popups: rule - my active Sim wins over a stale map", dr.route_target(555, 1, 555) == 1)
    del dr._owners[555]
    old_sim = Dialog()                    # p2 switched from 222 to 333: a prompt about 222 stays on the host
    out.clear()
    network._clients = {2: ("sock2", None)}
    check("popups: prompt about a Sim p2 left is NOT sent to p2", not dr.maybe_forward(svc, old_sim, {}) and not out)
    # joiner side: a prompt about a Sim nobody controls goes to the host, not shown on the joiner
    network._is_host, network._my_player_id, network._client_socket = False, 1, "hostsock"
    out.clear()
    check("popups: joiner - uncontrolled Sim's prompt goes to the host",
          dr.maybe_forward(svc, old_sim, {}) and out and out[-1][1]["to"] == 0)
    network._is_host, network._my_player_id, network._client_socket = True, 0, None


def run_peer(role):
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    from multimod import network, lobby, dialog_router as dr, sim_state_sync as ss, buy_sync
    log, got = [], {"fwd": [], "answer": [], "obj": [], "state": [], "owners": None}
    network._log = lambda m: log.append(str(m))
    network._notify = lambda m: None
    network._ensure_alarm = lambda: None
    network._load_launcher_config = lambda: {"name": role, "password": "", "relay": "127.0.0.1:%d" % RELAY_PORT}
    lobby.is_travel_active = lambda: False
    dr._show_forwarded = lambda m: (got["fwd"].append(m["dialog_id"]), dr._shown_remote.__setitem__(900, (m["origin"], m["dialog_id"])))
    dr._apply_answer = lambda m: got["answer"].append((m["dialog_id"], m["response"]))
    buy_sync.process_message = lambda d: got["obj"].append((d["type"], d["obj_id"]))
    ss.process_message = lambda d: got["state"].append(d["sim_id"])
    my_sim = {"host": 100, "p1": 101, "p2": 102}[role]
    if role == "host":
        network._is_host, network._my_player_id = True, 0
        lobby.ROOM_CODE = ROOM
        network._start_relay_host()
        time.sleep(1.5)
    else:
        time.sleep(2.0)
        network._is_host = False
        ok, desc = network._join_via_relay(ROOM)
        assert ok, desc
    start = time.time()
    phase = 0
    while time.time() < start + 16:
        network._process_incoming()
        network._desync_tick()
        el = time.time() - start
        if role != "host" and phase == 0 and el > 3:
            phase = 1      # everyone announces their Sim (host learns who controls what)
            network._send_json(network._client_socket, {"type": "sim_pos", "sim_id": my_sim, "position": [0, 0, 0], "seq": 1})
        if role == "p2" and phase == 1 and el > 4:
            phase = 2
            network._send_json(network._client_socket, {"type": "sim_state", "sim_id": 102, "traits": [5], "careers": [], "sat": 10})
        if role == "p1" and phase == 1 and el > 6 and 102 in dr._owners:
            phase = 2      # p1's game raises a pop-up about p2's Sim
            network._send_json(network._client_socket, {"type": "object_new", "obj_id": 77, "def_id": 5, "x": 0, "y": 0, "z": 0, "rot": 0, "level": 0})
            dr._route({"type": "dialog_fwd", "to": dr._owners[102], "origin": network._my_player_id, "dialog_id": 4242,
                       "msg_type": 1, "proto": base64.b64encode(b"x").decode()})
        if role == "p2" and phase == 2 and got["fwd"]:
            phase = 3      # p2 answers
            dr.on_respond(900, 3)
        time.sleep(0.03)
    got["owners"] = {str(k): v for k, v in dr._owners.items()}
    got["pid"] = network._my_player_id
    print("RESULT " + json.dumps({"role": role, "got": got, "errors": [l for l in log if "err" in l.lower()][:5]}))


def part_notify_travel():
    """Pop-ups said at the main menu wait for the lot; travel restores the host's live speed."""
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    from multimod import network, lobby, clock_sync
    import services
    real_notify, real_log = network._notify, network._log
    network._log = lambda *a: None
    old_cm = getattr(services, "client_manager", None)
    services.client_manager = lambda: None
    try:
        del network._pending_notifs[:]
        del network._notif_q[:]
        network._notif_recent.clear()
        network._notif_last = 0.0
        real_notify("S4OM online room code: ABC123")
        real_notify("S4OM online room code: ABC123")
        network._drain_notifs()                       # pop-ups are spaced out now: the game tick shows (here: holds) them
        check("notify: main-menu message queued once, not dropped",
              [x for _, x in network._pending_notifs] == ["S4OM online room code: ABC123"])
        shown = []
        network._notify = shown.append
        network._flush_pending_notifs()
        check("notify: queued message shown on entering the lot",
              shown == ["S4OM online room code: ABC123"] and not network._pending_notifs)
        network._pending_notifs.append((time.time() - 3600, "old"))
        shown[:] = []
        network._flush_pending_notifs()
        check("notify: stale queued messages dropped", shown == [])

        sent = []
        real_bc, real_host, real_speed = getattr(network, "_send_clock_broadcast", None), network._is_host, clock_sync.get_current_speed
        network._send_clock_broadcast = sent.append
        network._is_host = True
        lobby._travel_saved_speed = 0                 # captured during the loading-screen pause
        clock_sync.get_current_speed = lambda: 2
        lobby._travel_restore_clock()
        clock_sync.get_current_speed = lambda: None
        lobby._travel_restore_clock()
        check("travel: joiners get the host's live speed, not the loading pause", sent == [2, 0])
        network._send_clock_broadcast, network._is_host, clock_sync.get_current_speed = real_bc, real_host, real_speed
    finally:
        network._notify, network._log = real_notify, real_log
        services.client_manager = old_cm


def part_b():
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    relay = subprocess.Popen([sys.executable, t.RELAY_PY, "--open", "--port", str(RELAY_PORT), "--status-port",
                              str(STATUS_PORT), "--bind", "127.0.0.1", "--log", os.devnull],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    while relay.stdout.readline().strip() != b"READY":
        pass
    try:
        procs = {r: subprocess.Popen([sys.executable, __file__, r], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
                 for r in ("host", "p1", "p2")}
        out = {}
        for r, p in procs.items():
            txt = p.communicate(timeout=90)[0].decode("utf-8", "replace")
            line = [l for l in txt.splitlines() if l.startswith("RESULT ")]
            out[r] = json.loads(line[-1][7:]) if line else {"error": txt[-1500:]}
    finally:
        relay.kill()
    for r in out:
        if "error" in out[r]:
            print(out[r]["error"])
    h, p1, p2 = (out[r].get("got", {}) for r in ("host", "p1", "p2"))
    check("net: host knows who controls each Sim", h.get("owners", {}).get("101") == p1.get("pid") and
          h.get("owners", {}).get("102") == p2.get("pid"))
    check("net: owner map shared with joiners", p1.get("owners", {}).get("102") == p2.get("pid"))
    check("net: p1's pop-up about p2's Sim reached p2 (via host)", p2.get("fwd") == [4242] and not h.get("fwd"))
    check("net: p2's answer reached p1", p1.get("answer") == [[4242, 3]])
    check("net: object bought on p1 reached host and p2", ["object_new", 77] in h.get("obj", []) and ["object_new", 77] in p2.get("obj", []))
    check("net: p2's Sim state reached host and p1", 102 in h.get("state", []) and 102 in p1.get("state", []))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        run_peer(sys.argv[1])
        sys.exit(0)
    part_notify_travel()
    part_a()
    part_b()
    print("FEATURES {} ({}/{})".format("PASS" if all(res) else "FAIL", sum(res), len(res)))
    sys.exit(0 if all(res) else 1)
