# -*- coding: utf-8 -*-
"""Two-process loopback test: real host and real client in separate interpreters.

The older virtual_test_* suites run host and client inside one process, so both
sides share network.py's module globals (_my_player_id, _hmac_keys, ...). This
test runs each side in its own process, like two real PCs, over 127.0.0.1.

Usage:  python tools/two_process_test.py
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "src")

# Every test that loads the mod goes through this file. The mod writes into Documents\Electronic
# Arts\The Sims 4\Mods (logs, mp_cmd.json the REAL game polls, launcher config) - so tests run
# with their own private Documents and can never touch a game running on the same PC.
if not os.environ.get("S4OM_TEST_HOME"):
    import tempfile
    _home = tempfile.mkdtemp(prefix="s4om_test_")
    os.makedirs(os.path.join(_home, "Documents", "Electronic Arts", "The Sims 4", "Mods"), exist_ok=True)
    os.makedirs(os.path.join(_home, "Documents", "Electronic Arts", "The Sims 4", "Saves"), exist_ok=True)
    os.environ["S4OM_TEST_HOME"] = _home
os.environ["USERPROFILE"] = os.environ["HOME"] = os.environ["S4OM_TEST_HOME"]
PORT = 19777
ROLES = ("host",) + tuple("client" if i == 1 else "client%d" % i for i in range(1, int(os.environ.get("S4OM_TEST_PLAYERS", "3"))))
RUN_SECONDS = float(os.environ.get("S4OM_TEST_SECONDS", "8"))


def _install_game_stubs():
    class _Commands:
        CommandType = type('CT', (), {'Live': 1, 'Cheat': 2})

        def Command(self, name, command_type=None):
            def deco(fn):
                return fn
            return deco

        def CheatOutput(self, conn):
            return lambda msg: None

    class _Sims4:
        commands = _Commands()

    sys.modules['sims4'] = _Sims4()
    sys.modules['sims4.commands'] = _Sims4.commands
    sys.modules['services'] = type('services', (), {})
    sys.modules['sims4'].services = sys.modules['services']
    sys.modules['autonomy'] = type('autonomy', (), {})
    sys.modules['autonomy.settings'] = type('settings', (), {})
    sys.modules['sims4.resources'] = type('resources', (), {})


RELAY_PORT = 17656
RELAY_STATUS_PORT = 17657
ROOM = "TESTRM"
PRIVATE_PW = "pw42"
RELAY_PY = os.path.join(HERE, "..", "..", "relay", "relay.py")


def run_peer(role, mode="lan"):
    _install_game_stubs()
    sys.path.insert(0, SRC)
    import threading
    from multimod import network, lobby

    log = []
    network._log = lambda msg: log.append(str(msg))
    network._notify = lambda msg: log.append("NOTIFY " + str(msg))
    network._ensure_alarm = lambda: None
    # 'private' = LAN room with a password (fork 2026-11-27: joiners' keys never matched there)
    cfg = {"name": role, "password": PRIVATE_PW if mode == "private" else ""}
    if mode == "relay":
        cfg["relay"] = "127.0.0.1:{}".format(RELAY_PORT)
    network._load_launcher_config = lambda: cfg
    network.ALLOW_SELF = True

    if role == "host":
        network._is_host = True
        network._my_player_id = 0
        if mode == "private":
            lobby.ROOM_VISIBILITY = "private"
            lobby.ROOM_PASSWORD = PRIVATE_PW
        if mode == "relay":
            lobby.ROOM_CODE = ROOM
            assert network._start_relay_host(), "relay host did not start"
        else:
            threading.Thread(target=network._server_thread, args=(PORT,), daemon=True).start()
    else:
        time.sleep(1.0 if role == "client" else 1.5)  # let the host bind first
        network._is_host = False
        if mode == "relay":
            ok, desc = network._join_via_relay(ROOM.lower())  # codes are case-insensitive
            assert ok, desc
        else:
            threading.Thread(target=network._client_thread, args=("127.0.0.1", PORT), daemon=True).start()

    said = False
    ever_connected = False
    deadline = time.time() + RUN_SECONDS
    while time.time() < deadline:
        try:
            network._process_incoming()
        except Exception as e:
            log.append("process_incoming error: {!r}".format(e))
        connected = (len(network._clients) > 0) if role == "host" else (network._client_socket is not None)
        ever_connected = ever_connected or connected
        if connected and not said and time.time() > deadline - RUN_SECONDS + 3.0:
            try:
                network.mp_say("hello from " + role)
                said = True
            except Exception as e:
                log.append("mp_say error: {!r}".format(e))
        time.sleep(0.05)

    others = [r for r in ROLES if r != role]
    texts = [c.get("text") for c in lobby._chat_history]
    # client-originated chat must arrive labelled with the sender's real name
    by_text = {c.get("text"): c.get("from") for c in lobby._chat_history}
    bad_names = [(t, by_text.get(t)) for t in ("hello from " + o for o in others if o != "host")
                 if t in by_text and by_text.get(t) != t[len("hello from "):]]
    result = {
        "role": role,
        "connected": ever_connected,
        "my_player_id": network._my_player_id,
        "said": said,
        "got_peer_chat": all(("hello from " + o) in texts for o in others),
        "bad_names": bad_names,
        "chat": texts[-5:],
        "rtt_ms": network.get_rtt_ms(),
        "preauth_drops": [l for l in log if "pre-auth" in l],
        "hmac_drops": [l for l in log if "HMAC mismatch" in l],
        "log_tail": log[-15:],
    }
    print("RESULT " + json.dumps(result, ensure_ascii=False))


def main(mode="lan"):
    relay_box = []
    try:
        return _main(mode, relay_box)
    finally:
        for r in relay_box:
            r.kill()


def _main(mode, relay_box):
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    relay = None
    if mode == "relay":
        relay = subprocess.Popen([sys.executable, RELAY_PY, "--open", "--port", str(RELAY_PORT),
                                  "--status-port", str(RELAY_STATUS_PORT), "--bind", "127.0.0.1",
                                  "--log", os.devnull], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        relay_box.append(relay)
        for _ in range(20):
            line = relay.stdout.readline()
            if not line or line.strip() == b"READY":
                break
        assert line.strip() == b"READY", "relay failed to start: " + line.decode("utf-8", "replace")
    procs = {r: subprocess.Popen([sys.executable, __file__, r, mode], stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env)
             for r in ROLES}
    results = {}
    for role, p in procs.items():
        out, _ = p.communicate(timeout=RUN_SECONDS + 15)
        text = out.decode("utf-8", "replace")
        line = [l for l in text.splitlines() if l.startswith("RESULT ")]
        if not line:
            print("[{}] no result; output:\n{}".format(role, text))
            results[role] = None
            continue
        results[role] = json.loads(line[-1][len("RESULT "):])

    ok = True
    for role in ROLES:
        r = results.get(role)
        if r is None:
            ok = False
            continue
        passed = (r["connected"] and r["said"] and r["got_peer_chat"] and not r["preauth_drops"]
                  and not r["bad_names"] and not r["hmac_drops"])
        ok = ok and passed
        print("{:6} {}  connected={} pid={} said={} got_peer_chat={} preauth_drops={} hmac_drops={} rtt={}".format(
            role, "PASS" if passed else "FAIL", r["connected"], r["my_player_id"],
            r["said"], r["got_peer_chat"], len(r["preauth_drops"]), len(r["hmac_drops"]), r["rtt_ms"]))
        if not passed:
            print("  chat:", r["chat"], "bad_names:", r["bad_names"])
            for l in r["log_tail"]:
                print("  log:", l)
    print("MODE", mode, "OVERALL", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ROLES:
        run_peer(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "lan")
    else:
        sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "lan"))
