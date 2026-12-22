# -*- coding: utf-8 -*-
"""S4OM lot decorations (Seasons holiday / everyday decorations) - the same on every PC. 12-22.

A decoration box (or the phone / mailbox "Decorate" menu) runs an interaction on the Sim's own
player's PC, and its elements call LotDecorationService directly:
    apply_decoration_for_holiday(decoration, location, holiday_id)   one spot (roof, fence, windows...)
    remove_decoration_for_holiday(location, holiday_id)
    reset_decoration_to_holiday_default(holiday_id)
    decorate_zone_for_holiday(zone_id, holiday_id_or_None, preset)    put all up / take all down
So a joiner's decorations only showed on their own screen and never reached the host's save
(S4MP fixed the same thing for their joiners in 2026.13.0, 12-20).

Each of the four calls, when made by this PC's own game, goes out as "lot_deco"; every other PC
runs the same call (decoration guid64 + DecorationLocation value + holiday id). The host also sends
its lot's decoration state ("lot_deco_state") when it changes and every 2 minutes, so a missed
message or a joiner who arrived later is corrected. No Seasons (no lot_decoration_service) = off.
"""
import time

from multimod import network

STATE_EVERY = 120.0       # host: full state at least this often
CHECK_EVERY = 10.0        # host: look for a change this often
_applying = False         # running another PC's change: don't send it back
_installed = False
_last_check = 0.0
_last_state = 0.0
_last_sent = None


# ---------- pure (tested) ----------
def state_key(decorated, deco_type, custom):
    """Comparable form of a lot's decorations: (decorated, type id, sorted (location, guid) pairs)."""
    return (bool(decorated), int(deco_type or 0), tuple(sorted((int(l), int(g)) for l, g in custom or ())))


def plan_heal(mine, host):
    """Joiner: our state_key vs the host's -> list of steps to match it.
    ("zone", holiday_or_None) puts the right set up / takes it down; ("apply", loc, guid, holiday) and
    ("remove", loc, holiday) fix single spots."""
    steps = []
    if mine == host:
        return steps
    m_dec, m_type, m_custom = mine
    h_dec, h_type, h_custom = host
    if m_dec != h_dec or m_type != h_type:
        steps.append(("zone", h_type if h_dec else None))
        m_custom = ()               # a new set starts from its defaults
    want, have = dict(h_custom), dict(m_custom)
    for loc in sorted(set(have) - set(want)):
        steps.append(("remove", loc, h_type))
    for loc in sorted(want):
        if have.get(loc) != want[loc]:
            steps.append(("apply", loc, want[loc], h_type))
    return steps


def wire_call(op, zone, holiday, location=None, decoration=None, preset=None):
    return {"type": "lot_deco", "op": op, "zone": int(zone or 0),
            "holiday": None if holiday is None else int(holiday),
            "loc": None if location is None else int(location),
            "deco": None if decoration is None else int(decoration),
            "preset": None if preset is None else int(preset)}


# ---------- the game ----------
def in_session():
    return (network._is_host and bool(network._clients)) or network._client_socket is not None


def _svc():
    import services
    f = getattr(services, "lot_decoration_service", None)
    return f() if f else None


def _send(msg):
    if network._is_host:
        network._broadcast(msg)
    else:
        network._send_json(network._client_socket, msg)


def _guid(x):
    return getattr(x, "guid64", None) if x is not None else None


def _loc_value(loc):
    return int(getattr(loc, "value", loc))


def install():
    """Wrap the four LotDecorationService calls. False when the game has no Seasons."""
    global _installed
    if _installed:
        return True
    if _svc() is None:
        return False
    from lot_decoration.lot_decoration_service import LotDecorationService as S
    if getattr(S, "_s4om_deco", False):
        _installed = True
        return True
    real_apply = S.apply_decoration_for_holiday
    real_remove = S.remove_decoration_for_holiday
    real_reset = S.reset_decoration_to_holiday_default
    real_zone = S.decorate_zone_for_holiday

    def _out(msg):
        try:
            if not _applying and in_session():
                _send(msg)
                network._log("lot deco: sent {} (spot {}, decoration {})".format(msg["op"], msg["loc"], msg["deco"]))
        except Exception as e:
            network._log("lot deco: send failed: {}".format(e))

    def _zone_now():
        import services
        return services.current_zone_id()

    def apply_decoration_for_holiday(self, decoration_resource, decoration_location, holiday_id):
        r = real_apply(self, decoration_resource, decoration_location, holiday_id)
        _out(wire_call("apply", _zone_now(), holiday_id, _loc_value(decoration_location), _guid(decoration_resource)))
        return r

    def remove_decoration_for_holiday(self, decoration_location, holiday_id):
        r = real_remove(self, decoration_location, holiday_id)
        _out(wire_call("remove", _zone_now(), holiday_id, _loc_value(decoration_location)))
        return r

    def reset_decoration_to_holiday_default(self, holiday_id):
        r = real_reset(self, holiday_id)
        _out(wire_call("reset", _zone_now(), holiday_id))
        return r

    def decorate_zone_for_holiday(self, zone_id, holiday_id, preset_override=None):
        r = real_zone(self, zone_id, holiday_id, preset_override=preset_override)
        _out(wire_call("zone", zone_id, holiday_id, preset=_guid(preset_override)))
        return r

    S.apply_decoration_for_holiday = apply_decoration_for_holiday
    S.remove_decoration_for_holiday = remove_decoration_for_holiday
    S.reset_decoration_to_holiday_default = reset_decoration_to_holiday_default
    S.decorate_zone_for_holiday = decorate_zone_for_holiday
    S._s4om_deco = True
    _installed = True
    network._log("lot deco: sync installed")
    return True


def _resources():
    import services
    from sims4.resources import Types
    return (services.get_instance_manager(Types.LOT_DECORATION),
            services.get_instance_manager(Types.LOT_DECORATION_PRESET))


def _run(op, zone, holiday, loc=None, deco=None, preset=None):
    """Run one decoration call here, as another PC's change. -> True when it ran."""
    global _applying
    import services
    from lot_decoration.lot_decoration_enums import DecorationLocation
    svc = _svc()
    if svc is None:
        return False
    if op in ("apply", "remove", "reset") and int(zone or 0) != int(services.current_zone_id() or 0):
        return False                # those change the lot we are on: another lot's change isn't ours to make
    decos, presets = _resources()
    _applying = True
    try:
        if op == "apply":
            d = decos.get(int(deco or 0))
            if d is None:
                network._log("lot deco: decoration {} not in this game (missing pack?)".format(deco))
                return False
            svc.apply_decoration_for_holiday(d, DecorationLocation(int(loc)), holiday)
        elif op == "remove":
            svc.remove_decoration_for_holiday(DecorationLocation(int(loc)), holiday)
        elif op == "reset":
            svc.reset_decoration_to_holiday_default(holiday)
        elif op == "zone":
            p = presets.get(int(preset)) if preset else None
            svc.decorate_zone_for_holiday(int(zone), holiday, preset_override=p)
        else:
            return False
        return True
    finally:
        _applying = False


def on_msg(data, sender_pid=None):
    try:
        if not install():
            return
        if _run(data.get("op"), data.get("zone"), data.get("holiday"), data.get("loc"), data.get("deco"), data.get("preset")):
            network._log("lot deco: applied {} from {} (spot {}, decoration {})".format(
                data.get("op"), sender_pid, data.get("loc"), data.get("deco")))
    except Exception as e:
        network._log("lot deco apply error: {}".format(e))


def _current_key():
    """(zone id, state_key) of the lot we are on, or (zone, None) when it has no decoration data."""
    import services
    svc = _svc()
    zone = int(services.current_zone_id() or 0)
    if svc is None:
        return zone, None
    st = svc.get_neighborhood_state_for_zone(zone)
    lot = st.get_deco_lot_by_zone_id(zone) if st is not None else None
    if lot is None:
        return zone, None
    custom = [(_loc_value(l), _guid(d) or 0) for l, d in lot.deco_state.custom_decorations]
    return zone, state_key(lot.is_decorated, lot.deco_type_id, custom)


def on_state(data, sender_pid=None):
    """Joiner: the host's decoration state for its lot -> match it."""
    try:
        if network._is_host or not install():
            return
        zone, mine = _current_key()
        if mine is None or int(data.get("zone") or 0) != zone:
            return
        host = state_key(data.get("decorated"), data.get("deco_type"), data.get("custom") or ())
        steps = plan_heal(mine, host)
        for s in steps:
            if s[0] == "zone":
                _run("zone", zone, s[1])
            elif s[0] == "remove":
                _run("remove", zone, s[2], loc=s[1])
            else:
                _run("apply", zone, s[3], loc=s[1], deco=s[2])
        if steps:
            network._log("lot deco: matched the host's lot ({} change(s))".format(len(steps)))
    except Exception as e:
        network._log("lot deco state error: {}".format(e))


def tick(now=None):
    """Host: send the lot's decoration state when it changes, and every STATE_EVERY seconds."""
    global _last_check, _last_state, _last_sent
    now = now or time.time()
    if not in_session() or not network.zone_ready():
        _last_sent = None
        return
    if not install() or not network._is_host or now - _last_check < CHECK_EVERY:
        return
    _last_check = now
    try:
        zone, key = _current_key()
        if key is None:
            return
        if (zone, key) == _last_sent and now - _last_state < STATE_EVERY:
            return
        _last_sent, _last_state = (zone, key), now
        _send({"type": "lot_deco_state", "zone": zone, "decorated": key[0], "deco_type": key[1],
               "custom": [list(p) for p in key[2]]})
    except Exception as e:
        network._log("lot deco tick error: {}".format(e))
