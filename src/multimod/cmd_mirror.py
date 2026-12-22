# -*- coding: utf-8 -*-
"""S4OM command mirror - S4MP parity 12-11: dynasties (Royalty & Legacy), kingdom decrees / titles,
small business (Businesses & Hobbies) register / edit / rules / pay, owned-business quality + advertising.

Those panels talk to the game through Live console commands (dynasty.create_dynasty "<proto>",
business.update_small_business <sim> "<proto>", ...). The ids in them (Sims, dynasties, businesses) are the
same on every PC because everyone loaded the same save, so running the SAME command everywhere gives the
same result. Each listed command is registered again with a wrapper: the player's own run goes out as
"cmd_mirror" (host forwards a joiner's to the others) and every peer runs it with the same raw arguments.

Two things differ per PC and are fixed before sending:
  * "the active Sim" - an empty / 0 Sim argument means YOUR Sim; it's filled with the sender's Sim id.
  * "the active Sim's dynasty" - dynasty id 0 likewise.
A new dynasty gets a random id; peers are made to use the sender's id (one-shot id override) so later
edits find it.
Commands that only open a panel (show_*, request_*), push an interaction (hire/fire/order food - those are
synced as interactions) or move money (synced by money_sync) are left out on purpose.
Launcher config "world_sync": false turns it off.
"""
import inspect
import time

from multimod import network

# name -> (module, function, {"sim": [arg positions], "dyn": [positions], "create": kind, "pack": "EP21"})
SPECS = {
    "dynasty.create_dynasty": ("dynasty.dynasty_commands", "create_dynasty", {"create": "dynasty"}),
    "dynasty.update_dynasty": ("dynasty.dynasty_commands", "update_dynasty", {}),
    "dynasty.remove_member": ("dynasty.dynasty_commands", "remove_member", {"sim": [0], "dyn": [1]}),
    "dynasty.add_alliance": ("dynasty.dynasty_commands", "add_alliance", {"dyn": [0]}),
    "dynasty.add_rivalry": ("dynasty.dynasty_commands", "add_rivalry", {"dyn": [0]}),
    "dynasty.set_heir": ("dynasty.dynasty_commands", "set_heir", {"sim": [0], "dyn": [1]}),
    "dynasty.remove_heir": ("dynasty.dynasty_commands", "remove_heir", {"dyn": [0]}),
    "dynasty.set_head": ("dynasty.dynasty_commands", "set_head", {"sim": [0], "dyn": [1]}),
    "dynasty.set_black_sheep": ("dynasty.dynasty_commands", "set_black_sheep", {"sim": [0]}),
    "dynasty.remove_dynasty": ("dynasty.dynasty_commands", "remove_dynasty", {}),
    "dynasty.head_step_down": ("dynasty.dynasty_commands", "head_step_down", {"sim": [0]}),
    "dynasty.set_dynasty_child": ("dynasty.dynasty_commands", "set_dynasty_child", {}),
    "dynasty.set_dynasty_name_description": ("dynasty.dynasty_commands", "set_dynasty_name_description", {}),
    "dynasty.invite_to_dynasty": ("dynasty.dynasty_commands", "invite_to_dynasty", {"sim": [1]}),
    "dynasty.set_dynasty_prestige_decay_enabled": ("dynasty.dynasty_commands", "set_dynasty_prestige_decay_enabled",
                                                   {"pack": "EP21"}),
    "kingdom.set_enacted_decrees": ("kingdom.kingdom_commands", "set_enacted_decrees", {}),
    "kingdom.update_titles": ("kingdom.kingdom_commands", "update_titles", {}),
    "kingdom.set_default_pronouns": ("kingdom.kingdom_commands", "set_default_pronouns", {}),
    "business.register_small_business": ("business.business_commands", "register_small_business", {"sim": [0]}),
    "business.update_small_business": ("business.business_commands", "update_small_business", {"sim": [0]}),
    "business.set_business_name_description": ("business.business_commands", "set_business_name_description", {}),
    "business.set_small_business_attendance_sale_mode": ("business.business_commands",
                                                         "set_small_business_attendance_sale_mode", {"sim": [1]}),
    "business.set_small_business_light_retail_sale_mode": ("business.business_commands",
                                                           "set_small_business_light_retail_sale_mode", {"sim": [1]}),
    "business.add_small_business_rule_for_employee": ("business.business_commands",
                                                      "add_small_business_rule_for_employee", {"sim": [1, 2]}),
    "business.set_pay_level_small_business_employee": ("business.business_commands",
                                                       "set_pay_level_small_business_employee", {"sim": [0, 1]}),
    "business.save_small_business_employees_rules": ("business.business_commands",
                                                     "save_small_business_employees_rules", {}),
    "business.set_advertising": ("business.business_commands", "set_advertising_type", {}),
    "business.set_quality": ("business.business_commands", "set_quality", {}),
    "restaurant.set_ingredient_quality": ("restaurants.restaurant_commands", "set_ingredient_quality", {}),
    # perks bought with Club Bucks / business perk points / fame, spells, etc. (bucks trackers aren't synced
    # otherwise). No owner = "my household" -> the sender's Sim (its household).
    "bucks.unlock_perk": ("bucks.bucks_commands", "unlock_perk_by_name_or_id", {"sim": [3]}),
    "bucks.unlock_multiple_perks": ("bucks.bucks_commands", "unlock_multiple_perks_with_buck_type", {}),
    "bucks.lock_perk": ("bucks.bucks_commands", "lock_perk_by_name_or_id", {"sim": [2]}),
    "bucks.lock_all_perks_for_bucks_type": ("bucks.bucks_commands", "lock_all_perks_for_bucks_type", {"sim": [1]}),
    # from S4MP's own command list (12-11 dig): For Rent landlords, notes, Social Bunny, university, fame,
    # whim locks, Eco Lifestyle utilities. Ids in them are the same on every PC.
    # (the game's file defines select_tenant twice; the second is a debug command, which leaves the module name
    # None - the real one is found by its arguments)
    "multi_unit.select_tenant": ("multi_unit.multi_unit_commands", "select_tenant", {"has_arg": "household_id"}),
    "multi_unit.set_unit_rent_price": ("multi_unit.multi_unit_commands", "set_unit_rent_price", {}),
    "multi_unit.set_unit_signed_lease_length": ("multi_unit.multi_unit_commands", "set_unit_signed_lease_length", {}),
    "notebook.save_notes": ("notebook.notebook_commands", "save_notes", {}),
    "social_media.add_reaction_to_post_ids": ("social_media.social_media_commands",
                                              "add_social_media_reaction_to_post_ids", {}),
    "social_media.social_media_mark_messages_seen": ("social_media.social_media_commands",
                                                     "social_media_mark_messages_seen", {}),
    "social_media.social_media_mark_posts_seen": ("social_media.social_media_commands", "social_media_mark_posts_seen", {}),
    "social_media.social_media_remove_friend": ("social_media.social_media_commands", "social_media_remove_friend", {}),
    # 12-22 (S4MP 2026.13.0 parity): university housing on another lot would split the Sim out of the shared
    # household -> in a session they enrol living at home ("stay_home": position of destination_zone_id).
    # Cancelling the enrolment panel / withdrawing reach every PC (a cancel on one PC left the others' degree
    # tracker waiting, so the Sim couldn't enrol again).
    "university.enroll": ("sims.university.university_commands", "enroll", {"sim": [2], "stay_home": 8}),
    "university.cancel_enrollment_dialog": ("sims.university.university_commands", "cancel_enrollment_dialog",
                                            {"sim": [0]}),
    "university.withdraw": ("sims.university.university_commands", "withdraw", {"sim": [0]}),
    "fame.set_allow_fame": ("fame.fame_commands", "set_allow_fame", {"sim": [1]}),
    "whims.toggle_lock": ("server_commands.whim_commands", "toggle_lock", {"sim": [1]}),
    "bills.sell_excess_utility": ("sims.bills_commands", "sell_excess_utility", {"active_sim": True}),
    "bills.set_utility_end_bill_action": ("sims.bills_commands", "set_utility_end_bill_action", {"active_sim": True}),
    # custom holidays (Seasons calendar): add gets a random id -> forced to the sender's
    "holiday.add_holiday": ("holidays.holiday_commands", "add_holiday", {"create": "holiday"}),
    "holiday.update_holiday": ("holidays.holiday_commands", "update_holiday", {}),
    "holiday.remove_holiday": ("holidays.holiday_commands", "remove_holiday", {}),
    # a joiner's Save (ESC menu) saved only their own copy - the host's world is the real one, so the host
    # saves too (S4MP does the same). Not mirrored: "save" = ask the host.
    "persistence.override_save_slot": ("server_commands.persistence_commands", "override_save_slot", {"save": True}),
    "persistence.save_to_new_slot": ("server_commands.persistence_commands", "save_to_new_slot", {"save": True}),
    "persistence.save_game_with_autosave": ("server_commands.persistence_commands", "save_game_with_autosave",
                                            {"save": True}),
    # club outfits: club_sync moves the club itself, but the game's update_club_from_data skips these three
    "clubs.set_club_outfit_style": ("clubs.club_commands", "set_club_outfit_style", {}),
    "clubs.set_club_outfit_color": ("clubs.club_commands", "set_club_outfit_color", {}),
    "clubs.set_outfit_setting": ("clubs.club_commands", "set_outfit_setting", {}),
    # getaways (Adventure Awaits, EP20). Plan + edit = create_getaway_situation (drama_node_uid = the plan being
    # edited, or the running getaway's travel group); the plan's drama node gets the sender's uid everywhere.
    # zone 0 = "here", time 0 = "now", and the planner = "the active Sim": all made the sender's.
    "custom_schedule.create_getaway_situation": ("custom_schedules.custom_schedule_commands", "create_getaway_situation",
                                                 {"create": "drama", "active_sim": True, "zone": [0], "now": [2],
                                                  "tg": [3]}),
    "custom_schedule.cancel_getaway": ("custom_schedules.custom_schedule_commands", "cancel_getaway",
                                       {"sim": [0], "tg": [1]}),
}
EMPTY = ("", "0", "none", "None")
SAVE_COOLDOWN = 60.0
_last_save_req = 0.0
RECHECK = 120.0            # a pack module imported late would put the game's own handler back

_funcs = {}                # name -> game function (wrapped by us)
_methods_done = False
_in_extend = False
calls = {}                 # name -> times our wrapper ran (mp_opsdev mirror)
_mirroring = False
_last_install = 0.0


# ---------- pure (tested) ----------
def fill_args(raw, spec, defaults, my_sim, my_dynasty, extra=None):
    """raw: the command's string arguments as typed. Positions listed in spec["sim"] / ["dyn"] / ["zone"] /
    ["now"] that are missing / empty / 0 get the sender's Sim / dynasty / lot / game time (extra = {"zone": ..,
    "now": ..}); missing positions before them are padded with the function's defaults so the filled one lands
    in the right place. -> list of strings."""
    out = [str(a) for a in raw]
    vals = dict(extra or {})
    vals["sim"], vals["dyn"] = my_sim, my_dynasty
    want = {}
    for key in ("sim", "dyn", "zone", "now"):
        for p in spec.get(key, ()):
            if vals.get(key):
                want[p] = str(vals[key])
    for p, val in sorted(want.items()):
        while len(out) < p:
            d = defaults[len(out)] if len(out) < len(defaults) else None
            out.append(pad_value(d))
        if len(out) == p:
            out.append(val)
        elif out[p] in EMPTY:
            out[p] = val
    return out


def stay_home_args(args, pos, home_zone):
    """Pure (tested). enroll's destination_zone_id at args[pos]: another lot -> the Sim's home lot (enrol
    living at home). -> (args, True when changed). Missing / empty / 0 / already home = unchanged."""
    if pos is None or pos >= len(args) or not home_zone:
        return list(args), False
    try:
        dest = int(args[pos])
    except (TypeError, ValueError):
        return list(args), False
    if dest in (0, int(home_zone)):
        return list(args), False
    out = list(args)
    out[pos] = str(int(home_zone))
    return out, True


def _home_zone(sim_id):
    try:
        import services
        si = services.sim_info_manager().get(int(sim_id)) if sim_id else None
        hh = si.household if si is not None else services.active_household()
        return int(hh.home_zone_id) if hh is not None else 0
    except Exception:
        return 0


def pad_value(d):
    """A missing argument before one we fill, typed the way the console parser reads it back
    (enum default -> its name, e.g. BucksType.INVALID -> "INVALID")."""
    if d is None:
        return "0"
    if isinstance(d, bool):
        return str(d)
    name = getattr(d, "name", None)
    if isinstance(name, str) and type(d) not in (int, float, str):
        return name
    return str(d)


def new_ids(before, after):
    return sorted(set(after) - set(before))


def tg_zones(args, positions, node_uids, tg_zone_by_uid):
    """Sender: an id argument that is a travel group (a running getaway) - those ids differ per PC - is sent as
    its lot instead. Plan (drama node) uids are the same everywhere and stay. -> {position: zone}"""
    out = {}
    for p in positions:
        try:
            v = int(args[p], 0)
        except (IndexError, ValueError, TypeError):
            continue
        if v > 0 and v not in node_uids and v in tg_zone_by_uid:
            out[p] = tg_zone_by_uid[v]
    return out


def apply_tg(args, tgz, tg_uid_by_zone):
    """Receiver: put this PC's travel group id for that lot back in. -> new list"""
    out = list(args)
    for p, zone in tgz.items():
        p = int(p)
        if p < len(out) and int(zone) in tg_uid_by_zone:
            out[p] = str(tg_uid_by_zone[int(zone)])
    return out


# ---------- the game ----------
def enabled():
    try:
        from multimod import world_sync
        return world_sync.enabled()
    except Exception:
        return True


def in_session():
    return (network._is_host and bool(network._clients)) or network._client_socket is not None


def _defaults(func):
    """Positional defaults by position (None where there is none)."""
    spec = inspect.getfullargspec(func)
    args = [a for a in spec.args if a not in ("_connection", "_account")]
    d = list(spec.defaults or ())
    pad = [None] * (len(spec.args) - len(d)) + d
    by = dict(zip(spec.args, pad))
    return [by[a] for a in args]


def _run(func, raw, session):
    """What the game's own command wrapper does (sims4/commands.py invoke_command)."""
    import sims4.commands
    spec = inspect.getfullargspec(func)
    kw = {}
    if "_connection" in spec.args or "_connection" in spec.kwonlyargs:
        kw["_connection"] = session
    if "_account" in spec.args or "_account" in spec.kwonlyargs:
        kw["_account"] = session
    args = sims4.commands.parse_args(spec, list(raw), session)
    return func(*args, **kw)


def _safe(func, raw, session, name):
    """Like the game's wrapper: a failing command prints its error instead of raising into the engine."""
    try:
        return _run(func, raw, session)
    except Exception as e:
        try:
            import sims4.commands
            sims4.commands.output("Error: {}".format(e), session)
        except Exception:
            pass
        network._log("cmd_mirror: {} error: {}".format(name, e))
        return None


def _my_sim():
    try:
        import services
        info = services.active_sim_info()
        return int(info.sim_id) if info is not None else 0
    except Exception:
        return 0


def _my_dynasty(sim_id):
    try:
        import services
        svc = services.dynasty_service()
        d = svc.get_sim_dynasty(sim_id) if svc is not None and sim_id else None
        return int(d.id) if d is not None else 0
    except Exception:
        return 0


def _dynasty_ids():
    try:
        import services
        svc = services.dynasty_service()
        return list(svc.get_all_dynasties()) if svc is not None else []
    except Exception:
        return []


def _node_ids():
    try:
        import services
        return [int(n.uid) for n in services.drama_scheduler_service().scheduled_nodes_gen()]
    except Exception:
        return []


def _travel_groups():
    """{travel group uid: zone id}"""
    try:
        import services
        return {int(g.uid): int(g.zone_id) for g in services.travel_group_manager().values()}
    except Exception:
        return {}


def _zone():
    try:
        import services
        return int(services.current_zone_id() or 0)
    except Exception:
        return 0


def _now():
    try:
        import services
        return int(services.time_service().sim_now.absolute_ticks())
    except Exception:
        return 0


def _holiday_ids():
    try:
        import services
        svc = services.holiday_service()
        return [int(h) for h in getattr(svc, "_holidays", {})] if svc is not None else []
    except Exception:
        return []


# create kind -> (module, the name in it that makes the new thing's id, reader of the ids that exist)
CREATE = {"dynasty": ("dynasty.dynasty", "id_generator", _dynasty_ids),
          "drama": ("drama_scheduler.drama_scheduler", "id_generator", _node_ids),
          "holiday": ("holidays.holiday_service", "generate_object_id", _holiday_ids)}


def forced_fn(real, forced):
    """Pure (tested). A generate_object_id stand-in whose first answer is the sender's id."""
    left = [forced]

    def generate_object_id(*a, **kw):
        if left:
            return left.pop()
        return real(*a, **kw)
    return generate_object_id


class _ForcedId:
    """Stands in for the id_generator module inside dynasty.dynasty for one Dynasty(): the first id asked
    for is the sender's."""
    def __init__(self, real, forced):
        self._real, self._forced = real, forced

    def generate_object_id(self, *a, **kw):
        if self._forced:
            f, self._forced = self._forced, 0
            return f
        return self._real.generate_object_id(*a, **kw)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _session():
    try:
        import services
        c = services.client_manager().get_first_client()
        return c.id if c is not None else 0
    except Exception:
        return 0


def _send(msg):
    try:
        if network._is_host:
            network._broadcast(msg)
        elif network._client_socket is not None:
            network._send_json(network._client_socket, msg)
    except Exception as e:
        network._log("cmd_mirror: send failed: {}".format(e))


def _make_handler(name, func, spec):
    defaults = _defaults(func)

    def handler(*raw, _session_id=0, **kw):
        calls[name] = calls.get(name, 0) + 1
        if _mirroring or not in_session() or not enabled():
            return _safe(func, raw, _session_id, name)
        if spec.get("save"):
            result = _safe(func, raw, _session_id, name)
            if not network._is_host:
                _send({"type": "save_req", "by": network._my_player_id, "ts": time.time()})
                network._log("cmd_mirror: my Save -> asking the host to save the shared game too")
            return result
        sim = _my_sim()
        args = fill_args(raw, spec, defaults, sim, _my_dynasty(sim) if spec.get("dyn") else 0,
                         {"zone": _zone() if spec.get("zone") else 0, "now": _now() if spec.get("now") else 0})
        if spec.get("stay_home") is not None:
            sid = args[spec["sim"][0]] if spec.get("sim") and len(args) > spec["sim"][0] else sim
            args, moved = stay_home_args(args, spec["stay_home"], _home_zone(sid))
            if moved:
                network._notify("S4OM: in multiplayer your Sim enrols living at home - university housing on "
                                "another lot would take them out of the shared household.")
                network._log("cmd_mirror: {} housing on another lot -> living at home".format(name))
        tgz = tg_zones(args, spec.get("tg", ()), set(_node_ids()), _travel_groups()) if spec.get("tg") else {}
        kind = CREATE.get(spec.get("create"))
        before = kind[2]() if kind else None
        result = _safe(func, args, _session_id, name)
        try:
            made = new_ids(before, kind[2]()) if kind else []
            _send({"type": "cmd_mirror", "name": name, "args": args, "new_id": made[0] if made else 0,
                   "sim": sim, "tgz": {str(k): v for k, v in tgz.items()},
                   "by": network._my_player_id, "ts": time.time()})
            network._log("cmd_mirror: {} -> everyone".format(name))
        except Exception as e:
            network._log("cmd_mirror: {} not sent: {}".format(name, e))
        return result
    handler.__name__ = "invoke_command ({}) s4om".format(name)
    return handler


def save_allowed(now, last, cooldown=SAVE_COOLDOWN):
    """Pure (tested). One host save per minute however many joiners press Save."""
    return now - last >= cooldown


def on_save_req(data, sender_pid=None):
    """Host: a joiner pressed Save - save the host's game (the shared world) into its current slot."""
    global _last_save_req
    if not network._is_host or not enabled():
        return
    now = time.time()
    if not save_allowed(now, _last_save_req):
        network._log("cmd_mirror: save request from player {} skipped (saved {:.0f} s ago)".format(
            sender_pid, now - _last_save_req))
        return
    try:
        from multimod import resync
        slot_id, slot_name = resync._current_slot()
        if slot_id is None:
            _last_save_req = now
            network._notify("S4OM: a player pressed Save, but this game has no save slot yet - "
                            "save once with Esc > Save As, then their Save saves the shared world too.")
            network._log("cmd_mirror: save request from player {} skipped (no usable save slot)".format(sender_pid))
            return
        _last_save_req = now
        resync._start_save(slot_id, slot_name)
        try:
            name = network._member_name(sender_pid)
        except Exception:
            name = "A player"
        network._notify("S4OM: {} saved - your game (the shared world) was saved too.".format(name))
        network._log("cmd_mirror: player {} pressed Save -> host saved slot {}".format(sender_pid, slot_id))
    except Exception as e:
        network._log("cmd_mirror: host save failed: {}".format(e))


def _on_extend(data, sender_pid):
    """Someone extended a getaway / vacation (the extend dialog or travel_groups.extend_vacation)."""
    global _mirroring
    uid = {z: u for u, z in _travel_groups().items()}.get(int(data.get("zone") or 0))
    if uid is None:
        network._log("cmd_mirror: no travel group on lot {} to extend".format(data.get("zone")))
        return
    import services
    _mirroring = True
    try:
        services.travel_group_manager().get(uid).extend_vacation(int(data.get("days") or 0), int(data.get("cost") or 0))
        network._log("cmd_mirror: player {} extended the stay by {} day(s)".format(sender_pid, data.get("days")))
    except Exception as e:
        network._log("cmd_mirror: extend failed here: {}".format(e))
    finally:
        _mirroring = False


def on_message(data, sender_pid=None):
    """Any peer: run a command another player ran."""
    global _mirroring
    if not enabled():
        return
    name = data.get("name")
    if name == "@extend":
        return _on_extend(data, sender_pid)
    func = _funcs.get(name)
    if func is None:
        install()
        func = _funcs.get(name)
    if func is None:
        network._log("cmd_mirror: {} not available here (pack missing?)".format(name))
        return
    spec = SPECS[name][2]
    real = mod = real_active = None
    import importlib
    import services
    _mirroring = True
    try:
        kind = CREATE.get(spec.get("create"))
        if kind and data.get("new_id"):
            if int(data["new_id"]) in kind[2]():
                return                                     # already have it
            mod = importlib.import_module(kind[0])
            real = getattr(mod, kind[1])
            setattr(mod, kind[1], _ForcedId(real, int(data["new_id"])) if kind[1] == "id_generator"
                    else forced_fn(real, int(data["new_id"])))
        if spec.get("active_sim") and data.get("sim"):
            them = services.sim_info_manager().get(int(data["sim"]))
            if them is not None:                           # "the active Sim / household" = the sender's
                real_active = (services.active_sim_info, services.active_household)
                services.active_sim_info = lambda: them
                services.active_household = lambda: them.household
        args = data.get("args") or []
        if data.get("tgz"):
            args = apply_tg(args, data["tgz"], {z: u for u, z in _travel_groups().items()})
        _run(func, args, _session())
        network._log("cmd_mirror: ran {} from player {}".format(name, sender_pid))
    except Exception as e:
        network._log("cmd_mirror: {} failed here: {}".format(name, e))
    finally:
        if real is not None:
            setattr(mod, kind[1], real)
        if real_active is not None:
            services.active_sim_info, services.active_household = real_active
        _mirroring = False


def _argnames(func):
    try:
        return inspect.getfullargspec(func).args
    except Exception:
        return []


_shadowed = {}             # (module, function, arg) -> found function or None (looked once: gc walk is slow)


def _find_shadowed(modname, fname, arg):
    """A command function whose module name was taken by a later definition (still alive in the game's
    command registration)."""
    key = (modname, fname, arg)
    if key not in _shadowed:
        import gc
        _shadowed[key] = next((o for o in gc.get_objects() if inspect.isfunction(o) and o.__name__ == fname
                               and o.__module__ == modname and arg in _argnames(o)), None)
    return _shadowed[key]


def install(force=False):
    """(Re-)register the listed commands with our wrapper. Safe to call again."""
    global _last_install
    import importlib
    import sims4.commands
    _last_install = time.time()
    done = 0
    for name, (modname, fname, spec) in SPECS.items():
        try:
            if spec.get("pack"):
                import sims4.common
                if not sims4.common.are_packs_available(getattr(sims4.common.Pack, spec["pack"])):
                    continue
            mod = importlib.import_module(modname)
            func = getattr(mod, fname, None)
            if spec.get("has_arg") and (func is None or spec["has_arg"] not in _argnames(func)):
                func = _find_shadowed(modname, fname, spec["has_arg"])
            if func is None:
                continue
            if _funcs.get(name) is func and not force:
                continue
            _funcs[name] = func
            sims4.commands.register(name, sims4.commands.CommandRestrictionFlags.UNRESTRICTED,
                                    _make_handler(name, func, spec), "", "", sims4.commands.CommandType.Live)
            done += 1
        except Exception as e:
            network._log("cmd_mirror: {} not hooked: {}".format(name, e))
    if done:
        network._log("cmd_mirror: {} command(s) hooked".format(done))
    return done


def _patch_extend(cls):
    if cls.__dict__.get("_s4om_extend") or "extend_vacation" not in cls.__dict__:
        return
    orig = cls.__dict__["extend_vacation"]

    def extend_vacation(self, duration_days, cost=0, *a, **kw):
        global _in_extend
        if not _in_extend and not _mirroring and in_session() and enabled():
            try:
                _send({"type": "cmd_mirror", "name": "@extend", "zone": int(self.zone_id), "days": int(duration_days),
                       "cost": int(cost or 0), "by": network._my_player_id, "ts": time.time()})
            except Exception as e:
                network._log("cmd_mirror: extend not sent: {}".format(e))
        was, _in_extend = _in_extend, True               # the getaway class calls the base one: send once
        try:
            return orig(self, duration_days, cost, *a, **kw)
        finally:
            _in_extend = was
    cls.extend_vacation = extend_vacation
    cls._s4om_extend = True


def install_methods():
    """Getaway extend + who travels when a getaway starts. Safe to call again."""
    global _methods_done
    if _methods_done:
        return
    _methods_done = True
    try:
        from travel_group.travel_group import TravelGroup
        _patch_extend(TravelGroup)
        from travel_group.travel_group_getaway import TravelGroupGetaway
        _patch_extend(TravelGroupGetaway)
    except Exception as e:
        network._log("cmd_mirror: extend hook skipped: {}".format(e))
    try:
        # A getaway starting runs on every PC (same plan, same time); its "OK" is answered once (dialog_router
        # links the copies). Only the host moves Sims - joiners follow the host as with any travel.
        import custom_schedules.player_planned_getaway_drama_node as g
        if not getattr(g, "_s4om_travel", False):
            real = g.travel_sims_to_zone

            def travel_sims_to_zone(*a, **kw):
                if not network._is_host and in_session() and enabled():
                    network._log("cmd_mirror: getaway travel left to the host (this PC follows)")
                    return None
                return real(*a, **kw)
            g.travel_sims_to_zone = travel_sims_to_zone
            g._s4om_travel = True
    except Exception as e:
        network._log("cmd_mirror: getaway travel hook skipped: {}".format(e))


def tick(now=None):
    now = now or time.time()
    if now - _last_install < RECHECK or not in_session() or not enabled():
        return
    install(force=True)
    install_methods()
