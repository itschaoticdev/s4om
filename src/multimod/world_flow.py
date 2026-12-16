# -*- coding: utf-8 -*-
"""Leaving the lot: Manage Worlds, the main menu, or travel the mod didn't start.

The game has no Python event for Manage Worlds - from Python it's just "this lot shut down
and no new one has loaded yet". Two game hooks cover it:

  Zone.on_teardown                          a player's lot is shutting down
  Zone.on_loading_screen_animation_finished a lot finished loading

Host leaves  -> joiners get "host_left" : notification + their clock is paused, so nobody plays
                on alone while the host is in Manage Worlds or loading somewhere
Host is back -> joiners get "host_back" : same lot -> carry on (host's speed comes with it);
                another lot -> the usual travel follow (lobby.on_host_zone_changed) takes them
Joiner leaves on their own (their Manage Worlds / main menu) -> the host and others are told;
                when they come back, desync repair puts them on the host's lot again.
"""
import time

from multimod import network

_hooked = False
_host_away_since = None
_following = False          # set while a travel_follow we started is moving us
_lot_up = False             # a lot finished loading since the last teardown
# 12-13: a lot that starts loading and never finishes (hang, or the player gives up) logged nothing at all -
# one player restarted 5 times in an hour, every log ended at the main menu. Start, slow and done are logged.
_loading = {"zone": 0, "since": 0.0, "told": 0}
LOAD_WARN_SECS = (60, 180, 600)


def on_lot_loading(zone_id, now=None):
    now = time.time() if now is None else now
    _loading.update(zone=zone_id, since=now, told=0)
    network._log("world_flow: lot {} starts loading".format(zone_id))


def _load_secs(now=None):
    if not _loading["since"]:
        return None
    return (time.time() if now is None else now) - _loading["since"]


def loading_watch(now=None):
    """Live-log thread, every few seconds: a load that takes long is logged at 1, 3 and 10 minutes."""
    secs = _load_secs(now)
    if secs is None:
        return None
    told = _loading["told"]
    if told < len(LOAD_WARN_SECS) and secs >= LOAD_WARN_SECS[told]:
        _loading["told"] = told + 1
        network._log("world_flow: lot {} still loading after {:.0f} s (stuck on the loading screen? a broken "
                     "script mod often stops it - see mod health)".format(_loading["zone"], secs))
        return secs
    return None


def _my_name():
    try:
        return str((network._load_launcher_config() or {}).get("name") or "A player")[:16]
    except Exception:
        return "A player"


def _in_session():
    return bool(network._clients) or network._client_socket is not None


def _zone_id():
    try:
        import services
        return int(services.current_zone_id() or 0)
    except Exception:
        return 0


def _send(msg):
    if network._is_host:
        network._broadcast(msg)
    elif network._client_socket is not None:
        network._send_json(network._client_socket, msg)


# ---------- our own lot ----------
def on_lot_teardown(zone_id):
    global _lot_up
    network._log("world_flow: lot {} teardown (session={}, host={})".format(zone_id, _in_session(), network._is_host))
    if not _lot_up:
        # 12-12: players whose lot never loads (broken mods raise during the load) only ever logged "teardown":
        # no update install, no notices. Say so, and log what failed to load.
        network._log("world_flow: lot {} shut down before it finished loading - often a broken script mod "
                     "(the game's lastException file says which)".format(zone_id))
        try:
            from multimod import mod_health
            mod_health.on_failed_load()
        except Exception as e:
            network._log("world_flow: mod health failed: {}".format(e))
    secs = _load_secs()
    if secs is not None and not _lot_up:
        network._log("world_flow: lot {} gave up loading after {:.0f} s".format(_loading["zone"], secs))
    _loading.update(zone=0, since=0.0, told=0)
    _lot_up = False
    try:
        from multimod import buy_sync
        buy_sync.lot_down()         # unloading isn't "selling everything" (ticket #4)
    except Exception as e:
        network._log("world_flow: buy hold failed: {}".format(e))
    if not _in_session():
        return
    if network._is_host:
        network._log("world_flow: host left lot {}".format(zone_id))
        _send({"type": "host_left", "zone": zone_id})
    elif not _following:
        network._log("world_flow: left lot {} on my own".format(zone_id))
        _send({"type": "player_left_lot", "name": _my_name(), "zone": zone_id})


def on_lot_loaded(zone_id):
    global _following, _lot_up
    _following = False
    _lot_up = True
    secs = _load_secs()
    if secs is not None:
        network._log("world_flow: lot {} took {:.0f} s to load".format(zone_id, secs))
    _loading.update(zone=0, since=0.0, told=0)
    network._log("world_flow: lot {} loaded (session={})".format(zone_id, _in_session()))
    try:
        from multimod import api
        api.emit("lot_loaded", zone_id)
    except Exception:
        pass
    try:
        from multimod import capture
        capture.census("lot {} loaded".format(zone_id))
    except Exception as e:
        network._log("capture census error: {}".format(e))
    try:
        from multimod import buy_sync
        buy_sync.lot_up()           # this lot's objects = baseline, not purchases (ticket #4)
    except Exception as e:
        network._log("world_flow: buy baseline failed: {}".format(e))
    try:
        # 12-15: a pool copy without water kept in the save (Damian + brook) - solo too, where no tick runs
        from multimod import buy_sync
        buy_sync.scrub_dry_pools(force=True)
    except Exception as e:
        network._log("world_flow: pool check failed: {}".format(e))
    try:
        # fork 2026-10-26: test rig - read mp_cmd.json before any session (dev_console only;
        # players' behaviour unchanged: the tick still starts when they host or join)
        if (network._load_launcher_config() or {}).get("dev_console") is True:
            from multimod import core_hooks
            core_hooks.install_on_tick_hook()
    except Exception as e:
        network._log("world_flow: dev tick failed: {}".format(e))
    try:
        # 12-11: a downloaded self-update was only installed from the network tick's "lot status changed", which never
        # runs in a solo game - 0 of 14 solo sessions that downloaded one installed it (same for the out-of-date
        # notice). Every lot load installs it now; solo shows the message directly (the queue drains on that tick).
        from multimod import update_check
        update_check.on_lot(network._notify if _in_session() else network._notify_now)
    except Exception as e:
        network._log("world_flow: update install failed: {}".format(e))
    try:
        from multimod import join_request
        join_request.on_lot_loaded()    # 12-13: drop-in requests that came while this lot loaded
    except Exception as e:
        network._log("world_flow: join request ask failed: {}".format(e))
    first_lot_notices()
    if not _in_session():
        start_solo_notice_pump()
        return
    if network._is_host:
        try:
            from multimod import clock_sync
            speed = clock_sync.shareable_speed(clock_sync.get_current_speed() or 1)
        except Exception:
            speed = 1
        network._log("world_flow: host back on lot {} (speed {})".format(zone_id, speed))
        _send({"type": "host_back", "zone": zone_id, "speed": speed})


# ---------- first-lot notices, also in a solo game ----------
# 12-12: mod_conflicts / mod_health / howto_tip ran only from the network tick's "lot status changed",
# and the notice queue only drained there - neither runs in a solo game, where 200 of 246 sessions were
# (the how-to tip is for solo players only). Now every lot load calls them (each says its piece once per
# game start), and in a solo game a 1 s real-time alarm drains the queue for PUMP_SECS, spaced as usual.
PUMP_MS = 1000
PUMP_SECS = 120.0


class _PumpOwner(object):
    pass


_pump_owner = _PumpOwner()
_pump = {"handle": None, "until": 0.0}


def first_lot_notices():
    for name in ("mod_conflicts", "mod_health", "howto_tip"):
        try:
            mod = __import__("multimod." + name, fromlist=[name])
            mod.on_lot(notify=network._notify)
        except Exception as e:
            network._log("world_flow: {} notice failed: {}".format(name, e))


def pump_step(now=None):
    """One pump tick: pop-ups held back while the lot loaded go into the queue once a Sim is active, then
    the next one is shown. Returns False when the pump should stop (nothing left, or time is up)."""
    now = time.time() if now is None else now
    try:
        if network._pending_notifs and network._has_active_sim():
            network._flush_pending_notifs()
        network._drain_notifs()
    except Exception as e:
        network._log("world_flow: notice pump: {}".format(e))
        return False
    if now > _pump["until"]:
        return False
    return bool(network._notif_q or network._pending_notifs)


def _pump_cb(_handle):
    if not pump_step() or _in_session():      # in a session the network tick drains the queue
        stop_solo_notice_pump()


def start_solo_notice_pump(add_alarm=None):
    _pump["until"] = time.time() + PUMP_SECS
    if _pump["handle"] is not None or not (network._notif_q or network._pending_notifs):
        return False
    try:
        if add_alarm is None:
            import alarms
            from date_and_time import TimeSpan
            add_alarm = lambda cb: alarms.add_alarm_real_time(_pump_owner, TimeSpan(PUMP_MS), cb, repeating=True,
                                                              cross_zone=True)
        _pump["handle"] = add_alarm(_pump_cb)
        return True
    except Exception as e:
        network._log("world_flow: notice pump not started: {}".format(e))
        return False


def stop_solo_notice_pump(cancel=None):
    h, _pump["handle"] = _pump["handle"], None
    if h is None:
        return
    try:
        if cancel is None:
            import alarms
            cancel = alarms.cancel_alarm
        cancel(h)
    except Exception as e:
        network._log("world_flow: notice pump stop: {}".format(e))


# ---------- messages ----------
def on_host_left(data):
    global _host_away_since
    _host_away_since = time.time()
    try:
        from multimod import clock_sync
        clock_sync.apply_remote_clock(0)
    except Exception as e:
        network._log("world_flow pause: {}".format(e))
    network._notify("S4OM: the host left the lot (Manage Worlds, the main menu or travel). "
                    "Your game is paused - you'll follow them when they're back.")


def on_host_back(data):
    global _host_away_since, _following
    _host_away_since = None
    hz = int(data.get("zone") or 0)
    if hz and hz != _zone_id():
        # the host's own zone-change check sends travel_follow (lobby.on_host_zone_changed) -
        # just don't report our coming teardown as "left on my own"
        _following = True
        network._notify("S4OM: the host is on another lot - taking you there.")
        return
    try:
        from multimod import clock_sync
        clock_sync.apply_remote_clock(int(data.get("speed", 1)))
    except Exception as e:
        network._log("world_flow resume: {}".format(e))
    network._notify("S4OM: the host is back - carry on!")


def on_player_left(data):
    network._notify("S4OM: {} left the lot - they'll be brought back when they return."
                    .format(str(data.get("name", "A player"))[:16]))


def handle(mtype, data):
    {"host_left": on_host_left, "host_back": on_host_back,
     "player_left_lot": on_player_left}[mtype](data)


# ---------- hooks ----------
def install():
    global _hooked
    if _hooked:
        return
    import zone as zone_mod
    Zone = zone_mod.Zone
    if not getattr(Zone.on_teardown, "_s4om_patched", False):
        orig_down = Zone.on_teardown

        def on_teardown(self, *args, **kwargs):
            try:
                on_lot_teardown(int(getattr(self, "id", 0) or 0))
            except Exception as e:
                network._log("world_flow teardown: {}".format(e))
            return orig_down(self, *args, **kwargs)
        on_teardown._s4om_patched = True
        Zone.on_teardown = on_teardown
    # (skipped if a game patch renames it: the other two hooks don't depend on it)
    if hasattr(Zone, "start_services") and not getattr(Zone.start_services, "_s4om_patched", False):
        orig_start = Zone.start_services

        def start_services(self, *args, **kwargs):
            try:
                on_lot_loading(int(getattr(self, "id", 0) or 0))
            except Exception as e:
                network._log("world_flow loading: {}".format(e))
            return orig_start(self, *args, **kwargs)
        start_services._s4om_patched = True
        Zone.start_services = start_services
    if not getattr(Zone.on_loading_screen_animation_finished, "_s4om_patched", False):
        orig_up = Zone.on_loading_screen_animation_finished

        def on_loaded(self, *args, **kwargs):
            # 12-12: ours runs even when the game's (or another mod's wrapper) raises - before, an error there
            # skipped the update install and every first-lot notice.
            try:
                return orig_up(self, *args, **kwargs)
            finally:
                try:
                    on_lot_loaded(int(getattr(self, "id", 0) or 0))
                except Exception as e:
                    network._log("world_flow loaded: {}".format(e))
        on_loaded._s4om_patched = True
        Zone.on_loading_screen_animation_finished = on_loaded
    _hooked = True
    network._log("world_flow: lot leave/arrive hooks installed")


try:
    install()
except Exception as _e:
    network._log("world_flow: hook failed: {}".format(_e))
