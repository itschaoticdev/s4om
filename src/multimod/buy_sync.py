# -*- coding: utf-8 -*-
"""S4OM Buy mode sync - placing, moving, rotating, buying and deleting furniture.

Every second each player's mod looks at the movable objects on the lot:
  - moved or rotated       -> {type: object_pos, obj_id, x, y, z, rot, level}
  - new object (bought)    -> {type: object_new, obj_id, def_id, x, y, z, rot, level}
  - object gone (sold)     -> {type: object_del, obj_id}
Others apply it. Objects bought on another PC get a different id here, so ids are
mapped (_remote_ids: sender's id -> our id) and later moves/deletes of that object
find the right one. Walls/floors/rooms are build mode - see resync.py.

Game APIs (decompiled): objects.system.create_object(definition_id), obj.definition.id,
obj.orientation + sims4.math.yaw_quaternion_to_angle / angle_to_yaw_quaternion,
routing.SurfaceIdentifier(zone_id, level, SURFACETYPE_WORLD), obj.destroy(source, cause).
(The old code rotated with sims4.math.yaw_to_quaternion, which doesn't exist - rotations
never synced.)

Command: mp_buysync - turn Buy mode sync on/off.
"""
import threading
import time

try:
    import sims4.commands
except Exception:          # test stubs
    sims4 = None

try:
    from multimod import network
except Exception:
    network = None

SYNC_INTERVAL = 1.0
MOVE_THRESHOLD = 0.05      # metres
ROT_THRESHOLD = 0.035      # ~2 degrees
_IGNORED_TYPES = ("Floor", "Wall", "Stairs", "Roof", "Fence", "Column")   # build mode pieces

_running = False
_thread = None
_last_objs = {}            # our obj_id -> (x, y, z, rot, level, def_id)
_remote_ids = {}           # (sender's obj_id) -> our obj_id, for objects created from the network
_local_to_remote = {}      # our obj_id -> sender's obj_id (so we name it the way they know it)
_baseline_done = False
_lock = threading.Lock()


def _out(msg, _connection=None):
    try:
        if _connection is not None:
            sims4.commands.CheatOutput(_connection)(msg)
    except Exception:
        pass
    if network is not None:
        try:
            network._log(msg)
        except Exception:
            pass


def _iter_lot_objects():
    """Movable objects on the current lot (no Sims, no build-mode pieces)."""
    try:
        import services
        zone = services.current_zone()
        if zone is None:
            return []
        objs = []
        for obj in zone.object_manager.get_objects():
            if obj is None or getattr(obj, "is_sim", False):
                continue
            if any(t in obj.__class__.__name__ for t in _IGNORED_TYPES):
                continue
            objs.append(obj)
        return objs
    except Exception:
        return []


def _obj_state(obj):
    """(x, y, z, rot, level, def_id) or None."""
    try:
        pos = getattr(obj, "position", None)
        if pos is None:
            return None
        rot = 0.0
        try:
            import sims4.math
            rot = float(sims4.math.yaw_quaternion_to_angle(obj.orientation))
        except Exception:
            rot = 0.0
        level = 0
        try:
            level = int(obj.routing_surface.secondary_id)
        except Exception:
            level = 0
        def_id = 0
        try:
            def_id = int(obj.definition.id)
        except Exception:
            def_id = 0
        return (float(pos.x), float(pos.y), float(pos.z), rot, level, def_id)
    except Exception:
        return None


def _moved(prev, cur):
    dx = abs(prev[0] - cur[0]) + abs(prev[1] - cur[1]) + abs(prev[2] - cur[2])
    level_changed = len(prev) > 4 and len(cur) > 4 and prev[4] != cur[4]
    return dx >= MOVE_THRESHOLD or abs(prev[3] - cur[3]) >= ROT_THRESHOLD or level_changed


def diff(previous, current, baseline_done=True):
    """Events from two snapshots {obj_id: state}. Pure - tested without the game."""
    events = []
    for oid, st in current.items():
        prev = previous.get(oid)
        if prev is None:
            if baseline_done:
                events.append(("new", oid, st))
        elif _moved(prev, st):
            events.append(("pos", oid, st))
    for oid in previous:
        if oid not in current:
            events.append(("del", oid, None))
    return events


def _send(msg):
    if network is None:
        return
    try:
        if network._is_host:
            network._broadcast(msg)
        elif network._client_socket is not None:
            network._send_json(network._client_socket, msg)
    except Exception:
        pass


def _wire_id(local_id):
    """The id the other PCs know this object by."""
    return _local_to_remote.get(local_id, local_id)


def poll_once():
    global _baseline_done
    current = {}
    for obj in _iter_lot_objects():
        st = _obj_state(obj)
        if st is not None:
            current[int(getattr(obj, "id", 0))] = st
    with _lock:
        events = diff(_last_objs, current, _baseline_done)
        _last_objs.clear()
        _last_objs.update(current)
        _baseline_done = True
    for kind, oid, st in events:
        wid = _wire_id(oid)
        if kind == "pos":
            _send({"type": "object_pos", "obj_id": wid, "x": st[0], "y": st[1], "z": st[2], "rot": st[3],
                   "level": st[4], "ts": time.time()})
        elif kind == "new" and st[5]:
            _send({"type": "object_new", "obj_id": wid, "def_id": st[5], "x": st[0], "y": st[1], "z": st[2],
                   "rot": st[3], "level": st[4], "ts": time.time()})
        elif kind == "del":
            _send({"type": "object_del", "obj_id": wid, "ts": time.time()})
            _local_to_remote.pop(oid, None)


def _broadcast_loop():
    while _running:
        try:
            poll_once()
        except Exception:
            pass
        for _ in range(int(SYNC_INTERVAL / 0.05)):
            if not _running:
                return
            time.sleep(0.05)


def _local_obj(remote_id):
    import services
    om = services.object_manager()
    oid = _remote_ids.get(remote_id, remote_id)
    return om.get(oid) if om is not None else None


def _location(x, y, z, rot, level):
    import services
    import routing
    import sims4.math
    surface = routing.SurfaceIdentifier(services.current_zone_id(), int(level or 0),
                                        routing.SurfaceType.SURFACETYPE_WORLD)
    return sims4.math.Location(sims4.math.Transform(sims4.math.Vector3(x, y, z),
                                                    sims4.math.angle_to_yaw_quaternion(rot)), surface)


def _remember(obj):
    st = _obj_state(obj)
    if st is not None:
        with _lock:
            _last_objs[int(obj.id)] = st      # so our poll doesn't send it straight back


def process_message(data):
    """object_pos / object_new / object_del from another player."""
    try:
        t = data.get("type", "object_pos")
        rid = int(data.get("obj_id", 0))
        if not rid:
            return
        if t == "object_del":
            obj = _local_obj(rid)
            if obj is not None:
                with _lock:
                    _last_objs.pop(int(obj.id), None)
                obj.destroy(source=obj, cause="S4OM: removed by another player")
            _remote_ids.pop(rid, None)
            return
        x, y, z = float(data.get("x", 0)), float(data.get("y", 0)), float(data.get("z", 0))
        rot, level = float(data.get("rot", 0)), int(data.get("level", 0) or 0)
        obj = _local_obj(rid)
        if t == "object_new" and obj is None:
            from objects.system import create_object
            obj = create_object(int(data["def_id"]))
            if obj is None:
                return
            _remote_ids[rid] = int(obj.id)
            _local_to_remote[int(obj.id)] = rid
            try:
                import build_buy
                obj.location = _location(x, y, z, rot, level)
                build_buy.add_object_to_buildbuy_system(obj.id)
            except Exception as e:
                network._log("buy_sync place error: {}".format(e))
            _remember(obj)
            return
        if obj is None:
            return
        obj.location = _location(x, y, z, rot, level)
        _remember(obj)
    except Exception as e:
        if network is not None:
            try:
                network._log("buy_sync apply error: {}".format(e))
            except Exception:
                pass


if sims4 is not None:
    @sims4.commands.Command('mp_buysync', command_type=sims4.commands.CommandType.Live)
    def mp_buysync(*args, _connection=None):
        if _running:
            stop()
        else:
            start()
        _out('mp_buysync: buy-mode furniture sync {}'.format('on' if _running else 'off'), _connection)


def start():
    global _running, _thread, _baseline_done
    if _running:
        return
    _running = True
    _baseline_done = False         # first poll = what's already there, not "new"
    _thread = threading.Thread(target=_broadcast_loop, daemon=True)
    _thread.start()


def stop():
    global _running
    _running = False
