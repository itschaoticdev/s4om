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


def tick(now=None):
    global _last
    now = now or time.time()
    dust_tick(now)
    if not network._is_host or not network._clients or now - _last < CHECK_EVERY:
        return
    _last = now
    try:
        from multimod import buy_sync
        for obj in buy_sync._iter_lot_objects():
            st = read_states(obj)
            oid = int(obj.id)
            prev = _sent.get(oid)
            _sent[oid] = st
            if prev is None or prev == st:
                continue                # first look = everyone loaded the same save
            changed = {k: v for k, v in st.items() if prev.get(k) != v}
            network._broadcast({"type": "object_state", "obj_id": buy_sync._wire_id(oid), "states": changed})
            network._log("object_state: {} {}".format(oid, changed))
    except Exception as e:
        network._log("object_state tick error: {}".format(e))


def reset():
    _sent.clear()


def process_message(data):
    if network._is_host:
        return
    try:
        import services
        import sims4.resources
        from multimod import buy_sync
        obj = buy_sync._local_obj(int(data.get("obj_id", 0)))
        if obj is None or getattr(obj, "state_component", None) is None:
            return
        mgr = services.get_instance_manager(sims4.resources.Types.OBJECT_STATE)
        for sg, vg in (data.get("states") or {}).items():
            state, value = mgr.get(int(sg)), mgr.get(int(vg))
            if state is not None and value is not None and obj.has_state(state):
                obj.set_state(state, value, from_sync=True)
        network._log("object_state: applied {} on {}".format(data.get("states"), obj.id))
    except Exception as e:
        network._log("object_state apply error: {}".format(e))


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
