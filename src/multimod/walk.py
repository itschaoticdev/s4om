# -*- coding: utf-8 -*-
"""S4OM walking: another player's Sim WALKS to where they are instead of sliding there.

sync.py receives each remote Sim's position. Before this, the receiving game slid the Sim
along the ground (set location in small steps) - no walk animation, it looked like gliding.
Now, when the Sim is more than a step away, its game pushes the game's own "Go Here"
(terrain-GoHere) at that spot, so it routes around furniture with the normal walk. Short
corrections still slide; a Sim that's very far away (or not getting anywhere) still jumps.

Runs on the game's main thread (called from sync.process_message).
"""
import time

from multimod import network

WALK_MIN = 1.0          # closer than this: just slide the last bit
TELEPORT_DIST = 30.0    # further than this: jump (other floor, other side of the lot)
REPUSH_MOVE = 1.0       # the target moved this far from where we sent them -> walk there instead
REPUSH_EVERY = 1.0      # at most one new Go Here per Sim per second
STUCK_AFTER = 8.0       # walking this long without getting there -> fall back to sliding

_pushed = {}            # sim id -> (target (x, y, z), time pushed)
FAILS_BEFORE_PAUSE = 3  # Go Here refused this many times in a row ->
PAUSE_AFTER_FAILS = 30.0  # ... slide this Sim for a while instead of asking again
_fails = {}             # sim id -> (refusals in a row, no Go Here until)
_go_here = None
_lookup_failed = False


# ---------- pure (tested) ----------
def _d(a, b):
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2) ** 0.5


def decide(cur, target, pushed, now):
    """What to do with a remote Sim: 'slide', 'teleport', 'walk' (push Go Here) or 'walking'
    (already on the way - leave them alone). pushed = (target, time) of the last Go Here or None."""
    dist = _d(cur, target)
    if dist < WALK_MIN:
        return "slide"
    if dist > TELEPORT_DIST:
        return "teleport"
    if pushed is not None:
        p_target, p_at = pushed
        if _d(p_target, target) < REPUSH_MOVE:
            return "slide" if now - p_at > STUCK_AFTER else "walking"
        if now - p_at < REPUSH_EVERY:
            return "walking"
    return "walk"


def note_push(fails, sim_id, ok, now):
    """Pure (tested). Count refused Go Heres; returns True when this Sim should pause walking.
    fork 2026-11-27: a player's log had visitors refused 155 times (2 pushes per position update,
    every update, on the game's main thread) while they slid around anyway."""
    if ok:
        fails.pop(sim_id, None)
        return False
    n = fails.get(sim_id, (0, 0.0))[0] + 1
    until = now + PAUSE_AFTER_FAILS if n >= FAILS_BEFORE_PAUSE else 0.0
    fails[sim_id] = (0 if until else n, until)
    return bool(until)


def paused(fails, sim_id, now):
    return fails.get(sim_id, (0, 0.0))[1] > now


def queued_blocker(entries):
    """Pure (tested). entries = (name, visible, finishing, is_super, collapsible) for the Sim's QUEUED
    super interactions in order. The game collapses two collapsible SIs next to each other by cancelling
    the EARLIER one (InteractionQueue._resolve_collapsible_interaction), and our Go Here goes in NEXT -
    in front of anything queued. 12-13: 65 of 97 "refused Go Here" in real logs were exactly that
    ("Interaction finished during append ... INTERACTION_QUEUE"), then the Sim slid for 30 s.
    Returns (name, is_go_here) of the first queued SI that would cancel ours, or None."""
    for name, visible, finishing, is_super, collapsible in entries:
        if visible and not finishing and is_super and collapsible:
            n = str(name or "")
            return n, "gohere" in n.lower().replace("_", "").replace("-", "")
    return None


def _queued_entries(sim):
    out = []
    try:
        for si in sim.queue.queued_super_interactions_gen():
            out.append((getattr(getattr(si, "affordance", None), "__name__", type(si).__name__),
                        bool(getattr(si, "visible", False)), bool(getattr(si, "is_finishing", False)),
                        bool(getattr(si, "is_super", False)), bool(getattr(si, "collapsible", False))))
    except Exception:
        pass
    return out


_queued_told = {}       # sim id -> last time "waits for its queued action" was logged


def queued_action(sim, sim_id, now):
    """Game side: a queued action that would cancel a new Go Here. An older Go Here of ours is cancelled
    here (the new one replaces it) and None is returned; another action (mirrored from its owner, it
    routes the Sim itself) is returned by name - don't push, it isn't a refusal."""
    b = queued_blocker(_queued_entries(sim))
    if b is None:
        return None
    name, is_go_here = b
    if is_go_here:
        try:
            from interactions.interaction_finisher import FinishingType
        except Exception:
            try:
                from interactions import FinishingType
            except Exception:
                FinishingType = None
        try:
            for si in list(sim.queue.queued_super_interactions_gen()):
                if getattr(getattr(si, "affordance", None), "__name__", "") == name and FinishingType is not None:
                    si.cancel(FinishingType.INTERACTION_QUEUE, cancel_reason_msg="S4OM: a newer Go Here replaces it")
        except Exception as e:
            network._log("walk: couldn't cancel the older Go Here: {}".format(e))
        return None
    if now - _queued_told.get(sim_id, 0.0) >= 60.0:
        _queued_told[sim_id] = now
        network._log("walk: sim {} has {} queued - it walks there itself; no Go Here".format(sim_id, name))
    return name


def pick_go_here(affs):
    """The plain adult Go Here among the game's Go Here interactions (pure, tested):
    not the toddler/bike/ocean/pool/rally/debug variants; shortest name wins."""
    bad = ("toddler", "bike", "ocean", "pool", "rally", "debug", "swim", "horse", "child", "pet", "dog",
           "cat", "fade", "canoe", "snow", "moveaway")
    ok = [a for a in affs if not any(b in getattr(a, "__name__", "").lower() for b in bad)]
    exact = [a for a in ok if getattr(a, "__name__", "").lower() in ("terrain-gohere", "terrain_gohere")]
    pool = exact or ok
    return min(pool, key=lambda a: len(getattr(a, "__name__", ""))) if pool else None


# ---------- game ----------
def _affordance():
    global _go_here, _lookup_failed
    if _go_here is not None or _lookup_failed:
        return _go_here
    try:
        import services
        import sims4.resources
        # the same list the game's own click-on-the-ground menu uses
        terrain = services.terrain_service.terrain_object()
        found = [a for a in terrain.super_affordances() if "gohere" in getattr(a, "__name__", "").lower()]
        if not found:
            mgr = services.get_instance_manager(sims4.resources.Types.INTERACTION)
            found = [a for a in mgr.types.values() if "gohere" in getattr(a, "__name__", "").lower()]
        network._log("walk: Go Here candidates: {}".format(sorted(getattr(a, "__name__", "?") for a in found)[:20]))
        _go_here = pick_go_here(found)
        network._log("walk: using {}".format(getattr(_go_here, "__name__", None)))
    except Exception as e:
        network._log("walk: Go Here lookup failed: {}".format(e))
    if _go_here is None:
        _lookup_failed = True
        network._log("walk: no Go Here interaction found - remote Sims slide instead")
    return _go_here


# 12-12: positions carried no floor. Go Here and slides used the copy's OWN routing surface, so when the
# owner went upstairs (or into the pool) the copy was sent to that x,z on its old floor: 8 of the reasoned
# refusals in the logs were "Cannot GoHere! Unroutable area". Positions now carry [level, surface type].
def surface_key(rs):
    """[level, surface type] of a routing surface, or None."""
    try:
        return [int(rs.secondary_id), int(rs.type)]
    except Exception:
        return None


def same_surface(cur_key, key):
    """Pure (tested): True when key names the surface we're on already (or says nothing usable)."""
    try:
        if not key or len(key) != 2:
            return True
        return cur_key is not None and [int(key[0]), int(key[1])] == [int(cur_key[0]), int(cur_key[1])]
    except Exception:
        return True


def surface_from_key(key, current):
    """The routing surface key names on this lot; current when it's the same one or can't be made."""
    if same_surface(surface_key(current), key):
        return current
    try:
        import routing
        import services
        return routing.SurfaceIdentifier(services.current_zone_id() or 0, int(key[0]), routing.SurfaceType(int(key[1])))
    except Exception:
        return current


def push_go_here(sim, pos, srf=None):
    """Make this Sim walk to pos with the game's own Go Here. Returns True if it was queued."""
    aff = _affordance()
    if aff is None:
        return False
    try:
        from sims4.math import Vector3
        from objects.terrain import TerrainPoint
        from interactions.context import InteractionContext, QueueInsertStrategy
        from interactions.priority import Priority
        from server.pick_info import PickInfo, PickType
        v = Vector3(float(pos[0]), float(pos[1]), float(pos[2]))
        surface = surface_from_key(srf, sim.routing_surface)
        target = TerrainPoint.create_for_position_and_orientation(position=v, routing_surface=surface)
        pick = PickInfo(pick_type=PickType.PICK_TERRAIN, target=target, location=v, routing_surface=surface)
        ctx = InteractionContext(sim, InteractionContext.SOURCE_SCRIPT, Priority.High,
                                 insert_strategy=QueueInsertStrategy.NEXT, pick=pick)
        res = sim.push_super_affordance(aff, target, ctx)
        if not res:
            # 12-11: 365 "refused Go Here" in 2 days of real logs with no reason kept - keep the game's
            _last_refusal[getattr(getattr(sim, "sim_info", None), "id", 0)] = str(res)[:160]
        return bool(res)
    except Exception as e:
        network._log("walk: Go Here failed: {}".format(e))
        return False


_last_refusal = {}      # sim id -> why the game refused the last Go Here
_routes = {}            # sim id -> (dest (x, y, z), time) - walking the owner's own route


def route_action(current, dest, has_dest, now, cur_pos, pos):
    """Pure (tested). The owner's game says where its Sim's walk ends ("dest") the moment the
    walk starts, so we walk the same route at the same time instead of chasing old positions.
    Returns 'go' (push Go Here to dest), 'follow' (on that walk - ignore in-between positions),
    'stop' (owner stopped walking - forget the route) or None (no route info, old behaviour)."""
    if has_dest and dest is None:
        return "stop" if current is not None else None
    if dest is not None:
        d = (float(dest[0]), float(dest[1]), float(dest[2]))
        if current is None or _d(current[0], d) > 0.5:
            return "go"
        return "follow" if now - current[1] < 30.0 and _d(cur_pos, pos) < TELEPORT_DIST else None
    if current is not None and now - current[1] < 30.0 and _d(cur_pos, pos) < TELEPORT_DIST:
        return "follow"
    return None


def handle(sim, sim_id, pos, dest=None, has_dest=False, srf=None, dsrf=None):
    """Called for each remote position. Returns True if the Sim is walking (caller must NOT also
    slide it), False to let the caller slide/jump as before."""
    try:
        c = sim.position
        cur = (c.x, c.y, c.z)
    except Exception:
        return False
    target = (float(pos[0]), float(pos[1]), float(pos[2]))
    now = time.time()
    if paused(_fails, sim_id, now):
        _routes.pop(sim_id, None)
        _pushed.pop(sim_id, None)
        return False            # this Sim keeps refusing Go Here - slide it for now
    r = route_action(_routes.get(sim_id), dest, has_dest, now, cur, target)
    if r == "go":
        d = (float(dest[0]), float(dest[1]), float(dest[2]))
        if _d(cur, target) < TELEPORT_DIST and queued_action(sim, sim_id, now):
            return True         # its queued action takes it there; a Go Here would only be collapsed away
        ok = push_go_here(sim, d, dsrf or srf)
        if note_push(_fails, sim_id, ok, now):
            network._log("walk: sim {} refused Go Here {} times - sliding it for {:.0f}s ({})".format(
                sim_id, FAILS_BEFORE_PAUSE, PAUSE_AFTER_FAILS, _last_refusal.pop(int(sim_id), "no reason")))
        elif ok or _fails.get(sim_id, (0, 0))[0] <= 1:
            network._log("walk: sim {} walking to {:.1f},{:.1f} -> {}".format(sim_id, d[0], d[2], ok))
        if ok:
            _routes[sim_id] = (d, now)
            return True
        _pushed.pop(sim_id, None)
        return False            # refused just now - don't ask a second time in the same update
    elif r == "follow":
        return True
    elif r == "stop":
        _routes.pop(sim_id, None)
    what = decide(cur, target, _pushed.get(sim_id), now)
    try:
        from multimod import interaction_sync
        busy = interaction_sync.recently_applied(sim_id)
    except Exception:
        busy = False
    if busy and what != "teleport":
        return True             # sitting / cooking / chatting for the other player - leave them be
    if what == "walking":
        return True
    if what == "walk":
        if queued_action(sim, sim_id, now):
            return True
        ok = push_go_here(sim, target, srf)
        note_push(_fails, sim_id, ok, now)
        if ok:
            _pushed[sim_id] = (target, now)
            return True
    _pushed.pop(sim_id, None)
    return False


# ---------- console (testing) ----------
try:
    import sims4.commands

    @sims4.commands.Command('mp_walk_test', command_type=sims4.commands.CommandType.Live)
    def mp_walk_test(dx="4", dz="0", _connection=None):
        """Send the selected Sim walking dx/dz metres with the same call remote Sims get."""
        import services
        out = sims4.commands.CheatOutput(_connection)
        sim = services.client_manager().get_first_client().active_sim
        p = sim.position
        ok = push_go_here(sim, (p.x + float(dx), p.y, p.z + float(dz)))
        out("walk test: {}".format(ok))
        network._log("walk test: {} from {:.1f},{:.1f} by {},{}".format(ok, p.x, p.z, dx, dz))
except Exception:
    pass
