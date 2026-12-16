# -*- coding: utf-8 -*-
"""S4OM plugin API (12-16, Kody: "make both mods capable to use mods on it - full plugin").

Other Sims 4 script mods can build multiplayer features on S4OM: send their own messages to the other
players and hear when players join or leave, a session starts or ends, or a lot loads.

    try:
        from multimod import api as s4om          # S4OM installed?
    except ImportError:
        s4om = None

    def on_gift(data, sender):                    # runs on the game's main thread
        print("player", sender, "sent", data)

    if s4om:
        s4om.register("my_gifts", "gift", on_gift)          # (your mod id, message type, handler)
        s4om.on("player_joined", lambda pid, name: ...)
        s4om.send("my_gifts", "gift", {"sim": 123, "item": "cake"})   # to everyone; to=pid for one player

Rules (docs: https://s4om.gg/plugins):
  - payloads are plain data only: dict / list / tuple / str / int / float / bool / None, at most
    MAX_PAYLOAD bytes; anything else is refused (send returns False);
  - at most RATE_PER_S messages a second per mod id (more are dropped, logged once);
  - messages travel in S4OM's own signed frames (HMAC session key), through the host: a joiner's message
    to everyone goes to the host, which hands it on. `sender` is set by the host, never by the sender;
  - handlers and event callbacks run on the game's main thread; an exception in one is logged (first few
    times) and never stops S4OM or other plugins;
  - a message for a mod id nobody registered here is dropped quietly (the other player may have a mod you
    don't);
  - nothing is sent while no session is live (send returns False).

Events: "session_start" (), "session_end" (), "player_joined" (pid, name), "player_left" (pid, name),
"lot_loaded" (zone_id). Host = player 0.

No game imports at module level: the parts that need the session read network / lobby when called.
"""
import collections
import pickle
import time

API_VERSION = 1
MAX_PAYLOAD = 64 * 1024
RATE_PER_S = 30
MAX_ID = 64
MAX_DEPTH = 12
EVENTS = ("session_start", "session_end", "player_joined", "player_left", "lot_loaded")
MSG_TYPE = "plugin"

_handlers = {}                 # (mod, type) -> handler
_listeners = {e: [] for e in EVENTS}
_events = collections.deque()  # (event, args) waiting for the main thread
_errors = collections.Counter()
_rate = {}                     # mod -> [window start, count, told]
# 0.7.6.100: the host also limits what each joiner sends through it (a joiner's own rate_ok can be skipped by a
# changed or broken copy): per joiner per mod, with slack over RATE_PER_S, and per joiner in all.
RX_RATE_PER_MOD = RATE_PER_S * 2
RX_RATE_PER_PLAYER = RATE_PER_S * 4
_rx_rate = {}                  # (pid, mod) or pid -> [window start, count, told]
_stats = collections.Counter()
_state = {"live": False, "players": {}}
_internal_limits = {}          # mod -> payload cap (S4OM's own built-in plugins, e.g. the mod list)
_tick_hooks = []               # S4OM's own built-in plugins: called on the main thread every tick


def _log(msg):
    try:
        from multimod import network
        network._log(msg)
    except Exception:
        pass


# ---------- pure checks (tools/api_test.py) ----------
def valid_id(s):
    return isinstance(s, str) and 0 < len(s) <= MAX_ID and s.isprintable()


def plain(v, depth=0):
    """Only plain data crosses the network."""
    if depth > MAX_DEPTH:
        return False
    if v is None or isinstance(v, (bool, int, float, str)):
        return True
    if isinstance(v, (list, tuple)):
        return all(plain(x, depth + 1) for x in v)
    if isinstance(v, dict):
        return all(isinstance(k, (str, int)) and plain(x, depth + 1) for k, x in v.items())
    return False


def rate_ok(mod, now, rate=_rate, limit=RATE_PER_S, who=None):
    r = rate.setdefault(mod, [now, 0, False])
    if now - r[0] >= 1.0:
        r[0], r[1] = now, 0
    if r[1] >= limit:
        if not r[2]:
            r[2] = True
            _log("api: {} sends more than {} messages a second - the rest are dropped".format(who or mod, limit))
        return False
    r[1] += 1
    return True


def rx_ok(sender, mod, now, rate=None):
    """Host: may this frame from joiner `sender` be handled and handed on? Per player first (so a flood of made-up
    mod ids is caught too), then per player per mod. The table is cleared when it grows past 512 keys."""
    rate = _rx_rate if rate is None else rate
    if len(rate) > 512:
        rate.clear()
    if not rate_ok(sender, now, rate, RX_RATE_PER_PLAYER, "player {} (all mods)".format(sender)):
        return False
    return rate_ok((sender, mod), now, rate, RX_RATE_PER_MOD, "player {} mod {}".format(sender, mod))


def envelope(mod, mtype, data, to, sender):
    return {"type": MSG_TYPE, "m": mod, "t": mtype, "d": data, "to": to, "from": sender}


def route(is_host, my_pid, msg, sender_pid, clients):
    """Pure: what to do with a plugin frame that arrived. -> (deliver here?, [pids to hand it on to], sender).
    Host: the sender is the connection it came on; to None = everyone else, to pid = that player.
    Joiner: everything comes from the host, which already chose who gets it; its "from" is trusted."""
    to = msg.get("to")
    if is_host:
        sender = sender_pid if sender_pid is not None else 0
        if to is None:
            return True, [p for p in clients if p != sender], sender
        if to == 0:
            return True, [], sender
        return False, ([to] if to in clients and to != sender else []), sender
    sender = msg.get("from", 0)
    return (to is None or to == my_pid), [], sender if isinstance(sender, int) else 0


# ---------- public API ----------
def version():
    return API_VERSION


def register(mod, mtype, handler):
    """handler(data, sender_pid) for messages of `mtype` from mod `mod`. Registering again replaces it."""
    if not (valid_id(mod) and valid_id(mtype) and callable(handler)):
        raise ValueError("register(mod id, message type, handler): ids are short strings")
    _handlers[(mod, mtype)] = handler


def unregister(mod, mtype=None):
    for k in [k for k in _handlers if k[0] == mod and (mtype is None or k[1] == mtype)]:
        _handlers.pop(k, None)


def on(event, callback):
    if event not in _listeners or not callable(callback):
        raise ValueError("on(event, callback): event is one of " + ", ".join(EVENTS))
    if callback not in _listeners[event]:
        _listeners[event].append(callback)


def off(event, callback):
    try:
        _listeners[event].remove(callback)
    except (KeyError, ValueError):
        pass


def in_session():
    return bool(_state["live"])


def is_host():
    try:
        from multimod import network
        return bool(network._is_host)
    except Exception:
        return False


def my_player_id():
    try:
        from multimod import network
        return 0 if network._is_host else network._my_player_id
    except Exception:
        return None


def _live(network):
    return (len(network._clients) > 0) if network._is_host else (network._client_socket is not None)


def players():
    """{pid: name} of the other players in the session (not you). Read now, not at the last tick: a
    message can arrive in the same tick its sender connected."""
    try:
        from multimod import network, lobby
        return _current_players(network, lobby) if _live(network) else {}
    except Exception:
        return dict(_state["players"])


def send(mod, mtype, data, to=None, _now=None):
    """Send `data` to every other player (to=None) or to one (to=pid). True when it went out."""
    if not (valid_id(mod) and valid_id(mtype)):
        return False
    try:
        from multimod import network as _n
        if not _live(_n):
            return False
    except Exception:
        return False
    if not plain(data):
        _log("api: {}/{} payload refused - plain data only (dict, list, str, numbers, bool, None)".format(mod, mtype))
        return False
    try:
        size = len(pickle.dumps(data, protocol=2))
    except Exception:
        return False
    if size > _internal_limits.get(mod, MAX_PAYLOAD):
        _log("api: {}/{} payload refused - {} bytes (max {})".format(mod, mtype, size, MAX_PAYLOAD))
        return False
    if not rate_ok(mod, _now if _now is not None else time.time()):
        return False
    try:
        from multimod import network
        me = 0 if network._is_host else network._my_player_id
        msg = envelope(mod, mtype, data, to, me)
        if network._is_host:
            with network._clients_lock:
                targets = list(network._clients.items())
            sent = False
            for pid, (sock, _a) in targets:
                if to is None or to == pid:
                    sent = bool(network._send_json(sock, msg)) or sent
            _stats["sent"] += 1
            return sent
        if network._client_socket is None:
            return False
        _stats["sent"] += 1
        return bool(network._send_json(network._client_socket, msg))
    except Exception as e:
        _log("api send error ({}/{}): {}".format(mod, mtype, e))
        return False


# ---------- S4OM side (network.py / world_flow.py) ----------
def deliver(msg, sender_pid):
    """network._process_incoming, main thread: a plugin frame came in."""
    try:
        from multimod import network
        mod, mtype, data = msg.get("m"), msg.get("t"), msg.get("d")
        if not (valid_id(mod) and valid_id(mtype)) or not plain(data):
            _stats["bad"] += 1
            return
        is_host = bool(network._is_host)
        clients = list(network._clients.keys()) if is_host else []
        here, onward, sender = route(is_host, network._my_player_id, msg, sender_pid, clients)
        if is_host and sender != 0 and not rx_ok(sender, mod, time.time()):
            _stats["dropped_rx"] += 1
            return
        if onward:
            fwd = envelope(mod, mtype, data, msg.get("to"), sender)
            for pid in onward:
                c = network._clients.get(pid)
                if c is not None:
                    network._send_json(c[0], fwd)
        if not here:
            return
        h = _handlers.get((mod, mtype))
        if h is None:
            _stats["no_handler"] += 1
            return
        _stats["delivered"] += 1
        _call(h, "{}/{}".format(mod, mtype), data, sender)
    except Exception as e:
        _log("api deliver error: {}".format(e))


def _call(fn, what, *args):
    try:
        fn(*args)
    except Exception as e:
        _errors[what] += 1
        if _errors[what] <= 3:
            import traceback
            _log("api: plugin handler {} failed: {}: {} | {}".format(
                what, type(e).__name__, e, " / ".join(traceback.format_exc().strip().splitlines()[-4:])[:600]))


def emit(event, *args):
    """Any thread: queue an event; tick() hands it to the callbacks on the main thread."""
    _events.append((event, args))


def _current_players(network, lobby):
    me = 0 if network._is_host else network._my_player_id
    out = {}
    try:
        with lobby._members_lock:
            items = list(lobby._members.items())
    except Exception:
        items = []
    for pid, m in items:
        if pid == me or not isinstance(m, dict) or m.get("online") is False:
            continue
        out[pid] = str(m.get("name") or "Player {}".format(pid))
    if not network._is_host and 0 not in out:
        out[0] = "the host"          # a joiner is always connected to the host, named or not
    return out


def peer_changes(before, after):
    """Pure: (joined [(pid, name)], left [(pid, name)])."""
    joined = [(p, after[p]) for p in sorted(after) if p not in before]
    left = [(p, before[p]) for p in sorted(before) if p not in after]
    return joined, left


def tick():
    """network main loop (every ~500 ms, main thread): session / player changes, then queued events."""
    try:
        from multimod import network, lobby
        live = _live(network)
        now_players = _current_players(network, lobby) if live else {}
        if live and not _state["live"]:
            _state["live"] = True
            _events.append(("session_start", ()))
        joined, left = peer_changes(_state["players"], now_players)
        _state["players"] = now_players
        for pid, name in left:
            _events.append(("player_left", (pid, name)))
        for pid, name in joined:
            _events.append(("player_joined", (pid, name)))
        if not live and _state["live"]:
            _state["live"] = False
            _events.append(("session_end", ()))
    except Exception as e:
        _log("api tick error: {}".format(e))
    for hook in list(_tick_hooks):
        _call(hook, "tick hook")
    for _ in range(200):
        try:
            event, args = _events.popleft()
        except IndexError:
            break
        for cb in list(_listeners.get(event, ())):
            _call(cb, "event " + event, *args)
