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
}
EMPTY = ("", "0", "none", "None")
RECHECK = 120.0            # a pack module imported late would put the game's own handler back

_funcs = {}                # name -> game function (wrapped by us)
calls = {}                 # name -> times our wrapper ran (mp_opsdev mirror)
_mirroring = False
_last_install = 0.0


# ---------- pure (tested) ----------
def fill_args(raw, spec, defaults, my_sim, my_dynasty):
    """raw: the command's string arguments as typed. Positions listed in spec["sim"] / ["dyn"] that are
    missing / empty / 0 get the sender's Sim / dynasty; missing positions before them are padded with the
    function's defaults so the filled one lands in the right place. -> list of strings."""
    out = [str(a) for a in raw]
    want = {}
    for p in spec.get("sim", ()):
        if my_sim:
            want[p] = str(my_sim)
    for p in spec.get("dyn", ()):
        if my_dynasty:
            want[p] = str(my_dynasty)
    for p, val in sorted(want.items()):
        while len(out) < p:
            d = defaults[len(out)] if len(out) < len(defaults) else None
            out.append("0" if d is None else str(d))
        if len(out) == p:
            out.append(val)
        elif out[p] in EMPTY:
            out[p] = val
    return out


def new_ids(before, after):
    return sorted(set(after) - set(before))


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
        sim = _my_sim()
        args = fill_args(raw, spec, defaults, sim, _my_dynasty(sim) if spec.get("dyn") else 0)
        before = _dynasty_ids() if spec.get("create") == "dynasty" else None
        result = _safe(func, args, _session_id, name)
        try:
            made = new_ids(before, _dynasty_ids()) if before is not None else []
            _send({"type": "cmd_mirror", "name": name, "args": args, "new_id": made[0] if made else 0,
                   "by": network._my_player_id, "ts": time.time()})
            network._log("cmd_mirror: {} -> everyone".format(name))
        except Exception as e:
            network._log("cmd_mirror: {} not sent: {}".format(name, e))
        return result
    handler.__name__ = "invoke_command ({}) s4om".format(name)
    return handler


def on_message(data, sender_pid=None):
    """Any peer: run a command another player ran."""
    global _mirroring
    if not enabled():
        return
    name = data.get("name")
    func = _funcs.get(name)
    if func is None:
        install()
        func = _funcs.get(name)
    if func is None:
        network._log("cmd_mirror: {} not available here (pack missing?)".format(name))
        return
    spec = SPECS[name][2]
    real = None
    mod = None
    _mirroring = True
    try:
        if spec.get("create") == "dynasty" and data.get("new_id"):
            if int(data["new_id"]) in _dynasty_ids():
                return                                     # already have it
            import dynasty.dynasty as mod
            real = mod.id_generator
            mod.id_generator = _ForcedId(real, int(data["new_id"]))
        _run(func, data.get("args") or [], _session())
        network._log("cmd_mirror: ran {} from player {}".format(name, sender_pid))
    except Exception as e:
        network._log("cmd_mirror: {} failed here: {}".format(name, e))
    finally:
        if real is not None:
            mod.id_generator = real
        _mirroring = False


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


def tick(now=None):
    now = now or time.time()
    if now - _last_install < RECHECK or not in_session() or not enabled():
        return
    install(force=True)
