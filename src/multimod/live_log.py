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

12-06: earlier sessions too. mp_debug.log keeps every session, but only this session's lines were sent,
so a game that ended before its lines went out, and every session from before the live log, never
reached us. At start, the part of the log not sent yet (from where mp_live_log_state.json says we got
to, at most the last 1 MB) goes first, each line marked "[earlier] ". Lines written while "live_log"
was false are read and dropped, never sent later (before, turning it back on sent them).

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
BACKLOG_MAX = 1024 * 1024   # earlier, not yet sent part of mp_debug.log sent at start (at most)
BATCH_BYTES = 600 * 1024    # the server takes 1 MB a request
EARLIER = "[earlier] "

LOG_PATH = _userdir.sims_path("Mods", "mp_debug.log")
CFG_PATH = _userdir.sims_path("Mods", "mp_launcher_config.json")
STATE_NAME = "mp_live_log_state.json"    # next to mp_debug.log: how far the log has been sent / skipped

_TOKEN_RE = re.compile(r"\b[a-z0-9]{2,20}-[0-9a-f]{16}\b")
_CODE_RE = re.compile(r"(\bcode[=:] ?)[A-Z0-9]{6}\b")     # 12-06: older builds logged "code=Q8KT4L" (LAN rooms)
_USER_RE = re.compile(r"([A-Za-z]:[\\/]+Users[\\/]+)[^\\/\r\n\"']+", re.I)
# 12-17: a Mac player's folder went out as "/Users/<their name>/Documents/..." (the Windows pattern needs a
# drive letter); Linux/Proton homes too.
_HOME_RE = re.compile(r"((?:^|(?<=[\s'\"(=:,\[]))/(?:Users|home)/)[^/\r\n\"']+")


# ---------- pure helpers (tools/live_log_test.py) ----------
def redact(line, secrets=()):
    """Room code, relay token and user name (Windows, Mac, Linux home folder) out of one line."""
    for s in secrets:
        if s and len(s) >= 4:
            line = line.replace(s, "<removed>")
    line = _TOKEN_RE.sub("<token>", line)
    line = _CODE_RE.sub(r"\1<room>", line)
    line = _USER_RE.sub(r"\1<user>", line)
    line = _HOME_RE.sub(r"\1<user>", line)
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


def backlog_range(sent_to, size_at_start, max_bytes=BACKLOG_MAX):
    """Pure (tested). Byte range of mp_debug.log not sent yet. sent_to None = no state yet (first run);
    a sent_to past the start size = the log was cleared since."""
    lo = 0 if sent_to is None or sent_to > size_at_start else sent_to
    return max(lo, size_at_start - max_bytes), size_at_start


def take_batch(lines, max_lines, max_bytes=BATCH_BYTES):
    """Pure (tested). How many lines from the front fit in one request (at least one)."""
    n, size = 0, 0
    for l in lines[:max_lines]:
        size += len(l.encode("utf-8")) + 4
        if n and size > max_bytes:
            break
        n += 1
    return n


def expand_report_lines(lines):
    """Pure (tested). The game writes each report as ONE xml line with its traceback's line breaks escaped
    (&#13;&#10;); cut at MAX_LINE that lost the deepest frames and the error itself (12-13: a 'must be
    _resourceman.Key' report ended at transition_sequence.py). One line per traceback line instead."""
    out = []
    for l in lines:
        if "&#10;" in l or "&#13;" in l:
            l = l.replace("&#13;&#10;", "\n").replace("&#10;", "\n").replace("&#13;", "")
            out += [x for x in l.split("\n") if x.strip()]
        else:
            out.append(l)
    return out


_XML_WRAPPER = re.compile(r"^\s*(<\?xml[^>]*\?>|</?root>)\s*$")


def report_content(lines):
    """Pure (tested). The lines that say something: the game's xml wrapper lines (<?xml ...?>, <root>,
    </root>) don't. 12-14: each rewrite of lastException.txt added one lone </root>, logged as 4 reports."""
    return [l for l in lines if not _XML_WRAPPER.match(l)]


def new_exception_lines(prev, body):
    """Pure (tested). Index of the first line of `body` not sent yet. prev = (mtime, lines sent,
    first line) from the last send of this file, or None. A file that is shorter now or starts
    differently was rewritten: everything is new."""
    if not prev:
        return 0
    _m, n, first = prev
    if n <= len(body) and body and body[0] == first:
        return n
    return 0


class Shipper:
    """Reads new log lines and sends them. All state on one thread (its own)."""

    def __init__(self, log_path=LOG_PATH, cfg_path=CFG_PATH, sims_dir=None, post=None, now=time.time,
                 state_path=None):
        self.log_path = log_path
        self.cfg_path = cfg_path
        self.state_path = state_path or os.path.join(os.path.dirname(log_path), STATE_NAME)
        self.sims_dir = sims_dir if sims_dir is not None else _userdir.SIMS_DIR
        self.session = uuid.uuid4().hex
        self.started = now()
        self.now = now
        try:
            self.offset = os.path.getsize(log_path)
        except OSError:
            self.offset = 0
        self.start_size = self.offset
        self.backlog = None        # earlier lines, loaded on the first tick that is allowed to send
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

    def load_state(self):
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                v = json.load(f).get("sent_to")
            return int(v) if v is not None else None
        except Exception:
            return None

    def save_state(self, sent_to):
        try:
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"sent_to": int(sent_to), "at": int(time.time())}, f)
            os.replace(tmp, self.state_path)
        except Exception:
            pass

    def read_backlog(self, secrets=()):
        """The earlier, not yet sent part of the log, each line marked [earlier]."""
        lo, hi = backlog_range(self.load_state(), self.start_size)
        if hi <= lo:
            return []
        try:
            with open(self.log_path, "rb") as f:
                f.seek(lo)
                buf = f.read(hi - lo)
        except OSError:
            return []
        lines, _ = split_new(buf if buf.endswith(b"\n") else buf + b"\n")
        if lo > 0 and lines:
            lines = lines[1:]          # cut in the middle of a line
        lines = [l for l in lines if l.strip()]
        if not lines:
            return []
        head = "{}---- {} lines from before this session (earlier sessions in mp_debug.log not sent yet) ----".format(
            EARLIER, len(lines))
        return [head] + [EARLIER + redact(l, secrets) for l in lines] + [EARLIER + "---- end of earlier lines ----"]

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
            prev = self.seen_exc.get(n)
            if m < self.started - PREV_WINDOW or (prev is not None and prev[0] == m):
                continue
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read(400000)
            except OSError:
                continue
            body = [l for l in text.splitlines() if l.strip()]
            # 12-12: the game APPENDS reports to lastException.txt; each change used to send the whole
            # file again (one live log had the same report 156 times, 570 KB). Send only the new lines;
            # a file that was rewritten (shorter, or its start changed) goes again whole.
            start = new_exception_lines(prev, body)
            self.seen_exc[n] = (m, len(body), body[0] if body else "")
            new = expand_report_lines(body[start:])
            if start and not report_content(new):
                continue        # 12-14: only a closing </root> was added: no "1 new lines" report each time
            if not new:
                continue
            out.append("[{}] [lastException] the game wrote {} ({}){}".format(
                time.strftime("%H:%M:%S"), n,
                "{} lines".format(len(body)) if start == 0 else "{} new lines, {} in all".format(len(body) - start, len(body)),
                ", {} min before this session started (how the last one ended)".format(
                    max(1, int((self.started - m) / 60))) if m < self.started else ""))
            out += ["[lastException] " + l for l in new[:EXC_MAX_LINES]]
            if len(new) > EXC_MAX_LINES:
                out.append("[lastException] ... {} more lines".format(len(new) - EXC_MAX_LINES))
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
            self.read_log()                 # read and dropped: never sent later
            self.backlog = []
            self.save_state(self.offset)
            return None
        secrets = secrets_of(cfg)
        if self.backlog is None:
            self.backlog = self.read_backlog(secrets)
        new = [redact(l, secrets) for l in self.read_log()] + [redact(l, secrets) for l in self.read_exceptions()]
        self.queue += new
        if len(self.queue) > MAX_QUEUE:
            cut = len(self.queue) - MAX_QUEUE
            del self.queue[:cut]
            self.dropped += cut
        src = self.backlog if self.backlog else self.queue
        if not src or self.now() < self.next_try:
            return 0
        batch = src[:take_batch(src, MAX_BATCH)]
        was = self.transport
        try:
            n, refused = self.send(list(batch), cfg)
        except Exception:
            self.fail_streak += 1
            self.next_try = self.now() + min(60, INTERVAL * (2 ** min(self.fail_streak, 5)))
            return 0
        self.fail_streak = 0
        del src[:len(batch)]
        if not self.backlog and not self.queue and not self.rest:
            self.save_state(self.offset)    # everything read so far is sent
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
                try:
                    # 12-13: this thread runs on while a lot loads - it says when a load takes minutes.
                    from multimod import world_flow
                    world_flow.loading_watch()
                except Exception:
                    pass
                time.sleep(INTERVAL)

        threading.Thread(target=run, name="s4om-live-log", daemon=True).start()
        on = enabled(sh.cfg())
        _log_line("S4OM live log: {} - this session's log (and earlier lines of it not sent yet) goes to S4OM "
                  "support (session {}; room codes and tokens removed; \"live_log\": false in "
                  "mp_launcher_config.json turns it off)".format(
                      "ON" if on else "OFF", sh.session[:8]))
    except Exception as e:
        _log_line("S4OM live log could not start: {}".format(e))
    return _shipper
