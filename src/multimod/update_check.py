"""S4OM: tell players without the S4OM app that their mod is out of date.

2026-12-06: a player copied S4OM.ts4script into Mods by hand (no launcher, log says "auto-apply
skipped: no launcher config"). The launcher is what updates the mod, so she stayed on an old
build all day and kept hitting bugs fixed hours earlier. The mod only knows its own file hash,
so: read s4om.gg/download/latest.json once per game start (background thread) and if our hash is
neither the current release nor the current test build, tell the player once they're in a lot.

Players WITH the launcher are skipped: it swaps the mod itself before the game starts.
"""
import json
import os
import threading

from multimod import userdir as _userdir

URL_HTTPS = "https://s4om.gg/download/latest.json"
URL_HTTP = "http://relay.s4om.gg/download/latest.json"   # grey-cloud name; no _ssl in some game installs
TEST_HTTPS = "https://s4om.gg/download/latest-test.json"
HOST_HEADER = "s4om.gg"
UA = "S4OM-mod-update-check"
CFG_PATH = _userdir.sims_path("Mods", "mp_launcher_config.json")

_state = {"message": None, "told": False}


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


def message(info):
    v = (info or {}).get("mod_version") or "a newer version"
    return ("S4OM: your copy of the mod is out of date (latest is {}). Install the S4OM app from "
            "s4om.gg/download - it keeps the mod up to date by itself.".format(v))


def _get(url, host=None):
    import urllib.request
    headers = {"User-Agent": UA}
    if host:
        headers["Host"] = host
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def _fetch(https_url, http_fallback=None):
    try:
        return _get(https_url)
    except Exception:
        if not http_fallback:
            return None
    try:
        return _get(http_fallback, HOST_HEADER)
    except Exception:
        return None


def has_launcher(cfg_path=CFG_PATH):
    return os.path.isfile(cfg_path)


def run(build, log, fetch=_fetch, launcher=has_launcher):
    """Check once. Sets the message to show (or None). Returns it (tests)."""
    mine = own_hash(build)
    if not mine or launcher():
        return None
    latest = fetch(URL_HTTPS, URL_HTTP)
    if not latest:
        log("update check: couldn't read latest.json")
        return None
    test = fetch(TEST_HTTPS) if not is_current(mine, latest) else None
    if is_current(mine, latest, test):
        log("update check: mod is current ({})".format(latest.get("mod_version")))
        return None
    msg = message(latest)
    _state["message"] = msg
    log("update check: OUT OF DATE - running {}, latest {}".format(mine, latest.get("mod_version")))
    return msg


def start(build, log):
    if os.environ.get("S4OM_UPDATE_CHECK") == "0":     # tests
        return

    def go():
        try:
            run(build, log)
        except Exception as e:
            log("update check error: {}".format(e))

    threading.Thread(target=go, name="s4om-update-check", daemon=True).start()


def on_lot(notify):
    """First time in a lot: show the warning once."""
    if _state["message"] and not _state["told"]:
        _state["told"] = True
        notify(_state["message"])
