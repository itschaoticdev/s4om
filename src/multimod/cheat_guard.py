"""S4OM joiner cheats: a host setting - allow / ask / off.

Cheat results already reach everyone through the normal state sync (money_sync, stats_sync,
sim_state_sync: money, skills, careers, reward points, needs). What a host of a PUBLIC room
could not do was stop a stranger typing motherlode or maxing every skill. This adds:

  allow  joiners' cheats run as normal (default for private games)
  ask    the host gets a pop-up "<player> wants to use <cheat>": Allow / Always for them / No
         (default for public games)
  off    joiners' cheats are refused with a message

The host sets it in the launcher config ("joiner_cheats") or in game with  mp_cheats allow|ask|off.
The host sends the mode to everyone every 10 s ("cheat_rules"). A joiner only gates while it
has a mode from its host, so an older host that never sends one leaves cheats as they were.
The host's own cheats are never gated.
"""
import time

from multimod import network

MODES = ("allow", "ask", "off")
SEND_EVERY = 10.0
ASK_TIMEOUT = 60.0
RECHECK = 120.0

# command name -> (module, function). Commands handled in the C++ client (cas.fulleditmode,
# bb.moveobjects, freerealestate) never reach Python and can't be gated here.
CHEATS = {
    "testingcheats": ("server_commands.cheat_commands", "testing_cheats"),
    "motherlode": ("server_commands.sim_commands", "motherlode"),
    "rosebud": ("server_commands.sim_commands", "rosebud"),
    "kaching": ("server_commands.sim_commands", "rosebud"),
    "money": ("server_commands.sim_commands", "set_money"),
    "sims.modify_funds": ("server_commands.sim_commands", "modify_funds"),
    "sims.give_satisfaction_points": ("server_commands.sim_commands", "give_satisfaction_points"),
    "sims.fill_all_commodities": ("server_commands.sim_commands", "set_commodities_to_best_values"),
    "stats.fill_commodities_household": ("server_commands.statistic_commands",
                                         "set_commodities_to_best_values_household"),
    "stats.set_skill_level": ("server_commands.statistic_commands", "set_skill_level"),
    "careers.add_career": ("server_commands.career_commands", "add_career_to_sim"),
    "careers.remove_career": ("server_commands.career_commands", "remove_career_from_sim"),
    "careers.promote": ("server_commands.career_commands", "career_promote_sim"),
    "careers.retire": ("server_commands.career_commands", "career_retire_sim"),
    "aspirations.complete_current_milestone": ("server_commands.aspiration_commands",
                                               "complete_current_milestone"),
    "death.toggle": ("server_commands.death_commands", "death_toggle"),
}

_cmd_mode = None          # host: set with mp_cheats (beats the launcher config)
_host_mode = None         # joiner: what the host last said (None = host never said = no gate)
_last_send = 0.0
_last_install = 0.0
_funcs = {}               # command name -> the game's own function we wrapped
_pending = {}             # joiner: request id -> (name, raw, session, when)
_trusted = set()          # host: players allowed every cheat this session ("Always for them")
_next_rid = 0


# ---------- pure (tested) ----------
def clean_mode(v):
    v = str(v or "").strip().lower()
    v = {"on": "allow", "yes": "allow", "true": "allow", "no": "off", "deny": "off", "false": "off",
         "confirm": "ask", "approve": "ask"}.get(v, v)
    return v if v in MODES else None


def pick_mode(cmd_mode, cfg_mode, public):
    """Host's mode: mp_cheats beats the launcher config; neither -> ask in public games, allow in private."""
    return clean_mode(cmd_mode) or clean_mode(cfg_mode) or ("ask" if public else "allow")


def decide(mode, player, trusted):
    """Host answer to one joiner request: 'ok', 'no' or 'ask' (show the pop-up)."""
    mode = clean_mode(mode) or "allow"
    if mode == "allow":
        return "ok"
    if mode == "off":
        return "no"
    return "ok" if player in trusted else "ask"


def gate(is_host, host_mode):
    """Joiner side: what to do with a cheat right now - 'run', 'refuse' or 'ask'."""
    if is_host or host_mode is None:
        return "run"
    return {"allow": "run", "off": "refuse"}.get(host_mode, "ask")


def describe(name, raw):
    """Short text for the host's pop-up, e.g. 'stats.set_skill_level Major_Painting 10'."""
    parts = [str(a) for a in raw if str(a) not in ("", "None")][:4]
    return " ".join([name] + parts)[:80]


def expired(pending, now, timeout=ASK_TIMEOUT):
    return [rid for rid, p in pending.items() if now - p[3] > timeout]


# ---------- the game ----------
def in_session():
    return (network._is_host and bool(network._clients)) or network._client_socket is not None


def _run(name, raw, session):
    from multimod import cmd_mirror
    func = _funcs.get(name)
    return cmd_mirror._safe(func, raw, session, name) if func is not None else None


def _out(text, session):
    try:
        import sims4.commands
        sims4.commands.output(text, session)
    except Exception:
        pass


def _make_handler(name):
    def handler(*raw, _session_id=0, **kw):
        g = gate(network._is_host, _host_mode) if in_session() else "run"
        if g == "run":
            return _run(name, raw, _session_id)
        if g == "refuse":
            _out("S4OM: the host has turned cheats off for joiners.", _session_id)
            network._notify("S4OM: the host has turned cheats off for joiners.")
            return None
        global _next_rid
        _next_rid += 1
        rid = "{}-{}".format(network._my_player_id, _next_rid)
        _pending[rid] = (name, tuple(str(a) for a in raw), _session_id, time.time())
        try:
            from multimod import lobby
            who = lobby._get_player_name()
        except Exception:
            who = "A player"
        network._send_json(network._client_socket, {"type": "cheat_req", "rid": rid, "name": name,
                                                    "what": describe(name, raw), "who": who,
                                                    "ts": time.time()})
        _out("S4OM: asking the host to allow {}...".format(name), _session_id)
        network._notify("S4OM: asked the host to allow {}.".format(name))
        return None
    handler.__name__ = "invoke_command ({}) s4om cheat guard".format(name)
    return handler


def install(force=False):
    global _last_install
    import importlib
    import sims4.commands
    _last_install = time.time()
    done = 0
    changed = 0
    for name, (modname, fname) in CHEATS.items():
        try:
            func = getattr(importlib.import_module(modname), fname, None)
            if func is None or (_funcs.get(name) is func and not force):
                continue
            if _funcs.get(name) is not func:
                changed += 1
            _funcs[name] = func
            sims4.commands.register(name, sims4.commands.CommandRestrictionFlags.UNRESTRICTED,
                                    _make_handler(name), "", "", sims4.commands.CommandType.Live)
            done += 1
        except Exception as e:
            network._log("cheat_guard: {} not hooked: {}".format(name, e))
    # 12-12: the 2-minute re-register (another mod may register the same command after us) logged
    # "16 hooked" every time - 720 lines a day in every player's live log. Logged only when something changed.
    if changed:
        network._log("cheat_guard: {} cheat command(s) hooked".format(changed))
    return done


def host_mode_now():
    cfg = network._load_launcher_config() or {}
    return pick_mode(_cmd_mode, cfg.get("joiner_cheats"), bool(cfg.get("public_game")))


# ---------- messages ----------
def on_rules(data):
    """Joiner: the host's mode."""
    global _host_mode
    m = clean_mode(data.get("mode"))
    if m != _host_mode:
        _host_mode = m
        network._log("cheat_guard: host says joiner cheats = {}".format(m))
        if m == "off":
            network._notify("S4OM: the host has cheats turned off for joiners in this game.")
        elif m == "ask":
            network._notify("S4OM: cheats in this game need the host's OK.")


def _reply(pid, rid, ok):
    entry = network._clients.get(pid)
    if entry:
        network._send_json(entry[0], {"type": "cheat_answer", "rid": rid, "ok": bool(ok), "ts": time.time()})


def on_request(data, sender_pid):
    """Host: a joiner wants to use a cheat."""
    if not network._is_host or sender_pid in (None, 0):
        return
    rid = str(data.get("rid") or "")
    who = str(data.get("who") or "A player")[:32]
    what = str(data.get("what") or data.get("name") or "a cheat")[:80]
    answer = decide(host_mode_now(), who, _trusted)
    if answer != "ask":
        _reply(sender_pid, rid, answer == "ok")
        network._log("cheat_guard: {} {} -> {}".format(who, what, answer))
        return
    try:
        import services
        from ui.ui_dialog import UiDialog, UiDialogResponse, ButtonType
        from sims4.localization import LocalizationHelperTuning
        raw = LocalizationHelperTuning.get_raw_text
        client = services.client_manager().get_first_client()
        owner = client.active_sim_info if client is not None else None
        dlg = UiDialog.TunableFactory().default(
            owner, title=lambda *a, **k: raw("S4OM - cheat request"),
            text=lambda *a, **k: raw("{} wants to use a cheat:\n\n{}\n\nAllow it?".format(who, what)))
        dlg.set_responses((
            UiDialogResponse(dialog_response_id=ButtonType.DIALOG_RESPONSE_OK, sort_order=0,
                             text=lambda *a, **k: raw("Allow")),
            UiDialogResponse(dialog_response_id=ButtonType.DIALOG_RESPONSE_CUSTOM_1, sort_order=1,
                             text=lambda *a, **k: raw("Always for {}".format(who))),
            UiDialogResponse(dialog_response_id=ButtonType.DIALOG_RESPONSE_CANCEL, sort_order=2,
                             text=lambda *a, **k: raw("No"))))

        def on_response(d):
            r = getattr(d, "response", None)
            if r == ButtonType.DIALOG_RESPONSE_CUSTOM_1:
                _trusted.add(who)
            ok = r in (ButtonType.DIALOG_RESPONSE_OK, ButtonType.DIALOG_RESPONSE_CUSTOM_1)
            _reply(sender_pid, rid, ok)
            network._log("cheat_guard: host answered {} {} -> {}".format(who, what, ok))
        dlg.show_dialog(on_response=on_response)
    except Exception as e:
        network._log("cheat_guard: dialog failed ({}), refusing {}".format(e, what))
        _reply(sender_pid, rid, False)


def on_answer(data):
    """Joiner: the host's yes/no - run the cheat now, or say no."""
    p = _pending.pop(str(data.get("rid") or ""), None)
    if p is None:
        return
    name, raw, session, _ = p
    if data.get("ok"):
        network._log("cheat_guard: host allowed {}".format(name))
        _run(name, raw, session)
        network._notify("S4OM: the host allowed {}.".format(name))
    else:
        network._log("cheat_guard: host said no to {}".format(name))
        network._notify("S4OM: the host said no to {}.".format(name))


def set_mode(mode):
    """mp_cheats (host)."""
    global _cmd_mode, _last_send
    _cmd_mode = clean_mode(mode)
    _last_send = 0.0
    return host_mode_now()


def tick(now=None):
    global _last_send
    now = now or time.time()
    if now - _last_install >= RECHECK:
        install(force=bool(_funcs))
    if network._is_host and network._clients and now - _last_send >= SEND_EVERY:
        _last_send = now
        network._broadcast({"type": "cheat_rules", "mode": host_mode_now()})
    if not network._is_host:
        if not in_session() and _host_mode is not None:
            on_rules({"mode": None})
        for rid in expired(_pending, now):
            name = _pending.pop(rid)[0]
            network._notify("S4OM: no answer from the host about {}.".format(name))


try:
    import sims4.commands

    @sims4.commands.Command('mp_cheats', command_type=sims4.commands.CommandType.Live)
    def mp_cheats(mode="", _connection=None):
        """mp_cheats [allow | ask | off] - host: what joiners' cheats do. No argument = show it."""
        out = sims4.commands.CheatOutput(_connection)
        try:
            if not mode:
                if network._is_host:
                    out("Joiner cheats: {} (mp_cheats allow | ask | off)".format(host_mode_now()))
                else:
                    out("Joiner cheats in this game: {}".format(_host_mode or "allow"))
                return
            if not network._is_host and in_session():
                out("Only the host can change this.")
                return
            if clean_mode(mode) is None:
                out("Use: mp_cheats allow | ask | off")
                return
            out("Joiner cheats: {}".format(set_mode(mode)))
        except Exception as e:
            network._log("cheat_guard: mp_cheats failed: {}".format(e))
            out("mp_cheats failed: {}".format(e))
except Exception:
    pass
