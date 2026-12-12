# -*- coding: utf-8 -*-
"""S4OM fires - the same fire on every PC. 12-11.

Every PC ran its own fire service: a failed cook set the stove alight on one PC only, fire spread
by its own dice on each, and buy_sync copied the flame to the others as a plain object that
burned nothing, so Sims panicked on one screen and cooked on another.

  host:   decides. Every fire it spawns (services/fire_service.FireService._spawn_fire, which also
          spreads fire) goes out as "fire_new"; a fire going out (objects/fire/fire.Fire.on_remove)
          as "fire_out". While anything burns, the list of fires goes out every few seconds.
  joiner: spawns no fire and spreads none of its own. A fire its game wanted to start (its
          player's Sim's cooking went wrong there) is sent to the host as "fire_req" and comes
          back as fire_new. Mirrored fires are made with the joiner's own fire service, so alarms,
          sprinklers, panic, burning objects and the fire brigade all work there too.
buy_sync leaves fire objects alone.
"""
import time

from multimod import network

LIST_EVERY = 5.0
_applying = False
_map = {}             # joiner: host fire id -> our fire object id
_installed = False
_last_list = 0.0


# ---------- pure (tested) ----------
def plan_list(host_ids, mapped):
    """Joiner: host's burning fire ids vs our map -> (host ids to spawn, host ids to put out)."""
    host_ids = set(int(i) for i in host_ids)
    return sorted(host_ids - set(mapped)), sorted(set(mapped) - host_ids)


def already_burning(pos, fires, radius=1.5):
    """Pure: a fire request next to a fire that's already burning (host's own copy of the same accident)."""
    return any((pos[0] - x) ** 2 + (pos[2] - z) ** 2 <= radius * radius for x, z in fires)


def may_spawn(in_session, is_host, applying):
    """Pure: does this PC's fire service spawn a fire itself? Alone / host: yes. Joiner: only ours."""
    return (not in_session) or is_host or applying


# ---------- the game ----------
def in_session():
    return (network._is_host and bool(network._clients)) or network._client_socket is not None


def fire_def_id():
    try:
        from services.fire_service import FireService
        return int(FireService.FIRE_OBJECT_DEF.id)
    except Exception:
        return 0


def _wire(transform, routing_surface):
    import services
    t, q = transform.translation, transform.orientation
    return {"pos": [float(t.x), float(t.y), float(t.z)], "rot": [float(q.x), float(q.y), float(q.z), float(q.w)],
            "level": int(routing_surface.secondary_id), "zone": int(services.current_zone_id() or 0)}


def _same_lot(d):
    import services
    z = int(d.get("zone") or 0)
    return not z or z == int(services.current_zone_id() or 0)


def _unwire(d):
    import routing
    import services
    import sims4.math
    tr = sims4.math.Transform(sims4.math.Vector3(*d["pos"]), sims4.math.Quaternion(*d["rot"]))
    rs = routing.SurfaceIdentifier(services.current_zone_id(), int(d.get("level", 0)), routing.SurfaceType.SURFACETYPE_WORLD)
    return tr, rs


def _send(msg):
    if network._is_host:
        network._broadcast(msg)
    else:
        network._send_json(network._client_socket, msg)


def install():
    global _installed
    if _installed:
        return True
    from services.fire_service import FireService
    from objects.fire.fire import Fire
    if getattr(FireService, "_s4om_fire", False):
        _installed = True
        return True
    real_spawn = FireService._spawn_fire
    real_spread = FireService.spread_fire
    real_remove = Fire.on_remove

    def _spawn_fire(self, transform, routing_surface, run_placement_tests=True):
        try:
            sess = in_session()
            if not may_spawn(sess, network._is_host, _applying):
                if not _spreading[0]:
                    _send(dict(_wire(transform, routing_surface), type="fire_req"))
                    network._log("fire: our game started a fire - asking the host")
                return None
        except Exception as e:
            network._log("fire: spawn check failed: {}".format(e))
        obj = real_spawn(self, transform, routing_surface, run_placement_tests=run_placement_tests)
        try:
            if obj is not None and network._is_host and in_session():
                _send(dict(_wire(obj.transform, obj.routing_surface), type="fire_new", id=int(obj.id)))
                network._log("fire: {} started - sent".format(obj.id))
        except Exception as e:
            network._log("fire: send failed: {}".format(e))
        return obj

    def spread_fire(self, *a, **kw):
        _spreading[0] = True
        try:
            if not may_spawn(in_session(), network._is_host, _applying):
                return None                 # the host's dice decide spreading
            return real_spread(self, *a, **kw)
        finally:
            _spreading[0] = False

    def on_remove(self):
        try:
            if network._is_host and in_session():
                _send({"type": "fire_out", "id": int(self.id)})
        except Exception:
            pass
        return real_remove(self)

    FireService._spawn_fire = _spawn_fire
    FireService.spread_fire = spread_fire
    Fire.on_remove = on_remove
    FireService._s4om_fire = True
    _installed = True
    network._log("fire: sync installed")
    return True


_spreading = [False]


def _svc():
    import services
    return services.get_fire_service()


def spawn_here(d):
    """Make the host's fire here with our own fire service. -> our fire object or None."""
    global _applying
    hid = int(d.get("id") or 0)
    if hid in _map:
        return None
    tr, rs = _unwire(d)
    _applying = True
    try:
        obj = _svc()._spawn_fire(tr, rs, run_placement_tests=False)
    finally:
        _applying = False
    if obj is not None:
        _map[hid] = int(obj.id)
    return obj


def put_out_here(hid):
    import services
    oid = _map.pop(int(hid), None)
    obj = services.object_manager().get(oid) if oid else None
    if obj is not None:
        obj.destroy(source=obj, cause="S4OM: the fire went out on the host")
        return True
    return False


def on_msg(data, sender_pid=None):
    t = data.get("type")
    try:
        install()
        if t in ("fire_req", "fire_new") and not _same_lot(data):
            return                      # another lot's fire
        if t == "fire_list" and not _same_lot(data):
            return
        if t == "fire_req":
            if network._is_host:
                near = [(f.position.x, f.position.z) for f in (_svc()._fire_objects or ())]
                if already_burning(data["pos"], near):
                    return              # the same cooking went wrong here too - one fire is enough
                tr, rs = _unwire(data)
                _svc()._spawn_fire(tr, rs, run_placement_tests=False)      # sends fire_new to everyone
                network._log("fire: player {}'s game started a fire".format(sender_pid))
            return
        if network._is_host:
            return
        if t == "fire_new":
            obj = spawn_here(data)
            network._log("fire: host fire {} -> ours {}".format(data.get("id"), obj.id if obj else None))
        elif t == "fire_out":
            put_out_here(data.get("id"))
        elif t == "fire_list":
            spawn, out = plan_list([f["id"] for f in data.get("fires") or ()], _map)
            byid = {int(f["id"]): f for f in data.get("fires") or ()}
            for h in spawn:
                spawn_here(byid[h])
            for h in out:
                put_out_here(h)
            if spawn or out:
                network._log("fire: list +{} -{}".format(len(spawn), len(out)))
    except Exception as e:
        network._log("fire {} error: {}".format(t, e))


def tick(now=None):
    global _last_list
    now = now or time.time()
    if not in_session() or not network.zone_ready():
        if _map:
            _map.clear()
        return
    try:
        install()
    except Exception:
        return
    if not network._is_host or now - _last_list < LIST_EVERY:
        return
    _last_list = now
    try:
        fires = list(_svc()._fire_objects or ())
        if fires or _was_burning[0]:
            import services
            _send({"type": "fire_list", "zone": int(services.current_zone_id() or 0),
                   "fires": [dict(_wire(f.transform, f.routing_surface), id=int(f.id)) for f in fires]})
        _was_burning[0] = bool(fires)
    except Exception as e:
        network._log("fire list error: {}".format(e))


_was_burning = [False]
