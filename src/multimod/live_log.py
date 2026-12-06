# -*- coding: utf-8 -*-
"""Live log: this game session's mp_debug.log lines (and any new lastException file the game
writes) go to S4OM support while you play, so a problem can be read without asking for logs.

Same idea as the Crimson Desert mod's live log. On by default; "live_log": false in
mp_launcher_config.json turns it off (read again every few seconds, so it stops at once).
Room codes, relay tokens and the Windows user name in paths are removed before sending.

POST https://s4om.gg/api/live a batch every ~3 s:
{"session": 32 hex, "version", "role": host|guest|solo, "name", "dropped", "lines": [...]}
If the game's Python can't do HTTPS, it falls back to plain HTTP straight to the S4OM box
(relay.s4om.gg, Host: s4om.gg). Stops itself after 5 MB in one session.

No game imports: it runs before the rest of the mod loads and only reads files.
"""
import json
import os
import re
import threading
import time
import uuid

from multimod import userdir as _userdir

URL_HTTPS = "https://s4om.gg/api/live"
URL_HTTP = "http://relay.s4om.gg/api/live"   # grey-cloud name of the S4OM box
HOST_HEADER = "s4om.gg"
UA = "S4OM-mod-livelog"

INTERVAL = 3.0
MAX_QUEUE = 4000            # lines kept while the server can't be reached
MAX_BATCH = 800
MAX_LINE = 2000
SESSION_CAP = 5 * 1024 * 1024
EXC_MAX_LINES = 400         # per lastException file
PREV_WINDOW = 15 * 60       # error/crash files this recent at start = how the previous session ended

LOG_PATH = _userdir.sims_path("Mods", "mp_debug.log")
CFG_PATH = _userdir.sims_path("Mods", "mp_launcher_config.json")

_TOKEN_RE = re.compile(r"\b[a-z0-9]{2,20}-[0-9a-f]{16}\b")
_USER_RE = re.compile(r"([A-Za-z]:[\\/]+Users[\\/]+)[^\\/\r\n\"']+", re.I)


# ---------- pure helpers (tools/live_log_test.py) ----------
def redact(line, secrets=()):
    """Room code, relay token and Windows user name out of one line."""
    for s in secrets:
        if s and len(s) >= 4:
            line = line.replace(s, "<removed>")
    line = _TOKEN_RE.sub("<token>", line)
    line = _USER_RE.sub(r"\1<user>", line)
    return line[:MAX_LINE]


def split_new(buf):
    """bytes -> (complete lines as str, leftover bytes of an unfinished last line)."""
    if not buf:
        return [], b""
    parts = buf.split(b"\n")
    rest = parts.pop()
    return [p.rstrip(b"\r").decode("utf-8", "replace") for p in parts], rest


def role_of(cfg):
    mode = (cfg or {}).get("mode")
    return "host" if mode == "host" else "guest" if mode == "join" else "solo"


def secrets_of(cfg):
    cfg = cfg or {}
    return [str(cfg.get(k) or "") for k in ("room_code", "relay_token")]


def enabled(cfg):
    return (cfg or {}).get("live_log", True) is not False


class Shipper:
    """Reads new log lines and sends them. All state on one thread (its own)."""

    def __init__(self, log_path=LOG_PATH, cfg_path=CFG_PATH, sims_dir=None, post=None, now=time.time):
        self.log_path = log_path
        self.cfg_path = cfg_path
        self.sims_dir = sims_dir if sims_dir is not None else _userdir.SIMS_DIR
        self.session = uuid.uuid4().hex
        self.started = now()
        self.now = now
        try:
            self.offset = os.path.getsize(log_path)
        except OSError:
            self.offset = 0
        self.rest = b""
        self.queue = []
        self.dropped = 0
        self.sent_bytes = 0
        self.seen_exc = {}
        self.version = "?"
        self.post = post or self._post
        self.transport = None      # "https" / "http" once one worked
        self.https_broken = False  # the game's Python has no working SSL
        self.fail_streak = 0
        self.next_try = 0.0
        self.stopped = None        # reason

    # ----- reading -----
    def cfg(self):
        try:
            with open(self.cfg_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def read_log(self):
        try:
            size = os.path.getsize(self.log_path)
        except OSError:
            return []
        if size < self.offset:          # file replaced or cleared: start over
            self.offset, self.rest = 0, b""
        if size == self.offset:
            return []
        with open(self.log_path, "rb") as f:
            f.seek(self.offset)
            buf = f.read(min(size - self.offset, 2 * 1024 * 1024))
        self.offset += len(buf)
        lines, self.rest = split_new(self.rest + buf)
        return lines

    def read_exceptions(self):
        """lastException / lastUIException / lastCrash *.txt written since this session started, and
        those written in the PREV_WINDOW before it: a crash ends the game before its own live log can send
        the file, so the next start sends it (12-06: a host's game ended twice with nothing in its log)."""
        out = []
        try:
            names = os.listdir(self.sims_dir)
        except OSError:
            return out
        for n in sorted(names):
            low = n.lower()
            if not low.startswith(("lastexception", "lastuiexception", "lastcrash")) or not low.endswith(".txt"):
                continue
            p = os.path.join(self.sims_dir, n)
            try:
                m = os.path.getmtime(p)
            except OSError:
                continue
            if m < self.started - PREV_WINDOW or self.seen_exc.get(n) == m:
                continue
            self.seen_exc[n] = m
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read(400000)
            except OSError:
                continue
            body = [l for l in text.splitlines() if l.strip()]
            out.append("[{}] [lastException] the game wrote {} ({} lines){}".format(
                time.strftime("%H:%M:%S"), n, len(body),
                ", {} min before this session started (how the last one ended)".format(
                    max(1, int((self.started - m) / 60))) if m < self.started else ""))
            out += ["[lastException] " + l for l in body[:EXC_MAX_LINES]]
            if len(body) > EXC_MAX_LINES:
                out.append("[lastException] ... {} more lines".format(len(body) - EXC_MAX_LINES))
        return out

    # ----- sending -----
    def _post(self, url, data, host=None):
        import urllib.request
        headers = {"Content-Type": "application/json", "User-Agent": UA}
        if host:
            headers["Host"] = host
        req = urllib.request.Request(url, data=data, method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status

    def send(self, batch_lines, cfg):
        body = json.dumps({"session": self.session, "version": self.version, "role": role_of(cfg),
                           "name": str(cfg.get("name") or "")[:40], "dropped": self.dropped,
                           "lines": batch_lines}).encode("utf-8")
        tries = []
        if not self.https_broken:
            tries.append(("https", URL_HTTPS, None))
        tries.append(("http", URL_HTTP, HOST_HEADER))
        last = None
        for kind, url, host in tries:
            try:
                status = self.post(url, body, host)
            except Exception as e:
                last = e
                if kind == "https" and _is_ssl_problem(e):
                    self.https_broken = True
                code = getattr(e, "code", None)
                if code in (400, 413):          # the server refused this batch: don't resend it
                    return len(body), "refused {}".format(code)
                if code == 429:
                    break
                continue
            if status == 200:
                self.transport = kind
                return len(body), None
            last = "HTTP {}".format(status)
        raise RuntimeError(str(last))

    def tick(self):
        """One round: read, then send what's queued. -> lines sent (or None when off)."""
        if self.stopped:
            return None
        cfg = self.cfg()
        if not enabled(cfg):
            self.queue.clear()
            return None
        secrets = secrets_of(cfg)
        new = [redact(l, secrets) for l in self.read_log()] + [redact(l, secrets) for l in self.read_exceptions()]
        self.queue += new
        if len(self.queue) > MAX_QUEUE:
            cut = len(self.queue) - MAX_QUEUE
            del self.queue[:cut]
            self.dropped += cut
        if not self.queue or self.now() < self.next_try:
            return 0
        batch = self.queue[:MAX_BATCH]
        was = self.transport
        try:
            n, refused = self.send(list(batch), cfg)
        except Exception:
            self.fail_streak += 1
            self.next_try = self.now() + min(60, INTERVAL * (2 ** min(self.fail_streak, 5)))
            return 0
        self.fail_streak = 0
        del self.queue[:len(batch)]
        self.sent_bytes += n
        if was != self.transport:
            _log_line("S4OM live log: sending over {}".format(self.transport))
        if self.sent_bytes >= SESSION_CAP:
            self.stopped = "5 MB sent"
            _log_line("S4OM live log: stopped after 5 MB this session")
        return len(batch)

def _is_ssl_problem(e):
    """No _ssl module, or certificates the game's Python can't check: HTTPS won't work this session.
    A plain network error is not one (it is tried again next time)."""
    if isinstance(e, ImportError):
        return True
    t = "{} {}".format(type(e).__name__, getattr(e, "reason", e)).lower()
    return "ssl" in t or "certificate" in t or "unknown url type: https" in t


def _log_line(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[{}] {}\n".format(time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


_shipper = None


def start(version="?"):
    """Called first thing from multimod/__init__.py (so the session's first lines are included)."""
    global _shipper
    if _shipper is not None or os.environ.get("S4OM_LIVE_LOG") == "0":   # tests set it
        return _shipper
    if str(version) == "source tree" and os.environ.get("S4OM_LIVE_LOG") != "1":
        return _shipper     # 12-06: our test rigs run from the source tree and were uploading sessions
    try:
        sh = Shipper()
        sh.version = str(version)[:60]
        _shipper = sh

        def run():
            while not sh.stopped:
                try:
                    sh.tick()
                except Exception as e:      # never let the log take the game down
                    _log_line("S4OM live log error: {}".format(e))
                time.sleep(INTERVAL)

        threading.Thread(target=run, name="s4om-live-log", daemon=True).start()
        on = enabled(sh.cfg())
        _log_line("S4OM live log: {} - this session's log goes to S4OM support (session {}; room codes and "
                  "tokens removed; \"live_log\": false in mp_launcher_config.json turns it off)".format(
                      "ON" if on else "OFF", sh.session[:8]))
    except Exception as e:
        _log_line("S4OM live log could not start: {}".format(e))
    return _shipper
