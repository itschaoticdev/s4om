# -*- coding: utf-8 -*-
"""S4OM visitors & walk-bys: joiners show exactly the Sims the host's game has on the lot.

Each PC used to spawn its own NPCs (walk-bys, visitors, neighbours), so the host saw a neighbour
the joiner didn't, and the joiner's own walk-bys never existed for the host. The host already
reports every Sim it controls (sync.py: position + walk every 5 s at least). On a joiner:
  - a reported Sim that isn't on the lot here -> spawned at that spot (if the Sim exists in
    this save - a brand-new generated NPC doesn't yet; logged)
  - an NPC on the lot here that the host hasn't reported for STALE seconds -> removed
Household Sims and the Sim this player plays are never touched.
"""
import time

from multimod import network

STALE = 20.0            # host reports every Sim at least every 5 s
RETRY = 10.0            # don't retry a failed spawn more often than this
_reported = {}          # sim id -> last time the host reported it
_tried = {}             # sim id -> last spawn attempt
_missing_logged = set()
_last_tick = 0.0


# ---------- pure (tested) ----------
def to_remove(instanced, household, mine, reported, now, joined_at, stale=STALE):
    """NPC ids on our lot the host no longer has. Nothing until we've been in the session a
    while (the host's first reports need time to arrive)."""
    if now - joined_at < stale:
        return []
    return sorted(s for s in instanced
                  if s not in household and s != mine and now - reported.get(s, 0) > stale)


def should_spawn(sim_id, now, tried, retry=RETRY):
    return now - tried.get(sim_id, 0) >= retry


# ---------- called by sync.process_message ----------
def reported(sim_id, pos):
    """Host reported this Sim. Spawn it here if it isn't on our lot."""
    if network._is_host:
        return
    sid = int(sim_id)
    now = time.time()
    _reported[sid] = now
    try:
        import services
        si = services.sim_info_manager().get(sid)
        if si is None:
            if sid not in _missing_logged:
                _missing_logged.add(sid)
                network._log("npc_sync: host has Sim {} that isn't in this save yet".format(sid))
            return
        if si.get_sim_instance() is not None or not should_spawn(sid, now, _tried):
            return
        _tried[sid] = now
        from sims.sim_spawner import SimSpawner
        from sims4.math import Vector3
        SimSpawner.spawn_sim(si, sim_position=Vector3(float(pos[0]), float(pos[1]), float(pos[2])),
                             spawn_at_lot=False, use_fgl=True)
        network._log("npc_sync: spawned {} {} like on the host".format(si.first_name, sid))
    except Exception as e:
        network._log("npc_sync spawn error: {}".format(e))


_joined_at = None


def tick():
    """Joiner, every few seconds: remove NPCs the host doesn't have."""
    global _last_tick, _joined_at
    now = time.time()
    if network._is_host or network._client_socket is None:
        _joined_at = None
        return
    if _joined_at is None:
        _joined_at = now
    if now - _last_tick < 3.0:
        return
    _last_tick = now
    try:
        import services
        from multimod import sync
        hh = services.active_household()
        household = {int(s.id) for s in hh.sim_info_gen()} if hh is not None else set()
        inst = {int(s.sim_info.id): s for s in services.sim_info_manager().instanced_sims_gen()}
        for sid in to_remove(set(inst), household, sync._get_my_sim_id(), _reported, now, _joined_at):
            sim = inst[sid]
            sim.schedule_destroy_asap(source=sim, cause="S4OM: not on the host's lot")
            network._log("npc_sync: removed {} {} (host doesn't have them)".format(sim.sim_info.first_name, sid))
            _reported[sid] = now        # don't spam while it's leaving
    except Exception as e:
        network._log("npc_sync tick error: {}".format(e))
