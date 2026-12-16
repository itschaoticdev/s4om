# -*- coding: utf-8 -*-
"""Capture on request (12-15; same as the Crimson Desert mod's 0.5.113 capture).

S4OM support can ask for a recording of ONE player's next session (on the box: relay/capture_rules.py add
NAME). At start the mod asks GET https://s4om.gg/api/capture/want?name=..&role=..&version=.. ; only when the
answer has a ticket does it record that session to <The Sims 4>/s4om_capture/s4om_capture_<time>.jsonl:
  - every sync message sent and received: time, in/out, player, type, size and its fields (long values cut,
    keys, tokens, room codes and hello/welcome contents removed),
  - a list of the lot's objects (class, definition, place, level, routing surface, pool cache) when a lot
    loads and every 10 min.
The NEXT start sends the recording (zlib parts, POST /api/capture?ticket=..&part=N&of=M&raw=R, resumable
through GET /api/capture/status) 45 s after the game starts, then deletes it. Nobody is recorded unless
support named them; "live_log": false or "capture": false in mp_launcher_config.json = never asked, and a
waiting recording is deleted unsent. Server side: relay/captures.py.

No game imports at module level (loaded right after live_log, before the rest of the mod).
"""
import collections
import json
import os
import threading
import time
import urllib.parse
import zlib

from multimod import userdir as _userdir

BASE_HTTPS = "https://s4om.gg/api/capture"
BASE_HTTP = "http://relay.s4om.gg/api/capture"
HOST_HEADER = "s4om.gg"
UA = "S4OM-mod-capture"

DIR = _userdir.sims_path("s4om_capture")
CFG_PATH = _userdir.sims_path("Mods", "mp_launcher_config.json")
LOG_PATH = _userdir.sims_path("Mods", "mp_debug.log")
BLOCK = 4 * 1024 * 1024          # raw bytes per part (server: captures.BLOCK)
MAX_BYTES = 120 * 1024 * 1024    # one recording (server: 40 parts)
MAX_QUEUE = 50000                # records waiting for the writer thread
FLUSH_EVERY = 1.0
CENSUS_EVERY = 600.0
UPLOAD_DELAY = 45.0
MAX_STR = 120
MAX_ITEMS = 8
MAX_DEPTH = 4
MAX_RECORD = 4000                # chars per message line
QUIET_TYPES = ("hello", "welcome", "chat")     # handshake (password, nonces) and chat: field names only
SECRET_KEYS = ("key", "sig", "code", "room_code", "nonce")
SECRET_PARTS = ("token", "secret", "passw", "hmac")

active = False                   # a recording is on (read by network.py on every message: keep it cheap)
_q = collections.deque()
_state = {"path": None, "bytes": 0, "stopped": None, "last_census": 0.0, "secrets": [], "dropped": 0}


# ---------- pure helpers (tools/capture_test.py) ----------
def enabled(cfg):
    cfg = cfg or {}
    return cfg.get("live_log", True) is not False and cfg.get("capture", True) is not False


def valid_ticket(t):
    return isinstance(t, str) and len(t) == 32 and all(c in "0123456789abcdef" for c in t)


def _secret_key(k):
    k = str(k).lower()
    return k in SECRET_KEYS or any(w in k for w in SECRET_PARTS)


def summarize(v, depth=0):
    """A JSON-safe, size-bounded copy of a message value."""
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, str):
        return v if len(v) <= MAX_STR else v[:MAX_STR] + "...<{} chars>".format(len(v))
    if isinstance(v, (bytes, bytearray, memoryview)):
        return "<bytes {}>".format(len(v))
    if depth >= MAX_DEPTH:
        return "<{} {}>".format(type(v).__name__, len(v) if hasattr(v, "__len__") else "")
    if isinstance(v, dict):
        out = {}
        for i, (k, x) in enumerate(v.items()):
            if i >= MAX_ITEMS * 4:
                out["..."] = "{} more keys".format(len(v) - i)
                break
            out[str(k)[:40]] = "<removed>" if _secret_key(k) else summarize(x, depth + 1)
        return out
    if isinstance(v, (list, tuple, set, frozenset)):
        items = list(v)[:MAX_ITEMS]
        out = [summarize(x, depth + 1) for x in items]
        if len(v) > MAX_ITEMS:
            out.append("...<{} items>".format(len(v)))
        return out
    return "<{}>".format(type(v).__name__)


def message_record(t, direction, payload, size, pid, secrets=()):
    """One jsonl line (str) for a sync message."""
    mtype = payload.get("type") if isinstance(payload, dict) else type(payload).__name__
    rec = {"t": round(t, 3), "k": direction, "p": pid, "type": mtype, "n": size}
    if isinstance(payload, dict):
        if mtype in QUIET_TYPES:
            rec["keys"] = sorted(str(k) for k in payload)[:40]
        elif mtype == "batch" and isinstance(payload.get("msgs"), list):
            rec["msgs"] = [m.get("type") if isinstance(m, dict) else "?" for m in payload["msgs"][:200]]
        else:
            rec["d"] = summarize({k: v for k, v in payload.items() if k != "type"})
    line = json.dumps(rec, ensure_ascii=False, default=str)
    if len(line) > MAX_RECORD:
        rec.pop("d", None)
        rec["cut"] = len(line)
        line = json.dumps(rec, ensure_ascii=False, default=str)
    for s in secrets:
        if s and len(s) >= 4:
            line = line.replace(s, "<removed>")
    return line


def parts_of(raw_len):
    return max(1, (raw_len + BLOCK - 1) // BLOCK)


def frame(index, count, raw, level=6):
    """'SCZ1' u32 index u32 count u32 raw_len u32 comp_len + zlib(raw) (server: captures.parse_frame)."""
    comp = zlib.compress(raw, level)
    head = b"SCZ1" + b"".join(int(x).to_bytes(4, "little") for x in (index, count, len(raw), len(comp)))
    return head + comp


def ticket_text(ticket):
    return ticket + "\n"


def parse_ticket_text(text):
    t = (text or "").strip().split("\n")[0].strip()
    return t if valid_ticket(t) else None


# ---------- recording ----------
def on_msg(direction, payload, size, pid):
    """network.py: every message sent ("out") and taken from the queue ("in"). Main thread or sender thread."""
    if not active:
        return
    if len(_q) >= MAX_QUEUE:
        _state["dropped"] += 1
        return
    _q.append((time.time(), direction, payload, size, pid))


def census(reason):
    """The lot's objects. Game thread only (world_flow.on_lot_loaded, tick())."""
    if not active:
        return
    _state["last_census"] = time.time()
    rows, errors = [], 0
    try:
        import services
        try:
            from objects.pools import pool_utils
            pools = set(getattr(pool_utils, "cached_pool_objects", ()) or ())
        except Exception:
            pools = set()
        zone = services.current_zone_id()
        for o in list(services.object_manager().values())[:30000]:
            try:
                row = {"id": o.id, "cls": type(o).__name__}
                d = getattr(o, "definition", None)
                if d is not None:
                    row["def"] = d.id
                try:
                    p = o.position
                    row["pos"] = [round(p.x, 2), round(p.y, 2), round(p.z, 2)]
                    row["lvl"] = o.level
                except Exception:
                    pass
                try:
                    rs = o.routing_surface
                    if rs is not None:
                        row["rs"] = [int(rs.type), rs.secondary_id]
                except Exception:
                    pass
                if getattr(o, "is_sim", False):
                    row["sim"] = getattr(getattr(o, "sim_info", None), "sim_id", None)
                if o in pools:
                    row["pool_cache"] = True
                    try:
                        row["pool_rs"] = [int(o.provided_routing_surface.type), o.provided_routing_surface.secondary_id]
                    except Exception:
                        row["pool_rs"] = None
                rows.append(row)
            except Exception:
                errors += 1
        rec = {"t": round(time.time(), 3), "k": "census", "why": reason, "zone": zone, "objects": rows,
               "errors": errors}
    except Exception as e:
        rec = {"t": round(time.time(), 3), "k": "census", "why": reason, "error": str(e)[:300]}
    _q.append(rec)


def tick():
    """network.py data tick: a census every 10 min while recording."""
    if active and time.time() - _state["last_census"] >= CENSUS_EVERY:
        census("every 10 min")


def _write_loop():
    global active
    path = _state["path"]
    checked = time.time()
    while active:
        time.sleep(FLUSH_EVERY)
        if time.time() - checked >= 10:
            checked = time.time()
            if not enabled(_cfg()):
                active = False
                _state["stopped"] = "turned off"
                _q.clear()
                _remove(path[:-6])
                _log_line("S4OM capture: turned off - this session's recording deleted, not sent")
                return
        lines = []
        while _q:
            item = _q.popleft()
            try:
                if isinstance(item, dict):
                    lines.append(json.dumps(item, ensure_ascii=False, default=str))
                else:
                    lines.append(message_record(*item, secrets=_state["secrets"]))
            except Exception as e:
                lines.append(json.dumps({"t": round(time.time(), 3), "k": "error", "e": str(e)[:200]}))
        if _state["dropped"]:
            lines.append(json.dumps({"t": round(time.time(), 3), "k": "dropped", "n": _state["dropped"]}))
            _state["dropped"] = 0
        if not lines:
            continue
        data = ("\n".join(lines) + "\n").encode("utf-8")
        if _state["bytes"] + len(data) > MAX_BYTES:
            data = (json.dumps({"t": round(time.time(), 3), "k": "end", "why": "120 MB reached"}) + "\n").encode()
            active = False
            _state["stopped"] = "120 MB"
            _log_line("S4OM capture: stopped at 120 MB")
        try:
            with open(path, "ab") as f:
                f.write(data)
            _state["bytes"] += len(data)
        except Exception as e:
            active = False
            _state["stopped"] = "write failed: {}".format(e)
            _log_line("S4OM capture: stopped, can't write {} ({})".format(path, e))
    _q.clear()


def _begin(ticket, version, cfg, session):
    global active
    os.makedirs(DIR, exist_ok=True)
    stem = os.path.join(DIR, "s4om_capture_" + time.strftime("%Y%m%d-%H%M%S"))
    with open(stem + ".ticket", "w", encoding="utf-8") as f:
        f.write(ticket_text(ticket))
    head = {"t": round(time.time(), 3), "k": "start", "version": version, "role": _role(cfg),
            "name": str(cfg.get("name") or "")[:40], "live_log_session": session, "ticket8": ticket[:8]}
    with open(stem + ".jsonl", "w", encoding="utf-8") as f:
        f.write(json.dumps(head) + "\n")
    _state.update(path=stem + ".jsonl", bytes=0, stopped=None, last_census=0.0,
                  secrets=[str(cfg.get(k) or "") for k in ("room_code", "relay_token", "password")])
    active = True
    threading.Thread(target=_write_loop, name="s4om-capture-write", daemon=True).start()
    _log_line("S4OM capture: S4OM support asked for a recording of this session (sync messages and lot "
              "objects, no chat or passwords) - it is sent at your next start; \"capture\": false in "
              "mp_launcher_config.json turns this off")


# ---------- network ----------
def _role(cfg):
    mode = (cfg or {}).get("mode")
    return "host" if mode == "host" else "guest" if mode == "join" else "solo"


class Net:
    """https first, plain http to the box when the game's Python can't do SSL (as live_log)."""

    def __init__(self, opener=None):
        self.https_broken = False
        self.opener = opener or self._open

    def _open(self, method, url, body, host, ctype):
        import urllib.request
        import urllib.error
        headers = {"User-Agent": UA}
        if host:
            headers["Host"] = host
        if ctype:
            headers["Content-Type"] = ctype
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read(65536)
        except urllib.error.HTTPError as e:
            return e.code, e.read(65536) if hasattr(e, "read") else b""

    def call(self, method, path_q, body=None, ctype=None):
        """-> (status, parsed json or {}); status 0 = no connection."""
        tries = []
        if not self.https_broken:
            tries.append((BASE_HTTPS + path_q, None))
        tries.append((BASE_HTTP + path_q, HOST_HEADER))
        for url, host in tries:
            try:
                status, raw = self.opener(method, url, body, host, ctype)
            except Exception as e:
                t = "{} {}".format(type(e).__name__, getattr(e, "reason", e)).lower()
                if host is None and ("ssl" in t or "certificate" in t or "https" in t or isinstance(e, ImportError)):
                    self.https_broken = True
                continue
            try:
                return status, json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                return status, {}
        return 0, {}


def ask(net, cfg, version):
    q = urllib.parse.urlencode({"name": str(cfg.get("name") or "")[:40], "role": _role(cfg),
                                "version": str(version)[:60]})
    status, reply = net.call("GET", "/want?" + q)
    if status == 200 and reply.get("record") and valid_ticket(reply.get("ticket")):
        return reply["ticket"]
    return None


def send_one(net, stem, ticket, sleep=time.sleep):
    """-> "sent" / "gone" (server doesn't know the ticket: drop it) / "later"."""
    path = stem + ".jsonl"
    try:
        size = os.path.getsize(path)
    except OSError:
        return "gone"
    count = parts_of(size)
    status, reply = net.call("GET", "/status?ticket=" + ticket)
    if status in (403, 404):
        return "gone"
    if status != 200:
        return "later"
    have = set(x for x in reply.get("have") or [] if isinstance(x, int))
    with open(path, "rb") as f:
        for i in range(count):
            raw = f.read(BLOCK)
            if i in have:
                continue
            body = frame(i, count, raw)
            st, _rep = net.call("POST", "?ticket={}&part={}&of={}&raw={}".format(ticket, i, count, len(raw)),
                                body, "application/octet-stream")
            if st in (403, 404):
                return "gone"
            if st != 200:
                return "later"
            sleep(0.5)
    return "sent"


def send_waiting(net, skip_stem=None, sleep=time.sleep, log=None):
    log = log or _log_line
    try:
        names = sorted(os.listdir(DIR))
    except OSError:
        return
    for n in names:
        if not n.endswith(".ticket"):
            continue
        stem = os.path.join(DIR, n[:-7])
        if stem == skip_stem:
            continue
        try:
            with open(stem + ".ticket", encoding="utf-8") as f:
                ticket = parse_ticket_text(f.read())
        except OSError:
            ticket = None
        res = send_one(net, stem, ticket, sleep) if ticket else "gone"
        if res == "later":
            log("S4OM capture: {} not sent yet (no connection), trying again next start".format(n[:-7]))
            continue
        if res == "sent":
            log("S4OM capture: sent {} to S4OM support".format(n[:-7]))
        _remove(stem)


def _remove(stem):
    for ext in (".jsonl", ".ticket"):
        try:
            os.remove(stem + ext)
        except OSError:
            pass


def drop_waiting():
    """Capture turned off: recordings not sent yet are deleted, never sent later."""
    try:
        for n in os.listdir(DIR):
            if n.startswith("s4om_capture_") and n.endswith((".jsonl", ".ticket")):
                os.remove(os.path.join(DIR, n))
    except OSError:
        pass


def _cfg():
    try:
        with open(CFG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _log_line(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[{}] {}\n".format(time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


_started = False


def start(version="?"):
    """multimod/__init__.py, right after live_log.start. Network work on its own thread."""
    global _started
    if _started or os.environ.get("S4OM_LIVE_LOG") == "0" or os.environ.get("S4OM_CAPTURE") == "0":
        return
    if str(version) == "source tree" and os.environ.get("S4OM_CAPTURE") != "1":
        return
    _started = True

    def run():
        try:
            cfg = _cfg()
            if not enabled(cfg):
                drop_waiting()
                return
            net = Net()
            session = None
            try:
                from multimod import live_log
                session = live_log._shipper.session[:8] if live_log._shipper else None
            except Exception:
                pass
            ticket = ask(net, cfg, version)
            if ticket:
                _begin(ticket, str(version)[:60], cfg, session)
            time.sleep(UPLOAD_DELAY)
            if enabled(_cfg()):
                send_waiting(net, skip_stem=_state["path"][:-6] if _state["path"] else None)
            else:
                drop_waiting()
        except Exception as e:
            _log_line("S4OM capture error: {}".format(e))

    threading.Thread(target=run, name="s4om-capture", daemon=True).start()
