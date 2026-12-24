# -*- coding: utf-8 -*-
"""2026-12-11 S4MP parity: buy-mode colour/scale sync + host UI pauses not shared.

Run:  py -3.7 -X utf8 tools/s4mp_parity_test.py
"""
import os
import sys
import types

# Own Documents folder: never touch the real game's Mods (log, config) - same as fake_peer.py
import tempfile as _tf
_HOME = _tf.mkdtemp(prefix="s4om_test_")
os.makedirs(os.path.join(_HOME, "Documents", "Electronic Arts", "The Sims 4", "Mods", ), exist_ok=True)
os.environ["USERPROFILE"] = _HOME
os.environ["HOME"] = _HOME

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


def buy_tests():
    from multimod import network, buy_sync
    logs = []
    network._log = logs.append

    # --- diff: colour (definition) / size changes on the same object
    base = {1: (0, 0, 0, 0, 0, 10, 1.0), 2: (1, 0, 1, 0, 0, 11, 1.0)}
    ev = buy_sync.diff(base, {1: (0, 0, 0, 0, 0, 99, 1.0), 2: (1, 0, 1, 0, 0, 11, 1.0)})
    check("diff: new colour -> look event", [(k, o) for k, o, _ in ev] == [("look", 1)])
    ev = buy_sync.diff(base, {1: (0, 0, 0, 0, 0, 10, 1.5), 2: (1, 0, 1, 0, 0, 11, 1.0)})
    check("diff: resized -> look event", [(k, o) for k, o, _ in ev] == [("look", 1)])
    ev = buy_sync.diff(base, {1: (0, 0, 0, 0, 0, 10, 1.004), 2: (1, 0, 1, 0, 0, 11, 1.0)})
    check("diff: float noise in scale -> nothing", ev == [])
    ev = buy_sync.diff(base, {1: (5, 0, 5, 0, 0, 99, 2.0), 2: (1, 0, 1, 0, 0, 11, 1.0)})
    check("diff: recoloured + moved -> look + pos", sorted(k for k, _, _ in ev) == ["look", "pos"])
    old = {1: (0, 0, 0, 0, 0, 10)}
    check("diff: old 6-field states still work", buy_sync.diff(old, {1: (0, 0, 0, 0, 0, 10)}) == [])
    check("diff: unknown def (0) is not a colour change",
          buy_sync.diff({1: (0, 0, 0, 0, 0, 0, 1.0)}, {1: (0, 0, 0, 0, 0, 10, 1.0)}) == [])
    lit = {1: (0, 0, 0, 0, 0, 10, 1.0, (0xFFAA00, 0.5))}
    ev = buy_sync.diff(lit, {1: (0, 0, 0, 0, 0, 10, 1.0, (0x0000FF, 0.5))})
    check("diff: light colour -> look event", [(k, o) for k, o, _ in ev] == [("look", 1)])
    ev = buy_sync.diff(lit, {1: (0, 0, 0, 0, 0, 10, 1.0, (0xFFAA00, 0.2))})
    check("diff: light intensity -> look event", [(k, o) for k, o, _ in ev] == [("look", 1)])
    check("diff: same light -> nothing", buy_sync.diff(lit, dict(lit)) == [])
    check("diff: light unreadable now (None) -> nothing",
          buy_sync.diff(lit, {1: (0, 0, 0, 0, 0, 10, 1.0, None)}) == [])

    class _Lamp:
        def __init__(self):
            self.lighting_component = types.SimpleNamespace(_color=None, _user_intensity_overrides=None)
            self.definition = types.SimpleNamespace(id=10)
            self.scale = 1.0

        def set_light_color(self, c):
            self.lighting_component._color = c

        def set_user_intensity_override(self, v):
            self.lighting_component._user_intensity_overrides = v
    lamp = _Lamp()
    got = buy_sync._apply_look(lamp, None, None, (0x112233, 0.4))
    check("apply: light colour + intensity set", got == ["light"] and buy_sync._light(lamp) == (0x112233, 0.4))
    check("apply: same light again -> no change", buy_sync._apply_look(lamp, None, None, (0x112233, 0.4)) == [])

    # --- poll sends object_look with def + scale
    sent = []
    buy_sync._send = sent.append
    live = {1: (1, 0, 1, 0, 0, 10, 1.0)}   # 12-14: not at the origin (0,0 = in limbo, never sent)
    buy_sync._iter_lot_objects = lambda: [types.SimpleNamespace(id=k) for k in live]
    buy_sync._obj_state = lambda o: live[o.id]
    buy_sync._zone_running = lambda: True
    buy_sync.lot_up()
    buy_sync.poll_once()
    live[1] = (1, 0, 1, 0, 0, 12, 0.5)
    buy_sync.poll_once()
    looks = [m for m in sent if m.get("type") == "object_look"]
    check("poll: object_look sent with new def + scale",
          len(looks) == 1 and looks[0]["def_id"] == 12 and looks[0]["scale"] == 0.5 and looks[0]["obj_id"] == 1)
    live[2] = (3, 0, 3, 0, 0, 20, 2.0)
    buy_sync.poll_once()
    news = [m for m in sent if m.get("type") == "object_new"]
    check("poll: object_new carries scale", len(news) == 1 and news[0]["scale"] == 2.0)

    # --- receiving side
    class Obj:
        def __init__(self, oid, def_id=10, scale=1.0):
            self.id, self.scale, self.location, self.destroyed = oid, scale, None, False
            self.definition = types.SimpleNamespace(id=def_id)

        def set_definition(self, def_id):
            self.definition = types.SimpleNamespace(id=def_id)

        def destroy(self, **kw):
            self.destroyed = True
    store = {700: Obj(700)}
    made = []

    def create_object(def_id):
        o = Obj(9000 + len(made), def_id)
        made.append(o)
        store[o.id] = o
        return o
    sys.modules["objects"] = types.ModuleType("objects")
    sys.modules["objects.system"] = types.SimpleNamespace(create_object=create_object)
    sys.modules["build_buy"] = types.SimpleNamespace(add_object_to_buildbuy_system=lambda oid: None)
    sys.modules["services"].object_manager = lambda: types.SimpleNamespace(get=store.get)
    buy_sync._location = lambda *a: ("loc",) + a
    buy_sync._obj_state = lambda o: (0, 0, 0, 0, 0, o.definition.id, o.scale)
    buy_sync.process_message({"type": "object_look", "obj_id": 700, "def_id": 55, "scale": 1.25})
    o = store[700]
    check("apply: colour + size set on our copy", o.definition.id == 55 and o.scale == 1.25)
    check("apply: remembered, so our poll doesn't echo it", buy_sync._last_objs.get(700) == (0, 0, 0, 0, 0, 55, 1.25))
    buy_sync.process_message({"type": "object_look", "obj_id": 700, "def_id": 55, "scale": 999})
    check("apply: absurd scale refused", o.scale == 1.25)
    buy_sync.process_message({"type": "object_look", "obj_id": 4242, "def_id": 55, "scale": 2})
    check("apply: unknown object ignored quietly", not any("error" in str(l) for l in logs))
    buy_sync.process_message({"type": "object_new", "obj_id": 801, "def_id": 77, "x": 1, "y": 0, "z": 2,
                              "rot": 0, "level": 0, "scale": 0.75})
    check("apply: new object placed at the sender's size", made and made[-1].scale == 0.75)
    buy_sync.process_message({"type": "object_new", "obj_id": 802, "def_id": 78, "x": 1, "y": 0, "z": 2,
                              "rot": 0, "level": 0})
    check("apply: old sender without scale -> default size", made[-1].scale == 1.0)

    from multimod import network as nw
    check("network: object_look relayed to other joiners", "object_look" in nw.PEER_RELAY_TYPES)
    check("network: object_look waits for the lot", "object_look" in nw.ZONE_EVENT_TYPES)


def clock_tests():
    from multimod import clock_sync, network
    gcs = types.SimpleNamespace(clock_speed=0, persistable_clock_speed=2)
    check("clock: UI pause not in the shared speed", clock_sync.gameplay_speed(gcs) == 2)
    check("clock: no persistable -> clock_speed",
          clock_sync.gameplay_speed(types.SimpleNamespace(clock_speed=3)) == 3)
    real = clock_sync._get_game_clock
    clock_sync._get_game_clock = lambda: gcs
    check("clock: get_current_speed (state refresh) ignores the host's pop-up pause",
          clock_sync.get_current_speed() == 2)
    clock_sync._get_game_clock = real
    check("clock: source UI_MODAL positional", clock_sync.is_ui_modal((1,), {}))
    check("clock: source UI_MODAL keyword", clock_sync.is_ui_modal((), {"source": 1}))
    check("clock: GAMEPLAY is a real speed change", not clock_sync.is_ui_modal((2,), {}))
    check("clock: no source = gameplay", not clock_sync.is_ui_modal((), {}))

    # the hook: a host UI pause isn't broadcast, a host play/pause is
    clk = sys.modules.get("clock") or types.ModuleType("clock")
    sys.modules["clock"] = clk
    calls = []

    class FakeClock:
        def set_clock_speed(self, speed, source=2, reason="", immediate=False):
            calls.append((speed, source))
            return True
    clk.GameClock = FakeClock
    clk.ClockSpeedMode = types.SimpleNamespace(PAUSED=0)
    sent = []
    network._send_clock_broadcast = sent.append
    clock_sync._orig_set_clock_speed = None
    clock_sync._install_clock_hook()
    clock_sync._is_host, clock_sync._clock_sync_enabled = True, True
    sys.modules["multimod.start_hold"] = types.SimpleNamespace(block_unpause=lambda s: False)
    import multimod
    real_sh = getattr(multimod, "start_hold", None)
    multimod.start_hold = sys.modules["multimod.start_hold"]
    fc = FakeClock()
    fc.set_clock_speed(0, 1, "From Command")
    check("hook: host UI pause applied locally, not broadcast", calls[-1] == (0, 1) and sent == [])
    fc.set_clock_speed(0, 2)
    check("hook: host pause button still broadcast", sent == [0])
    clock_sync._is_host = False
    notes = []
    network._notify = notes.append
    n0 = len(calls)
    fc.set_clock_speed(0, source=1)
    check("hook: joiner's own pop-up pause allowed (no 'controlled by host' notice)",
          len(calls) == n0 + 1 and not notes)
    fc.set_clock_speed(1, 2, "Exited SS3 interaction")
    check("hook: the game's own speed change on a joiner blocked, no notice", len(calls) == n0 + 1 and not notes)
    clock_sync._told_at[0] = 0.0
    fc.set_clock_speed(1, 2, "From Command", immediate=True)
    check("hook: joiner pressing play still blocked, told", len(calls) == n0 + 1 and notes)
    if real_sh is not None:
        multimod.start_hold = real_sh


def fav_tests():
    from multimod import inventory_sync as inv
    a, b, c = object(), object(), object()
    items = [(a, 100), (b, 200), (c, 100)]
    got = inv.fav_plan({b}, items, [100])
    check("favs: starred def stars every stack of it, unstarred def cleared",
          sorted((items.index((o, d)), on) for o, on in got for d in (100, 200) if (o, d) in items)
          == [(0, True), (1, False), (2, True)])
    check("favs: already matching -> nothing", inv.fav_plan({a, c}, items, [100]) == [])
    check("favs: none sent (old peer) -> everything unstarred", inv.fav_plan({a}, items, []) == [(a, False)])


def dust_tests():
    from multimod import object_state_sync as oss, network as nw
    check("dust: cleaning jump found", oss.dust_jumps({0: 80.0, 1: 50.0}, {0: 10.0, 1: 50.5}) == {0: 10.0})
    check("dust: slow build-up is not sent", oss.dust_jumps({0: 10.0}, {0: 11.0}) == {})
    check("dust: first look sends nothing", oss.dust_jumps({}, {0: 10.0}) == {})
    check("network: lot_dust relayed + waits for the lot",
          "lot_dust" in nw.PEER_RELAY_TYPES and "lot_dust" in nw.ZONE_EVENT_TYPES)


def club_tests():
    from multimod import club_sync as cs, network as nw
    check("clubs: new / changed / gone (full)", cs.plan_clubs({1: "a", 2: "b"}, {2: "x", 3: "c"}, True) == ([1], [2], [3]))
    check("clubs: partial set never deletes", cs.plan_clubs({1: "a"}, {3: "c"}, False) == ([1], [], []))
    check("clubs: same digests -> nothing", cs.plan_clubs({1: "a"}, {1: "a"}, True) == ([], [], []))
    check("clubs: gatherings start/end to match host", cs.plan_gatherings([1, 2], [2, 5]) == ([1], [5]))
    check("clubs: changed() new+edit+removed", cs.changed({1: "a", 2: "b"}, {1: "a", 2: "c", 4: "d"}) == ([2, 4], [])
          and cs.changed({1: "a"}, {}) == ([], [1]))
    check("clubs: members add/remove + leader", cs.plan_members([1, 2, 3], [2, 4], 3, 2) == ([1, 3], [4], 3))
    check("clubs: same leader -> no reassign", cs.plan_members([1], [1], 1, 1) == ([], [], None))
    check("network: club_state host-only + waits for lot, club_up not relayed",
          "club_state" in nw.HOST_ONLY_TYPES and "club_state" in nw.ZONE_EVENT_TYPES
          and "club_up" not in nw.PEER_RELAY_TYPES)


def mirror_tests():
    from multimod import cmd_mirror as cm, network as nw
    sp = {"sim": [0], "dyn": [1]}
    check("mirror: empty Sim + dynasty filled with the sender's", cm.fill_args([], sp, [None, 0, False], 11, 22) == ["11", "22"])
    check("mirror: given ids kept", cm.fill_args(["5", "6"], sp, [None, 0, False], 11, 22) == ["5", "6"])
    check("mirror: 0 means mine", cm.fill_args(["0", "0", "True"], sp, [None, 0, False], 11, 22) == ["11", "22", "True"])
    check("mirror: later Sim arg padded with defaults", cm.fill_args(["2"], {"sim": [1]}, [0, None], 11, 0) == ["2", "11"]
          and cm.fill_args([], {"sim": [2]}, [False, None, None], 11, 0) == ["False", "0", "11"])
    check("mirror: no dynasty -> left alone", cm.fill_args([], {"dyn": [0]}, [0], 11, 0) == [])
    check("mirror: new dynasty id found", cm.new_ids([1, 2], [2, 1, 9]) == [9])
    check("mirror: proto text args kept whole", cm.fill_args(['name: "A B"'], {}, [None], 11, 0) == ['name: "A B"'])
    check("network: cmd_mirror relayed + waits for the lot",
          "cmd_mirror" in nw.PEER_RELAY_TYPES and "cmd_mirror" in nw.ZONE_EVENT_TYPES)
    check("mirror: no panel-only / interaction / money commands",
          not any(n.split(".")[1].startswith(("show_", "request_", "employee_", "order_", "transfer"))
                  or n.endswith(("set_open", "set_markup", "sell_small_business")) for n in cm.SPECS))


def getaway_tests():
    import types
    from multimod import cmd_mirror as cm, world_sync as ws
    sp = cm.SPECS["custom_schedule.create_getaway_situation"][2]
    d = [None, None, 0, 0, None, 0, None, 0, False]
    got = cm.fill_args(["0", "3", "0", "0", "PROTO"], sp, d, 11, 0, {"zone": 77, "now": 900})
    check("getaway: here/now made the sender's lot + time", got == ["77", "3", "900", "0", "PROTO"])
    check("getaway: a chosen lot/time is kept", cm.fill_args(["5", "3", "123"], sp, d, 11, 0, {"zone": 77, "now": 900})
          == ["5", "3", "123"])
    check("getaway: travel group id sent as its lot", cm.tg_zones(["0", "3", "0", "41"], [3], {99}, {41: 500}) == {3: 500})
    check("getaway: a plan uid is not translated", cm.tg_zones(["0", "3", "0", "99"], [3], {99}, {99: 500}) == {})
    check("getaway: -1 / bad ids ignored", cm.tg_zones(["x", "-1"], [0, 1], set(), {}) == {})
    check("getaway: receiver puts its own travel group id back",
          cm.apply_tg(["0", "3", "0", "41"], {"3": 500}, {500: 64}) == ["0", "3", "0", "64"])
    check("getaway: unknown lot -> arg kept", cm.apply_tg(["7", "41"], {"1": 501}, {500: 64}) == ["7", "41"])
    check("getaway: plan is a create with the sender as planner", sp.get("create") == "drama" and sp.get("active_sim")
          and "drama" in cm.CREATE)
    check("getaway: world_sync leaves getaway nodes to cmd_mirror",
          ws.is_cmd_mirrored_node(types.SimpleNamespace(drama_node_type=types.SimpleNamespace(name="GETAWAY")))
          and not ws.is_cmd_mirrored_node(types.SimpleNamespace(drama_node_type=types.SimpleNamespace(name="HOLIDAY")))
          and not ws.is_cmd_mirrored_node(object()))


def dig_tests():
    import enum as _e
    from multimod import club_sync as cs, cmd_mirror as cm, build_ops as bo
    check("gathering end: joiner on the host's lot -> host told", cs.should_send_end(False, False, True, 5, 5, False))
    check("gathering end: leaving/loading, other lot, host, mirrored -> not sent",
          not any([cs.should_send_end(False, False, True, 5, 5, True), cs.should_send_end(False, False, True, 5, 6, False),
                   cs.should_send_end(True, False, True, 5, 5, False), cs.should_send_end(False, True, True, 5, 5, False),
                   cs.should_send_end(False, False, True, 0, 0, False)]))

    class BT(_e.IntEnum):
        INVALID = 0
    check("pad: enum default typed as its name", cm.pad_value(BT.INVALID) == "INVALID")
    check("pad: bool / int / None", cm.pad_value(False) == "False" and cm.pad_value(3) == "3" and cm.pad_value(None) == "0")
    sp = cm.SPECS["bucks.unlock_perk"][2]
    check("perks: no owner -> sender's Sim after padded defaults",
          cm.fill_args(["123"], sp, [None, False, BT.INVALID, None], 11, 0) == ["123", "False", "INVALID", "11"])
    check("perks: given owner (club id) kept", cm.fill_args(["123", "False", "CLUB", "777"], sp, [None, False, BT.INVALID, None],
                                                           11, 0) == ["123", "False", "CLUB", "777"])
    f = cm.forced_fn(lambda: 5, 99)
    check("holiday: forced id once, then the real generator", (f(), f(), f()) == (99, 5, 5))
    check("holiday: add is a create with its own id kind", cm.SPECS["holiday.add_holiday"][2].get("create") == "holiday"
          and cm.CREATE["holiday"][1] == "generate_object_id" and cm.CREATE["dynasty"][1] == "id_generator")
    from multimod import network as nw
    check("save: joiner Save asks the host, once a minute", cm.save_allowed(100.0, 0.0) and not cm.save_allowed(100.0, 70.0)
          and all(cm.SPECS[k][2].get("save") for k in ("persistence.override_save_slot", "persistence.save_to_new_slot",
                                                       "persistence.save_game_with_autosave")))
    check("save: request goes to the host only (not relayed)", "save_req" not in nw.PEER_RELAY_TYPES)
    # 12-22 university (S4MP 2026.13.0)
    sp = cm.SPECS["university.enroll"][2]
    args = ["M", "U", "11", "3", "0", "100", "0", "False", "555"]
    check("university: housing on another lot -> home lot", cm.stay_home_args(args, sp["stay_home"], 777) == (args[:8] + ["777"], True))
    check("university: already home / 0 / no arg unchanged", cm.stay_home_args(args[:8] + ["777"], 8, 777)[1] is False
          and cm.stay_home_args(args[:8] + ["0"], 8, 777)[1] is False and cm.stay_home_args(args[:8], 8, 777)[1] is False
          and cm.stay_home_args(args, 8, 0)[1] is False)
    check("university: cancel + withdraw mirrored for the Sim", all(cm.SPECS[k][2].get("sim") == [0] for k in
          ("university.cancel_enrollment_dialog", "university.withdraw")))
    check("stairs: only the missing-stair-data error is skipped",
          bo.stair_error_skippable(RuntimeError("Unable to acquire stair data for objID 5"))
          and not bo.stair_error_skippable(RuntimeError("other")) and not bo.stair_error_skippable(ValueError(bo.STAIR_ERR)))


def cheat_tests():
    from multimod import cheat_guard as cg, network as nw
    check("cheats: modes cleaned (deny/no -> off, on -> allow, junk -> None)",
          (cg.clean_mode("Deny"), cg.clean_mode("on"), cg.clean_mode(" ASK "), cg.clean_mode("x")) == ("off", "allow", "ask", None))
    check("cheats: mp_cheats beats config, default ask in public / allow in private",
          (cg.pick_mode("off", "allow", True), cg.pick_mode(None, "off", True), cg.pick_mode(None, None, True),
           cg.pick_mode(None, "junk", False)) == ("off", "off", "ask", "allow"))
    check("cheats: host answers allow/off/ask, trusted player skips the pop-up",
          (cg.decide("allow", "A", set()), cg.decide("off", "A", {"A"}), cg.decide("ask", "A", set()),
           cg.decide("ask", "A", {"A"})) == ("ok", "no", "ask", "ok"))
    check("cheats: host and old hosts (no mode sent) never gated",
          cg.gate(True, "off") == "run" and cg.gate(False, None) == "run")
    check("cheats: joiner run / refuse / ask by mode",
          (cg.gate(False, "allow"), cg.gate(False, "off"), cg.gate(False, "ask")) == ("run", "refuse", "ask"))
    check("cheats: pop-up text short, empty args dropped",
          cg.describe("stats.set_skill_level", ("Major_Painting", "10", "None", "")) == "stats.set_skill_level Major_Painting 10")
    check("cheats: unanswered asks expire after a minute",
          cg.expired({"a": ("m", (), 0, 0.0), "b": ("m", (), 0, 100.0)}, 120.0) == ["a"])
    check("cheats: rules + answers host-only, requests not relayed to other joiners",
          {"cheat_rules", "cheat_answer"} <= nw.HOST_ONLY_TYPES and "cheat_req" not in nw.PEER_RELAY_TYPES)
    check("cheats: money, skills, careers, testingcheats all guarded",
          {"motherlode", "rosebud", "kaching", "money", "stats.set_skill_level", "careers.promote", "testingcheats"} <= set(cg.CHEATS))


def career_tests():
    from multimod import sim_state_sync as ss
    base = {"traits": [], "careers": [], "at_work": []}
    loc = dict(base, careers=[[7, 5]], tracks={"7": [100, 4, 5]})
    rem = dict(base, careers=[[7, 6]], tracks={"7": [201, 0, 6]})
    p = ss.plan(loc, rem)
    check("careers: branch picked over there -> set to their branch, no promote (no picker here)",
          p["tracks"] == [(7, 201, 0, 6)] and p["level"] == [])
    same = dict(base, careers=[[7, 6]], tracks={"7": [100, 5, 6]})
    p = ss.plan(loc, same)
    check("careers: same branch -> normal promote", p["tracks"] == [] and p["level"] == [(7, 1)])
    p = ss.plan(dict(base), rem)
    check("careers: joining past a branch point -> their branch, not a random one",
          p["join"] == [(7, 6)] and p["tracks"] == [(7, 201, 0, 6)])
    old = dict(base, careers=[[7, 6]])
    p = ss.plan(loc, old)
    check("careers: old peer (no tracks) -> plain level sync as before", p["tracks"] == [] and p["level"] == [(7, 1)])
    check("careers: track for a career they quit ignored",
          ss.plan_tracks(loc, dict(base, careers=[], tracks={"7": [201, 0, 6]})) == [])
    check("careers: only the Sim's own player branches it (host owns unplayed Sims)",
          (ss.owns(True, 0, None, False), ss.owns(False, 3, None, False), ss.owns(False, 3, 3, False),
           ss.owns(True, 0, 3, False), ss.owns(False, 3, 0, True)) == (True, False, True, False, True))
    check("aspiration: theirs differs -> set here; same / old peer / none -> left alone",
          (ss.plan(dict(base, asp=5), dict(base, asp=9))["aspiration"], ss.plan(dict(base, asp=9), dict(base, asp=9))["aspiration"],
           ss.plan(dict(base, asp=5), dict(base))["aspiration"], ss.plan(dict(base, asp=5), dict(base, asp=0))["aspiration"])
          == (9, 0, 0, 0))


def birth_tests():
    from multimod import birth_sync as bs, network as nw
    check("birth: sent once naming/bassinet had 2 s", bs.due({1: (5, 6, 0.0), 2: (5, 6, 9.0)}, 10.0) == [1])
    check("birth: already here -> skip, no mother/household -> re-sync fallback, else make",
          (bs.what_to_do(True, False, False), bs.what_to_do(False, False, True), bs.what_to_do(False, True, False),
           bs.what_to_do(False, True, True)) == ("skip", "fail", "fail", "make"))
    check("birth: newborn relayed to every joiner; failures go to the host only",
          "sim_born" in nw.PEER_RELAY_TYPES and "born_fail" not in nw.PEER_RELAY_TYPES)
    check("death: no such Sim -> re-sync, already dead -> just the urn, else apply",
          (bs.death_todo(False, False), bs.death_todo(True, True), bs.death_todo(True, False)) == ("fail", "skip", "apply"))
    from multimod import resync as rs
    f, h = rs.hold_check({5, 6}, {}, set(), 100.0)
    check("death: host holds a death 15 s for the live message", f == set() and set(h) == {5, 6})
    f, h = rs.hold_check((), h, {5}, 116.0)
    check("death: live message came for 5 -> no re-sync; 6 never came -> re-sync", f == {6} and h == {})
    check("death: deaths relayed to every joiner", "sim_died" in nw.PEER_RELAY_TYPES)


def traits_tests():
    from multimod import object_state_sync as oss
    from multimod import network as nw
    check("lot traits: first look sends nothing", oss.traits_change(None, (1, 2)) is None)
    check("lot traits: same list sends nothing", oss.traits_change((1, 2), (1, 2)) is None)
    check("lot traits: a change sends the whole new list", oss.traits_change((1, 2), (1, 3)) == [1, 3])
    check("lot traits: all removed is still a change", oss.traits_change((1,), ()) == [])
    check("lot traits: any player's change reaches everyone", "lot_traits" in nw.PEER_RELAY_TYPES)
    check("lot traits: waits for the lot to load", "lot_traits" in nw.ZONE_EVENT_TYPES)


def milestone_tests():
    from multimod import sim_state_sync as ss
    check("milestones: the other player's new ones unlock here", ss.plan_milestones({"ms": [1]}, {"ms": [1, 2, 3]}) == [2, 3])
    check("milestones: never taken back", ss.plan_milestones({"ms": [1, 2]}, {"ms": [1]}) == [])
    check("milestones: old peer (no list) or no tracker -> nothing", ss.plan_milestones({"ms": [1]}, {}) == []
          and ss.plan_milestones({"ms": None}, {"ms": [5]}) == [])
    base = {"traits": [], "careers": []}
    check("milestones: part of the plan", ss.plan(dict(base, ms=[]), dict(base, ms=[7]))["milestones"] == [7])


def unlock_tests():
    from multimod import sim_state_sync as ss
    check("unlocks: a learned spell / recipe / named song is added here",
          ss.plan_unlocks({"unl": [[1, 5, ""]]}, {"unl": [[1, 5, ""], [2, 9, ""], [3, 4, "My Song"]]})
          == [(2, 9, ""), (3, 4, "My Song")])
    check("unlocks: never removed, old peer -> nothing",
          ss.plan_unlocks({"unl": [[1, 5, ""]]}, {"unl": []}) == [] and ss.plan_unlocks({"unl": []}, {}) == [])
    base = {"traits": [], "careers": []}
    check("unlocks: part of the plan", ss.plan(dict(base, unl=[]), dict(base, unl=[[1, 2, None]]))["unlocks"] == [(1, 2, "")])


def preg_tests():
    from multimod import sim_state_sync as ss
    P = [77, 1, 2, 0, 2, 4]
    check("pregnancy: owner pregnant, here not -> start the same one", ss.plan_preg({"preg": 0}, {"preg": P}) == ("start", P))
    check("pregnancy: same seed, progress moved -> progress", ss.plan_preg({"preg": P[:5] + [3]}, {"preg": P}) == ("progress", P))
    check("pregnancy: same -> nothing", ss.plan_preg({"preg": list(P)}, {"preg": P}) is None)
    check("pregnancy: owner's ended (birth / cancel) -> clear", ss.plan_preg({"preg": P}, {"preg": 0}) == "clear")
    check("pregnancy: old peer / no tracker -> leave it", ss.plan_preg({"preg": P}, {}) is None
          and ss.plan_preg({"preg": None}, {"preg": P}) is None)
    check("pregnancy: a different pregnancy (new seed) -> start over", ss.plan_preg({"preg": [5] + P[1:]}, {"preg": P})[0] == "start")


def life_tests():
    import types
    from multimod import session_tweaks as st
    from multimod import network as nw

    class SPS(object):
        ran = []

        def process_action_index(self, i):
            SPS.ran.append(i)

        @property
        def story_progression_enabled(self):
            return True

    class PT(object):
        born = []

        def __init__(self, npc):
            self._sim_info = types.SimpleNamespace(is_npc=npc)

        def _on_pregnancy_complete(self):
            PT.born.append(self._sim_info.is_npc)
    sp = types.ModuleType("story_progression.story_progression_service"); sp.StoryProgressionService = SPS
    pt = types.ModuleType("sims.pregnancy.pregnancy_tracker"); pt.PregnancyTracker = PT
    saved = {k: sys.modules.get(k) for k in (sp.__name__, pt.__name__)}
    sys.modules[sp.__name__], sys.modules[pt.__name__] = sp, pt
    try:
        st.install_world_life()
        old = (nw._is_host, nw._client_socket)
        nw._is_host, nw._client_socket = False, object()
        SPS().process_action_index(3)
        PT(True)._on_pregnancy_complete(); PT(False)._on_pregnancy_complete()
        check("world life: joiner in a session runs no story progression",
              SPS.ran == [] and SPS().story_progression_enabled is False)
        check("world life: joiner finishes no NPC pregnancy (own household's still yes)", PT.born == [False])
        nw._is_host, nw._client_socket = True, None
        SPS().process_action_index(4); PT(True)._on_pregnancy_complete()
        check("world life: host unchanged", SPS.ran == [4] and SPS().story_progression_enabled is True and PT.born == [False, True])
        nw._is_host, nw._client_socket = old
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def family_inv_tests():
    from multimod import family_inv as fi
    from multimod import network as nw
    check("family inventory: first look sends nothing", fi.diff(None, {1, 2}) == ([], []))
    check("family inventory: added + removed ids", fi.diff({1, 2}, {2, 3}) == ([3], [1]))
    check("family inventory: receiver copies only what it lacks, removes only what it has",
          fi.plan_apply({1, 2}, [2, 5], [1, 9]) == ([5], [1]))
    check("family inventory: any player's change reaches everyone, after the lot loads",
          "family_inv" in nw.PEER_RELAY_TYPES and "family_inv" in nw.ZONE_EVENT_TYPES)


def names_tests():
    import types
    from multimod import look_sync as ls
    si = types.SimpleNamespace(first_name="Bella", last_name="Goth", voice_pitch=0.0, voice_actor=1, voice_effect=0,
                               packed_pronouns="")
    n = ls.read_names(si)
    check("names: name + voice + pronouns read", n[:5] == ["Bella", "Goth", 0.0, 1, 0])
    check("names: a rename applies", ls.apply_names(si, ["Bea", "Goth", 0.5, 2, 0, "they"]) is True
          and (si.first_name, si.voice_pitch, si.voice_actor, si.packed_pronouns) == ("Bea", 0.5, 2, "they"))
    check("names: old peer (no names) -> nothing", ls.apply_names(si, None) is False and si.first_name == "Bea")
    check("names: part of the look fingerprint",
          ls.fingerprint({"names": ["A"]}) != ls.fingerprint({"names": ["B"]}))


def objname_tests():
    from multimod import buy_sync as bs
    a = (1.0, 0.0, 1.0, 0.0, 0, 5, 1.0, None, ("", ""))
    b = a[:8] + (("Mona", ""),)
    check("object name: a rename is a look change", bs._restyled(a, b) is True)
    check("object name: no name component (None) is not a change", bs._restyled(a[:8] + (None,), a) is False)
    ev = bs.diff({7: a}, {7: b})
    check("object name: diff sends it as a look", any(k == "look" for k, _, _ in ev))


def itemdata_tests():
    from multimod import inventory_sync as iv
    check("item data: first look sends none", iv.new_defs(None, {1: 2}) == [])
    check("item data: only kinds whose count went up", iv.new_defs({1: 2, 3: 1}, {1: 3, 3: 1, 5: 1}) == [1, 5])
    check("item data: fewer items need no data", iv.new_defs({1: 2}, {1: 1}) == [])


def objinv_tests():
    from multimod import obj_inv_sync as oi
    from multimod import network as nw
    check("object inventory: same as the host -> nothing", oi.joiner_up({1: 1}, {1: 1}, None, 10.0) == (False, None))
    check("object inventory: just differs -> wait", oi.joiner_up({1: 2}, {1: 1}, None, 10.0) == (False, 10.0))
    check("object inventory: host didn't match in 20 s -> send up", oi.joiner_up({1: 2}, {1: 1}, 10.0, 30.5) == (True, 10.0))
    check("object inventory: no host view yet -> nothing", oi.joiner_up({1: 2}, None, None, 10.0) == (False, None))
    check("object inventory: only the host sends contents", "obj_inv" in nw.HOST_ONLY_TYPES
          and "obj_inv_up" not in nw.PEER_RELAY_TYPES and "obj_inv" in nw.ZONE_EVENT_TYPES)


def sick_tests():
    from multimod import sim_state_sync as ss
    S = [9, False, [], [], [], []]
    check("sickness: owner sick, here well -> same illness", ss.plan_sick({"sick": 0}, {"sick": S}) == ("set", S))
    check("sickness: another illness -> set", ss.plan_sick({"sick": [8] + S[1:]}, {"sick": S})[0] == "set")
    D = [9, True, [4], [5], [], [6]]
    check("sickness: same illness, new findings -> diagnosis", ss.plan_sick({"sick": S}, {"sick": D}) == ("diag", D))
    check("sickness: cured on the owner's PC -> clear", ss.plan_sick({"sick": S}, {"sick": 0}) == "clear")
    check("sickness: same / old peer -> nothing", ss.plan_sick({"sick": list(D)}, {"sick": D}) is None
          and ss.plan_sick({"sick": S}, {}) is None)


def deathguard_tests():
    from multimod import birth_sync as bs
    check("death guard: alone -> deaths as normal", bs.may_die_here(False, False, False) is True)
    check("death guard: in a room, someone else's Sim -> not here (sim_died brings it)",
          bs.may_die_here(True, False, False) is False)
    check("death guard: own Sim, or applying the owner's sim_died -> yes",
          bs.may_die_here(True, True, False) is True and bs.may_die_here(True, False, True) is True)


def fire_tests():
    from multimod import fire_sync as fs
    from multimod import network as nw
    check("fire: alone / host spawn fires; a joiner only the host's", fs.may_spawn(False, False, False)
          and fs.may_spawn(True, True, False) and not fs.may_spawn(True, False, False) and fs.may_spawn(True, False, True))
    check("fire: list -> spawn the new, put out the gone", fs.plan_list([1, 2], {2: 9, 3: 8}) == ([1], [3]))
    check("fire: a joiner's request next to a burning fire is the same accident",
          fs.already_burning([1.0, 0, 1.0], [(1.5, 1.2)]) and not fs.already_burning([1.0, 0, 1.0], [(9.0, 9.0)]))
    check("fire: only the host sends fires; requests go to the host",
          {"fire_new", "fire_out", "fire_list"} <= nw.HOST_ONLY_TYPES and "fire_req" not in nw.PEER_RELAY_TYPES)


def twin_tests():
    from multimod import buy_sync as bs
    born = {1: (8493, 0.0, 0.0, 0.0, 100.0), 2: (8493, 5.0, 0.0, 5.0, 100.0), 3: (8493, 0.2, 0.0, 0.0, 0.0)}
    f = bs.fresh(born, 150.0, taken={2: 77})
    check("twins: only fresh, unlinked objects of ours can be a twin", sorted(f) == [1])
    check("twins: same kind within 1.5 m is the twin", bs.match_op_made(f, 8493, 1.0, 0.0, 0.5, max_dist=bs.TWIN_DIST) == 1)
    check("twins: another kind / too far is not",
          bs.match_op_made(f, 7444, 0.0, 0.0, 0.0, max_dist=bs.TWIN_DIST) is None
          and bs.match_op_made(f, 8493, 3.0, 0.0, 0.0, max_dist=bs.TWIN_DIST) is None)


def slot_tests():
    from multimod import buy_sync as bs
    base = (1.0, 0.0, 1.0, 0.0, 0, 5, 1.0, None, None)
    held = base + ((9, 1, True),)
    check("slots: an item in a Sim's hands never sends a move", bs._moved(held, (3.0,) + held[1:]) is False)
    slotted = base + ((7, 42, False),)
    check("slots: slotted item follows its parent (no move)", bs._moved(slotted, (3.0,) + slotted[1:]) is False)
    check("slots: a new slot is a move", bs._moved(slotted, base + ((7, 43, False),)) is True)
    check("slots: messages carry parent + slot, not for carried",
          bs._slot_fields(slotted) == {"parent": 7, "slot": 42} and bs._slot_fields(held) == {})
    check("slots: free-standing objects still move", bs._moved(base + (None,), (3.0,) + base[1:] + (None,)) is True)


def fold_tests():
    from multimod import network as nw
    st = {}
    check("fold: info lines always written", nw.fold_line("walk: sim 1 walking", 0, st) == "walk: sim 1 walking"
          and nw.fold_line("walk: sim 1 walking", 1, st) == "walk: sim 1 walking")
    e = "get_sim_by_id error: 'NoneType' object has no attribute 'sim_info_manager'"
    first = nw.fold_line(e, 100, st)
    skipped = [nw.fold_line(e, 100 + i, st) for i in range(1, 30)]
    check("fold: first error written, repeats inside 60s skipped", first == e and all(x is None for x in skipped))
    later = nw.fold_line(e, 170, st)
    check("fold: next copy after the window carries the count", later is not None and later.startswith(e) and "x29 more" in later)
    check("fold: count resets", nw.fold_line(e, 240, st) == e)
    check("fold: different errors are separate", nw.fold_line("x failed: 1", 241, st) == "x failed: 1"
          and nw.fold_line("x failed: 2", 241, st) == "x failed: 2")


def plainpop_tests():
    from multimod import dialog_router as dr
    UiDialogMessage = type("UiDialogMessage", (), {})
    ShowMapView = type("ShowMapView", (), {})
    ShowPlexView = type("ShowPlexView", (), {})
    check("popups: normal dialogs are forwarded", dr.plain_dialog(UiDialogMessage()) is True)
    check("popups: travel map / plex view are not (own game shows them)",
          dr.plain_dialog(ShowMapView()) is False and dr.plain_dialog(ShowPlexView()) is False)


def refusal_tests():
    from multimod import interaction_sync as isy

    class TR:
        def __init__(self, ok, why):
            self.ok, self.why = ok, why

        def __bool__(self):
            return self.ok

        def __str__(self):
            return self.why

    class ER(TR):
        def __init__(self, test_result, execute_result=None):
            TR.__init__(self, bool(test_result) and bool(execute_result), "EnqueueResult")
            self.test_result, self.execute_result = test_result, execute_result
    aff = type("generic_consume_food", (), {})
    seen = {}
    bad = ER(TR(False, "Object failed state check:\n  plate.Consumable != Consumable_Empty"))
    n1 = isy.refusal_note(aff, bad, seen)
    check("refusal: the game's reason is logged, one line", n1 == " (Object failed state check: plate.Consumable != Consumable_Empty)")
    check("refusal: every one has its reason, short from the 4th on", isy.refusal_note(aff, bad, seen) == n1
          and isy.refusal_note(aff, bad, seen) == n1 and 10 < len(isy.refusal_note(aff, bad, seen)) <= 63)
    check("refusal: test passed, run refused -> the run's reason",
          isy.refusal_note(type("x", (), {}), ER(TR(True, "ok"), TR(False, "Interaction finished during append")), {})
          == " (Interaction finished during append)")
    S = isy.state_refusal
    check("state refusal: only the game's object state checks", S(bad) and not S(ER(TR(True, "a"), TR(False, "Interaction finished during append")))
          and not S(ER(TR(False, "Cannot GoHere! Unroutable area"))) and not S(None) and not S(ER(TR(True, "a"), TR(True, "b"))))
    check("refusal: success / None -> nothing", isy.refusal_note(aff, ER(TR(True, "a"), TR(True, "b")), {}) == ""
          and isy.refusal_note(aff, None, {}) == "")


def cont_tests():
    from multimod import interaction_sync as isy
    SI = lambda gid, iid: type("SI", (), {"group_id": gid, "id": iid})()
    check("cont: the game's next step (group is another action) is marked", isy.is_continuation(SI(50, 51)))
    check("cont: an action that starts its own group is not", not isy.is_continuation(SI(47, 47)))
    check("cont: no ids / odd values -> not", not isy.is_continuation(object()) and not isy.is_continuation(SI("x", 1)))
    A = type("eat", (), {"guid64": 7})
    B = type("read", (), {"guid64": 8})
    plate = type("O", (), {"id": 5})()
    plate2 = type("O", (), {"id": 5})()
    other = type("O", (), {"id": 6})()
    sa = isy.same_action
    check("dup: same action + same target -> already doing it", sa(A, plate, False, A, plate))
    check("dup: same guid, the copy found again (same id) -> already", sa(type("eat2", (), {"guid64": 7}), plate2, False, A, plate))
    check("dup: other target / other action / finishing -> push", not sa(A, other, False, A, plate)
          and not sa(B, plate, False, A, plate) and not sa(A, plate, True, A, plate))
    check("dup: no target asked -> any target counts", sa(A, other, False, A, None))

    class Sim:
        def __init__(self, sis, q):
            self.si_state, self.queue = sis, q
    run = type("R", (), {"affordance": A, "target": plate, "is_finishing": False})()
    check("dup: found in the queue too", isy.already_doing(Sim([], [run]), A, plate)
          and isy.already_doing(Sim([run], []), A, plate) and not isy.already_doing(Sim([], []), A, plate))
    check("dup: a broken Sim never blocks", not isy.already_doing(object(), A, plate))


def hint_tests():
    import socket as _s
    from multimod import network as net
    e = OSError(10060, "Se produjo un error durante el intento de conexión")
    e.winerror = 10060
    h = net.connect_hint(e, "85.1.2.3")   # .87: 26.x is Radmin VPN now (vpn_kind) - a public address
    check("join hint: no answer -> room code / firewall, in plain words", "room code" in h and "Firewall" in h and "85.1.2.3" in h)
    check("join hint: socket timeout counts too", "didn't answer" in net.connect_hint(_s.timeout("timed out"), "h"))
    r = OSError(10061, "refused"); r.winerror = 10061
    check("join hint: refused -> nothing hosting there yet", "nothing is hosting" in net.connect_hint(r, "h"))
    check("join hint: bad address", "check the address" in net.connect_hint(_s.gaierror(11001, "getaddrinfo failed"), "nope"))
    check("join hint: home-network address explained",
          "home-network address" in net.connect_hint(_s.timeout("timed out"), "192.168.1.158"))
    check("join hint: public address keeps the generic text",
          "didn't answer" in net.connect_hint(_s.timeout("timed out"), "85.1.2.3"))
    _to = OSError(10060, "timed out"); _to.winerror = 10060
    _rf = OSError(10061, "refused"); _rf.winerror = 10061
    check("stop dialling: never-reached host stops after the limit",
          net.should_stop_dialling(_to, False, net.UNREACHED_MAX_TRIES))
    check("stop dialling: keeps trying below the limit",
          not net.should_stop_dialling(_to, False, net.UNREACHED_MAX_TRIES - 1))
    check("stop dialling: a host we played with keeps the full retry loop",
          not net.should_stop_dialling(_to, True, 99))
    check("stop dialling: refused (not hosting yet) keeps trying",
          not net.should_stop_dialling(_rf, False, 99))
    check("stop dialling: bad name stops",
          net.should_stop_dialling(_s.gaierror(11001, "getaddrinfo failed"), False, net.UNREACHED_MAX_TRIES))
    check("stop dialling: relay refusal never stops it",
          not net.should_stop_dialling(ValueError("ERR AUTH"), False, 99))
    check("room not open: checks every ~5 s", net.reconnect_plan(12.0, "ERR NO_ROOM")[0] == 5.0)
    check("room not open: waits ~10 min", net.reconnect_plan(1.5, "ERR NO_ROOM")[1] * 5 >= 590)
    check("other failures keep the 20-try backoff", net.reconnect_plan(1.5, "")[1] == 20 and net.reconnect_plan(1.5, "")[0] == 3.0)
    check("backoff still caps at 60 s", net.reconnect_plan(48.0, "ERR AUTH")[0] == 60.0)
    check("room not open notice says it keeps trying", "keeps checking" in net.RELAY_ERRORS["ERR NO_ROOM"])
    from multimod import buy_sync as _bs
    check("same id: sender id used when free", _bs.pick_obj_id(123456789, lambda i: False) == 123456789)
    check("same id: taken here -> game picks", _bs.pick_obj_id(123456789, lambda i: True) == 0)
    check("same id: bad ids -> game picks", _bs.pick_obj_id(0, lambda i: False) == 0 and _bs.pick_obj_id(-5, lambda i: False) == 0
          and _bs.pick_obj_id(1 << 64, lambda i: False) == 0 and _bs.pick_obj_id("x", lambda i: False) == 0)
    def _boom(i):
        raise RuntimeError("no zone")
    check("same id: lookup error -> game picks", _bs.pick_obj_id(42, _boom) == 0)
    check("join hint: anything else keeps the error", net.connect_hint(ValueError("ERR X"), "h") == "Connection failed: ERR X")


def relstuck_tests():
    from multimod import relationship_sync as rs
    st = {(1, 2, "24099"): (10.0, 1000.0)}
    check("rel stuck: the same value the game didn't keep is held 10 min", rs.held_stuck(st, (1, 2, "24099"), 10.0, 1500.0))
    check("rel stuck: after 10 min tried again", not rs.held_stuck(st, (1, 2, "24099"), 10.0, 1000.0 + 601))
    check("rel stuck: a new value from the host goes in", not rs.held_stuck(st, (1, 2, "24099"), 12.0, 1500.0))
    check("rel stuck: other pairs / tracks untouched", not rs.held_stuck(st, (2, 1, "24099"), 10.0, 1500.0)
          and not rs.held_stuck(st, (1, 2, "16650"), 10.0, 1500.0))


def floor_tests():
    from multimod import walk
    RS = type("RS", (), {})
    up = RS(); up.secondary_id = 1; up.type = 1
    check("floor: surface key is [level, type]", walk.surface_key(up) == [1, 1])
    check("floor: no surface -> None", walk.surface_key(None) is None)
    check("floor: same level + type = same surface", walk.same_surface([0, 1], [0, 1]))
    check("floor: upstairs is another surface", not walk.same_surface([0, 1], [1, 1]))
    check("floor: pool (type 2) on level 0 is another surface", not walk.same_surface([0, 1], [0, 2]))
    check("floor: nothing reported (old build) -> keep the copy's floor", walk.same_surface([0, 1], None)
          and walk.same_surface([0, 1], []) and walk.same_surface([0, 1], ["x", 1]))
    check("floor: surface_from_key keeps the current one when it's the same", walk.surface_from_key([1, 1], up) is up)
    check("floor: no game (can't make one) -> current", walk.surface_from_key([2, 1], up) is up)


def npcretry_tests():
    from multimod import npc_sync as ns
    check("npc load failed: asked again for the first 3 failures", all(ns.ask_again(n) for n in (1, 2, 3)))
    check("npc load failed: not after that (no request loop)", not ns.ask_again(4) and not ns.ask_again(0))


def clocktell_tests():
    from multimod import clock_sync as cs
    check("clock: speed buttons/keys count as the player's", cs.player_pressed((2, "From Command"), {"immediate": True})
          and cs.player_pressed((), {"source": 2, "reason": "x", "immediate": True}))
    check("clock: the game's own speed changes don't", not cs.player_pressed((), {"reason": "Exited SS3 interaction"})
          and not cs.player_pressed((), {}))
    told = [0.0]
    check("clock: told once, not again within 30 s, again after",
          cs.tell_now(True, 100.0, told) and not cs.tell_now(True, 120.0, told) and cs.tell_now(True, 131.0, told))
    check("clock: never told for the game's own change", not cs.tell_now(False, 1000.0, [0.0]))


def owner_tests():
    from multimod import dialog_router as dr
    NS = type("NS", (), {})

    def mk(**kw):
        o = NS()
        for k, v in kw.items():
            setattr(o, k, v)
        return o

    def dlg(owner):
        return mk(owner=owner)

    Dragging = type("LiveDragState", (), {"name": "LIVE_DRAGGING"})
    NotDragging = type("LiveDragState", (), {"name": "NOT_LIVE_DRAGGING"})
    sim = mk(sim_id=111, id=999, is_sim=True)
    check("owner: a Sim's pop-up is about that Sim", dr.owner_sim_id(dlg(sim)) == 111)
    check("owner: no owner = world pop-up", dr.owner_sim_id(dlg(None)) is None)
    dragged = mk(id=500, live_drag_component=mk(live_drag_state=Dragging()))
    check("owner: an item being dragged (Sell this?) stays with this player", dr.owner_sim_id(dlg(dragged)) is None)
    idle = mk(id=501, live_drag_component=mk(live_drag_state=NotDragging()), inventoryitem_component=None)
    check("owner: other objects still go by their id (host)", dr.owner_sim_id(dlg(idle)) == 501)
    inv = mk(owner=sim)
    held = mk(id=502, live_drag_component=None, inventoryitem_component=mk(get_inventory=lambda: inv))
    check("owner: an item in a Sim's inventory is that Sim's", dr.owner_sim_id(dlg(held)) == 111)
    lotinv = mk(owner=mk(id=7, is_sim=False))
    fridge_item = mk(id=503, inventoryitem_component=mk(get_inventory=lambda: lotinv))
    check("owner: an item in a fridge goes by its own id", dr.owner_sim_id(dlg(fridge_item)) == 503)
    bad = mk(id=504, live_drag_component=mk(), inventoryitem_component=mk(get_inventory=lambda: 1 / 0))
    check("owner: broken components don't throw", dr.owner_sim_id(dlg(bad)) == 504)


def work_tests():
    from multimod import sim_state_sync as ss
    tr = {}
    k = (1, "back", 7)
    got = [ss.work_retry(tr, k, 100 + i * 4) for i in range(10)]
    check("work: a go/back that doesn't take is tried 3 times, then left", got == [True] * 3 + [False] * 7)
    check("work: tried again after the pause", ss.work_retry(tr, k, 100 + 601) is True)
    check("work: other Sims/careers separate", ss.work_retry(tr, (2, "back", 7), 110) is True
          and ss.work_retry(tr, (1, "go", 7), 110) is True)


def picks_tests():
    from multimod import dialog_router as dr, network as nw
    sent = []
    old = dr._route
    dr._route = lambda m: sent.append(m)
    try:
        dr._shown_remote.clear(); dr._linked.clear()
        dr._shown_remote[900] = (2, 55)
        check("picks: a forwarded pop-up's pick goes to its owner, not used here",
              dr.send_extra("dialog_pick_result", "900", {"picked_results": ("11", 12)}) is True
              and sent[-1] == {"type": "dialog_extra", "to": 2, "dialog_id": 55, "call": "dialog_pick_result",
                               "kw": {"picked_results": ["11", 12]}})
        n = len(sent)
        check("picks: our own pop-up's pick stays here", dr.send_extra("dialog_text_input", 5, {"text_input_name": "a"}) is False
              and len(sent) == n)
        dr._linked[6] = [(3, 66)]
        check("picks: linked copies get it too, and it's used here",
              dr.send_extra("dialog_text_input", 6, {"text_input_value": "Bob"}) is False and sent[-1]["to"] == 3
              and sent[-1]["dialog_id"] == 66)
        dr._applying_extra = True
        n = len(sent)
        check("picks: a pick from another player is never sent on", dr.send_extra("dialog_pick_result", 900, {}) is False
              and len(sent) == n)
        dr._applying_extra = False
        check("picks: JSON-safe values", dr._plain((1, "a", None, [2.5])) == [1, "a", None, [2.5]])
        check("picks: routed through the host", "dialog_extra" in open(nw.__file__, encoding="utf-8").read())
    finally:
        dr._route = old
        dr._shown_remote.clear(); dr._linked.clear()


def syncstart_tests():
    from multimod import sync as sy
    check("syncstart: host with a joiner starts sync", sy.should_run(True, 1, False, False) is True)
    check("syncstart: host alone waits", sy.should_run(True, 0, False, False) is False)
    check("syncstart: connected joiner starts sync", sy.should_run(False, 0, True, False) is True)
    check("syncstart: not connected / already running: nothing", sy.should_run(False, 0, False, False) is False
          and sy.should_run(True, 2, False, True) is False)


def main():
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    buy_tests()
    clock_tests()
    fav_tests()
    dust_tests()
    club_tests()
    mirror_tests()
    getaway_tests()
    dig_tests()
    cheat_tests()
    career_tests()
    birth_tests()
    traits_tests()
    milestone_tests()
    unlock_tests()
    preg_tests()
    life_tests()
    family_inv_tests()
    names_tests()
    objname_tests()
    itemdata_tests()
    objinv_tests()
    sick_tests()
    deathguard_tests()
    fire_tests()
    twin_tests()
    slot_tests()
    fold_tests()
    plainpop_tests()
    owner_tests()
    clocktell_tests()
    cont_tests()
    hint_tests()
    relstuck_tests()
    floor_tests()
    npcretry_tests()
    refusal_tests()
    work_tests()
    picks_tests()
    syncstart_tests()
    print("\n{}/{} passed".format(sum(res), len(res)))
    return 0 if all(res) else 1


if __name__ == "__main__":
    sys.exit(main())
