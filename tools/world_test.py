# -*- coding: utf-8 -*-
"""world_sync tests: calendar mirroring, action plans, businesses, social events, Sim stats.
Part A: logic + the game hooks (stand-in game classes). Part B: real relay, 3 processes.
Run:  python tools/world_test.py"""
import json
import os
import subprocess
import sys
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

RELAY_PORT, STATUS_PORT = 19056, 19057
ROOM = "WORLD1"
res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


def stub_game():
    """Stand-ins for the game classes world_sync patches."""
    calls = {"score": 0, "create": [], "destroy": [], "open": [], "markup": [], "vote": []}

    class DramaScheduleService:
        def score_and_schedule_nodes_gen(self, *a, **k):
            calls["score"] += 1
            yield "scheduled"

    class SituationManager:
        def create_situation(self, st, guest_list=None, user_facing=True, creation_source=None, **k):
            calls["create"].append((st.guid64, creation_source))
            return 500 + len(calls["create"])

        def destroy_situation_by_id(self, sid):
            calls["destroy"].append(sid)

    class BusinessManager:
        def set_open(self, is_open, is_npc_business=False):
            calls["open"].append(is_open)

        def set_markup_multiplier(self, m):
            calls["markup"].append(m)

    class BaseCivicPolicyProvider:
        def vote_by_instance(self, inst, count=1, user_directed=False, lobby_interaction=False):
            calls["vote"].append((inst.guid64, count))
            return True

    for name, cls in (("drama_scheduler.drama_scheduler", DramaScheduleService),
                      ("situations.situation_manager", SituationManager),
                      ("business.business_manager", BusinessManager),
                      ("civic_policies.base_civic_policy_provider", BaseCivicPolicyProvider)):
        pkg = name.split(".")[0]
        sys.modules.setdefault(pkg, types.ModuleType(pkg))
        mod = types.ModuleType(name)
        setattr(mod, cls.__name__, cls)
        sys.modules[name] = mod
    sys.modules["situations.situation_guest_list"] = types.SimpleNamespace(
        SituationGuestList=lambda invite_only=False, host_sim_id=0: types.SimpleNamespace(host_sim_id=host_sim_id))
    return calls, DramaScheduleService, SituationManager, BusinessManager, BaseCivicPolicyProvider


def part_a():
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    calls, DSS, SM, BM, CP = stub_game()
    from multimod import network, world_sync as w, sim_state_sync as ss, sync
    w._installed = False
    check("hooks install on the game classes", w.install())
    sent = []
    network._log = lambda m: None
    network._notify = lambda m: None
    network._send_json = lambda sock, m, **k: sent.append(m)
    network._broadcast = lambda m, **k: sent.append(m)
    network._load_launcher_config = lambda: {}

    # pure planning
    host = [{"uid": 1, "guid": 10, "time": 100}, {"uid": 2, "guid": 11, "time": 200}]
    to_s, to_c = w.plan_drama(host, local_uids={1, 77}, node_map={9: 77})
    check("calendar: copy what the host scheduled", [n["uid"] for n in to_s] == [2])
    check("calendar: drop what the host cancelled", to_c == [77])
    d = w.plan_civic({"5": {"enacted": [1, 2], "ballot": [3]}}, {"5": {"enacted": [2, 4], "ballot": []}})
    check("action plans: enact / repeal / ballot to match host", d == {"5": {"enact": [1], "repeal": [4], "ballot": [3]}})

    # joiner doesn't roll its own calendar
    network._is_host, network._client_socket = False, object()
    out = list(DSS().score_and_schedule_nodes_gen())
    check("calendar: joiner in a session doesn't schedule its own events", out == [] and calls["score"] == 0)
    network._is_host, network._clients = True, {1: (None, None)}
    out = list(DSS().score_and_schedule_nodes_gen())
    check("calendar: host schedules as normal", out == ["scheduled"] and calls["score"] == 1)

    # social events
    sync._get_my_sim_id = lambda: 42
    sent.clear()
    sid = SM().create_situation(types.SimpleNamespace(guid64=900), guest_list=types.SimpleNamespace(host_sim_id=42))
    check("events: starting a party tells everyone", sent and sent[-1]["type"] == "event_start" and sent[-1]["guid"] == 900)
    sent.clear()
    SM().create_situation(types.SimpleNamespace(guid64=901), guest_list=types.SimpleNamespace(host_sim_id=7))
    check("events: an NPC's event isn't broadcast", not sent)
    SM().destroy_situation_by_id(sid)
    check("events: ending it ends it everywhere", sent and sent[-1] == {"type": "event_end", "origin": 0, "id": sid})
    sys.modules["services"].get_zone_situation_manager = lambda: SM()
    w._manager = lambda kind: types.SimpleNamespace(get=lambda g: types.SimpleNamespace(guid64=g))
    sent.clear()
    w.on_event_start({"origin": 2, "id": 33, "guid": 900, "host_sim": 99, "by": "Sam"})
    check("events: mirrored event created, not re-broadcast", calls["create"][-1] == (900, w.S4OM_SOURCE) and not sent)
    w.on_event_end({"origin": 2, "id": 33})
    check("events: mirrored event ended", calls["destroy"][-1] == w._events_in.get((2, 33), calls["destroy"][-1]))

    # 12-24 zippy + derek: the household's own holiday tracker is not a party
    def typ(g, opt):
        return types.SimpleNamespace(guid64=g, situation_serialization_option=types.SimpleNamespace(name=opt))
    sent.clear()
    n = len(calls["create"])
    hid = SM().create_situation(typ(950, "HOLIDAY"), guest_list=types.SimpleNamespace(host_sim_id=42))
    SM().destroy_situation_by_id(hid)
    check("events: our own holiday still starts here, isn't sent", len(calls["create"]) == n + 1 and not sent)
    SM().create_situation(typ(951, "LOT"), guest_list=types.SimpleNamespace(host_sim_id=42))
    check("events: a party with a lot type is still sent", [m["guid"] for m in sent] == [951])
    told, n = [], len(calls["create"])
    network._notify = told.append
    w._manager = lambda kind: types.SimpleNamespace(get=lambda g: typ(g, "HOLIDAY"))
    w.on_event_start({"origin": 2, "id": 34, "guid": 950, "host_sim": 99, "by": "Sam"})
    check("events: an older partner's holiday is ignored, no message", len(calls["create"]) == n and not told
          and (2, 34) not in w._events_in)
    network._notify = lambda m: None

    # joiner business / votes go to the host
    network._is_host, network._clients = False, {}
    sent.clear()
    BM().set_open(True)
    BM().set_markup_multiplier(1.5)
    check("business: joiner's open/price change sent to host", [m.get("what") for m in sent] == ["business", "business"]
          and sent[0]["open"] is True and sent[1]["markup"] == 1.5)
    sys.modules["services"].street_service = lambda: types.SimpleNamespace(get_street=lambda p: types.SimpleNamespace(guid64=5))
    sent.clear()
    CP().vote_by_instance(types.SimpleNamespace(guid64=8), 1, True)
    check("action plans: joiner's vote sent to host", sent and sent[-1]["what"] == "vote" and sent[-1]["policy"] == 8)
    sent.clear()
    CP().vote_by_instance(types.SimpleNamespace(guid64=8), 1, False)
    check("action plans: automatic (non-player) votes not forwarded", not sent)

    # calendar apply on a joiner
    sched, cancelled = [], []

    class DS:
        def scheduled_nodes_gen(self):
            return iter([types.SimpleNamespace(uid=77)])

        def schedule_node(self, node_type, resolver, specific_time=None):
            sched.append((node_type.guid64, int(specific_time)))
            return 1000 + len(sched)

        def cancel_scheduled_node(self, uid):
            cancelled.append(uid)
    sys.modules["services"].drama_scheduler_service = lambda: DS()
    sys.modules["services"].sim_info_manager = lambda: types.SimpleNamespace(get=lambda i: types.SimpleNamespace(sim_id=i))
    sys.modules["services"].time_service = lambda: types.SimpleNamespace(sim_now=150)
    sys.modules["services"].active_household = lambda: None
    sys.modules["date_and_time"] = types.SimpleNamespace(DateAndTime=int)
    sys.modules["event_testing"] = types.ModuleType("event_testing")
    sys.modules["event_testing.resolver"] = types.SimpleNamespace(SingleSimResolver=lambda si: si)
    w._node_map.clear()
    w._node_map[9] = 77
    w._apply_drama([{"uid": 2, "guid": 11, "time": 200, "receiver": 5, "sender": 0},
                    {"uid": 3, "guid": 12, "time": 100, "receiver": 5, "sender": 0}])
    check("calendar: future host event copied at the same time", sched == [(11, 200)])
    check("calendar: past event skipped, cancelled one removed", cancelled == [77] and w._node_map == {2: 1001})

    # sim stats
    p = ss.plan({"traits": [], "careers": [], "sat": 0, "stats": {"1": 10, "2": 5}},
                {"traits": [], "careers": [], "sat": 0, "stats": {"1": 10, "2": 9, "3": 4}})
    check("stats: followers/ranks/points differences only", p["stats"] == {"2": 9, "3": 4})

    # 12-14 dihandbawls: between lots the game's business_service() raises (no service manager) - no error, no business
    def _no_zone():
        raise AttributeError("'NoneType' object has no attribute 'business_service'")
    real_bs = getattr(sys.modules["services"], "business_service", None)
    sys.modules["services"].business_service = _no_zone
    logged = []
    real_log, network._log = network._log, logged.append
    real_host, network._is_host = network._is_host, True
    check("business: between lots -> no business, no error", w.read_business() is None and w._business_manager() is None)
    w.on_request(1, {"what": "business", "open": True})
    check("business: a joiner's request between lots is not an error", not any("request failed" in m for m in logged))
    network._log, network._is_host = real_log, real_host
    if real_bs is not None:
        sys.modules["services"].business_service = real_bs


def run_peer(role):
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    stub_game()
    from multimod import network, lobby, world_sync as w
    log, got = [], {"world": 0, "req": [], "ev": []}
    network._log = lambda m: log.append(str(m))
    network._notify = lambda m: None
    network._ensure_alarm = lambda: None
    network._load_launcher_config = lambda: {"name": role, "password": "", "relay": "127.0.0.1:%d" % RELAY_PORT}
    lobby.is_travel_active = lambda: False
    w.apply_world = lambda d: got.__setitem__("world", got["world"] + 1)
    w.on_request = lambda pid, d: got["req"].append(d["what"])
    w.on_event_start = lambda d: got["ev"].append(d["guid"])
    w.read_drama = lambda: [{"uid": 1, "guid": 2, "time": 3, "receiver": 0, "sender": 0}]
    w.read_civic = lambda: {}
    w.read_business = lambda: None
    w.SEND_EVERY = 1.0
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
    start, done = time.time(), False
    while time.time() < start + 12:
        network._process_incoming()
        network._desync_tick()
        if role == "p1" and not done and time.time() - start > 5:
            done = True
            network._send_json(network._client_socket, {"type": "world_req", "what": "vote", "street": 1, "policy": 2})
            network._send_json(network._client_socket, {"type": "event_start", "origin": network._my_player_id,
                                                        "id": 1, "guid": 777, "host_sim": 101})
        time.sleep(0.03)
    print("RESULT " + json.dumps({"role": role, "got": got}))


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
            txt = p.communicate(timeout=60)[0].decode("utf-8", "replace")
            line = [l for l in txt.splitlines() if l.startswith("RESULT ")]
            out[r] = json.loads(line[-1][7:])["got"] if line else {"error": txt[-1200:]}
    finally:
        relay.kill()
    for r, g in out.items():
        if "error" in g:
            print(g["error"])
    h, p1, p2 = out["host"], out["p1"], out["p2"]
    check("net: host's world state reaches joiners", p1.get("world", 0) >= 5 and p2.get("world", 0) >= 5)
    check("net: joiner's vote reaches only the host", h.get("req") == ["vote"] and not p2.get("req"))
    check("net: p1's party reaches host and p2", h.get("ev") == [777] and p2.get("ev") == [777])


if __name__ == "__main__":
    if len(sys.argv) > 1:
        run_peer(sys.argv[1])
        sys.exit(0)
    part_a()
    part_b()
    print("WORLD {} ({}/{})".format("PASS" if all(res) else "FAIL", sum(res), len(res)))
    sys.exit(0 if all(res) else 1)
