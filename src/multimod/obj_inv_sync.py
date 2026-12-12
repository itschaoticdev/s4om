# -*- coding: utf-8 -*-
"""S4OM object inventories - fridge leftovers, bookshelves, toy boxes, dressers... 12-11.

Only Sims' own inventories were synced (inventory_sync). What was inside a fridge or a bookcase
drifted apart per PC. Interactions run on every PC (interaction_sync), so the same "put the
leftovers away" usually happens everywhere - which is why the HOST's copy is the record:
  host:   every few seconds reads each lot object's contents {kind: count}; a change goes out
          with the new items' save data (quality, freshness... like inventory_sync).
  joiner: mirrors it. A change only on the joiner (e.g. dragging something into the fridge in
          the inventory panel - the host never does that itself) that the host still hasn't
          matched after UP_AFTER seconds is sent up; the host makes it, and it comes back out.
"""
import time

from multimod import network

CHECK_EVERY = 4.0
UP_AFTER = 20.0       # a mirrored interaction can finish well after ours - only a lone change goes up
HEAL_EVERY = 90.0

_host_seen = {}        # host: wire id -> items last sent
_mirror = {}           # joiner: wire id -> what the host has (or the first look: same save)
_diverged = {}         # joiner: wire id -> since when ours differs from _mirror
_last = 0.0
_last_heal = 0.0


# ---------- pure (tested) ----------
def joiner_up(cur, mirror, since, now, wait=UP_AFTER):
    """-> (send up now?, new since). Ours differs from the host's for `wait` s -> send."""
    if mirror is None or cur == mirror:
        return False, None
    since = now if since is None else since
    return (now - since >= wait), since


# ---------- the game ----------
def in_session():
    return (network._is_host and bool(network._clients)) or network._client_socket is not None


def _containers():
    from multimod import buy_sync
    for o in buy_sync._iter_lot_objects():
        if getattr(o, "is_sim", False) or getattr(o, "inventory_component", None) is None:
            continue
        yield buy_sync._wire_id(int(o.id)), o


def _data_for(obj, defs):
    """Save data of one item of each kind in `defs` (main thread)."""
    import base64
    from protocolbuffers import FileSerialization_pb2
    from multimod import inventory_sync as iv
    out, size = {}, 0
    for it in obj.inventory_component:
        d = int(getattr(getattr(it, "definition", None), "id", 0) or 0)
        if d not in defs or str(d) in out:
            continue
        try:
            sd = it.save_object(FileSerialization_pb2.ObjectList().objects)
            b = base64.b64encode(iv.one_item(sd.SerializeToString())).decode()
        except Exception:
            continue
        if size + len(b) > iv.MAX_DATA:
            break
        out[str(d)] = b
        size += len(b)
    return out


def _send(msg):
    if network._is_host:
        network._broadcast(msg)
    else:
        network._send_json(network._client_socket, msg)


def tick(now=None):
    global _last, _last_heal
    now = now or time.time()
    if now - _last < CHECK_EVERY:
        return
    _last = now
    if not in_session() or not network.zone_ready():
        _host_seen.clear()
        _mirror.clear()
        _diverged.clear()
        return
    try:
        from multimod import inventory_sync as iv
        heal = network._is_host and now - _last_heal >= HEAL_EVERY
        if heal:
            _last_heal = now
        for wid, obj in _containers():
            items = iv.collect_inventory(obj)
            if network._is_host:
                prev = _host_seen.get(wid)
                _host_seen[wid] = items
                if prev is not None and prev != items:
                    grew = iv.new_defs(prev, items)
                    _send({"type": "obj_inv", "obj": wid, "items": items,
                           "data": _data_for(obj, set(grew)) if grew else {}})
                    network._log("obj_inv: {} now {}".format(wid, items))
                elif heal and prev is not None and items:
                    _send({"type": "obj_inv", "obj": wid, "items": items, "data": {}, "heal": True})
                continue
            if wid not in _mirror:
                _mirror[wid] = items              # first look = the host's save
                continue
            go, since = joiner_up(items, _mirror[wid], _diverged.get(wid), now)
            if since is None:
                _diverged.pop(wid, None)
            elif go:
                grew = iv.new_defs(_mirror[wid], items)
                _send({"type": "obj_inv_up", "obj": wid, "items": items,
                       "data": _data_for(obj, set(grew)) if grew else {}})
                _diverged[wid] = now              # again after another UP_AFTER if still different
                network._log("obj_inv: sent our change of {} up: {}".format(wid, items))
            else:
                _diverged[wid] = since
    except Exception as e:
        network._log("obj_inv tick error: {}".format(e))


def _apply(data):
    from multimod import buy_sync, inventory_sync as iv
    obj = buy_sync._local_obj(int(data.get("obj") or 0))
    if obj is None or getattr(obj, "inventory_component", None) is None:
        return None
    items = {int(k): int(v) for k, v in (data.get("items") or {}).items()}
    iv._apply_inventory(obj, items, data.get("data"))
    return items


def on_msg(data, sender_pid=None):
    """Joiner: the host's contents for one object."""
    if network._is_host:
        return
    try:
        items = _apply(data)
        if items is not None:
            wid = int(data.get("obj") or 0)
            _mirror[wid] = items
            _diverged.pop(wid, None)
    except Exception as e:
        network._log("obj_inv apply error: {}".format(e))


def on_up(data, sender_pid=None):
    """Host: a joiner changed an object's contents that the host didn't - make the same change."""
    if not network._is_host:
        return
    try:
        if _apply(data) is not None:
            network._log("obj_inv: player {} changed {}".format(sender_pid, data.get("obj")))
    except Exception as e:
        network._log("obj_inv up error: {}".format(e))
