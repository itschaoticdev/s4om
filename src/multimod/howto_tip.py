"""How to start co-op, for players without the S4OM app.

12-12: 218 of 246 live logs (10-12 Dec) said "auto-apply skipped: no launcher config" - the S4OM app
was never used with that Sims folder (its mp_launcher_config.json stays once written) - and only 20
of those ever hosted or joined. Nothing in the game said how: mp_host / mp_join were only in the docs.
At the first lot of a game start, while not in a session, S4OM now says it once; at most MAX_SHOWN
game starts in all (counted in a small file next to mp_debug.log), so solo players are not nagged.
"""
import json
import os
import sys

from multimod import network

MAX_SHOWN = 3
STATE_PATH = os.path.join(os.path.dirname(network.LOG_PATH), "mp_tips_state.json")

CONSOLE_KEYS = "Cmd+Shift+C" if sys.platform == "darwin" else "Ctrl+Shift+C"
TIP = ("S4OM is on. To play together: one of you types mp_host in the cheat console (" + CONSOLE_KEYS + ") and "
       "S4OM says which address to give your friend, who types mp_join and that address. "
       "Easier: the free S4OM app from s4om.gg - Host / Join buttons and room codes.")


def should_show(has_app_config, in_session, shown):
    """Pure (tested)."""
    return not has_app_config and not in_session and shown < MAX_SHOWN


def _load(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return int(json.load(f).get("howto_shown", 0))
    except Exception:
        return 0


def _save(path, shown):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"howto_shown": shown}, f)
    except Exception as e:
        network._log("howto tip: could not save {}: {}".format(path, e))


def _in_session():
    t = getattr(network, "_network_thread", None)
    return bool(t is not None and t.is_alive())


_done = [False]


def on_lot(path=None, has_config=None, in_session=None, notify=None):
    """First lot of this game start: maybe show the tip (once)."""
    if _done[0]:
        return False
    _done[0] = True
    path = path or STATE_PATH
    if has_config is None:
        has_config = os.path.isfile(network.LAUNCHER_CONFIG_PATH)
    if in_session is None:
        in_session = _in_session()
    shown = _load(path)
    if not should_show(has_config, in_session, shown):
        return False
    _save(path, shown + 1)
    network._log("howto tip: shown ({} of {})".format(shown + 1, MAX_SHOWN))
    (notify or network._notify)(TIP)
    return True
