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
# 12-15 (Damian + brook, 0.7.6.92): pools, pool seats and ponds are build-mode water pieces with their own
# routing surface. Sent like furniture, the other PC made a bare copy (create_object + a WORLD-surface location),
# so the game never built its water surface; that copy joined the game's pool list with provided_routing_surface
# None, and every reach check (social groups, autonomy) then raised "'NoneType' object has no attribute
# 'secondary_id'" (constraints.py 1158) - 76 to 350 times a session, on both PCs, saved into their lot.
# An object_del for a rebuilt pool also destroyed the other PC's REAL pool (both PCs load one save = same ids).
_WATER_KINDS = None        # the game's water classes, looked up once (see _water_kinds)
_water_told = [0]
POOL_SCRUB_EVERY = 10.0    # seconds between checks of the game's pool list (in a session)
POOL_DRY_GRACE = 5.0       # a pool must be seen without water this long before it is fixed/removed
_dry_since = {}            # pool id -> when first seen without its water surface
_last_scrub = [0.0]

_running = False
_thread = None
_last_objs = {}            # our obj_id -> (x, y, z, rot, level, def_id)
_remote_ids = {}           # (sender's obj_id) -> our obj_id, for objects created from the network
_local_to_remote = {}      # our obj_id -> sender's obj_id (so we name it the way they know it)
_baseline_done = False
_hold = False              # lot_live: the whole lot is being replaced - send nothing meanwhile
_lock = threading.Lock()


def hold(on):
    global _hold
    _hold = bool(on)


# 12-11 wall-by-wall building (build_ops.py): another player's build op run here can add objects
# (doors, windows) or remove them. Those are the builder's, not ours: they are taken into the
# baseline (never sent back), and the builder's own object_new for the same thing - it comes
# from their buy_sync too - is matched to the object the op made instead of creating a second.
_op_made = {}              # our obj_id -> (def_id, x, y, z, when) made here by another player's op
_deferred = []             # (due, object_new) held a moment while build ops are arriving
OP_MATCH_DIST = 0.5        # metres
OP_DEFER = 2.0             # seconds an object_new waits for the op that may make the same object
OP_RECENT = 10.0           # ops applied this recently = build ops are flowing
OP_MADE_KEEP = 60.0


def match_op_made(op_made, def_id, x, y, z, taken=(), max_dist=OP_MATCH_DIST):
    """Pure (tested). The object an op made here that is this def at (about) this spot, or None."""
    best, best_d = None, max_dist * max_dist
    for oid, (d, ox, oy, oz, _when) in op_made.items():
        if d != def_id or oid in taken:
            continue
        dist = (ox - x) ** 2 + (oy - y) ** 2 + (oz - z) ** 2
        if dist <= best_d:
            best, best_d = oid, dist
    return best


# 12-11: TWINS. Interactions run on every PC (interaction_sync), so cooking, crafting, woodwork... made
# their own tray / pan / meal on each PC, and buy_sync then copied each PC's one to the others: two
# meals, two trays (live logs: IngredientTray, FryingPan, HotDog, FruitCake, WoodworkInProgress...).
# Now an incoming object_new next to a fresh object of ours of the same kind is linked to it instead
# of copied, and a fresh object of ours next to a fresh copy replaces that copy.
TWIN_DIST = 1.5            # metres (a carried item sits in each PC's own Sim's hands)
TWIN_WINDOW = 90.0
_born = {}                 # our obj_id -> (def_id, x, y, z, when): made on this PC, sent as new
_copies = {}               # our obj_id -> (remote id, def_id, x, y, z, when): made here from object_new
_suppress = set()          # our ids the poll must not report (a replaced copy being removed)
_twin_kill = []            # copies to destroy on the main thread


def fresh(entries, now, window=TWIN_WINDOW, taken=()):
    """Pure (tested): {id: (def, x, y, z, when)} younger than `window` and not already linked."""
    return {k: v for k, v in entries.items() if now - v[4] < window and k not in taken}


def absorb_build_op(now=None):
    """build_ops ran another player's op here (main thread): what it added/removed is theirs."""
    now = time.time() if now is None else now
    current = {}
    for obj in _iter_lot_objects():
        st = _obj_state(obj)
        if st is not None:
            current[int(getattr(obj, "id", 0))] = st
    with _lock:
        for oid, st in current.items():
            if oid not in _last_objs and oid not in _local_to_remote:
                _op_made[oid] = (st[5], st[0], st[1], st[2], now)
        _last_objs.clear()
        _last_objs.update(current)
        for oid in [k for k, v in _op_made.items() if now - v[4] > OP_MADE_KEEP or k not in current]:
            _op_made.pop(oid, None)


def _ops_flowing(now):
    try:
        from multimod import build_ops
        return now - build_ops._st.get("last_applied", 0.0) < OP_RECENT
    except Exception:
        return False


_new_pending = []           # (our obj id, object_new msg) waiting for data_tick
# objects whose look / meaning lives in their save data: crafted things, photos + paintings (the
# picture), urns + tombstones (which Sim they hold)
CARRY_DATA = ("crafting_component", "canvas_component", "storedsiminfo_component")
MAX_OBJ_DATA = 64 * 1024


def _crafted(oid):
    """Made by a Sim (painting, sculpture, meal, photo...): quality, who made it, the picture itself
    live in its save data - a plain new object of the same kind looked different on the other PCs."""
    try:
        import services
        obj = services.object_manager().get(int(oid))
        return obj is not None and any(getattr(obj, c, None) is not None for c in CARRY_DATA)
    except Exception:
        return False


def data_tick():
    """Main thread: send waiting object_new messages with the object's save data (12-11); remove
    copies that turned out to be twins of our own objects."""
    while _twin_kill:
        try:
            import services
            o = services.object_manager().get(_twin_kill.pop(0))
            if o is not None:
                o.destroy(source=o, cause="S4OM: twin of our own object")
        except Exception as e:
            network._log("buy_sync: twin remove failed: {}".format(e))
    if not _new_pending:
        return
    import base64
    import services
    from protocolbuffers import FileSerialization_pb2
    while _new_pending:
        oid, msg = _new_pending.pop(0)
        try:
            obj = services.object_manager().get(int(oid))
            if obj is not None:
                sd = obj.save_object(FileSerialization_pb2.ObjectList().objects)
                b = base64.b64encode(sd.SerializeToString()).decode() if sd is not None else ""
                if b and len(b) <= MAX_OBJ_DATA:
                    msg = dict(msg, data=b)
        except Exception as e:
            network._log("buy_sync: object data failed: {}".format(e))
        _send(msg)


def flush_deferred(now=None):
    """Main thread (build_ops.tick): object_new messages whose wait is over."""
    now = time.time() if now is None else now
    due = [d for t, d in _deferred if t <= now]
    _deferred[:] = [(t, d) for t, d in _deferred if t > now]
    for d in due:
        d = dict(d, _waited=True)
        process_message(d)


# fork 2026-11-15 (ticket #4): a lot unloading (loading the host's save, travel, resync) made
# every object "sold" and the next lot's objects "bought" - the other PC deleted its whole lot
# and rebuilt it with new ids, so ids never matched again (object repair "moved 0", Sims
# snapped off beds, stairs failed, duplicate furniture). Lot changes now reset the baseline.
_zone_down = False
MASS_DEL_MIN = 25          # this many objects vanishing in one poll...
MASS_DEL_SHARE = 0.5       # ...and at least this share of the lot = the lot unloaded, not a sale


def lot_down():
    """world_flow: our lot is tearing down - send nothing until the next lot has loaded."""
    global _zone_down, _baseline_done
    with _lock:
        _zone_down = True
        _baseline_done = False
    _limbo_since.clear()


def lot_up():
    """world_flow: a lot finished loading - its objects are the new baseline, not purchases."""
    global _zone_down, _baseline_done
    with _lock:
        _last_objs.clear()
        _remote_ids.clear()
        _local_to_remote.clear()
        _baseline_done = False
        _zone_down = False


def is_mass_delete(previous, events):
    """Pure (tested): most of the lot vanished in one poll = unload, never forward it."""
    dels = sum(1 for k, _, _ in events if k == "del")
    return dels >= MASS_DEL_MIN and dels >= MASS_DEL_SHARE * max(1, len(previous))


def _zone_running():
    try:
        import services
        zone = services.current_zone()
        if zone is None:
            return False
        return bool(getattr(zone, "is_zone_running", True))
    except Exception:
        return True


def rebaseline(host_objs):
    """lot_live placed the host's lot here: every object has a new id. Learn which of ours is
    which of the host's (same type, same spot) and take the lot as it is now as the baseline.
    Returns how many were matched."""
    from multimod import lot_live
    current, local = {}, []
    for obj in _iter_lot_objects():
        st = _obj_state(obj)
        if st is not None:
            current[int(obj.id)] = st
            local.append((int(obj.id), int(st[5]), st[0], st[1], st[2]))
    pairs = lot_live.match_objects([tuple(o) for o in host_objs], local)
    with _lock:
        _last_objs.clear()
        _last_objs.update(current)
        _remote_ids.clear()
        _local_to_remote.clear()
        for hid, lid in pairs.items():
            _remote_ids[hid] = lid
            _local_to_remote[lid] = hid
    return len(pairs)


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
        # fork 2026-10-26: was zone.object_manager.get_objects() - not a game API, so this always
        # returned [] and Buy mode never synced anything. The object manager's own generator:
        mgr = services.object_manager()
        if mgr is None:
            return []
        objs = []
        for obj in mgr.get_valid_objects_gen():
            if obj is None or getattr(obj, "is_sim", False):
                continue
            try:
                if not obj.is_on_active_lot():
                    continue            # street furniture, other lots
            except Exception:
                continue
            if any(t in obj.__class__.__name__ for t in _IGNORED_TYPES):
                continue
            if is_water_piece(obj):
                continue                # pools/ponds: build mode's own, never sent as furniture (12-15)
            if obj.__class__.__name__ == "Fire" or "objects.fire.fire" in getattr(type(obj), "__module__", ""):
                continue                # fire_sync makes fires with each PC's own fire service
            objs.append(obj)
        return objs
    except Exception as e:
        if network is not None:
            network._log("buy_sync: can't list lot objects: {}".format(e))
        return []


def _obj_state(obj):
    """(x, y, z, rot, level, def_id, scale) or None. def_id changes when a player picks another
    colour/swatch in buy mode (the same object, new definition); scale = buy mode's resize."""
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
        scale = 1.0
        try:
            scale = round(float(obj.scale), 3)
        except Exception:
            scale = 1.0
        return (float(pos.x), float(pos.y), float(pos.z), rot, level, def_id, scale, _light(obj), _name(obj), _slot(obj))
    except Exception:
        return None


def _slot(obj):
    """(parent wire id, slot hash, carried by a Sim) when the object sits in a slot (fruit on its plant,
    a plate on a counter, a vase on a shelf) or in a Sim's hands; None when it stands on its own."""
    try:
        par = getattr(obj, "parent", None)
        if par is None:
            return None
        loc = obj.location
        return (int(_wire_id(int(par.id))), int(loc.slot_hash or loc.joint_name_hash or 0),
                bool(getattr(par, "is_sim", False)))
    except Exception:
        return None


def _name(obj):
    """(custom name, custom description) a player gave the object (Rename / paintings, fish, plants...),
    None when it can't have one. 12-11: only that player's PC showed it."""
    if getattr(obj, "name_component", None) is None:
        return None
    try:
        n, d = getattr(obj, "custom_name", None), getattr(obj, "custom_description", None)
        return (str(n) if n else "", str(d) if d else "")
    except Exception:
        return None


def _light(obj):
    """(colour, intensity) a player picked with "Change Light" (S4MP parity 12-11), or None."""
    comp = getattr(obj, "lighting_component", None)
    if comp is None:
        return None
    try:
        color = getattr(comp, "_color", None)
        inten = getattr(comp, "_user_intensity_overrides", None)
        if color is None and inten is None:
            return None
        return (int(color) if color is not None else None, round(float(inten), 3) if inten is not None else None)
    except Exception:
        return None


def _moved(prev, cur):
    if len(cur) > 9 and cur[9] is not None and cur[9][2]:
        return False                   # in a Sim's hands: each PC's own Sim carries it (12-11)
    if len(cur) > 9 and len(prev) > 9 and cur[9] is not None:
        return tuple(cur[9]) != tuple(prev[9] or ())   # slotted: it follows its parent; only a new slot counts
    dx = abs(prev[0] - cur[0]) + abs(prev[1] - cur[1]) + abs(prev[2] - cur[2])
    level_changed = len(prev) > 4 and len(cur) > 4 and prev[4] != cur[4]
    return dx >= MOVE_THRESHOLD or abs(prev[3] - cur[3]) >= ROT_THRESHOLD or level_changed


SCALE_THRESHOLD = 0.01


def _restyled(prev, cur):
    """Same object, another colour (definition) or size. 2026-12-11: S4MP has synced buy-mode
    colour + scale since 2021; ours only sent moves, so a recoloured/resized object stayed as it
    was on everyone else's screen."""
    if len(prev) > 5 and len(cur) > 5 and prev[5] and cur[5] and prev[5] != cur[5]:
        return True
    if len(prev) > 7 and len(cur) > 7 and cur[7] is not None and prev[7] != cur[7]:
        return True                    # light colour / intensity
    if len(prev) > 8 and len(cur) > 8 and cur[8] is not None and prev[8] is not None and prev[8] != cur[8]:
        return True                    # renamed
    if len(prev) > 6 and len(cur) > 6:
        try:
            return abs(float(prev[6]) - float(cur[6])) >= SCALE_THRESHOLD
        except (TypeError, ValueError):
            return False
    return False


def diff(previous, current, baseline_done=True):
    """Events from two snapshots {obj_id: state}. Pure - tested without the game."""
    events = []
    for oid, st in current.items():
        prev = previous.get(oid)
        if prev is None:
            if baseline_done:
                events.append(("new", oid, st))
            continue
        if _restyled(prev, st):
            events.append(("look", oid, st))
        if _moved(prev, st):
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


LIMBO_HOLD_S = 12.0   # an object at the origin keeps its last place this long, then counts as gone
_limbo_since = {}     # object id -> when it was first seen at the origin


def at_origin(x, z, slotted=False):
    """Pure (tested). True for a free-standing object at the world origin (0, 0): an object in limbo - leaving or
    entering an inventory, being made - not a place on any lot. 12-14: 179 of 3155 placements/moves went there
    (34 sessions); brook's game then threw 26 pool/posture errors ('NoneType' has no attribute 'secondary_id')."""
    try:
        return not slotted and abs(float(x)) < 0.01 and abs(float(z)) < 0.01
    except Exception:
        return False


def _slot_fields(st):
    if len(st) > 9 and st[9] is not None and not st[9][2]:
        return {"parent": st[9][0], "slot": st[9][1]}
    return {}


def _put_in_slot(obj, parent_wid, slot_hash):
    """Put obj into the same slot of the same parent as on the sender's PC. -> True if done."""
    par = _local_obj(int(parent_wid))
    if par is None or not slot_hash:
        return False
    try:
        if obj.parent is par and int(obj.location.slot_hash or 0) == int(slot_hash):
            return True
        for rs in par.get_runtime_slots_gen():
            if int(rs.slot_name_hash) == int(slot_hash):
                if rs.empty or obj in rs.children:
                    rs.add_child(obj)
                    return True
                return False
    except Exception as e:
        network._log("buy_sync: slotting failed: {}".format(e))
    return False


def _wire_id(local_id):
    """The id the other PCs know this object by."""
    return _local_to_remote.get(local_id, local_id)


def poll_once():
    global _baseline_done
    if _zone_down or not _zone_running():
        return
    current = {}
    with _lock:
        last = dict(_last_objs)
    seen = set()
    for obj in _iter_lot_objects():
        st = _obj_state(obj)
        if st is not None:
            oid = int(getattr(obj, "id", 0))
            seen.add(oid)
            if at_origin(st[0], st[2], len(st) > 9 and st[9] is not None):
                since = _limbo_since.setdefault(oid, time.time())
                if oid in last and time.time() - since < LIMBO_HOLD_S:
                    current[oid] = last[oid]   # in limbo for a moment: keep its last real place, send nothing
                continue    # a new one waits until it stands somewhere; one still in limbo after LIMBO_HOLD_S is
                            # left out, so the other PCs remove their copy (no ghost at its old place - review 12-14)
            _limbo_since.pop(oid, None)
            current[oid] = st
    for k in [k for k in _limbo_since if k not in seen]:
        _limbo_since.pop(k, None)
    with _lock:
        if _zone_down:
            return
        events = [] if _hold else diff(_last_objs, current, _baseline_done)
        if events and is_mass_delete(_last_objs, events):
            if network is not None:
                network._log("buy_sync: {} of {} objects gone at once - lot unloading, not sending".format(
                    sum(1 for k, _, _ in events if k == "del"), len(_last_objs)))
            _remote_ids.clear()
            _local_to_remote.clear()
            _last_objs.clear()
            _baseline_done = False      # whatever loads next is the new lot, not purchases
            return
        _last_objs.clear()
        _last_objs.update(current)
        _baseline_done = bool(current) or _baseline_done
    now = time.time()
    for kind, oid, st in list(events):
        if kind == "new" and st and st[5] and oid not in _suppress:
            with _lock:
                cps = fresh({c: v[1:] for c, v in _copies.items()}, now)
                hit = match_op_made(cps, st[5], st[0], st[1], st[2], max_dist=TWIN_DIST)
                if hit is not None:
                    rid = _copies.pop(hit)[0]
                    _remote_ids[rid] = oid
                    _local_to_remote[oid] = rid
                    _local_to_remote.pop(hit, None)
                    _suppress.add(hit)
                    _twin_kill.append(hit)
                else:
                    _born[oid] = (st[5], st[0], st[1], st[2], now)
            if hit is not None:
                if network is not None:
                    network._log("buy_sync: our def {} {} is the twin of copy {} - copy removed".format(st[5], oid, hit))
                events.remove((kind, oid, st))
    for k in [k for k, v in list(_born.items()) if now - v[4] > TWIN_WINDOW]:
        _born.pop(k, None)
    for k in [k for k, v in list(_copies.items()) if now - v[5] > TWIN_WINDOW]:
        _copies.pop(k, None)
    for kind, oid, st in events:
        if oid in _suppress:
            if kind == "del":
                _suppress.discard(oid)
            continue
        wid = _wire_id(oid)
        if kind == "pos":
            _send(dict({"type": "object_pos", "obj_id": wid, "x": st[0], "y": st[1], "z": st[2], "rot": st[3],
                        "level": st[4], "ts": time.time()}, **_slot_fields(st)))
        elif kind == "look":
            _send({"type": "object_look", "obj_id": wid, "def_id": st[5],
                   "scale": st[6] if len(st) > 6 else 1.0, "light": st[7] if len(st) > 7 else None,
                   "name": st[8] if len(st) > 8 else None, "ts": time.time()})
        elif kind == "new" and st[5]:
            msg = {"type": "object_new", "obj_id": wid, "def_id": st[5], "x": st[0], "y": st[1], "z": st[2],
                   "rot": st[3], "level": st[4], "scale": st[6] if len(st) > 6 else 1.0,
                   "light": st[7] if len(st) > 7 else None, "name": st[8] if len(st) > 8 and st[8] and any(st[8]) else None,
                   "dn": def_name(st[5]), "ts": time.time()}
            msg.update(_slot_fields(st))
            if _crafted(oid):
                _new_pending.append((oid, msg))    # main thread adds its save data (data_tick)
            else:
                _send(msg)
        elif kind == "del":
            _send({"type": "object_del", "obj_id": wid, "ts": time.time()})
            _local_to_remote.pop(oid, None)


def _broadcast_loop():
    while _running:
        try:
            poll_once()
        except Exception as e:
            # fork 2026-10-26: was a bare pass - this loop failing silently is how several sync
            # features stayed broken unnoticed. Log each new error once.
            if network is not None and str(e) != getattr(_broadcast_loop, "_err", None):
                _broadcast_loop._err = str(e)
                network._log("{} loop error: {!r}".format(__name__.split(".")[-1], e))
        for _ in range(int(SYNC_INTERVAL / 0.05)):
            if not _running:
                return
            time.sleep(0.05)


def _is_baby_bassinet(def_id):
    """A bassinet WITH a baby in it: its object id is the baby's Sim id, made by birth_sync."""
    try:
        from sims.baby.baby_tuning import BabyTuning
        return any(int(d.id) == int(def_id) for d in BabyTuning.BABY_BASSINET_DEFINITION_MAP)
    except Exception:
        return False


def pick_obj_id(rid, taken):
    """Pure (tested): the id to create a mirrored object with - the sender's own when it is free here, else
    0 (the game picks one; the _remote_ids remap covers it). 12-12, idea from S4MP / s4-online (round-3
    review): every PC creates the object under the SAME id, as objects loaded from the shared save already
    are, so anything that names it later (interactions, inventory, state, slots) finds it with no remap."""
    try:
        rid = int(rid)
    except (TypeError, ValueError):
        return 0
    if rid <= 0 or rid >= (1 << 64):
        return 0
    try:
        return 0 if taken(rid) else rid
    except Exception:
        return 0


def _id_taken(oid):
    """Anything in this game already using that id (objects, inventory objects, Sims)."""
    import services
    om = services.object_manager()
    if om is None or om.get(oid) is not None:
        return True
    zone = services.current_zone()
    im = getattr(zone, "inventory_manager", None) if zone is not None else None
    if im is not None and im.get(oid) is not None:
        return True
    sm = services.sim_info_manager()
    return sm is not None and sm.get(oid) is not None


def _water_kinds():
    """The game's water-piece classes: pools (and the ocean: SwimmingMixin), pool seats, ponds. Looked up once."""
    global _WATER_KINDS
    if _WATER_KINDS is None:
        import importlib
        kinds = []
        for mod, name in (("objects.pools.swimming_mixin", "SwimmingMixin"),
                          ("objects.pools.pool_seat", "PoolSeat"),
                          ("objects.pools.pond", "Pond")):
            try:
                kinds.append(getattr(importlib.import_module(mod), name))
            except Exception:
                pass
        _WATER_KINDS = tuple(kinds)
    return _WATER_KINDS


def is_water_piece(obj_or_cls):
    """True for a pool / pool seat / pond object (or class): build mode's own, never synced as furniture."""
    if obj_or_cls is None:
        return False
    kinds = _water_kinds()
    if not kinds:
        return False
    try:
        cls = obj_or_cls if isinstance(obj_or_cls, type) else type(obj_or_cls)
        return issubclass(cls, kinds)
    except Exception:
        return False


def _def_is_water(def_id):
    try:
        import services
        d = services.definition_manager().get(int(def_id))
        return d is not None and is_water_piece(d.cls)
    except Exception:
        return False


def _water_msg(t, rid, data):
    """True when a message from another player is about a pool/pond piece: never applied (12-15). Older builds
    still send them: a new pool made a bare copy here, a delete removed our real pool (same save = same ids)."""
    try:
        obj = _local_obj(rid)
    except Exception:
        obj = None
    water = is_water_piece(obj) or (t in ("object_new", "object_look") and bool(data.get("def_id"))
                                    and _def_is_water(data["def_id"]))
    if water:
        _water_told[0] += 1
        if _water_told[0] <= 5 or _water_told[0] % 50 == 0:
            network._log("buy_sync: {} of pool/pond piece {} (def {}) ignored - build mode's own, not furniture #{}".format(
                t, rid, data.get("def_id"), _water_told[0]))
    return water


def dry_pool_action(on_pool_surface, on_pool_water, twin_of_healthy):
    """Pure (tested). What to do with a pool object the game lists without its water surface:
    'rebuild' - it stands on real pool water (or on a pool surface) and no healthy pool object covers that water,
                so it becomes that water's pool (an older build may have deleted the real one here);
    'remove'  - a leftover copy: not on pool water, or a second object for water that already has one."""
    if twin_of_healthy:
        return "remove"
    if on_pool_surface or on_pool_water:
        return "rebuild"
    return "remove"


def scrub_dry_pools(now=None, force=False, pools=None):
    """Main thread. 12-15: a pool object in the game's pool list without a water surface (provided_routing_surface
    None) makes the game's reach checks raise "'NoneType' object has no attribute 'secondary_id'" on every
    social-group / autonomy pass (Damian + brook: 76-350 a session, on both PCs, kept in their save).
    Rebuild it when it sits on real pool water, else remove it. force = right after a lot load (no grace:
    every real pool is set up by then). Returns how many were fixed."""
    now = now or time.time()
    if not force and now - _last_scrub[0] < POOL_SCRUB_EVERY:
        return 0
    _last_scrub[0] = now
    cache = None
    if pools is None:
        try:
            from objects.pools import pool_utils
            cache = pool_utils.cached_pool_objects
            pools = list(cache)
        except Exception:
            return 0
    healthy, dry = [], []
    for p in pools:
        try:
            (dry if p.provided_routing_surface is None else healthy).append(p)
        except Exception:
            continue
    seen = set()
    fixed = 0
    for p in dry:
        pid = int(getattr(p, "id", 0) or 0)
        seen.add(pid)
        first = _dry_since.setdefault(pid, now)
        if not force and now - first < POOL_DRY_GRACE:
            continue
        if _fix_dry_pool(p, healthy, cache):
            fixed += 1
            _dry_since.pop(pid, None)
    for k in list(_dry_since):
        if k not in seen:
            _dry_since.pop(k, None)
    return fixed


def _pool_block(p):
    try:
        return p.block_id
    except Exception:
        return None


def _fix_dry_pool(p, healthy, cache):
    pid = int(getattr(p, "id", 0) or 0)
    x = z = 0.0
    level = 0
    on_surface = on_water = False
    try:
        import routing
        loc = p._location
        pos = loc.transform.translation
        x, z = float(pos.x), float(pos.z)
        surf = loc.routing_surface
        level = int(surf.secondary_id) if surf is not None else 0
        on_surface = surf is not None and surf.type == routing.SurfaceType.SURFACETYPE_POOL
    except Exception:
        pass
    try:
        import build_buy
        on_water = bool(build_buy.is_location_pool(p.position, level))
    except Exception:
        on_water = False
    twin = False
    if on_surface or on_water:
        try:
            p._build_routing_surfaces()            # needed to read its block id; undone below if it's a twin
            block = _pool_block(p)
            twin = block is not None and any(_pool_block(h) == block for h in healthy)
        except Exception as e:
            network._log("pool_guard: rebuilding pool {} failed: {}".format(pid, e))
            on_surface = on_water = False
    action = dry_pool_action(on_surface, on_water, twin)
    made_here = pid in _local_to_remote
    try:
        def_id = int(p.definition.id)
    except Exception:
        def_id = 0
    where = "def {}, at {:.1f},{:.1f} level {}, {}".format(def_id, x, z, level,
                                                           "made by S4OM" if made_here else "came with the save")
    if action == "rebuild":
        try:
            p._create_bounding_polygon()
        except Exception:
            pass
        network._log("pool_guard: pool {} stood on pool water without its water surface ({}) - rebuilt".format(pid, where))
        return True
    try:
        p._provided_routing_surface = None     # (a twin got one above only to read its block id)
    except Exception:
        pass
    how = "removed"
    try:
        p.destroy(source=p, cause="S4OM: pool copy without water")
    except Exception as e:
        how = "taken off the game's pool list ({})".format(e)
    try:
        if cache is not None:
            cache.discard(p)
    except Exception:
        pass
    rid = _local_to_remote.pop(pid, None)
    if rid is not None:
        _remote_ids.pop(rid, None)
    with _lock:
        _last_objs.pop(pid, None)
    network._log("pool_guard: pool copy {} without water ({}{}) {} - the game's reach checks crashed on it".format(
        pid, where, ", a second one for that water" if twin else "", how))
    return True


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


def _apply_look(obj, def_id, scale, light=None, name=None):
    """Another player's colour (definition) / size / light / name for this object. Returns what changed."""
    changed = []
    if name is not None and getattr(obj, "name_component", None) is not None:
        try:
            if tuple(name) != (_name(obj) or ("", "")):
                obj.name_component.set_custom_name(name[0] or "")
                if (getattr(obj, "custom_name", None) or "") != (name[0] or ""):
                    obj.custom_name = name[0] or None      # Allow Name off (e.g. a crafted painting's title)
                obj.name_component.set_custom_description(name[1] or "", force_set=True)
                changed.append("name")
        except Exception as e:
            network._log("buy_sync: rename failed: {}".format(e))
    if light:
        try:
            color, inten = light[0], light[1]
            if (color, inten) != (_light(obj) or (None, None)):
                if inten is not None:
                    obj.set_user_intensity_override(float(inten))
                if color is not None:
                    obj.set_light_color(int(color))
                changed.append("light")
        except Exception as e:
            network._log("buy_sync: light change failed: {}".format(e))
    try:
        def_id = int(def_id or 0)
        if def_id and int(obj.definition.id) != def_id:
            obj.set_definition(def_id)
            changed.append("colour")
    except Exception as e:
        network._log("buy_sync: colour change failed: {}".format(e))
    try:
        if scale is not None:
            scale = float(scale)
            if 0.05 <= scale <= 20.0 and abs(float(obj.scale) - scale) >= SCALE_THRESHOLD:
                obj.scale = scale
                changed.append("size")
    except Exception as e:
        network._log("buy_sync: size change failed: {}".format(e))
    return changed


# 12-16: custom content the other player has and this PC doesn't. create_object() on an unknown definition
# made nothing (or raised) and the object was silently missing here. Now it's counted and the player is told
# once a minute at most, with the objects' names (sent as "dn" by 0.7.6.99+).
MISSING_CC_NOTICE_GAP = 60.0
_missing_cc = {}           # def_id -> name or ""
_missing_cc_told = [0.0, 0]


def def_name(def_id):
    """The definition's tuning name (e.g. 'object_ccSofa_Velvet'), "" when unknown here."""
    try:
        import services
        d = services.definition_manager().get(int(def_id))
        cls = getattr(d, "cls", None) if d is not None else None
        return str(getattr(cls, "__name__", "") or "")[:80]
    except Exception:
        return ""


def def_known(def_id):
    try:
        import services
        return services.definition_manager().get(int(def_id)) is not None
    except Exception:
        return True            # can't tell: try to make it as before


def missing_cc_notice(missing, already_told, now, last_told, gap=MISSING_CC_NOTICE_GAP):
    """Pure (tested): the notice text when new missing CC should be reported now, else None."""
    if len(missing) <= already_told or now - last_told < gap:
        return None
    names = [n for n in missing.values() if n][:3]
    n = len(missing)
    return ("S4OM: {} object{} the other player placed {} custom content you don't have, so you can't see "
            "{}{}. Install the same CC to see them.".format(
                n, "" if n == 1 else "s", "is" if n == 1 else "are", "it" if n == 1 else "them",
                " ({})".format(", ".join(names)) if names else ""))


def _note_missing_cc(def_id, name):
    if network is None:
        return
    if def_id not in _missing_cc:
        _missing_cc[def_id] = str(name or "")[:80]
        network._log("buy_sync: def {} ({}) is custom content this PC doesn't have - not made".format(
            def_id, name or "no name sent"))
    text = missing_cc_notice(_missing_cc, _missing_cc_told[1], time.time(), _missing_cc_told[0])
    if text:
        _missing_cc_told[0], _missing_cc_told[1] = time.time(), len(_missing_cc)
        network._notify(text)


def process_message(data):
    """object_pos / object_new / object_del / object_look from another player."""
    try:
        t = data.get("type", "object_pos")
        rid = int(data.get("obj_id", 0))
        if not rid:
            return
        if _water_msg(t, rid, data):
            return
        if t == "object_del":
            obj = _local_obj(rid)
            if obj is not None:
                with _lock:
                    _last_objs.pop(int(obj.id), None)
                oid = int(obj.id)
                obj.destroy(source=obj, cause="S4OM: removed by another player")
                network._log("buy_sync: removed {}".format(oid))
            _remote_ids.pop(rid, None)
            return
        if t == "object_look":
            obj = _local_obj(rid)
            if obj is None:
                return
            changed = _apply_look(obj, data.get("def_id"), data.get("scale"), data.get("light"), data.get("name"))
            _remember(obj)
            if changed:
                network._log("buy_sync: {} of {} changed ({})".format(" + ".join(changed), int(obj.id), data.get("def_id")))
            return
        x, y, z = float(data.get("x", 0)), float(data.get("y", 0)), float(data.get("z", 0))
        rot, level = float(data.get("rot", 0)), int(data.get("level", 0) or 0)
        if at_origin(x, z, bool(data.get("parent"))):
            # 12-14: an older build sends objects in limbo at the world origin; never place or move one there
            network._log("buy_sync: {} {} at the world origin ignored (in limbo on the other PC)".format(
                "new object" if t == "object_new" else "move of", rid))
            return
        obj = _local_obj(rid)
        if t == "object_new" and obj is None:
            if _is_baby_bassinet(int(data["def_id"])):
                return                             # the baby's bassinet comes with the baby (birth_sync)
            hit = match_op_made(_op_made, int(data["def_id"]), x, y, z, taken=_local_to_remote)
            if hit is not None:                    # a build op already made it here (12-11)
                _op_made.pop(hit, None)
                _remote_ids[rid] = hit
                _local_to_remote[hit] = rid
                network._log("buy_sync: def {} from {} = {}, already made by their build op".format(
                    data.get("def_id"), rid, hit))
                return
            if not data.get("_waited") and _ops_flowing(time.time()):
                _deferred.append((time.time() + OP_DEFER, data))
                return
            with _lock:
                twin = match_op_made(fresh(_born, time.time(), taken=_local_to_remote), int(data["def_id"]),
                                     x, y, z, max_dist=TWIN_DIST)
                if twin is not None:
                    _born.pop(twin, None)
                    _remote_ids[rid] = twin
                    _local_to_remote[twin] = rid
            if twin is not None:
                network._log("buy_sync: def {} from {} = our own {} (same interaction ran here)".format(
                    data.get("def_id"), rid, twin))
                return
            if not def_known(data["def_id"]):
                _note_missing_cc(int(data["def_id"]), data.get("dn"))
                return
            from objects.system import create_object
            want = pick_obj_id(rid, _id_taken)
            obj = create_object(int(data["def_id"]), obj_id=want) if want else None
            if obj is None:
                if want:
                    network._log("buy_sync: could not make {} under its own id {} - new id".format(
                        data.get("def_id"), rid))
                obj = create_object(int(data["def_id"]))
            if obj is None:
                return
            if data.get("data"):
                try:                               # the maker's copy: quality, picture, servings...
                    import base64
                    from protocolbuffers import FileSerialization_pb2
                    od = FileSerialization_pb2.ObjectData()
                    od.ParseFromString(base64.b64decode(data["data"]))
                    obj.load_object(od, inline_finalize=True)
                except Exception as e:
                    network._log("buy_sync: object data load failed: {}".format(e))
            _remote_ids[rid] = int(obj.id)
            _local_to_remote[int(obj.id)] = rid
            _copies[int(obj.id)] = (rid, int(data["def_id"]), x, y, z, time.time())
            try:
                import build_buy
                if not (data.get("parent") and _put_in_slot(obj, data["parent"], data.get("slot"))):
                    obj.location = _location(x, y, z, rot, level)
                build_buy.add_object_to_buildbuy_system(obj.id)
            except Exception as e:
                network._log("buy_sync place error: {}".format(e))
            if data.get("scale") not in (None, 1, 1.0) or data.get("light") or data.get("name"):
                _apply_look(obj, None, data.get("scale"), data.get("light"), data.get("name"))
            _remember(obj)
            network._log("buy_sync: placed def {} as {} at {:.1f},{:.1f}".format(data.get("def_id"), int(obj.id), x, z))
            return
        if obj is None:
            return
        if data.get("parent") and _put_in_slot(obj, data["parent"], data.get("slot")):
            _remember(obj)
            network._log("buy_sync: slotted {} on {}".format(int(obj.id), data["parent"]))
            return
        obj.location = _location(x, y, z, rot, level)
        _remember(obj)
        network._log("buy_sync: moved {} to {:.1f},{:.1f}".format(int(obj.id), x, z))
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


if sims4 is not None:
    @sims4.commands.Command('mp_buy_test', command_type=sims4.commands.CommandType.Live)
    def mp_buy_test(action="list", n=0, _connection=None):
        """Testing: 'list' logs the lot's furniture; 'copy <n>' places a copy of item n 1 m away
        (same as buying it); 'move <n>' nudges item n 1 m; 'del <n>' deletes item n."""
        objs = sorted((o for o in _iter_lot_objects()), key=lambda o: o.id)
        if action == "list":
            for i, o in enumerate(objs[:40]):
                st = _obj_state(o)
                network._log("buy test: #{} id {} def {} at {}".format(i, o.id, st[5] if st else "?", st[:3] if st else "?"))
            _out("buy test: {} objects listed in the log".format(len(objs)), _connection)
            return
        o = objs[int(n)]
        st = _obj_state(o)
        if action == "copy":
            import objects.system
            new = objects.system.create_object(st[5])
            new.location = _location(st[0] + 1.0, st[1], st[2], st[3], st[4])
            network._log("buy test: copied def {} -> new id {}".format(st[5], new.id))
        elif action == "move":
            o.location = _location(st[0] + 1.0, st[1], st[2], st[3], st[4])
            network._log("buy test: moved id {}".format(o.id))
        elif action == "del":
            o.destroy(source=o, cause="S4OM buy test")
            network._log("buy test: deleted id {}".format(o.id))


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
