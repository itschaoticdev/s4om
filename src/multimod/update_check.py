"""S4OM: tell players without the S4OM app that their mod is out of date.

2026-12-06: a player copied S4OM.ts4script into Mods by hand (no launcher, log says "auto-apply
skipped: no launcher config"). The launcher is what updates the mod, so she stayed on an old
build all day and kept hitting bugs fixed hours earlier. The mod only knows its own file hash,
so: read s4om.gg/download/latest.json once per game start (background thread) and if our hash is
neither the current release nor the current test build, tell the player once they're in a lot.

Players WITH the launcher are skipped: it swaps the mod itself before the game starts.

12-06 (0.7.6.3): every player in that evening's logs had no launcher, so a notice was all they got and
fixes reached nobody. Now the mod updates itself: it downloads mod_url, checks the file's full
SHA-256 against latest.json's mod_sha256 (background thread), and at the next lot entry (main thread)
puts it in place of its own .ts4script. The game reads modules out of that file on first import, so
any module of ours not imported yet is imported first - a file swapped under it would break a later
import. The new version runs at the next game start.
"""
import hashlib
import json
import os
import sys
import importlib
import threading
import time
try:   # 12-13: imported here, not from the update thread (an import there met another mod's import
    import winreg as _winreg   # hook mid-change: "dictionary changed size during iteration" - cache not seeded)
except Exception:
    _winreg = None

from multimod import userdir as _userdir

URL_HTTPS = "https://s4om.gg/download/latest.json"
URL_HTTP = "http://relay.s4om.gg/download/latest.json"   # grey-cloud name; no _ssl in some game installs
TEST_HTTPS = "https://s4om.gg/download/latest-test.json"
HOST_HEADER = "s4om.gg"
UA = "S4OM-mod-update-check"
CFG_PATH = _userdir.sims_path("Mods", "mp_launcher_config.json")

_state = {"message": None, "told": False, "pending": None, "log": None}


def own_hash(build):
    """'S4OM.ts4script sha256 aa09ba654d08' -> 'aa09ba654d08'; None for source tree / unknown."""
    parts = str(build or "").split()
    if len(parts) >= 3 and parts[-2] == "sha256" and len(parts[-1]) >= 8:
        return parts[-1].lower()
    return None


def is_current(mine, *infos):
    """Pure (tested): True if our short hash matches the mod_sha256 of any of the given latest.json dicts.
    True also when nothing could be compared (never nag on missing data)."""
    known = [str((i or {}).get("mod_sha256") or "").lower() for i in infos]
    known = [k for k in known if k]
    if not mine or not known:
        return True
    return any(k.startswith(mine) for k in known)


def message(info, launcher=False, platform=None):
    v = (info or {}).get("mod_version") or "a newer version"
    # 12-17: the S4OM app is Windows-only - a Mac player stuck on an old build was told to install it.
    if not launcher and (platform or sys.platform) != "win32":
        return ("S4OM: your copy of the mod is out of date (latest is {}). Download s4om.gg/download/S4OM.ts4script "
                "and put it in your Mods folder in place of the old S4OM.ts4script.".format(v))
    if launcher:
        return ("S4OM: your copy of the mod is out of date (latest is {}). Start the game from the S4OM app - "
                "it updates the mod before the game starts.".format(v))
    return ("S4OM: your copy of the mod is out of date (latest is {}). Install the S4OM app from "
            "s4om.gg/download - it keeps the mod up to date by itself.".format(v))


def updated_message(info):
    v = (info or {}).get("mod_version") or "a newer version"
    return "S4OM updated itself to {}. Restart the game to use it.".format(v)


def archive_path(path=None):
    """The .ts4script this module runs from, or None (source tree)."""
    p = path or __file__
    while p and not os.path.isfile(p):
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent
    return p if p and p.lower().endswith(".ts4script") else None


def modules_in(archive):
    """Dotted module names inside the archive ('multimod/sync.pyc' -> 'multimod.sync')."""
    import zipfile
    out = []
    with zipfile.ZipFile(archive) as z:
        for n in z.namelist():
            if n.endswith((".pyc", ".py")):
                m = n.rsplit(".", 1)[0].replace("/", ".")
                out.append(m[:-len(".__init__")] if m.endswith(".__init__") else m)
    return out


def not_loaded(names, loaded=None):
    """Pure (tested): the names not yet imported."""
    loaded = sys.modules if loaded is None else loaded
    return [n for n in names if n not in loaded]


def shadowed(name, archive, loaded=None):
    """Pure (tested): is this module's top package already loaded from somewhere other than our archive?
    12-13/12-14: games whose own Python has a ctypes package (no util module in it) loaded that one, so our
    bundled ctypes.util could never be imported ("No module named 'ctypes.util'") and every self-update was
    refused as "still not loaded: ctypes.util" (build 2a788055: 10 starts in a night). A module that can't come
    from our file is never read from it, so replacing the file can't break it."""
    loaded = sys.modules if loaded is None else loaded
    top = loaded.get(name.split(".")[0])
    if top is None:
        return False
    where = [str(w) for w in (list(getattr(top, "__path__", None) or []) or [getattr(top, "__file__", None)]) if w]
    if not where:
        return False        # nothing tells where it came from: treat it as ours
    arch = os.path.normcase(os.path.abspath(archive))
    return not any(os.path.normcase(os.path.abspath(w)).startswith(arch) for w in where)


def cant_load_here(e, names):
    """Pure (tested): did this import fail because something outside our file is missing in this game?
    12-15/12-16: on a Mac the game's Python has no _ctypes, so our bundled ctypes can never import and every
    self-update was refused as "still not loaded: ctypes, ctypes._endian, ..." (build 9a4e6ec1: 7 starts). A
    module that can't load in this game is never read from our file, so replacing the file can't break it."""
    missing = getattr(e, "name", None) if isinstance(e, ImportError) else None
    if not missing:
        return False
    tops = set(n.split(".")[0] for n in names)
    return missing not in names and missing.split(".")[0] not in tops


def download_verified(url, want_sha, get_bytes):
    """Pure-ish (tested): the bytes at url if their sha256 is want_sha (full, 64 hex), else None."""
    want = str(want_sha or "").lower()
    if len(want) != 64 or not url:
        return None
    data = get_bytes(url)
    if not data or hashlib.sha256(data).hexdigest() != want:
        return None
    return data


def _raw_http_get(url, host=HOST_HEADER, timeout=60):
    """12-13 Willi: some game installs have neither _ssl ("unknown url type: https") nor the idna codec, so even
    the plain-http fallback died in getaddrinfo ("unknown encoding: idna" - a str host name is idna-encoded).
    This one resolves the name as BYTES (no codec) and speaks HTTP/1.0 over a bare socket. Returns the body."""
    import socket
    if not url.startswith("http://"):
        raise ValueError("http only")
    rest = url[len("http://"):]
    name, _, path = rest.partition("/")
    addr = socket.getaddrinfo(name.encode("ascii"), 80, socket.AF_INET, socket.SOCK_STREAM)[0][4]
    # not create_connection: it looks the address up again as a str (idna); connect() takes an ASCII IP as is
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(addr)
        s.sendall("GET /{} HTTP/1.0\r\nHost: {}\r\nUser-Agent: {}\r\nConnection: close\r\n\r\n".format(
            path, host, UA).encode("ascii"))
        chunks = []
        while True:
            c = s.recv(65536)
            if not c:
                break
            chunks.append(c)
    finally:
        s.close()
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].split()
    if len(status) < 2 or status[1] != b"200":
        raise IOError("HTTP {}".format(status[1].decode("ascii", "replace") if len(status) > 1 else "?"))
    return body


def read_resumable(open_at, chunk=65536, max_opens=12, max_stalls=2):
    """Pure (tested): the whole body, resuming with a Range request when the connection drops mid-file.
    12-15: players on slow links (China) hit the 60 s read timeout part-way through the mod (131072 of 430860
    bytes), so the self-update said "download failed" and they stayed on an old build (nginx log: 5 cut
    downloads since 12-13, all 128 KiB multiples). open_at(offset) opens the URL - with "Range: bytes=offset-"
    when offset > 0 - and returns a response (status, headers.get, read, close). None when it never completes."""
    import re
    buf = bytearray()
    stalls = 0
    for _ in range(max_opens):
        start = len(buf)
        total = None
        clean = False
        try:
            r = open_at(start)
            try:
                status = getattr(r, "status", None) or r.getcode()
                if status == 206:
                    m = re.match(r"bytes (\d+)-\d+/(\d+)", r.headers.get("Content-Range") or "")
                    if not m or int(m.group(1)) != start:
                        return None         # a range we didn't ask for: don't stitch it on
                    total = int(m.group(2))
                elif status == 200:
                    del buf[:]              # server ignored the Range: the whole file again
                    n = str(r.headers.get("Content-Length") or "")
                    total = int(n) if n.isdigit() else None
                else:
                    return None
                while True:
                    c = r.read(chunk)
                    if not c:
                        break
                    buf += c
                clean = True
            finally:
                try:
                    r.close()
                except Exception:
                    pass
        except Exception:
            pass
        if total is not None and len(buf) >= total:
            return bytes(buf[:total])
        if total is None and clean:
            return bytes(buf)               # no length to check against: a clean end is the end
        stalls = 0 if len(buf) > start else stalls + 1
        if stalls >= max_stalls:
            return None
    return None


def _open_at(url, headers, offset, timeout=60):
    import urllib.request
    h = dict(headers)
    if offset:
        h["Range"] = "bytes={}-".format(offset)
    return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)


def _get_bytes(url):
    data = read_resumable(lambda o: _open_at(url, {"User-Agent": UA}, o))
    if data is not None:
        return data
    if url.startswith("https://s4om.gg/"):          # no _ssl in some game installs: the grey-cloud name
        http_url = "http://relay.s4om.gg/" + url[len("https://s4om.gg/"):]
        data = read_resumable(lambda o: _open_at(http_url, {"User-Agent": UA, "Host": HOST_HEADER}, o))
        if data is not None:
            return data
        try:
            return _raw_http_get(http_url)
        except Exception:
            return None
    return None


def launcher_cache_dir():
    """The S4OM app's mod cache (s4om_launcher.mod_cache_dir)."""
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "S4OM", "mod")


APP_UNINSTALL_KEY = "/".join(("Software", "Microsoft", "Windows", "CurrentVersion", "Uninstall",
                              "{7D3B6E2A-54F1-4C8E-9A0B-53344F4D0001}_is1")).replace("/", chr(92))


def installed_app_version():
    """The installed S4OM app's version from its uninstall entry (Inno Setup's DisplayVersion), or "".
    12-12: Axelnev + Ptitlu's app never reaches s4om.gg (no app requests from their IP, ever), so its cache had
    no mod.json and the self-update labelled the file with latest.json's app version (0.7.6). Their 0.7.5 app
    only takes a cached mod whose "launcher" is exactly its own version, so it put its packed 0.7.5.8 back."""
    if sys.platform != "win32":
        return ""
    winreg = _winreg
    if winreg is None:
        return ""
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, APP_UNINSTALL_KEY) as k:
                v = str(winreg.QueryValueEx(k, "DisplayVersion")[0] or "").strip()
                if v and all(x.isdigit() for x in v.split(".")):
                    return v
        except Exception:
            continue
    return ""


def seed_launcher_cache(latest, data, log, cache_dir=None):
    """12-10 (Axelnev + Ptitlu, both back on 0.7.5.8 the day after 0.7.6.14 had installed itself): the S4OM
    app copies ITS mod into Mods at every start whenever the files differ - its cached update, else the copy
    packed inside the app - so a mod that updated itself was put back to the app's older one each time. The
    verified new file goes into the app's cache too, with the app version the cache already names (else the
    app version from latest.json), so the app's next start installs this one. Returns True when written."""
    _json = json
    d = cache_dir or launcher_cache_dir()
    try:
        meta_p = os.path.join(d, "mod.json")
        old = {}
        try:
            with open(meta_p, encoding="utf-8") as f:
                old = _json.load(f) or {}
        except (OSError, ValueError):
            pass
        app = str(installed_app_version() or old.get("launcher") or (latest or {}).get("version") or "")
        if not app:
            return False
        vt = lambda v: tuple(int(x) for x in str(v).split(".") if x.isdigit())
        if vt(app) < vt((latest or {}).get("mod_min_launcher") or "0"):
            return False                      # that app can't run this mod: leave its cache alone
        os.makedirs(d, exist_ok=True)
        tmp = os.path.join(d, "S4OM.ts4script.download")
        with open(tmp, "wb") as f:
            f.write(data)
        _replace_retry(tmp, os.path.join(d, "S4OM.ts4script"))
        with open(meta_p + ".tmp", "w", encoding="utf-8") as f:
            _json.dump({"sha256": str(latest.get("mod_sha256") or "").lower(), "launcher": app,
                        "mod_version": latest.get("mod_version", ""), "at": int(time.time()),
                        "by": "mod self-update"}, f)
        _replace_retry(meta_p + ".tmp", meta_p)
        log("self-update: the S4OM app's mod cache now has {} too (app {})".format(latest.get("mod_version"), app))
        return True
    except Exception as e:
        log("self-update: couldn't update the app's mod cache: {}".format(e))
        return False


def prepare_update(latest, log, archive=None, get_bytes=_get_bytes):
    """Background thread: download + verify. Returns (latest, data, archive) or None."""
    archive = archive or archive_path()
    url = (latest or {}).get("mod_url") or ""
    if not archive or not url.startswith("https://s4om.gg/"):
        return None
    data = download_verified(url, latest.get("mod_sha256"), get_bytes)
    if data is None:
        log("self-update: download failed or the file's hash did not match - not installed")
        return None
    log("self-update: {} downloaded and verified ({} bytes); installed at the next lot entry".format(
        latest.get("mod_version"), len(data)))
    if not seed_launcher_cache(latest, data, log):
        time.sleep(1.0)   # 12-13: one retry - a passing RuntimeError (another mod's import hook) left the app's cache old
        seed_launcher_cache(latest, data, log)
    save_pending(latest, data, _state.get("mine"), log)
    return (latest, data, archive)


# 12-12: players who start the game, sit in the main menu and quit (or crash while loading) never reach a
# lot, so "installed at the next lot entry" never happened: one player made 11 starts on ce78f9d7 in a day,
# each one downloading the update again. The verified file is also kept on disk with the hash of the build
# it replaces, and the next start installs it when the main menu shows (main thread, game fully loaded).
PENDING_NAME = "selfupdate.ts4script"
PENDING_META = "selfupdate.json"


def _replace_retry(src, dst, tries=4, wait=1.0):
    """os.replace that waits out a file another process holds for a moment (12-17: WinError 32 on the fresh
    .tmp, the app's own cache write or an antivirus scan in the same second). Other errors raise at once."""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except OSError as e:
            if getattr(e, "winerror", None) not in (5, 32) or i == tries - 1:
                raise
            time.sleep(wait)


def save_pending(latest, data, replaces, log, cache_dir=None):
    """Keep the verified file for the next start. Returns True when written."""
    if not replaces or not data:
        return False
    d = cache_dir or launcher_cache_dir()
    try:
        os.makedirs(d, exist_ok=True)
        tmp = os.path.join(d, PENDING_NAME + ".tmp")
        with open(tmp, "wb") as f:
            f.write(data)
        _replace_retry(tmp, os.path.join(d, PENDING_NAME))
        meta = {"sha256": str((latest or {}).get("mod_sha256") or "").lower(),
                "mod_version": (latest or {}).get("mod_version", ""), "replaces": str(replaces).lower()}
        with open(os.path.join(d, PENDING_META + ".tmp"), "w", encoding="utf-8") as f:
            json.dump(meta, f)
        _replace_retry(os.path.join(d, PENDING_META + ".tmp"), os.path.join(d, PENDING_META))
        return True
    except Exception as e:
        log("self-update: couldn't keep the update for the next start: {}".format(e))
        return False


def clear_pending(cache_dir=None):
    d = cache_dir or launcher_cache_dir()
    for n in (PENDING_NAME, PENDING_META):
        try:
            os.remove(os.path.join(d, n))
        except OSError:
            pass


def load_pending(mine, archive, cache_dir=None):
    """The kept update as (latest, data, archive) when it was downloaded to replace exactly the build we
    run (mine = our 12-hex hash) and the file still has its sha256; None otherwise. A kept file for another
    build (the player put a newer one in by hand, or this one is already the update) is removed."""
    d = cache_dir or launcher_cache_dir()
    try:
        with open(os.path.join(d, PENDING_META), encoding="utf-8") as f:
            meta = json.load(f) or {}
    except (OSError, ValueError):
        return None
    mine = str(mine or "").lower()
    want = str(meta.get("sha256") or "")
    ok = bool(mine) and archive and str(meta.get("replaces") or "") == mine and len(want) == 64
    data = None
    if ok:
        try:
            with open(os.path.join(d, PENDING_NAME), "rb") as f:
                data = f.read()
        except OSError:
            data = None
        ok = data is not None and hashlib.sha256(data).hexdigest() == want
    if not ok:
        clear_pending(d)
        return None
    return ({"mod_version": meta.get("mod_version", ""), "mod_sha256": want}, data, archive)


def install_update(pending, log, loaded=None, import_module=importlib.import_module):
    """Main thread: import what's left of our modules, then replace our file. True when done."""
    latest, data, archive = pending
    try:
        names = modules_in(archive)
    except Exception as e:
        log("self-update: can't read our own file: {}".format(e))
        return False
    loaded = sys.modules if loaded is None else loaded
    unloadable = set()
    for n in not_loaded(names, loaded):
        if shadowed(n, archive, loaded):
            continue
        try:
            import_module(n)
        except Exception as e:
            if cant_load_here(e, names):
                unloadable.add(n)
                log("self-update: {} can't load in this game ({}) - not a reason to wait".format(n, e))
            else:
                log("self-update: importing {} first failed: {}".format(n, e))
    missing = [n for n in not_loaded(names, loaded) if not shadowed(n, archive, loaded) and n not in unloadable]
    if missing:
        log("self-update: not installed - still not loaded: {}".format(", ".join(missing[:8])))
        return False
    tmp = archive + ".new"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, archive)
    except Exception as e:
        log("self-update: couldn't replace {}: {}".format(os.path.basename(archive), e))
        try:
            os.remove(tmp)
        except Exception:
            pass
        return False
    log("self-update: installed {} ({} bytes, sha256 {}) - runs at the next game start".format(
        latest.get("mod_version"), len(data), str(latest.get("mod_sha256"))[:12]))
    return True


def _get(url, host=None):
    import urllib.request
    headers = {"User-Agent": UA}
    if host:
        headers["Host"] = host
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


_last_error = [""]     # why the last fetch failed (logged with "couldn't read latest.json")


def _fetch(https_url, http_fallback=None):
    try:
        return _get(https_url)
    except Exception as e:
        _last_error[0] = "https: {}".format(" ".join(str(e).split())[:120])
        if not http_fallback:
            return None
    try:
        return _get(http_fallback, HOST_HEADER)
    except Exception as e:
        _last_error[0] += "; http: {}".format(" ".join(str(e).split())[:120])
    try:
        data = json.loads(_raw_http_get(http_fallback, HOST_HEADER, timeout=15).decode("utf-8"))
        _last_error[0] = ""
        return data
    except Exception as e:
        _last_error[0] += "; raw: {}".format(" ".join(str(e).split())[:120])
        return None


RETRY_AFTER = (60, 300)    # 12-12: 24 sessions never checked again after one failed read at start-up


def has_launcher(cfg_path=CFG_PATH):
    return os.path.isfile(cfg_path)


def run(build, log, fetch=_fetch, launcher=has_launcher, updater=None):
    """Check once. Sets the message to show (or None). Returns it (tests)."""
    # 12-09: the launcher skip left players stuck who once used the app (mp_launcher_config.json stays) but
    # start the game from Steam/EA: 4 of them on 0.7.5.12 / 0.7.6.10 while 0.7.6.11 was out. The launcher
    # updates the mod before a game it starts, so a launcher start is current here and nothing happens.
    mine = own_hash(build)
    if not mine:
        return None
    _state["mine"] = mine
    latest = fetch(URL_HTTPS, URL_HTTP)
    if not latest:
        log("update check: couldn't read latest.json{}".format(" ({})".format(_last_error[0]) if _last_error[0] else ""))
        _last_error[0] = ""
        _state["failed"] = True
        return None
    _state["failed"] = False
    test = fetch(TEST_HTTPS) if not is_current(mine, latest) else None
    if is_current(mine, latest, test):
        log("update check: mod is current ({})".format(latest.get("mod_version")))
        return None
    log("update check: OUT OF DATE - running {}, latest {}".format(mine, latest.get("mod_version")))
    msg = message(latest, launcher())
    _state["message"] = msg
    if updater is not None:
        try:
            _state["pending"] = updater(latest, log)
        except Exception as e:
            log("self-update error: {}".format(e))
    return msg


def start(build, log):
    _state["log"] = log
    if os.environ.get("S4OM_UPDATE_CHECK") == "0":     # tests
        return

    def go():
        for wait in (0,) + RETRY_AFTER:
            if wait:
                time.sleep(wait)
                log("update check: trying again")
            try:
                run(build, log, updater=None if os.environ.get("S4OM_SELF_UPDATE") == "0" else prepare_update)
            except Exception as e:
                log("update check error: {}".format(e))
                _state["failed"] = True
            if not _state.get("failed"):
                return

    threading.Thread(target=go, name="s4om-update-check", daemon=True).start()


def installed_version():
    """The S4OM version installed this run for the next game start ("" if none)."""
    return str(_state.get("installed") or "")


def on_menu(build, installer=install_update, cache_dir=None, archive=None):
    """Main menu (main thread): install this session's download, or the one kept from an earlier start.
    True when installed."""
    log = _state["log"] or (lambda m: None)
    pending, _state["pending"] = _state["pending"], None
    try:
        if not pending:
            arch = archive or archive_path()
            pending = load_pending(own_hash(build), arch, cache_dir) if arch else None
            if pending:
                log("self-update: {} kept from an earlier start; installing it now".format(pending[0].get("mod_version")))
        if pending and installer(pending, log):
            clear_pending(cache_dir)
            _state["installed"] = pending[0].get("mod_version") or "a newer version"
            _state["message"] = updated_message(pending[0])
            _state["told"] = False
            return True
    except Exception as e:
        log("self-update error: {}".format(e))
    return False


def on_lot(notify, installer=install_update):
    """Lot entry (main thread): install a downloaded update, then show the message once."""
    pending, _state["pending"] = _state["pending"], None
    if pending:
        log = _state["log"] or (lambda m: None)
        try:
            if installer(pending, log):
                clear_pending()
                _state["installed"] = pending[0].get("mod_version") or "a newer version"
                _state["message"] = updated_message(pending[0])
                _state["told"] = False
        except Exception as e:
            log("self-update error: {}".format(e))
    if _state["message"] and not _state["told"]:
        _state["told"] = True
        notify(_state["message"])
