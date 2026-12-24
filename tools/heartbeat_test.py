# 12-24: the host was told "zippy disconnected" 19 s after zippy joined, while zippy's game was still loading.
import ast, os, sys
here = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(here, "..", "src", "multimod", "lobby.py"), encoding="utf-8").read()
WANT = ("HEARTBEAT_INTERVAL", "HEARTBEAT_TIMEOUT", "FIRST_HEARTBEAT_TIMEOUT", "_heartbeat_thread")
body = [n for n in ast.parse(src).body
        if (isinstance(n, ast.FunctionDef) and n.name in ("on_heartbeat", "check_heartbeats", "start_heartbeat"))
        or (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") in WANT)]
try:
    mod = ast.Module(body, [])
except TypeError:
    mod = ast.Module(body)


class Net(object):
    _is_host = True
    _client_socket = None
    _log = staticmethod(lambda s: None)
    _send_json = staticmethod(lambda *a: None)


class Clock(object):
    now = 1000.0

    @classmethod
    def time(cls):
        return cls.now

    @staticmethod
    def sleep(_):
        import threading
        threading.Event().wait(0.5)


notes, sent = [], []
ns = {"network": Net, "time": Clock, "_members": {}, "_notify": notes.append,
      "_broadcast_state": lambda: sent.append(1), "_last_heartbeat_ts": 0}
exec(compile(mod, "heartbeat", "exec"), ns)
M = ns["_members"]
ok = 0


def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok += bool(cond)
    if not cond:
        sys.exit(1)


def after(seconds):
    Clock.now += seconds
    ns["check_heartbeats"]()


M[0] = {"name": "host", "is_host": True, "online": True, "last_seen": 0}
M[1] = {"name": "zippy", "is_host": False, "online": True, "last_seen": Clock.now}
after(19)
t("still loading at 19 s: not reported gone", M[1]["online"] and not notes)
after(300)
t("a slow load (5 min): not reported gone", M[1]["online"] and not notes)
ns["on_heartbeat"](1)
after(14)
t("one late heartbeat is fine", M[1]["online"] and not notes)
after(5)
t("in the game and silent for 19 s: gone, said once", not M[1]["online"] and notes == ["zippy disconnected"])
after(5)
t("not said again", len(notes) == 1)
ns["on_heartbeat"](1)
t("back online", M[1]["online"])
M[2] = {"name": "ghost", "is_host": False, "online": True, "last_seen": Clock.now}
after(901)
t("never came in at all: gone after 15 min", not M[2]["online"])
t("the host itself is never marked", M[0]["online"])
Net._is_host = False
ns["start_heartbeat"]()
first = ns["_heartbeat_thread"]
ns["start_heartbeat"]()
t("a reconnect does not start a second heartbeat", first is not None and ns["_heartbeat_thread"] is first)
print("{} passed".format(ok))
