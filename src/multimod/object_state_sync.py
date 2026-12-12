# -*- coding: utf-8 -*-
"""S4OM object states: broken, dirty, repaired, burnt, spoiled... look the same on every PC.

The host's game is the truth (it runs the household's world). Every few seconds it reads the
states that players notice on lot objects (objects/components/state.py: state_component.items()
-> {ObjectState: ObjectStateValue}) and sends the ones that changed; joiners set the same value
on their copy (buy_sync maps ids of objects bought during play).
"""
import time

from multimod import network

CHECK_EVERY = 3.0
KEYWORDS = ("broken", "dirt", "clean", "burn", "spoil", "fresh", "fire", "repair", "wear", "puddle", "rot")
_sent = {}          # obj id -> {state guid: value guid} last sent
_last = 0.0
_last_full = 0.0
FULL_EVERY = 60.0


def interesting(name):
    """Pure (tested): states players can see (not the hundreds of internal ones)."""
    n = (name or "").lower()
    return any(k in n for k in KEYWORDS)


def read_states(obj):
    out = {}
    comp = getattr(obj, "state_component", None)
    if comp is None:
        return out
    for state, value in comp.items():
        try:
            if interesting(getattr(state, "__name__", "")):
                out[str(int(state.guid64))] = int(value.guid64)
        except Exception:
            continue
    return out


# 12-11 (S4MP parity) floor dust (Bust the Dust): one commodity per floor of the lot (DustService).
# It builds up slowly the same way on every PC; cleaning (or anything else) makes it jump. Whoever
# sees a jump sends the new value, everyone sets it - any player, not just the host.
DUST_EVERY = 3.0
DUST_JUMP = 3.0
_dust_seen = {}     # floor -> value last seen / applied
_dust_last = 0.0


def dust_jumps(prev, cur, jump=DUST_JUMP):
    """Pure (tested): floors whose dust moved by at least `jump` since the last look."""
    return {lvl: v for lvl, v in cur.items() if lvl in prev and abs(prev[lvl] - v) >= jump}


def _dust_commodity():
    try:
        from dust.dust_service import DustService
        return DustService.DUST_STATE_COMMODITY
    except Exception:
        return None


def _floors():
    import services
    lot = services.active_lot()
    return list(lot.lot_levels.values()) if lot is not None else []


def read_dust():
    com = _dust_commodity()
    out = {}
    if com is None:
        return out
    for lvl in _floors():
        tr = lvl.commodity_tracker
        if tr is not None and tr.has_statistic(com):
            out[int(lvl.level_index)] = float(tr.get_value(com))
    return out


def dust_tick(now=None):
    global _dust_last, _dust_seen
    now = now or time.time()
    if now - _dust_last < DUST_EVERY:
        return
    _dust_last = now
    if not ((network._is_host and network._clients) or network._client_socket is not None):
        _dust_seen = {}
        return
    try:
        cur = read_dust()
        jumps = dust_jumps(_dust_seen, cur)
        _dust_seen = cur
        if jumps:
            import services
            msg = {"type": "lot_dust", "levels": jumps, "zone": int(services.current_zone_id() or 0)}
            if network._is_host:
                network._broadcast(msg)
            else:
                network._send_json(network._client_socket, msg)
            network._log("lot_dust: sent {}".format(jumps))
    except Exception as e:
        network._log("lot_dust tick error: {}".format(e))


def on_dust(data):
    try:
        import services
        if data.get("zone") and int(data["zone"]) != int(services.current_zone_id() or 0):
            return
        com = _dust_commodity()
        if com is None:
            return
        levels = {int(k): float(v) for k, v in (data.get("levels") or {}).items()}
        for lvl in _floors():
            i = int(lvl.level_index)
            tr = lvl.commodity_tracker
            if i in levels and tr is not None and tr.has_statistic(com):
                tr.set_value(com, levels[i])
                _dust_seen[i] = levels[i]          # ours now - not a jump to send back
        network._log("lot_dust: applied {}".format(levels))
    except Exception as e:
        network._log("lot_dust apply error: {}".format(e))


# 12-11 (S4MP zone_modifier_sync parity) lot traits / lot challenges: picked in build mode on ONE PC
# (written into that zone's save data, applied when build mode closes), so they stayed there unless
# the build also changed walls (lot_live). Whoever sees the list change sends it; everyone sets the
# same list and lets the game apply it (enter/exit loots, object actions, schedules).
TRAITS_EVERY = 2.0
TRAITS_HEAL = 60.0
_traits_seen = {}   # zone id -> tuple of trait guids last seen / applied
_traits_last = 0.0
_traits_heal = 0.0


def traits_change(prev, cur):
    """Pure (tested): the list to send, or None (first look = everyone loaded the same save)."""
    if prev is None or tuple(prev) == tuple(cur):
        return None
    return list(cur)


def _zone_data(zone_id):
    import services
    return services.get_persistence_service().get_zone_proto_buff(int(zone_id))


def read_traits(zone_id):
    zd = _zone_data(zone_id)
    return tuple(int(t) for t in zd.lot_traits) if zd is not None else None


def _send(msg):
    if network._is_host:
        network._broadcast(msg)
    else:
        network._send_json(network._client_socket, msg)


def traits_tick(now=None):
    global _traits_last, _traits_seen, _traits_heal
    now = now or time.time()
    if now - _traits_last < TRAITS_EVERY:
        return
    _traits_last = now
    if not ((network._is_host and network._clients) or network._client_socket is not None):
        _traits_seen = {}
        return
    try:
        import services
        zid = int(services.current_zone_id() or 0)
        if not zid:
            return
        cur = read_traits(zid)
        if cur is None:
            return
        out = traits_change(_traits_seen.get(zid), cur)
        _traits_seen[zid] = cur
        heal = network._is_host and now - _traits_heal >= TRAITS_HEAL
        if out is not None or heal:
            _traits_heal = now if network._is_host else _traits_heal
            _send({"type": "lot_traits", "zone": zid, "traits": list(cur), "heal": out is None})
            if out is not None:
                network._log("lot_traits: sent {} for zone {}".format(out, zid))
    except Exception as e:
        network._log("lot_traits tick error: {}".format(e))


def on_traits(data):
    try:
        import services
        zid = int(data.get("zone") or 0)
        want = tuple(int(t) for t in (data.get("traits") or ()))
        zd = _zone_data(zid) if zid else None
        if zd is None:
            return
        have = tuple(int(t) for t in zd.lot_traits)
        _traits_seen[zid] = want              # ours now - not a change to send back
        if have == want:
            return
        if data.get("heal") and zid == int(services.current_zone_id() or 0):
            try:
                if services.current_zone().is_in_build_buy:
                    _traits_seen[zid] = have  # this player is editing right now - theirs goes out on change
                    return
            except Exception:
                pass
        zd.ClearField("lot_traits")
        for t in want:
            zd.lot_traits.append(t)
        if zid == int(services.current_zone_id() or 0):
            services.get_zone_modifier_service().check_for_and_apply_new_zone_modifiers(zid)
        network._log("lot_traits: zone {} {} -> {}".format(zid, list(have), list(want)))
    except Exception as e:
        network._log("lot_traits apply error: {}".format(e))


def tick(now=None):
    global _last
    now = now or time.time()
    dust_tick(now)
    traits_tick(now)
    if not network._is_host or not network._clients or now - _last < CHECK_EVERY:
        return
    _last = now
    global _last_full
    full = now - _last_full >= FULL_EVERY
    if full:
        _last_full = now
    try:
        from multimod import buy_sync
        batch = {}
        for obj in buy_sync._iter_lot_objects():
            st = read_states(obj)
            oid = int(obj.id)
            prev = _sent.get(oid)
            _sent[oid] = st
            if full and st:
                batch[str(buy_sync._wire_id(oid))] = st
            if prev is None or prev == st:
                continue                # first look = everyone loaded the same save
            changed = {k: v for k, v in st.items() if prev.get(k) != v}
            network._broadcast({"type": "object_state", "obj_id": buy_sync._wire_id(oid), "states": changed})
            network._log("object_state: {} {}".format(oid, changed))
        if batch:       # 12-11: everything once a minute - an object that broke on a joiner's PC only came back
            network._broadcast({"type": "object_state", "batch": batch})
    except Exception as e:
        network._log("object_state tick error: {}".format(e))


def reset():
    _sent.clear()


def process_message(data):
    if network._is_host:
        return
    if data.get("batch"):
        n = 0
        for oid, states in data["batch"].items():
            n += _apply_states(int(oid), states, quiet=True)
        if n:
            network._log("object_state: refresh fixed {} state(s)".format(n))
        return
    _apply_states(int(data.get("obj_id", 0)), data.get("states") or {})


def all_states(obj, limit=40):
    """Every state of an object ({state guid: value guid}) - sent with an action on it (interaction_sync)."""
    out = {}
    comp = getattr(obj, "state_component", None)
    if comp is None:
        return out
    try:
        for state, value in comp.items():
            if len(out) >= limit:
                break
            try:
                out[str(int(state.guid64))] = int(value.guid64)
            except Exception:
                continue
    except Exception:
        pass
    return out


def set_states(obj, states):
    """Set obj's states to `states` ({state guid: value guid}) where they differ. -> how many changed."""
    import services
    import sims4.resources
    if obj is None or getattr(obj, "state_component", None) is None:
        return 0
    n = 0
    mgr = services.get_instance_manager(sims4.resources.Types.OBJECT_STATE)
    for sg, vg in (states or {}).items():
        state, value = mgr.get(int(sg)), mgr.get(int(vg))
        if state is not None and value is not None and obj.has_state(state) and obj.get_state(state) is not value:
            obj.set_state(state, value, from_sync=True)
            n += 1
    return n


def _apply_states(oid, states, quiet=False):
    """-> how many states actually changed here."""
    n = 0
    try:
        from multimod import buy_sync
        obj = buy_sync._local_obj(oid)
        if obj is None or getattr(obj, "state_component", None) is None:
            return 0
        n = set_states(obj, states)
        if n and not quiet:
            network._log("object_state: applied {} on {}".format(states, obj.id))
    except Exception as e:
        network._log("object_state apply error: {}".format(e))
    return n


# ---------- testing ----------
try:
    import sims4.commands

    @sims4.commands.Command('mp_state_test', command_type=sims4.commands.CommandType.Live)
    def mp_state_test(_connection=None):
        """Testing: flip the first visible state (broken/dirty...) of a lot object to another value."""
        from multimod import buy_sync
        for obj in buy_sync._iter_lot_objects():
            comp = getattr(obj, "state_component", None)
            if comp is None:
                continue
            for state, value in list(comp.items()):
                vals = list(getattr(state, "values", ()) or ())
                if interesting(getattr(state, "__name__", "")) and len(vals) > 1:
                    new = next(v for v in vals if v is not value)
                    obj.set_state(state, new)
                    network._log("state test: {} {} {} -> {}".format(obj.id, state.__name__, value.__name__, new.__name__))
                    return
        network._log("state test: no object with a visible state")
except Exception:
    pass
