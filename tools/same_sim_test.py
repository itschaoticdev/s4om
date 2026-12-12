# -*- coding: utf-8 -*-
"""Desync fixes 2026-11-27 (from players' logs, tickets #4 + #5 and a #general report):
  1. a joiner who loads the host's save sits on the host's Sim -> host keeps its Sim, joiner moves
  2. frames sent before the session key exists are held and sent signed (were dropped)
  3. private rooms: the joiner's key uses the password it sent (never matched before)
"""
import os
import socket
import sys
import time
from struct import unpack

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402
t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import network, dialog_router, interaction_sync, desync_repair  # noqa: E402

log = []
network._log = lambda m: log.append(str(m))
network._notify = lambda m: log.append("NOTIFY " + str(m))
res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


HOST_SIM, JOINER_SIM, FREE_SIM = 111, 222, 333

print("-- host keeps its own Sim")
dialog_router._owners.clear()
dialog_router.note_owner(HOST_SIM, 1, host_sim=HOST_SIM)
check("joiner's sim_pos for the host's Sim doesn't hand it over", HOST_SIM not in dialog_router._owners)
dialog_router.note_owner(JOINER_SIM, 1, host_sim=HOST_SIM)
check("joiner's own Sim is still noted", dialog_router._owners.get(JOINER_SIM) == 1)
check("host reports its selected Sim even if a joiner claimed it",
      interaction_sync.owns(HOST_SIM, True, {HOST_SIM: 1}, HOST_SIM))
check("host still leaves a joiner's Sim alone", not interaction_sync.owns(JOINER_SIM, True, {JOINER_SIM: 1}, HOST_SIM))
check("joiner reports only its own Sim", interaction_sync.owns(JOINER_SIM, False, {}, JOINER_SIM)
      and not interaction_sync.owns(HOST_SIM, False, {}, JOINER_SIM))
dialog_router._owners.clear()

print("-- joiner moves off a Sim someone else is playing")
P = desync_repair.pick_free_sim
check("free Sim picked", P(["111", "222", "333"], {"111", "222"}) == "333")
check("none free -> None", P(["111", "222"], {"111", "222"}) is None)
check("control rules respected", P(["111", "222", "333"], {"111"}, allowed=[333]) == "333"
      and P(["111", "222"], {"111"}, allowed=[111]) is None)

desync_repair.reset()
switched = []
sw = lambda sid: switched.append(sid) or True  # noqa: E731
hh = [str(HOST_SIM), str(FREE_SIM)]
data = {"me": str(HOST_SIM), "taken": {}}
r1 = desync_repair.same_sim(data, str(HOST_SIM), household=hh, switch=sw, allowed=None)
check("one check alone doesn't switch (host may be mid-switch)", r1 is None and not switched)
r2 = desync_repair.same_sim(data, str(HOST_SIM), household=hh, switch=sw, allowed=None)
check("second check in a row switches to the free Sim", r2 == str(FREE_SIM) and switched == [str(FREE_SIM)])
check("player is told why", any("switched you" in l for l in log))
switched.clear()
check("different Sims -> nothing", desync_repair.same_sim(data, str(FREE_SIM), household=hh, switch=sw, allowed=None) is None
      and desync_repair.same_sim(data, str(FREE_SIM), household=hh, switch=sw, allowed=None) is None and not switched)
d2 = {"me": str(HOST_SIM), "taken": {str(JOINER_SIM): 1}}
for _ in range(3):
    r = desync_repair.same_sim(d2, str(JOINER_SIM), household=hh + [str(JOINER_SIM)], switch=sw, allowed=None, my_pid=1)
check("host lists my own Sim as mine -> I stay on it", r is None and not switched)
for _ in range(2):
    r = desync_repair.same_sim(d2, str(JOINER_SIM), household=hh + [str(JOINER_SIM)], switch=sw, allowed=None, my_pid=2)
check("another joiner already on that Sim -> I move to a free one", r == str(FREE_SIM))
switched.clear()
log.clear()
desync_repair.same_sim(data, str(HOST_SIM), household=[str(HOST_SIM)], switch=sw, allowed=None)
r = desync_repair.same_sim(data, str(HOST_SIM), household=[str(HOST_SIM)], switch=sw, allowed=None)
check("no free Sim -> no switch, one clear warning", r == "" and not switched and sum("same Sim" in l for l in log if l.startswith("NOTIFY")) == 1)
desync_repair.same_sim(data, str(HOST_SIM), household=[str(HOST_SIM)], switch=sw, allowed=None)
desync_repair.same_sim(data, str(HOST_SIM), household=[str(HOST_SIM)], switch=sw, allowed=None)
check("warning isn't repeated every check", sum("same Sim" in l for l in log if l.startswith("NOTIFY")) == 1)
check("old host (no 'me' in state_check) -> nothing", desync_repair.same_sim({}, str(HOST_SIM), household=hh, switch=sw, allowed=None) is None)

print("-- the game refuses some Sims (pets, babies): try the next one")
S = desync_repair.skewer_order
check("people first, then pets; unselectable left out",
      S([("dog", True, False), ("baby", False, True), ("mum", True, True), ("cat", False, False)]) == ["mum", "dog"])
desync_repair.reset()
tried = []
picky = lambda sid: tried.append(sid) or sid == "333"  # noqa: E731
desync_repair.same_sim(data, str(HOST_SIM), household=[str(HOST_SIM), "222", "333"], switch=picky, allowed=None)
r = desync_repair.same_sim(data, str(HOST_SIM), household=[str(HOST_SIM), "222", "333"], switch=picky, allowed=None)
check("first refused -> next one tried and used", r == "333" and tried == ["222", "333"])
desync_repair.reset()
log.clear()
never = lambda sid: False  # noqa: E731
for _ in range(4):
    r = desync_repair.same_sim(data, str(HOST_SIM), household=[str(HOST_SIM), "222"], switch=never, allowed=None)
check("all refused -> one clear warning, not repeated", r == ""
      and sum("same Sim" in l for l in log if l.startswith("NOTIFY")) == 1)

desync_repair.reset()
switched.clear()
loc = {"zone": 1, "speed": 1, "funds": 100, "sims": {}, "objs": [1], "me": str(HOST_SIM),
       "household": hh, "switch": sw}
sc = {"type": "state_check", "zone": 1, "speed": 1, "funds": 100, "sims": {}, "objs": [1], "me": str(HOST_SIM), "taken": {}}
desync_repair.on_state_check(sc, local=dict(loc))
f = desync_repair.on_state_check(sc, local=dict(loc))
check("state_check path runs it", "same_sim" in f and switched == [str(FREE_SIM)])

print("-- frames before the session key are held, then sent signed")


def frames(sock, wait=1.0):
    sock.settimeout(wait)
    buf = b""
    end = time.time() + wait
    while time.time() < end:
        try:
            d = sock.recv(65536)
        except socket.timeout:
            break
        if not d:
            break
        buf += d
    out = []
    while len(buf) >= 44:
        n, _crc = unpack('>QI', buf[:12])
        out.append((buf[12:44], buf[44:44 + n]))
        buf = buf[44 + n:]
    return out


a, b = socket.socketpair()
network._is_host = True
with network._clients_lock:
    network._clients[7] = (a, ("x", 0))
    network._sock_pid_index[id(a)] = 7
network._hmac_keys.pop(7, None)
network._send_json(a, {"type": "welcome", "player_id": 7})
network._send_json(a, {"type": "lobby", "members": []})
got = frames(b, 0.6)
check("welcome goes out before the key, lobby is held", len(got) == 1 and network._safe_loads(got[0][1]).get("type") == "welcome")
network._hmac_keys[7] = network._derive_hmac_key("", b"c" * 16, b"h" * 16)
network._flush_held(a)
got = frames(b, 0.6)
ok = len(got) == 1 and network._verify_frame(got[0][1], got[0][0], network._hmac_keys[7])
check("held lobby frame sent after the key, signed with it", ok and network._safe_loads(got[0][1]).get("type") == "lobby")
network._send_json(a, {"type": "clock", "speed": 1})
got = frames(b, 0.6)
check("later frames go straight out", len(got) == 1 and network._verify_frame(got[0][1], got[0][0], network._hmac_keys[7]))
network._hmac_keys.pop(7, None)
network._send_json(a, {"type": "clock", "speed": 2})
check("handshake done without a key (old peer) -> never held forever", len(frames(b, 0.6)) == 1)
with network._clients_lock:
    network._clients.pop(7, None)
    network._sock_pid_index.pop(id(a), None)
network._drop_held(a)
a.close()
b.close()

print("-- private rooms: joiner key uses the password it sent")
network._session_password = "pw42"
check("host says a password is mixed in -> joiner uses it", network.client_key_password({"pw": True}) == "pw42")
check("public room / older host -> ''", network.client_key_password({"pw": False}) == "" and network.client_key_password({}) == "")

print("-- autonomy comes back where the Sim is ours again")
from multimod import sync, walk  # noqa: E402
A = sync.autonomy_to_restore
check("session over -> everyone back", A({1, 2}, None, False, False, {}) == [1, 2])
check("joiner: the Sim I now play gets it back, others stay off", A({1, 2}, 2, True, False, {}) == [2])
check("host: a joiner left their Sim -> back on; Sims joiners hold stay off",
      A({5, 6}, 9, True, True, {6: 1}) == [5])
check("string ids from old messages handled", A({"7"}, 7, True, False, {}) == [7])

print("-- walking: a Sim that keeps refusing Go Here slides for a while")
f = {}
check("1st and 2nd refusal -> keep trying", not walk.note_push(f, 1, False, 100.0) and not walk.note_push(f, 1, False, 101.0))
check("3rd refusal -> pause", walk.note_push(f, 1, False, 102.0) and walk.paused(f, 1, 110.0))
check("pause ends", not walk.paused(f, 1, 102.0 + walk.PAUSE_AFTER_FAILS + 1))
walk.note_push(f, 1, False, 200.0)
check("a success clears the count", not walk.note_push(f, 1, True, 201.0) and 1 not in f)


class _P(object):
    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z


class _Sim(object):
    position = _P(0.0, 0.0, 0.0)


pushes = []
walk.push_go_here = lambda sim, pos, srf=None: pushes.append(pos) or False
walk._fails.clear(); walk._routes.clear(); walk._pushed.clear()
r = walk.handle(_Sim(), 42, (5.0, 0.0, 5.0), dest=(9.0, 0.0, 9.0), has_dest=True)
check("refused route walk isn't asked twice in the same update", r is False and len(pushes) == 1)
for _ in range(5):
    walk.handle(_Sim(), 42, (5.0, 0.0, 5.0), dest=(9.0 + _, 0.0, 9.0), has_dest=True)
check("after 3 refusals no more Go Here pushes for this Sim", len(pushes) == 3)

print("-- desync repair: no useless snaps, no endless furniture lists")
network._is_host = False
check("Sim at the origin isn't placed", not desync_repair.placed([0.2, 0.0, 0.1]) and desync_repair.placed([382, 153, 441]))
desync_repair.reset()
snaps = []
desync_repair._snap_sim = lambda sid, pos: snaps.append(sid)
far_host = {"type": "state_check", "zone": 1, "speed": 1, "funds": 1, "objs": [1], "sims": {"9": [382.0, 153.0, 441.0]}}
loc0 = {"zone": 1, "speed": 1, "funds": 1, "objs": [1], "me": None, "sims": {"9": [0.0, 0.0, 0.0]}}
for _ in range(6):
    desync_repair.on_state_check(dict(far_host), local=dict(loc0))
check("Sim at (0,0,0) here is never snapped (log: 604 m, 68 times)", snaps == [])
loc1 = dict(loc0, sims={"9": [100.0, 153.0, 100.0]})
for _ in range(12):
    desync_repair.on_state_check(dict(far_host), local=dict(loc1))
check("snap that doesn't move the Sim is tried twice, then left alone", snaps == ["9", "9"])
check("giving up is logged", any("snapping didn't move it" in l for l in log))
desync_repair.on_state_check(dict(far_host, zone=2), local=dict(loc1, zone=2))
for _ in range(2):
    desync_repair.on_state_check(dict(far_host, zone=2), local=dict(loc1, zone=2))
check("new lot -> tries again", snaps.count("9") == 3)

desync_repair.reset()
sent = []
network._is_host = False
network._client_socket = object()
_orig_send = network._send_json
network._send_json = lambda sock, msg, prio=1: sent.append(msg.get("type")) or True
hd = {"type": "state_check", "zone": 1, "speed": 1, "funds": 1, "sims": {}, "objs": [1, 2]}
ld = {"zone": 1, "speed": 1, "funds": 1, "sims": {}, "objs": [1, 3], "me": None}
desync_repair.on_state_check(dict(hd), local=dict(ld)); desync_repair.on_state_check(dict(hd), local=dict(ld))
check("furniture checksum differs twice -> asks for the list", sent.count("obj_list_req") == 1)
desync_repair.on_obj_list({"objs": [[1, 0.0, 0.0, 0.0, 0.0]]}, local=[(1, 0.0, 0.0, 0.0, 0.0)], apply=lambda m: None)
desync_repair._last_obj_req = 0.0
for _ in range(6):
    desync_repair.on_state_check(dict(hd), local=dict(ld))
check("list moved nothing -> doesn't ask again every minute", sent.count("obj_list_req") == 1)
network._send_json = _orig_send
network._client_socket = None

print("-- mp_join while already in that game")
s1, s2 = socket.socketpair()
check("not a joiner / no connection -> join normally",
      not network.already_joined("127.0.0.1", 1, sock=None, is_host=False) and not network.already_joined("x", 1, sock=s1, is_host=True))
peer = s1.getpeername()
check("same host + port -> already joined", network.already_joined(peer[0], peer[1], sock=s1, is_host=False))
check("other host -> join", not network.already_joined("10.9.9.9", peer[1], sock=s1, is_host=False))
s1.close(); s2.close()

print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
