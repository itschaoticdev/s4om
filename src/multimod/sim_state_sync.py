# -*- coding: utf-8 -*-
"""S4OM Sim state sync: traits, careers and satisfaction points - plus auto-solve needs.

Each player owns their own Sim. Every few seconds the mod reads that Sim's
  - traits that matter to gameplay: personality, reward-store traits, aspiration,
    lifestyles, likes/dislikes, fears, child rewards (traits.trait_type.TraitType)
  - careers and the level in each (career_tracker.careers -> career.user_level)
  - satisfaction points (rewards store currency)
and when anything changed, sends the full set. Everyone else applies it to that Sim on
their PC (the host forwards it to other joiners). Cheats that change these
(traits.equip_trait, careers.promote, sims.give_satisfaction_points, ...) sync the same way,
because the result is what's sent, not the command.

Auto-solve needs (launcher option "auto_needs", host only): Sims whose player isn't at
their PC, or household Sims nobody controls, get their needs topped up when they get low,
so nobody comes back to a starving Sim.
"""
import time

from multimod import network

SYNC_TRAIT_TYPES = (0, 1, 6, 21, 22, 23, 29, 36)   # PERSONALITY GAMEPLAY ASPIRATION LIFESTYLE LIKE DISLIKE FEAR CHILD_REWARD
# 12-22 (S4MP 2026.13.0 "trait syncing" + "phone cover colour"): WALKSTYLE 2, SIM_PHONE 9 (phone case colour),
# UNIVERSITY_DEGREE 18, FOOD_RESTRICTION 24, TEMPERAMENT 26 (horses), HIGH_SCHOOL 30,
# GAMEPLAY_OBJECT_PREFERENCE 31, HORSE_ACCOLADE 34, MASTERY_PERK 35. Left out: HIDDEN, GHOST, PHASE, INFECTION,
# CURSE, ROBOT*, PACK_* (their own systems set them on each PC).
SYNC_TRAIT_TYPES = SYNC_TRAIT_TYPES + (2, 9, 18, 24, 26, 30, 31, 34, 35)
# statistics worth sharing, matched on the tuning name: Social Bunny followers, occult ranks and
# power/perk/talent points (vampire, spellcaster, werewolf...), fame and reputation
STAT_KEYWORDS = ("skill", "follower", "rank", "perk", "point", "power", "fame", "reputation", "talent",
                 "spellcaster", "vampire", "werewolf", "occult", "mermaid", "alien")
SEND_EVERY = 3.0
NEEDS_EVERY = 10.0
NEED_LOW, NEED_REFILL = -40.0, 30.0               # motive commodities run -100..100

_last_sent = {}            # sim id -> last state sent (fork: the host sends ALL the Sims it controls)
MOTIVE_STEP = 5           # needs are sent rounded to 5 (they drift every second)
_last_read = 0.0
_last_needs = 0.0
_applying = False
REFRESH_EVERY = 60.0   # 12-11: resend unchanged too - another PC's own drift (a mirrored "try for baby"
_sent_at = {}          # rolling a pregnancy there) was never corrected while ours stayed the same


# ---------- reading ----------
def _my_sim_info():
    try:
        from multimod import sync
        sim = sync._get_active_sim()
        return sim.sim_info if sim is not None else None
    except Exception:
        return None


def read_state(si):
    traits = []
    try:
        for t in si.trait_tracker.equipped_traits:
            if int(getattr(t, "trait_type", -1)) in SYNC_TRAIT_TYPES:
                traits.append(int(t.guid64))
    except Exception:
        pass
    careers, at_work, tracks = [], [], {}
    try:
        for c in si.career_tracker.careers.values():
            careers.append([int(c.guid64), int(c.user_level)])
            try:                   # 12-11: which branch (Painter -> Realism / Patron) - see plan_tracks
                tracks[str(int(c.guid64))] = [int(c.current_track_tuning.guid64), int(c.level), int(c.user_level)]
            except Exception:
                pass
            if c.currently_at_work or getattr(c, "_rabbit_hole_id", None):   # 12-11: in the work rabbit
                at_work.append(int(c.guid64))                                  # hole counts (see work_retry)
    except Exception:
        pass
    try:
        sat = int(si.get_satisfaction_points())
    except Exception:
        sat = None
    stats, motives = {}, {}
    for tracker in (getattr(si, "statistic_tracker", None), getattr(si, "commodity_tracker", None)):
        try:
            for stat in (tracker or ()):
                name = type(stat).__name__.lower()
                if name.startswith("motive"):
                    # fork 2026-10-26: needs (hunger, energy, bladder, hygiene, fun, social) -
                    # the owner's PC decides them, everyone else shows the same bars
                    motives[str(int(stat.guid64))] = int(round(stat.get_value() / MOTIVE_STEP) * MOTIVE_STEP)
                    continue
                if not any(k in name for k in STAT_KEYWORDS):
                    continue                # skills now included (were skipped - Painting never synced)
                stats[str(int(stat.guid64))] = int(stat.get_value())
        except Exception:
            continue
    buffs = []
    try:
        for b in si.Buffs:              # moodlets (fork 2026-10-26: mood was only logged, never shown)
            if getattr(b, "visible", True) and getattr(b, "commodity", None) is None:
                buffs.append(int(b.guid64))   # commodity-driven ones follow the synced needs by themselves
    except Exception:
        pass
    try:
        age = int(si.age)
    except Exception:
        age = None
    try:                           # 12-11: chosen aspiration (age-up on another PC rolled a random one)
        asp = int(si.primary_aspiration.guid64) if si.primary_aspiration is not None else 0
    except Exception:
        asp = None
    return {"traits": sorted(traits), "careers": sorted(careers), "tracks": tracks, "asp": asp, "sat": sat, "stats": stats, "motives": motives,
            "buffs": sorted(buffs), "age": age, "ms": read_milestones(si), "unl": read_unlocks(si), "preg": read_preg(si), "sick": read_sick(si),
            "at_work": sorted(at_work)}


def read_milestones(si):
    """12-11 (S4MP developmental_milestones parity): milestones this Sim has done (first steps, first
    kiss, got married...). They unlock from events on the PC that ran them, so other PCs' panels
    stayed empty. Repeatable ones are left out (they restart by themselves). None = no tracker."""
    try:
        tr = si.developmental_milestone_tracker
        if tr is None:
            return None
        return sorted(int(m.guid64) for m in tr.get_all_completed_milestones() if not getattr(m, "repeatable", False))
    except Exception:
        return None


def read_unlocks(si):
    """12-11 (S4MP spell_overrides parity): what the Sim has learned - spells + potions (Realm of Magic),
    recipes from books, songs they wrote (custom name)... (sims/unlock_tracker.py). Unlocked by loot on
    the PC that ran it; the other PCs' spellbook / recipe lists stayed short. -> [[type, guid, name]]"""
    try:
        tr = si.unlock_tracker
        if tr is None:
            return None
        return sorted([int(u.tuning_class.tuning_manager.TYPE), int(u.tuning_class.guid64), u.name or ""]
                      for u in tr._unlocks)
    except Exception:
        return None


WORK_TRIES = 3
WORK_PAUSE = 600.0
_work_tries = {}   # (sim id, "go"/"back", career guid) -> [tries, first try]


def work_retry(tries, key, now, limit=WORK_TRIES, pause=WORK_PAUSE):
    """Pure (tested). 12-11 live logs: "synced back_from_work" 207 times for one Sim (and go_to_work 208
    for another) - every update, all session: this PC's career never changed (no rabbit hole to take
    them out of / the game refused one), so the plan asked again 4 s later. A go/back that keeps not
    taking is tried `limit` times, then left alone for `pause` seconds. True = try now."""
    t = tries.get(key)
    if t is None or now - t[1] > pause:
        tries[key] = [1, now]
        return True
    if t[0] >= limit:
        return False
    t[0] += 1
    return True


PREG_STEP = 5.0    # progress sent in steps (it creeps up every second)


def _preg_stat(si):
    tr = si.pregnancy_tracker
    typ = tr.PREGNANCY_COMMODITY_MAP.get(si.species)
    st_tr = si.get_tracker(typ) if typ is not None else None
    return typ, st_tr


def read_preg(si):
    """12-11 (S4MP pregnancy_overrides parity): pregnant on the owner's PC only - no bump, no "Pregnant"
    trait, no progress anywhere else, so other PCs never knew. -> 0 (not pregnant),
    [seed, parent_a, parent_b, origin, chosen partner, progress step] or None (no tracker)."""
    try:
        tr = si.pregnancy_tracker
        if tr is None:
            return None
        if not tr.is_pregnant:
            return 0
        typ, st_tr = _preg_stat(si)
        val = st_tr.get_value(typ) if st_tr is not None else 0
        pa, pb = (list(tr._parent_ids) + [0, 0])[:2]
        return [int(tr._seed), int(pa), int(pb), int(tr._origin), int(tr._chosen_partner_parent_id or 0),
                int(round(val / PREG_STEP))]
    except Exception:
        return None


def read_sick(si):
    """12-11: the illness itself (sickness_tracker: which one, found symptoms, exams/treatments tried).
    The buffs already synced, but the other PCs had no illness to diagnose or treat.
    -> 0 (well), [sickness, discovered, symptoms, exams, treatments, ruled out] or None (no tracker)."""
    try:
        tr = si.sickness_tracker
        if tr is None:
            return None
        cur = tr.current_sickness
        if cur is None:
            return 0
        g = lambda xs: sorted(int(x.guid64) for x in xs if x is not None)
        return [int(cur.guid64), bool(tr.has_discovered_sickness), g(tr.discovered_symptoms), g(tr.exams_performed),
                g(tr.treatments_performed), g(tr.ruled_out_treatments)]
    except Exception:
        return None


def plan_sick(local, remote):
    """Pure (tested) -> None, "clear", ("set", data) (another illness) or ("diag", data) (same one, new findings)."""
    r, l = remote.get("sick", None), local.get("sick", None)
    if r is None or l is None:
        return None
    if not r:
        return "clear" if l else None
    if not l or int(l[0]) != int(r[0]):
        return ("set", list(r))
    if list(l[1:]) != list(r[1:]):
        return ("diag", list(r))
    return None


def plan_preg(local, remote):
    """Pure (tested) -> None (leave it), "clear", or ("start" | "progress", data)."""
    r, l = remote.get("preg", None), local.get("preg", None)
    if r is None or l is None:
        return None                 # old peer / no tracker on one side
    if not r:
        return "clear" if l else None
    if not l or int(l[0]) != int(r[0]):
        return ("start", list(r))
    if int(l[5]) != int(r[5]):
        return ("progress", list(r))
    return None


def plan_unlocks(local, remote):
    """Pure (tested): unlocks to add here, as (type, guid, name). Add only."""
    r, l = remote.get("unl"), local.get("unl")
    if not isinstance(r, list) or not isinstance(l, list):
        return []
    have = {(int(a[0]), int(a[1]), a[2] or "") for a in l}
    return sorted({(int(a[0]), int(a[1]), a[2] or "") for a in r} - have)


def plan_milestones(local, remote):
    """Pure (tested): milestones to unlock here. Only ever adds - a milestone is never taken back."""
    r, l = remote.get("ms"), local.get("ms")
    if not isinstance(r, list) or not isinstance(l, list):
        return []
    return sorted(set(int(x) for x in r) - set(int(x) for x in l))


def tick(now=None):
    """Main thread: send our Sim's state when it changed; host: auto-solve needs."""
    global _last_sent, _last_read
    now = now or time.time()
    if not _branch_guard:
        try:
            _install_branch_guard()
        except Exception as e:
            network._log("sim_state: branch guard not installed: {}".format(e))
    if now - _last_read >= SEND_EVERY and _session():
        _last_read = now
        for si in _sims_to_send():
            state = read_state(si)
            stale = now - _sent_at.get(int(si.id), 0) >= REFRESH_EVERY
            if state != _last_sent.get(int(si.id)) or stale:
                _last_sent[int(si.id)] = state
                _sent_at[int(si.id)] = now
                msg = dict(state, type="sim_state", sim_id=int(si.id), ts=now)
                if network._is_host:
                    network._broadcast(msg)
                elif network._client_socket is not None:
                    network._send_json(network._client_socket, msg)
    _auto_needs(now)


def _session():
    return bool(network._clients) if network._is_host else network._client_socket is not None


def _sims_to_send():
    """Joiner: the Sim they play. Host: its own Sim + every household Sim no joiner plays
    (fork 2026-10-26 - before, only the host's selected Sim was ever sent)."""
    mine = _my_sim_info()
    out = [mine] if mine is not None else []
    if network._is_host:
        try:
            import services
            from multimod import dialog_router
            owners = dict(dialog_router._owners)
            for si in services.active_household().sim_info_gen():
                if si is not mine and owners.get(int(si.id)) in (None, 0) and si.is_instanced():
                    out.append(si)
        except Exception:
            pass
    return out


# ---------- applying ----------
def _manager(kind):
    import services
    import sims4.resources
    return services.get_instance_manager(getattr(sims4.resources.Types, kind))


def plan_tracks(local, remote):
    """Pure (tested). 12-11: careers whose branch differs here, as (career, track, level, user_level).
    A plain promote() across a branch point shows the "pick a branch" picker on THIS player's
    screen (or picks at random for a Sim they don't play), so those are set straight to the
    other player's branch instead. Old peers send no "tracks" -> nothing changes."""
    rt, lt = remote.get("tracks") or {}, local.get("tracks") or {}
    have = {int(g) for g, _ in (remote.get("careers") or [])}
    out = []
    for g, v in rt.items():
        try:
            g, track, level, user = int(g), int(v[0]), int(v[1]), int(v[2])
        except Exception:
            continue
        if g not in have:
            continue
        cur = lt.get(str(g))
        if cur is None or int(cur[0]) != track:
            out.append((g, track, level, user))
    return sorted(out)


def plan(local, remote):
    """What to change locally to match `remote`. Pure - tested without the game."""
    lt, rt = set(local["traits"]), set(remote.get("traits") or [])
    lc = {g: lvl for g, lvl in local["careers"]}
    rc = {int(g): int(lvl) for g, lvl in (remote.get("careers") or [])}
    out = {"add_traits": sorted(rt - lt), "remove_traits": sorted(lt - rt),
           "join": sorted((g, l) for g, l in rc.items() if g not in lc),
           "quit": sorted(g for g in lc if g not in rc),
           "tracks": plan_tracks(local, remote),
           "milestones": plan_milestones(local, remote),
           "unlocks": plan_unlocks(local, remote),
           "pregnancy": plan_preg(local, remote),
           "sickness": plan_sick(local, remote),
           "aspiration": int(remote["asp"]) if isinstance(remote.get("asp"), int) and remote["asp"]
           and remote["asp"] != local.get("asp") else 0,
           "level": sorted((g, rc[g] - lc[g]) for g in rc if g in lc and rc[g] != lc[g]
                           and g not in {t[0] for t in plan_tracks(local, remote)}),
           "sat_delta": 0,
           "go_to_work": sorted(set(remote.get("at_work") or []) - set(local.get("at_work") or [])),
           "back_from_work": sorted(set(local.get("at_work") or []) - set(remote.get("at_work") or []))
           if "at_work" in remote else [],
           "stats": {g: v for g, v in (remote.get("stats") or {}).items()
                     if g not in (local.get("stats") or {}) or abs(int(v) - int(local["stats"][g])) >= 1},
           "age_up": isinstance(remote.get("age"), int) and isinstance(local.get("age"), int)
           and remote["age"] > local["age"],
           "add_buffs": sorted(set(remote.get("buffs") or []) - set(local.get("buffs") or []))
           if "buffs" in remote else [],
           "remove_buffs": sorted(set(local.get("buffs") or []) - set(remote.get("buffs") or []))
           if "buffs" in remote else [],
           "motives": {g: v for g, v in (remote.get("motives") or {}).items()
                       if g not in (local.get("motives") or {})
                       or abs(int(v) - int(local["motives"][g])) >= MOTIVE_STEP}}
    if isinstance(remote.get("sat"), int) and isinstance(local.get("sat"), int):
        out["sat_delta"] = remote["sat"] - local["sat"]
    return out


def owns(is_host, my_pid, owner, is_my_sim):
    """Pure (tested). Whose game decides about this Sim: the player who plays it; Sims nobody
    plays belong to the host."""
    if is_my_sim:
        return True
    if owner in (None, 0):
        return bool(is_host)
    return owner == my_pid


_branch_guard = False


def _install_branch_guard():
    """12-11: every PC runs end-of-work promotions for every household Sim, so a Sim reaching a
    branch point showed its "pick a branch" picker on EVERY player's screen. Only the game that
    owns the Sim branches it; the others get the branch from its sim_state (set_track)."""
    global _branch_guard
    if _branch_guard:
        return
    from careers.career_base import CareerBase
    real = CareerBase._promote_to_new_branch

    def _promote_to_new_branch(self, *a, **kw):
        try:
            if _session() and not _applying:
                from multimod import dialog_router
                si = self._sim_info
                mine = _my_sim_info()
                if not owns(network._is_host, network._my_player_id, dialog_router._owners.get(int(si.id)),
                            mine is not None and int(mine.id) == int(si.id)):
                    network._log("sim_state: {}'s branch is picked on their player's PC".format(si.id))
                    return None
        except Exception as e:
            network._log("sim_state: branch guard check failed: {}".format(e))
        return real(self, *a, **kw)
    CareerBase._promote_to_new_branch = _promote_to_new_branch
    _branch_guard = True
    try:
        _install_sick_guard()
    except Exception as e:
        network._log("sim_state: sickness guard not installed: {}".format(e))


def _owns_si(si):
    from multimod import dialog_router
    mine = _my_sim_info()
    return owns(network._is_host, network._my_player_id, dialog_router._owners.get(int(si.id)),
                mine is not None and int(mine.id) == int(si.id))


def _install_sick_guard():
    """12-11: every PC rolled random illnesses for every Sim (sickness_service.make_sick), so a Sim
    could be sick on one PC and well on another. Only the Sim's own game makes them sick; the
    others get the illness from its sim_state."""
    from sickness.sickness_service import SicknessService
    if getattr(SicknessService.make_sick, "_s4om", False):
        return
    real = SicknessService.make_sick

    def make_sick(self, sim_info, *a, **kw):
        try:
            if _session() and not _applying and not _owns_si(sim_info):
                network._log("sim_state: {} gets sick on their own player's PC".format(sim_info.id))
                return None
        except Exception:
            pass
        return real(self, sim_info, *a, **kw)
    make_sick._s4om = True
    SicknessService.make_sick = make_sick


def set_track(c, track, level, user_level):
    """Put a career on another player's branch and level without the branch picker
    (the same steps as the game's own set_new_career_track, minus the promotion pop-ups)."""
    if c is None or track is None:
        return False
    level = max(0, min(int(level), len(track.career_levels) - 1))
    c.career_stop()
    c._current_track = track
    c._level = level
    c._user_level = max(1, int(user_level))
    c._pending_promotion = False
    c._reset_career_objectives(track, level)
    c._sim_info.career_tracker.update_history(c)
    c.career_start()
    c.resend_career_data()
    c.resend_at_work_info()
    return True


def process_message(data):
    global _applying
    try:
        import services
        si = services.sim_info_manager().get(int(data.get("sim_id", 0)))
    except Exception:
        return
    if si is None:
        return
    mine = _my_sim_info()
    if mine is not None and int(mine.id) == int(si.id):
        return                     # nobody else decides about our own Sim
    p = plan(read_state(si), data)
    _applying = True
    errors = []

    def step(name, fn):
        # fork 2026-10-26: one failing part used to abort the whole apply (the reward-points
        # call below raised on every update, so needs/skills after it NEVER applied)
        try:
            fn()
        except Exception as e:
            errors.append("{}: {}".format(name, e))

    def do_traits():
        traits = _manager("TRAIT")
        for g in p["remove_traits"]:
            t = traits.get(g)
            if t is not None:
                si.remove_trait(t)
        for g in p["add_traits"]:
            t = traits.get(g)
            if t is not None:
                si.add_trait(t)

    def do_careers():
        careers = _manager("CAREER")
        for g, lvl in p["join"]:
            ct = careers.get(g)
            if ct is not None:
                si.career_tracker.add_career(ct(si), show_confirmation_dialog=False, user_level_override=max(1, lvl),
                                             give_skipped_rewards=False, show_join_msg=False,
                                             show_icon_override_picker=False)
        for g in p["quit"]:
            si.career_tracker.remove_career(g, post_quit_msg=False)
        for g, track, level, user in p.get("tracks") or ():
            set_track(si.career_tracker.careers.get(g), _manager("CAREER_TRACK").get(track), level, user)
        for g, diff in p["level"]:
            c = si.career_tracker.careers.get(g)
            if c is not None:
                (c.promote(levels_to_promote=diff) if diff > 0 else c.demote(levels_to_demote=-diff))
        now = time.time()
        for g in p["go_to_work"]:          # their Sim left for work -> leaves here too
            c = si.career_tracker.careers.get(g)
            if c is not None and work_retry(_work_tries, (si.id, "go", g), now):
                if not c.put_sim_in_career_rabbit_hole() and not c.currently_at_work:
                    c.attend_work(start_tones=False)    # no rabbit hole here: at work all the same
        for g in p["back_from_work"]:      # ...and comes home when they do
            c = si.career_tracker.careers.get(g)
            if c is not None and work_retry(_work_tries, (si.id, "back", g), now):
                if getattr(c, "_rabbit_hole_id", None):
                    c.remove_sim_from_career_rabbit_hole(suppress_error=True)
                if c.currently_at_work or getattr(c, "_rabbit_hole_id", None):
                    # box 12-11: for a Sim off this lot the rabbit hole goes but the career still says "at
                    # work" - end the work day the way the game does at its end (no pay: the owner's game
                    # pays, money comes from there)
                    try:
                        c.end_tones_and_get_hours_worked()
                    except Exception:
                        pass
                    c.end_career_session()

    def do_sat():
        if p["sat_delta"]:
            si.apply_satisfaction_points_delta(p["sat_delta"], 0)   # reason is a telemetry int, not text

    def do_stats():
        if p["stats"] or p["motives"]:
            stat_mgr = _manager("STATISTIC")
            for g, v in list(p["stats"].items()) + list(p["motives"].items()):
                st = stat_mgr.get(int(g))
                tracker = si.get_tracker(st) if st is not None else None
                if tracker is not None:
                    tracker.set_value(st, int(v))

    def do_buffs():
        if p["add_buffs"] or p["remove_buffs"]:
            mgr = _manager("BUFF")
            for g in p["add_buffs"]:
                bt = mgr.get(int(g))
                if bt is not None:
                    si.Buffs.add_buff_from_op(bt)
            for g in p["remove_buffs"]:
                bt = mgr.get(int(g))
                if bt is not None:
                    si.Buffs.remove_buff_by_type(bt)

    def do_age():
        # their Sim had a birthday on the owner's PC -> the same age-up here (fork 2026-10-26)
        for _ in range(3):
            if not isinstance(data.get("age"), int) or int(si.age) >= int(data["age"]):
                break
            si.advance_age()

    def do_aspiration():
        if p.get("aspiration"):
            track = _manager("ASPIRATION_TRACK").get(p["aspiration"])
            if track is not None:
                si.primary_aspiration = track

    def do_milestones():
        if p.get("milestones"):
            tr = si.developmental_milestone_tracker
            mgr = _manager("DEVELOPMENTAL_MILESTONE")
            from developmental_milestones.developmental_milestone_tracker import MilestoneTelemetryContext
            ctx = MilestoneTelemetryContext.NONE
            for g in p["milestones"]:
                m = mgr.get(int(g))
                if m is None or tr is None or not tr.is_milestone_valid_for_sim(m) or tr.is_milestone_unlocked(m):
                    continue        # an earlier age's milestone (archived) can't be unlocked now - harmless
                tr.recursively_unlock_prerequisites(m, telemetry_context=ctx)
                if not tr.is_milestone_active(m):
                    tr.activate_milestone(m, telemetry_context=ctx)
                tr.unlock_milestone(m, telemetry_context=ctx)

    def do_unlocks():
        if p.get("unlocks") and si.unlock_tracker is not None:
            import services
            import sims4.resources
            for typ, g, name in p["unlocks"]:
                mgr = services.get_instance_manager(sims4.resources.Types(typ))
                tc = mgr.get(g) if mgr is not None else None
                if tc is not None:
                    si.unlock_tracker.add_unlock(tc, name or None)

    def do_sick():
        todo = p.get("sickness")
        if not todo:
            return
        tr = si.sickness_tracker
        if todo == "clear" or todo[0] == "set":
            if si.current_sickness is not None:
                si.current_sickness.remove_from_sim_info(si)
        if todo == "clear":
            return
        kind, d = todo
        smgr = _manager("SICKNESS")
        imgr = _manager("INTERACTION")
        if kind == "set":
            sk = smgr.get(int(d[0]))
            if sk is None:
                return
            sk.apply_to_sim_info(si)
            if tr.current_sickness is None:
                tr.add_sickness(sk)           # its own tests said no here - the owner's game said yes
        tr.clear_diagnosis_data()
        if d[1]:
            tr.discover_sickness()
        for g in d[2]:
            x = smgr.get(int(g))
            if x is not None:
                tr.discover_symptom(x)
        for adder, gs in ((tr.track_examination, d[3]), (tr.track_treatment, d[4]), (tr.rule_out_treatment, d[5])):
            for g in gs:
                x = imgr.get(int(g))
                if x is not None:
                    adder(x)

    def do_preg():
        todo = p.get("pregnancy")
        if not todo:
            return
        tr = si.pregnancy_tracker
        if todo == "clear":
            tr.clear_pregnancy()
            return
        kind, d = todo
        if kind == "start":
            if tr.is_pregnant:
                tr.clear_pregnancy()
            from sims.pregnancy.pregnancy_enums import PregnancyOrigin
            tr._seed = int(d[0])
            tr._parent_ids = (int(d[1]), int(d[2]))
            tr._origin = PregnancyOrigin(int(d[3]))
            tr._chosen_partner_parent_id = int(d[4]) or None
            tr._offspring_data = []
            tr.enable_pregnancy()
        typ, st_tr = _preg_stat(si)
        if st_tr is not None:
            st_tr.set_value(typ, float(d[5]) * PREG_STEP)

    try:
        for name, fn in (("age", do_age), ("pregnancy", do_preg), ("sickness", do_sick), ("aspiration", do_aspiration), ("milestones", do_milestones),
                         ("unlocks", do_unlocks), ("traits", do_traits), ("careers", do_careers),
                         ("reward points", do_sat), ("skills/needs", do_stats), ("moodlets", do_buffs)):
            step(name, fn)
        changed = [k for k, v in p.items() if v]
        if changed:
            network._log("sim_state: sim {} synced {}".format(si.id, ", ".join(changed)))
        if errors:
            network._log("sim_state apply errors: {}".format("; ".join(errors)))
    finally:
        _applying = False


# ---------- auto-solve needs (host) ----------
def _auto_needs(now):
    global _last_needs
    if not network._is_host or now - _last_needs < NEEDS_EVERY or not network._game_services_up():
        return
    _last_needs = now
    try:
        if (network._load_launcher_config() or {}).get("auto_needs", False) is not True:
            return
        import services
        hh = services.active_household()
        mine = _my_sim_info()
        for si in (hh.sim_info_gen() if hh is not None else ()):
            if mine is not None and si.id == mine.id:
                continue           # the host looks after their own Sim
            top_up(si)
    except Exception as e:
        network._log("auto needs error: {}".format(e))


def top_up(si, low=NEED_LOW, refill=NEED_REFILL):
    """Raise motives (hunger, energy, bladder, hygiene, fun, social...) that dropped below `low`."""
    fixed = 0
    tracker = getattr(si, "commodity_tracker", None)
    if tracker is None:
        return 0
    for stat in list(tracker):
        name = type(stat).__name__.lower()
        if not name.startswith("motive_") and "_motive_" not in name:
            continue
        try:
            if stat.get_value() < low:
                stat.set_value(refill)
                fixed += 1
        except Exception:
            continue
    return fixed
