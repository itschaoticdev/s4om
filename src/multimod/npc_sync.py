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
_load_fails = {}        # sim id -> failed loads of the host's copy (12-12: a failed load never asked again)
LOAD_RETRIES = 3
_last_tick = 0.0


# ---------- pure (tested) ----------
def to_remove(instanced, household, mine, reported, now, joined_at, stale=STALE):
    """NPC ids on our lot the host no longer has. Nothing until we've been in the session a
    while (the host's first reports need time to arrive)."""
    if now - joined_at < stale:
        return []
    return sorted(s for s in instanced
                  if s not in household and s != mine and now - reported.get(s, 0) > stale)


MAX_BACKOFF = 300.0     # fork 2026-11-15 (ticket #4): a Sim that won't stay was re-spawned every 10 s forever
_attempts = {}          # sim id -> spawns in a row that didn't leave the Sim on the lot


def retry_after(attempts, retry=RETRY, cap=MAX_BACKOFF):
    """Pure (tested): 10 s, 20 s, 40 s ... up to 5 min between tries for the same Sim."""
    return min(cap, retry * (2 ** max(0, attempts - 1))) if attempts else retry


def should_spawn(sim_id, now, tried, retry=RETRY, attempts=None):
    n = (attempts or {}).get(sim_id, 0)
    return now - tried.get(sim_id, 0) >= retry_after(n, retry)


# ---------- called by sync.process_message ----------
def host_should_spawn(reported_zone, my_zone, host_in_lot, travelling, instanced):
    """Pure (tested). Host: a joiner reported its own Sim. Put it on our lot only when the joiner
    is on this same lot (zone in its keyframe - old builds send none -> never), the host is in,
    no travel is under way, and our game doesn't have the Sim here."""
    return bool(reported_zone) and int(reported_zone) == int(my_zone or 0) and host_in_lot \
        and not travelling and not instanced


def reported(sim_id, pos, zone=None):
    """Host reported this Sim. Spawn it here if it isn't on our lot.

    2026-11-28 (ticket #6): on the HOST, a joiner's own Sim that the host's game left on another
    lot (travelled back without it) never came back - every action for it was dropped as "not on
    this lot" and the joiner's Sim was simply missing at home. Same spawn, joiner -> host."""
    sid = int(sim_id)
    now = time.time()
    # 12-06: while this PC's lot is still loading there is no zone yet: every report for a Sim
    # logged "'NoneType' object has no attribute 'sim_info_manager'" (dozens per join). Wait.
    try:
        import services
        if services.current_zone() is None:
            return
    except Exception:
        return
    # 12-10 (Ptitlu, 7 in one join): the zone exists while the loading screen is still up, and the game's
    # spawner failed there ("'NoneType' object has no attribute 'try_get_spawner_tag_override'",
    # LoadingScreenActiveFlag 1). Spawn only once our own Sim is in the lot; reports repeat every few seconds.
    if not network._has_active_sim():
        return
    if network._is_host:
        if not zone:
            return
        try:
            import services
            from multimod import lobby
            si = services.sim_info_manager().get(sid)
            if si is None or not host_should_spawn(zone, services.current_zone_id(), network._has_active_sim(),
                                                   lobby.is_travel_active(), instanced(si)):
                if si is not None and instanced(si):
                    _attempts.pop(sid, None)
                return
        except Exception as e:
            network._log("npc_sync host check error: {}".format(e))
            return
    _reported[sid] = now
    try:
        import services
        si = services.sim_info_manager().get(sid)
        if si is None:
            if sid not in _missing_logged:
                _missing_logged.add(sid)
                network._log("npc_sync: host has Sim {} that isn't in this save yet - asking for them".format(sid))
                network._send_json(network._client_socket, {"type": "npc_req", "sim_id": sid})
            return
        if instanced(si):
            _attempts.pop(sid, None)            # they're here - next time they leave, start fresh
            return
        if not should_spawn(sid, now, _tried, attempts=_attempts):
            return
        _tried[sid] = now
        n = _attempts[sid] = _attempts.get(sid, 0) + 1
        from sims.sim_spawner import SimSpawner
        from sims4.math import Vector3
        global _allow
        _allow = True
        try:
            ok = SimSpawner.spawn_sim(si, sim_position=Vector3(float(pos[0]), float(pos[1]), float(pos[2])),
                                      spawn_at_lot=False, use_fgl=True)
        finally:
            _allow = False
        if ok is False:
            network._log("npc_sync: game refused to spawn {} {} (try {}, next in {:.0f}s)".format(
                si.first_name, sid, n, retry_after(n)))
        elif n == 1 or n in (3, 6):
            network._log("npc_sync: spawned {} {} like on {}{}".format(
                si.first_name, sid, "the joiner's lot (their Sim)" if network._is_host else "the host",
                "" if n == 1 else " (try {}, they keep leaving - next in {:.0f}s)".format(n, retry_after(n))))
    except Exception as e:
        network._log("npc_sync spawn error: {}".format(e))


def instanced(si):
    """True when the Sim is on this lot in any form - also hidden (rabbit hole, abduction, in a car...).
    12-07 dora: get_sim_instance() leaves hidden Sims out, so npc_sync spawned one that was there and the
    game raised "Attempting to set instanced sim into current zone" into lastException."""
    try:
        from objects import ALL_HIDDEN_REASONS
        return si.get_sim_instance(allow_hidden_flags=ALL_HIDDEN_REASONS) is not None
    except Exception:
        try:
            return si.is_instanced() or si.get_sim_instance() is not None
        except Exception:
            return si.get_sim_instance() is not None


_joined_at = None
_allow = False          # True while npc_sync itself spawns a host-reported Sim
_blocked = 0


def should_block(is_host, in_session, from_load, selectable, in_household, allowed):
    """Pure (tested): refuse the joiner's own NPC spawns (walk-bys, visitors, service Sims) -
    the host's game decides who is on the lot and npc_sync spawns them here."""
    return (not is_host) and in_session and not from_load and not selectable and not in_household and not allowed


_leave_off = {"mgr": None}


def keep_visitors(joined):
    """The game puts every NPC without a role on this lot in its "leave" situation and sends them home 5 game minutes
    later (situations/complex/leave_situation.py). The host's visitors have their role on the host's PC only, so on
    every joiner they walked off and were spawned again about every 10 s (12-24: half of all spawns). The host's game
    decides who leaves, so that situation is off while joined - with the game's own switch - and back on after."""
    if not joined and _leave_off["mgr"] is None:
        return False
    try:
        import services
        mgr = services.get_zone_situation_manager()
        if not joined and mgr is not _leave_off["mgr"]:
            _leave_off["mgr"] = None            # another lot since: that one was never switched
            return False
        leave = mgr.get(mgr._leave_situation_id) if mgr is not None else None
        if leave is None:
            return False
        if bool(leave.leave_enabled) == (not joined):
            _leave_off["mgr"] = mgr if joined else None
            return False
        leave.set_leave_enabled(not joined)
        _leave_off["mgr"] = mgr if joined else None
        network._log("npc_sync: the game's own 'send visitors home' is {}".format(
            "off (the host decides who leaves)" if joined else "on again"))
        return True
    except Exception as e:
        if not _leave_off.get("told"):
            _leave_off["told"] = True
            network._log("npc_sync: leave switch failed: {}".format(e))
        return False


_guard = {"installed": False, "told": False}


def install():
    """Wrap SimSpawner.spawn_sim (sims/sim_spawner.py). The game has its own switch that refuses
    non-selectable spawns (disable_spawning_non_selectable_sims), so callers handle False."""
    try:
        from sims.sim_spawner import SimSpawner
        if getattr(SimSpawner.spawn_sim, "_s4om", False):
            return True
        if _guard["installed"]:
            # 12-17 (USER111): another mod wrapped spawn_sim over ours 25 s later with a plain function. Ours is
            # still inside its wrapper; re-wrapping failed every 3 s ("'function' object has no attribute
            # '__func__'", 300+ log lines). Leave it.
            if not _guard["told"]:
                _guard["told"] = True
                network._log("npc_sync: another mod wrapped the Sim spawner over ours ({}); ours still runs "
                             "inside it".format(getattr(SimSpawner.spawn_sim, "__module__", "?")))
            return True
        orig = getattr(SimSpawner.spawn_sim, "__func__", None)
        if orig is None:
            if not _guard["told"]:
                _guard["told"] = True
                network._log("npc_sync: spawn guard not installed - another mod ({}) replaced the Sim spawner with "
                             "a plain function".format(getattr(SimSpawner.spawn_sim, "__module__", "?")))
            return False

        def spawn_sim(cls, sim_info, *args, **kwargs):
            global _blocked
            try:
                import services
                hh = services.active_household()
                block = should_block(network._is_host, network._client_socket is not None,
                                     bool(kwargs.get("from_load")), bool(getattr(sim_info, "is_selectable", False)),
                                     hh is not None and sim_info.household is hh, _allow)
            except Exception:
                block = False
            if block:
                _blocked += 1
                if _blocked <= 20 or _blocked % 50 == 0:
                    network._log("npc_sync: kept {} off the lot (the host decides who's here) #{}".format(
                        getattr(sim_info, "first_name", "?"), _blocked))
                return False
            return orig(cls, sim_info, *args, **kwargs)
        spawn_sim._s4om = True
        SimSpawner.spawn_sim = classmethod(spawn_sim)
        _guard["installed"] = True
        network._log("npc_sync: spawn guard installed")
        return True
    except Exception as e:
        network._log("npc_sync: spawn guard failed: {}".format(e))
        return False


def tick():
    """Joiner, every few seconds: remove NPCs the host doesn't have."""
    global _last_tick, _joined_at
    now = time.time()
    if network._is_host or network._client_socket is None:
        _joined_at = None
        if network.zone_ready():
            keep_visitors(False)
        return
    # 12-06: between lots (after a teardown, before the next load) every tick failed ('NoneType' ...
    # 'client_manager', live log). Wait for the lot, and start the grace period again after each load so
    # NPCs the host has not reported yet on the new lot are not removed straight away.
    if not network.zone_ready():
        _joined_at = None
        return
    if _joined_at is None:
        _joined_at = now
    if now - _last_tick < 3.0:
        return
    _last_tick = now
    install()
    keep_visitors(True)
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


# ---------- brand-new NPCs (made during play on the host's PC) ----------
def on_request(data, sender_pid=None):
    """Host: a joiner doesn't have this Sim (generated during play) - send the Sim and their
    household as the game saves them (persistence protos), so the joiner can load them."""
    if not network._is_host:
        return
    try:
        import base64
        import services
        sid = int(data.get("sim_id", 0))
        si = services.sim_info_manager().get(sid)
        if si is None or si.household is None:
            return
        hh = si.household
        ps = services.get_persistence_service()
        sims = []
        for member in hh.sim_info_gen():
            member.save_sim()
            proto = ps.get_sim_proto_buff(member.sim_id)
            if proto is not None:
                sims.append(base64.b64encode(proto.SerializeToString()).decode())
        hh.save_data()
        hproto = ps.get_household_proto_buff(hh.id)
        if hproto is None:
            return
        network._broadcast({"type": "npc_data", "sim_id": sid, "household_id": int(hh.id), "sims": sims,
                            "household": base64.b64encode(hproto.SerializeToString()).decode()})
        network._log("npc_sync: sent {} {} (+{} household) to joiners".format(si.first_name, sid, len(sims) - 1))
    except Exception as e:
        network._log("npc_sync: send npc failed: {}".format(e))


def on_data(data):
    """Joiner: load a Sim (and household) the host made during play into this game."""
    if network._is_host:
        return
    try:
        import base64
        import services
        from protocolbuffers import FileSerialization_pb2, Sims_pb2
        from sims.household_manager import HouseholdFixupHelper
        sim_cls = type(Sims_pb2.AccountFamilyData().sim.add())   # the save's Sim record type (byos.py loads these)
        hm = services.household_manager()
        if hm.get(int(data.get("household_id", 0))) is not None:
            return
        ps = services.get_persistence_service()
        for b in data.get("sims") or []:
            raw = base64.b64decode(b)
            probe = sim_cls()
            probe.ParseFromString(raw)
            if ps.get_sim_proto_buff(probe.sim_id) is None:
                ps.add_sim_proto_buff(probe.sim_id).MergeFrom(probe)
        hproto = FileSerialization_pb2.HouseholdData()
        hproto.ParseFromString(base64.b64decode(data.get("household") or ""))
        fixup = HouseholdFixupHelper()
        hm.load_household_from_household_proto(hproto, fixup_helper=fixup)
        fixup.fix_shared_sim_households()
        _missing_logged.discard(int(data.get("sim_id", 0)))
        network._log("npc_sync: loaded new Sim {} from the host".format(data.get("sim_id")))
    except Exception as e:
        sid = int(data.get("sim_id", 0) or 0)
        n = _load_fails[sid] = _load_fails.get(sid, 0) + 1
        if ask_again(n):
            _missing_logged.discard(sid)        # the next report asks the host again
        network._log("npc_sync: load npc failed: {}{}".format(
            e, " - asking again at the next report" if ask_again(n) else " - not asked again"))


def ask_again(fails, retries=LOAD_RETRIES):
    """Pure (tested): after a failed load, ask the host for the Sim again (up to `retries` times)."""
    return 0 < fails <= retries


# ---------- testing ----------
try:
    import sims4.commands

    @sims4.commands.Command('mp_npc_test', command_type=sims4.commands.CommandType.Live)
    def mp_npc_test(_connection=None):
        """Testing: make a brand-new Sim (new household) and put them on the lot near the selected Sim."""
        import services
        from sims.sim_spawner import SimSpawner
        from sims.sim_info_types import Age, Gender
        try:
            from sims.sim_spawner import SimCreator
        except ImportError:
            from sims.sim_creator import SimCreator      # moved between game versions
        (infos, hh) = SimSpawner.create_sim_infos((SimCreator(age=Age.ADULT, gender=Gender.FEMALE),),
                                                  creation_source="S4OM npc test")
        si = infos[0]
        me = services.client_manager().get_first_client().active_sim
        SimSpawner.spawn_sim(si, sim_position=me.position, spawn_at_lot=False)
        network._log("npc test: new Sim {} {} (household {})".format(si.first_name, si.sim_id, hh.id))
except Exception:
    pass
