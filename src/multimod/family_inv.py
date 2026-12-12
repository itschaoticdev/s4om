# -*- coding: utf-8 -*-
"""S4OM family (household) inventory - the same on every PC. 12-11.

Moving an object from the lot to the family inventory (build mode, "send to household inventory",
packing up a lot) took it off the lot for everyone (buy_sync object_del) but put it in only that
player's family inventory, so the others could never place it back. Selling or placing one from
the inventory had the same problem the other way.

Every PC looks at the inventory's object ids every few seconds. Ids that appeared here go out with
the object's save data (build_buy.get_object_data_from_household_inventory); ids that went go out
as removed. Everyone else copies / removes the same id (copy_objectdata_to_household_inventory
keeps the object id - checked in game). Money moves with money_sync as before.
"""
import base64
import time

from multimod import network

CHECK_EVERY = 3.0
MAX_ADD = 40              # objects per message (a whole lot packed up goes out over a few ticks)
_seen = None              # set of ids last seen / applied here; None = no baseline yet
_hh = None                # household id the baseline belongs to
_last = 0.0
_retry = {}               # id -> [b64 data, tries left]: the lot copy of the object may still exist for a moment


# ---------- pure (tested) ----------
def diff(prev, cur):
    """-> (added ids, removed ids), sorted. No baseline yet -> nothing (everyone loaded the same save)."""
    if prev is None:
        return [], []
    return sorted(set(cur) - set(prev)), sorted(set(prev) - set(cur))


def plan_apply(have, add_ids, del_ids):
    """What a receiver actually changes: copy only ids it lacks, remove only ids it has."""
    have = set(have)
    return sorted(i for i in add_ids if i not in have), sorted(i for i in del_ids if i in have)


# ---------- the game ----------
def in_session():
    return (network._is_host and bool(network._clients)) or network._client_socket is not None


def _household():
    import services
    return services.active_household()


def _ids(hh):
    import build_buy
    return set(int(i) for i in (build_buy.get_object_ids_in_household_inventory(hh.id) or ()))


def _send(msg):
    if network._is_host:
        network._broadcast(msg)
    else:
        network._send_json(network._client_socket, msg)


def _copy(hh, oid, b64):
    import build_buy
    from protocolbuffers import FileSerialization_pb2
    od = FileSerialization_pb2.ObjectData()
    od.ParseFromString(base64.b64decode(b64))
    try:
        return bool(build_buy.copy_objectdata_to_household_inventory(od, hh))
    except Exception:
        return False


def _do_retries(hh):
    global _seen
    have = _ids(hh)
    for oid in list(_retry):
        b64, left = _retry[oid]
        if oid in have:
            _retry.pop(oid)
            if _seen is not None:
                _seen = set(_seen) | {oid}
            continue
        if _copy(hh, oid, b64) or left <= 1:
            _retry.pop(oid)
            network._log("family_inv: retry {} {}".format(oid, "ok" if oid in _ids(hh) else "gave up"))
            if _seen is not None and oid in _ids(hh):
                _seen = set(_seen) | {oid}
        else:
            _retry[oid][1] = left - 1


def tick(now=None):
    global _seen, _hh, _last
    now = now or time.time()
    if now - _last < CHECK_EVERY:
        return
    _last = now
    if not in_session() or not network.zone_ready():
        _seen = None
        return
    try:
        import build_buy
        hh = _household()
        if hh is None:
            return
        cur = _ids(hh)
        if _hh != int(hh.id):
            _hh, _seen = int(hh.id), None
            _retry.clear()
        if _retry:
            _do_retries(hh)
        added, removed = diff(_seen, cur)
        if added[MAX_ADD:]:
            cur = cur - set(added[MAX_ADD:])    # the rest count as new again next tick
            added = added[:MAX_ADD]
        _seen = cur
        if not added and not removed:
            return
        data = {}
        for oid in added:
            d = build_buy.get_object_data_from_household_inventory(oid, hh.id)
            if d is not None:
                data[str(oid)] = base64.b64encode(d.SerializeToString()).decode()
        _send({"type": "family_inv", "hh": int(hh.id), "add": data, "del": removed})
        network._log("family_inv: sent +{} -{}".format(len(data), len(removed)))
    except Exception as e:
        network._log("family_inv tick error: {}".format(e))


def on_msg(data, sender_pid=None):
    global _seen
    try:
        import build_buy
        hh = _household()
        if hh is None or int(data.get("hh") or 0) != int(hh.id):
            return                  # another household's inventory (not the one this room plays)
        adds = {int(k): v for k, v in (data.get("add") or {}).items()}
        have = _ids(hh)
        to_add, to_del = plan_apply(have, list(adds), [int(i) for i in data.get("del") or ()])
        done_add, done_del = [], []
        for oid in to_add:
            if _copy(hh, oid, adds[oid]):
                done_add.append(oid)
            else:
                _retry[oid] = [adds[oid], 3]
        for oid in to_del:
            _retry.pop(oid, None)
            if build_buy.remove_object_from_household_inventory(oid, hh, update_funds=False):
                done_del.append(oid)
        if _seen is not None:       # ours now - not a change to send back
            _seen = (set(_seen) | set(adds)) - set(int(i) for i in data.get("del") or ())
        if done_add or done_del:
            network._log("family_inv: applied +{} -{} from {}".format(len(done_add), len(done_del), sender_pid))
    except Exception as e:
        network._log("family_inv apply error: {}".format(e))
