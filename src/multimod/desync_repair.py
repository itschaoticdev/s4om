# -*- coding: utf-8 -*-
"""S4OM desync auto-repair.

The host is the source of truth. Every CHECK_EVERY seconds it broadcasts a small
"state_check": its lot, game speed, household money, where every Sim stands, and a
checksum of the furniture on the lot. Each joiner compares that with its own game and
quietly fixes what drifted:

  - game speed       -> applied straight away (host decides the speed)
  - wrong lot        -> follows the host (same native travel as travel_follow)
  - money            -> host's value, once the difference held still for two checks
                        (a purchase in flight must not be undone)
  - a Sim in the wrong place -> snapped to the host's spot, once the Sim stood still
                        at the host for two checks (walking Sims are never touched)
  - furniture        -> checksum differs for two checks: ask the host for its object
                        list and move every object that's out of place back

Only furniture that exists on both PCs can be fixed this way; walls/floors (build mode)
aren't synced by S4OM, so those differences are just reported once.

Position keyframes (sync.py) fix the other half: every player re-sends their exact
position every few seconds, so one lost delta never leaves a Sim drifting.

Command: mp_repair  - show what was repaired this session / force a check now.
"""
import json
import time
import zlib

try:
    import sims4.commands
except Exception:          # test stubs
    sims4 = None

from multimod import network

CHECK_EVERY = 10.0
SIM_TOLERANCE = 1.5        # metres: closer than this is "the same spot"
SIM_STILL = 0.3            # host-side movement between checks that still counts as standing still
FUNDS_TOLERANCE = 50       # same threshold money_sync uses
OBJ_POS_TOLERANCE = 0.05
OBJ_ROT_TOLERANCE = 0.035  # ~2 degrees
OBJ_LIST_COOLDOWN = 60.0
MAX_OBJECTS = 3000

_last_check = 0.0
_seq = 0
_prev = None               # previous state_check from the host (joiner side)
_sim_strikes = {}          # sim_id -> consecutive mismatches
_funds_seen = None         # (host_funds, local_funds) from the last check that disagreed
_zone_strikes = 0
_obj_strikes = 0
_last_obj_req = 0.0
_reported_missing = False
_repairs = {"speed": 0, "zone": 0, "funds": 0, "sims": 0, "objects": 0, "checks": 0}


# ---------- state readers (safe outside the game: they return None/empty) ----------
def _zone_id():
    try:
        import services
        return services.current_zone_id()
    except Exception:
        return None


def _speed():
    try:
        from multimod import menus
        if menus.in_build_mode():
            return None      # paused for build mode: not a speed to copy or correct
    except Exception:
        pass
    try:
        from multimod import clock_sync
        s = clock_sync.get_current_speed()
        return int(s) if s is not None else None
    except Exception:
        return None


def _funds():
    try:
        from multimod import money_sync
        return money_sync.collect_snapshot()
    except Exception:
        return None


def _sims():
    try:
        from multimod import sync
        return {str(k): v for k, v in sync.collect_snapshot().items()}
    except Exception:
        return {}


def collect_objects():
    """[[obj_id, x, y, z, rot], ...] for the movable objects on this lot (buy_sync's view)."""
    out = []
    try:
        from multimod import buy_sync
        # 12-10 (macho + Judith): an object the host bought is placed here under a NEW id (buy_sync._remote_ids:
        # host id -> ours), so every synced purchase counted as "1 only at the host, 1 only here" for good and
        # the digest never matched. A joiner reports such objects under the host's id; the host's ids are the
        # reference, so the host reports its own.
        to_host = {} if network._is_host else {int(l): int(h) for h, l in getattr(buy_sync, "_remote_ids", {}).items()}
        for obj in buy_sync._iter_lot_objects():
            st = buy_sync._obj_state(obj)
            oid = getattr(obj, "id", 0)
            if st is None or not oid:
                continue
            if len(st) > 9 and st[9] is not None:
                continue            # in a slot / a Sim's hands: follows its parent, a spot would unslot it
            oid = to_host.get(int(oid), int(oid))
            out.append([int(oid), round(st[0], 2), round(st[1], 2), round(st[2], 2), round(st[3], 3)])
            if len(out) >= MAX_OBJECTS:
                break
    except Exception:
        pass
    out.sort()
    return out


def objects_digest(objs):
    """Count + CRC over ids and coarse positions (coarse so float noise doesn't trip it)."""
    coarse = [[o[0], round(o[1], 1), round(o[2], 1), round(o[3], 1), round(o[4], 1)] for o in objs]
    return [len(objs), zlib.crc32(json.dumps(coarse, separators=(",", ":")).encode()) & 0xFFFFFFFF]


# ---------- host ----------
def host_tick(now=None):
    """Called from the main-thread housekeeping tick on the host."""
    global _last_check, _seq
    if not network._is_host or not network._clients:
        return
    now = now or time.time()
    if now - _last_check < CHECK_EVERY:
        return
    _last_check = now
    try:
        from multimod import lobby
        if lobby.is_travel_active():
            return
    except Exception:
        pass
    _seq += 1
    msg = {"type": "state_check", "seq": _seq, "ts": now, "zone": _zone_id(), "speed": _speed(),
           "funds": _funds(), "sims": _sims(), "objs": objects_digest(collect_objects()),
           "me": _my_sim_id(), "taken": _taken_by_joiners()}
    network._broadcast(msg)


def on_obj_list_req(sender_pid):
    if not network._is_host or sender_pid not in network._clients:
        return
    objs = collect_objects()
    network._send_json(network._clients[sender_pid][0], {"type": "obj_list", "objs": objs, "ts": time.time()})
    network._log("desync: sent object list ({} objects) to pid {}".format(len(objs), sender_pid))


# ---------- joiner ----------
def _dist(a, b):
    return sum((float(a[i]) - float(b[i])) ** 2 for i in range(3)) ** 0.5


def _my_sim_id():
    try:
        from multimod import sync
        sid = sync._get_my_sim_id()
        return str(sid) if sid is not None else None
    except Exception:
        return None


def _taken_by_joiners():
    """Host: {sim id: player id} for the Sims joiners are playing (ids as strings, like 'sims')."""
    try:
        from multimod import dialog_router
        return {str(s): int(p) for s, p in dialog_router._owners.items() if p not in (None, 0)}
    except Exception:
        return {}


def pick_free_sim(household, taken, allowed=None):
    """First household Sim nobody else is playing (and this player may control). Pure."""
    free = pick_free_sims(household, taken, allowed)
    return free[0] if free else None


def pick_free_sims(household, taken, allowed=None):
    """Every household Sim nobody else is playing (and this player may control), in order. Pure."""
    taken = {str(t) for t in taken}
    pool = [str(s) for s in household if allowed is None or int(s) in set(int(a) for a in allowed)]
    return [sid for sid in pool if sid not in taken]


def skewer_order(sims):
    """Pure (tested): [(sim_id, selectable, human)] -> ids the player can be switched to, people first.
    12-12 (players b156447f/bf398261, 0.7.6.37): the joiner was moved off the host's Sim onto the family
    dog - the game refuses pets (and babies, Sims away) unless they can be picked in the Sim bar: FAILED,
    and both players kept playing the same Sim."""
    ok = [(sid, human) for sid, selectable, human in sims if selectable]
    return [sid for sid, human in ok if human] + [sid for sid, human in ok if not human]


def _household_on_lot():
    """Household Sims that are on this lot right now (ids as strings)."""
    try:
        import services
        hh = services.active_household()
        if hh is None:
            return []
        sims = []
        for si in hh.sim_info_gen():
            if not si.is_instanced():
                continue
            try:
                selectable = bool(si.get_is_enabled_in_skewer(consider_active_sim=False))
            except Exception:
                selectable = True
            sims.append((str(int(si.sim_id)), selectable, bool(getattr(si, "is_human", True))))
        return skewer_order(sims)
    except Exception:
        return []


def _switch_to(sid):
    try:
        import services
        client = services.client_manager().get_first_client()
        return bool(client is not None and client.set_active_sim_by_id(int(sid)))
    except Exception as e:
        network._log("desync: switch to sim {} failed: {}".format(sid, e))
        return False


def same_sim(data, me, household=None, switch=None, allowed="auto", my_pid="auto"):
    """Joiner: the host (or another joiner) is playing the Sim we have selected. Loading the
    host's save selects the host's Sim, and nothing moved the joiner off it - both players then
    gave the same Sim orders, the host stopped reporting it and the joiner ignored the host's
    actions for it: the 'really bad desync' a new pair gets on their first try (ticket #5).
    After two checks in a row, switch to a free household Sim. Returns the new id, '' when no
    Sim is free (player is told), or None when nothing was wrong."""
    global _same_strikes, _same_told
    host_me = data.get("me")
    if my_pid == "auto":
        my_pid = network._my_player_id
    owners = data.get("taken") or {}
    if not isinstance(owners, dict):
        owners = {}
    taken = set(str(s) for s, p in owners.items() if p != my_pid)     # my own entry is me
    if host_me is not None:
        taken.add(str(host_me))
    if me is None or str(me) not in taken:
        _same_strikes = 0
        return None
    _same_strikes += 1
    if _same_strikes < 2:
        return None
    _same_strikes = 0
    if allowed == "auto":
        try:
            from multimod import control
            allowed = control.allowed_for(control._my_name(), control._household_ids())
        except Exception:
            allowed = None
    frees = pick_free_sims(household if household is not None else _household_on_lot(), taken | {str(me)}, allowed)
    who = "the host" if str(me) == str(host_me) else "another player"
    free, ok = None, False
    for cand in frees:
        free = cand
        ok = (switch or _switch_to)(cand)
        if ok:
            break
    if not ok:
        if not _same_told:
            _same_told = True
            network._log("desync: same Sim as {} ({}) and no free Sim to move to{}".format(
                who, me, " ({} refused)".format(len(frees)) if frees else ""))
            network._notify("You and {} are controlling the same Sim - that makes the game go out "
                            "of sync. Pick a different Sim, or add one to the household.".format(who))
        return ""
    network._log("desync: same Sim as {} ({}) -> switched to {} ({}{})".format(
        who, me, free, "ok" if ok else "FAILED", "" if len(frees) < 2 else ", {} tried".format(frees.index(free) + 1)))
    if ok:
        network._notify("{} is playing that Sim, so S4OM switched you to another one in the "
                        "household.".format(who[0].upper() + who[1:]))
    return free if ok else ""


_same_strikes = 0
_same_told = False


SNAP_GIVE_UP = 300.0
OBJ_IDLE_BACKOFF = 600.0
_obj_backoff_until = 0.0
_last_host_zone = None


def placed(pos):
    """A Sim at the world origin isn't really on the lot (hidden, at work, still spawning).
    fork 2026-11-27: a player's log snapped the host's Sim 604 m to the host's spot every 20 s,
    68 times - it was at (0,0,0) here and the move never took."""
    try:
        return abs(float(pos[0])) + abs(float(pos[2])) > 1.0
    except Exception:
        return False


def snap_useless(history, sid, dist):
    """Pure (tested). True once two snaps in a row left the Sim just as far off."""
    h = history.setdefault(sid, [])
    h.append(round(float(dist), 1))
    del h[:-3]
    return len(h) >= 3 and max(h) - min(h) < 0.5


_snap_history = {}         # sim id -> distances seen when we decided to snap
_snap_given_up = {}        # sim id -> don't snap before this time


def _snap_sim(sid, pos):
    try:
        from multimod import sync
        sync.process_snapshot({sid: pos})
        sync._delta_base[int(sid)] = list(pos)
        sync._remote_targets.pop(int(sid), None)
    except Exception as e:
        network._log("desync: snap sim {} failed: {}".format(sid, e))


def on_state_check(data, local=None):
    """Compare the host's state with ours and repair. `local` lets tests inject our state."""
    global _prev, _funds_seen, _zone_strikes, _obj_strikes, _last_obj_req
    if network._is_host:
        return []
    try:
        from multimod import lobby
        if lobby.is_travel_active():
            _prev = None
            return []
    except Exception:
        pass
    _repairs["checks"] += 1
    loc = local or {"zone": _zone_id(), "speed": _speed(), "funds": _funds(), "sims": _sims(),
                    "objs": None, "me": _my_sim_id()}
    fixed = []

    # lot first: if we're somewhere else nothing else is comparable
    hz, lz = data.get("zone"), loc.get("zone")
    global _last_host_zone, _obj_backoff_until, _same_told
    if hz != _last_host_zone:
        _last_host_zone = hz                 # new lot / re-sync: per-lot give-ups start over
        _snap_history.clear()
        _snap_given_up.clear()
        _obj_backoff_until = 0.0
        _same_told = False
    if hz is not None and lz is not None and hz != lz:
        _zone_strikes += 1
        if _zone_strikes >= 2:
            _zone_strikes = 0
            _repairs["zone"] += 1
            fixed.append("zone")
            network._log("desync: on zone {} but host is on {} - following".format(lz, hz))
            try:
                from multimod import lobby
                lobby.on_travel_follow({"zone_id": hz})
            except Exception as e:
                network._log("desync: follow failed: {}".format(e))
        _prev = data
        return fixed
    _zone_strikes = 0

    try:
        if same_sim(data, loc.get("me"), household=loc.get("household"), switch=loc.get("switch")):
            fixed.append("same_sim")
    except Exception as e:
        network._log("desync: same-Sim check error: {}".format(e))

    hs, ls = data.get("speed"), loc.get("speed")
    if hs is not None and ls is not None and hs != ls:
        try:
            from multimod import clock_sync
            clock_sync.apply_remote_clock(int(hs))
        except Exception:
            pass
        _repairs["speed"] += 1
        fixed.append("speed")

    hf, lf = data.get("funds"), loc.get("funds")
    if isinstance(hf, int) and isinstance(lf, int) and abs(hf - lf) > FUNDS_TOLERANCE:
        if _funds_seen == (hf, lf):          # same disagreement twice in a row = real drift
            try:
                from multimod import money_sync
                money_sync.process_message({"type": "money_sync", "funds": hf})
            except Exception:
                pass
            _repairs["funds"] += 1
            fixed.append("funds")
            _funds_seen = None
        else:
            _funds_seen = (hf, lf)
    else:
        _funds_seen = None

    prev_sims = (_prev or {}).get("sims") or {}
    me = loc.get("me")
    now = time.time()
    for sid, hpos in (data.get("sims") or {}).items():
        lpos = (loc.get("sims") or {}).get(sid)
        if sid == me or lpos is None or hpos is None or not placed(lpos) or not placed(hpos):
            _sim_strikes.pop(sid, None)
            continue
        if _snap_given_up.get(sid, 0) > now:
            continue
        still = sid in prev_sims and _dist(prev_sims[sid], hpos) < SIM_STILL
        if still and _dist(hpos, lpos) > SIM_TOLERANCE:
            _sim_strikes[sid] = _sim_strikes.get(sid, 0) + 1
            if _sim_strikes[sid] >= 2:
                if snap_useless(_snap_history, sid, _dist(hpos, lpos)):
                    _snap_given_up[sid] = now + SNAP_GIVE_UP
                    _sim_strikes.pop(sid, None)
                    network._log("desync: sim {} is {:.1f}m off and snapping didn't move it - "
                                 "leaving it for {:.0f} min".format(sid, _dist(hpos, lpos), SNAP_GIVE_UP / 60))
                    continue
                _snap_sim(sid, hpos)
                _sim_strikes.pop(sid, None)
                _repairs["sims"] += 1
                fixed.append("sim:" + sid)
                network._log("desync: sim {} was {:.1f}m off - snapped to host".format(sid, _dist(hpos, lpos)))
        else:
            _sim_strikes.pop(sid, None)
            if _dist(hpos, lpos) <= SIM_TOLERANCE:
                _snap_history.pop(sid, None)        # back in sync - a later drift starts fresh

    hd = data.get("objs")
    ld = loc.get("objs") if loc.get("objs") is not None else objects_digest(collect_objects())
    if hd and ld and list(hd) != list(ld):
        _obj_strikes += 1
        now = time.time()
        if (_obj_strikes >= 2 and now - _last_obj_req > OBJ_LIST_COOLDOWN and now > _obj_backoff_until
                and network._client_socket is not None):
            _obj_strikes = 0
            _last_obj_req = now
            network._send_json(network._client_socket, {"type": "obj_list_req", "ts": now})
            fixed.append("objects?")
    else:
        _obj_strikes = 0

    if any(f in ("zone", "funds") or f.startswith("sim:") for f in fixed):
        network._log("desync: repaired {}".format(", ".join(fixed)))
    _prev = data
    return fixed


_loading_skips = 0
_small_since = None
LOADING_GRACE = 120     # s: a joiner's lot fills up for a while after it says it is loaded


def still_loading(n_host, n_mine, now, since):
    """Pure (tested). (loading?, new since). 12-09 (Ptitlu): the 12-06 guard only skipped 0 objects here; 11 s
    after the lot loaded Ptitlu had 1 of the host's 349, so it logged "348 only at the host" and waited 10 min.
    Far fewer objects than the host (under a tenth) counts as still loading for LOADING_GRACE seconds; a lot
    that really is that empty (the host built there, this save didn't) is reported after that."""
    small = n_host > 0 and n_mine < max(1, n_host // 10)
    if not small:
        return False, None
    if since is None:
        since = now
    return now - since < LOADING_GRACE, since


def on_obj_list(data, local=None, apply=None):
    """Host's object list arrived: move every shared object that's out of place."""
    global _reported_missing
    if network._is_host:
        return 0
    host = {o[0]: o for o in (data.get("objs") or [])[:MAX_OBJECTS] if isinstance(o, list) and len(o) == 5}
    mine = {o[0]: o for o in (local if local is not None else collect_objects())}
    # 12-06: a joiner whose lot was still loading got the host's list, saw 0 objects here, logged
    # "N only at the host" and then backed off for 10 minutes - so the real check never ran. Skip
    # it while loading; the state check asks for the list again once the lot is up.
    global _small_since
    loading, _small_since = still_loading(len(host), len(mine), time.time(), _small_since)
    if local is None and loading:
        global _loading_skips
        _loading_skips += 1
        if _loading_skips in (1, 10, 100):
            network._log("desync: host's object list came while this lot is still loading - checked again once it's loaded")
        return 0
    if apply is None:
        from multimod import buy_sync
        apply = buy_sync.process_message
    moved = 0
    for oid, h in host.items():
        m = mine.get(oid)
        if m is None:
            continue
        off = _dist(h[1:4], m[1:4]) > OBJ_POS_TOLERANCE or abs(h[4] - m[4]) > OBJ_ROT_TOLERANCE
        if off:
            apply({"type": "object_pos", "obj_id": oid, "x": h[1], "y": h[2], "z": h[3], "rot": h[4]})
            moved += 1
    only_host = len(set(host) - set(mine))
    only_me = len(set(mine) - set(host))
    if moved:
        _repairs["objects"] += moved
        network._notify("S4OM fixed {} piece{} of furniture that had drifted out of sync".format(
            moved, "" if moved == 1 else "s"))
    if (only_host or only_me) and not _reported_missing:
        _reported_missing = True
        network._log("desync: {} objects only at the host, {} only here (new purchases / build mode "
                     "aren't synced - reload the host's save to match)".format(only_host, only_me))
    network._log("desync: object repair moved {} (host {}, here {})".format(moved, len(host), len(mine)))
    # fork 2026-11-27: nothing to move means the difference is objects that exist on one PC only
    # (build mode / new buys) - asking again every minute just re-sent the whole list (a player's
    # host sent 1,100 objects 43 times). Ask again in 10 minutes, or after a re-sync.
    global _obj_backoff_until
    _obj_backoff_until = time.time() + OBJ_IDLE_BACKOFF if moved == 0 else 0.0
    return moved


def summary():
    r = _repairs
    return ("Desync checks: {checks}. Repaired - speed {speed}, lot {zone}, money {funds}, "
            "Sims {sims}, furniture {objects}.").format(**r)


def reset():
    global _same_strikes, _same_told
    global _last_check, _seq, _prev, _funds_seen, _zone_strikes, _obj_strikes, _last_obj_req, _reported_missing
    _last_check, _seq, _prev, _funds_seen, _zone_strikes, _obj_strikes, _last_obj_req = 0.0, 0, None, None, 0, 0, 0.0
    _reported_missing = False
    _same_strikes, _same_told = 0, False
    _sim_strikes.clear()
    _snap_history.clear()
    _snap_given_up.clear()
    global _obj_backoff_until
    _obj_backoff_until = 0.0
    for k in _repairs:
        _repairs[k] = 0


if sims4 is not None:
    @sims4.commands.Command('mp_repair', command_type=sims4.commands.CommandType.Live)
    def mp_repair(_connection=None):
        out = sims4.commands.CheatOutput(_connection)
        global _last_check
        if network._is_host:
            _last_check = 0.0
            host_tick()
            out("Sent a desync check to everyone. " + summary())
        else:
            if network._client_socket is not None:
                network._send_json(network._client_socket, {"type": "obj_list_req", "ts": time.time()})
            out("Asked the host for a full furniture check. " + summary())
