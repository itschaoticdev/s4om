# -*- coding: utf-8 -*-
"""S4OM pop-up routing: a question about your Sim shows up on YOUR screen.

The Sims 4 shows choice pop-ups (job offers, phone calls, "Sim wants to...", event
invitations) on whichever PC's game raised them - often the host's, even when the pop-up
is about another player's Sim. S4OM sends those pop-ups to the player who controls that
Sim instead, and sends their answer back so it's applied where the event lives.

How (decompiled ui/ui_dialog_service.py, ui/ui_dialog.py):
  - UiDialogService.dialog_show(dialog, ...) is patched. If dialog.owner is a Sim another
    player controls, the dialog stays registered (so it can still be answered) but isn't
    shown here; dialog.build_msg() - the exact Dialog_pb2.UiDialogMessage the game would
    display - is serialized and sent to that player.
  - Their game displays it with a local id; UiDialogService.dialog_respond for that id is
    patched to send the answer back, and the original PC calls dialog_respond(real id).
  - If the owner's own game raised the same pop-up a moment ago (both PCs ran the event),
    they don't see it twice - their answer is passed on to the other PC too.

Who controls which Sim: the host learns it from each player's position/state messages
and shares the map (sim_owners). Turn off with launcher config "route_popups": false.
"""
import base64
import itertools
import time

from multimod import network

DEDUPE_SECONDS = 30.0
FAKE_ID_BASE = 0x7E000000

_owners = {}               # sim_id -> player id (0 = host)
_owners_sent = None
_fake_ids = itertools.count(FAKE_ID_BASE)
_shown_remote = {}         # our display id -> (origin pid, origin dialog id)
_recent_local = {}         # text fingerprint -> (time, local dialog id)
_linked = {}               # local dialog id -> [(origin pid, origin dialog id)] answered together
_sent = {}                 # our dialog id -> (time, show-it-here callable): forwarded, may come back
SENT_KEEP_SECONDS = 600.0
_installed = False


def enabled():
    try:
        return (network._load_launcher_config() or {}).get("route_popups", True) is not False
    except Exception:
        return True


def in_session():
    return bool(network._clients) if network._is_host else network._client_socket is not None


# ---------- who controls which Sim ----------
def note_owner(sim_id, pid, host_sim=None):
    """Host: called for every sim_pos / sim_state - the sender is actively controlling that Sim.
    One active Sim per player: switching to another Sim releases the old one, so a pop-up about
    the Sim you just left no longer chases you (2026-10-25 - Kody saw other players' prompts)."""
    try:
        sim_id, pid = int(sim_id), int(pid)
    except (TypeError, ValueError):
        return
    # fork 2026-11-27: a joiner who loads the host's save starts on the host's selected Sim.
    # Handing that Sim to the joiner made the host stop reporting what its own Sim does (ticket
    # #5: the joiner got 0 actions all session). The host's own Sim stays the host's; the joiner
    # is moved to a free Sim by desync_repair (same_sim) instead.
    if host_sim is None:
        host_sim = _my_active_sim()
    if host_sim is not None and sim_id == host_sim:
        return
    if _owners.get(sim_id) == pid:
        return
    for sid in [s for s, p in _owners.items() if p == pid]:
        del _owners[sid]
    _owners[sim_id] = pid


def _my_active_sim():
    try:
        from multimod import sync
        sid = sync._get_my_sim_id()
        return int(sid) if sid is not None else None
    except Exception:
        return None


def owner_sim_id(dialog):
    """The Sim a pop-up is about, or None (household/world pop-ups, and things this player has in hand).
    12-11 (player 4a009d11): any object's id was taken for a Sim's, so a joiner dragging an item to sell
    got its "Sell this?" box on the host's screen (3 in a row, 2 answered after the item was gone -
    'cancel_live_dragging' on None). An item being dragged is this player's question; an item in a Sim's
    inventory is that Sim's; any other object stays with the host as before."""
    try:
        owner = dialog.owner
        sid = getattr(owner, "sim_id", None)
        if sid:
            return int(sid)
        if owner is None:
            return None
        if being_dragged(owner):
            return None
        holder = inventory_sim(owner)
        if holder:
            return int(holder)
        oid = getattr(owner, "id", None)
        return int(oid) if oid else None
    except Exception:
        return None


def being_dragged(obj):
    """Pure-ish (tested): the object is in someone's live drag (hand cursor) right now."""
    try:
        comp = getattr(obj, "live_drag_component", None)
        if comp is None:
            return False
        state = getattr(comp, "live_drag_state", None)
        return state is not None and getattr(state, "name", str(state)) != "NOT_LIVE_DRAGGING"
    except Exception:
        return False


def inventory_sim(obj):
    """Pure-ish (tested): the sim_id of the Sim whose inventory holds obj, else None."""
    try:
        comp = getattr(obj, "inventoryitem_component", None)
        inv = comp.get_inventory() if comp is not None else None
        holder = getattr(inv, "owner", None)
        if holder is not None and getattr(holder, "is_sim", False):
            return getattr(holder, "sim_id", None)
    except Exception:
        pass
    return None


def route_target(sim_id, me, my_active, allowed_pids=None):
    """Who should see a pop-up about `sim_id`. Pure - the whole routing rule in one place:
      - the Sim I'm actively controlling          -> me
      - a Sim another player actively controls    -> that player
      - nobody on it now, but the host gave it to players (control.py) -> one of them (host first)
      - a Sim nobody controls                      -> the host (someone has to answer, and only once)
    """
    if sim_id is None or sim_id == my_active:
        return me
    pid = _owners.get(sim_id)
    if pid is not None:
        return pid
    if allowed_pids:
        return 0 if 0 in allowed_pids else allowed_pids[0]
    return 0


def _allowed_pids(sim_id):
    if sim_id is None:
        return []
    try:
        from multimod import control
        return control.players_allowed(sim_id)
    except Exception:
        return []


def note_my_sim():
    try:
        from multimod import sync
        sid = sync._get_my_sim_id()
        if sid is not None and network._is_host:
            note_owner(sid, 0)
    except Exception:
        pass


def tick():
    """Host: share the owner map when it changes."""
    global _owners_sent
    if not network._is_host or not network._clients:
        return
    note_my_sim()
    snap = dict(_owners)
    if snap != _owners_sent:
        _owners_sent = snap
        network._broadcast({"type": "sim_owners", "owners": {str(k): v for k, v in snap.items()}})


def on_owners(data):
    try:
        _owners.clear()
        _owners.update({int(k): int(v) for k, v in (data.get("owners") or {}).items()})
    except Exception:
        pass


# ---------- sending ----------
def _route(msg):
    """Deliver a dialog_fwd / dialog_answer to player msg['to'] (through the host)."""
    to = msg.get("to")
    if network._is_host:
        if to == 0:
            handle(msg)
            return
        entry = network._clients.get(to)
        if entry:
            network._send_json(entry[0], msg)
    elif network._client_socket is not None:
        network._send_json(network._client_socket, msg)


def handle(msg):
    """Host relays messages for someone else; everyone handles their own."""
    to = msg.get("to")
    me = 0 if network._is_host else network._my_player_id
    if to != me:
        if network._is_host:
            _route(msg)
        return
    if msg.get("type") == "dialog_fwd":
        _show_forwarded(msg)
    elif msg.get("type") == "dialog_answer":
        _apply_answer(msg)
    elif msg.get("type") == "dialog_back":
        _show_back(msg)
    elif msg.get("type") == "dialog_extra":
        _apply_extra(msg)


# ---------- picks / typed text (12-11) ----------
# A picker (choose a Sim / an object / a recipe) or a name box sends its result with its own command before
# the button answer (ui.dialog.pick_result, text_input, multi_picker_result...). A forwarded pop-up is shown
# under a made-up id this game's dialog service doesn't know, so those results were refused ("That is not a
# valid pick result") and the owner's game got only the button: the pick / the name was lost.
EXTRA_CALLS = ("dialog_pick_result", "dialog_pick_result_family_recipe", "dialog_pick_result_def_ids_and_counts",
               "dialog_text_input", "multi_picker_result", "multi_picker_selection_update")


def _plain(v):
    """Pure (tested): JSON-safe copy of a pick result (ids stay ints, anything else becomes text)."""
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    try:
        return int(v)
    except Exception:
        return str(v)


def extra_targets(dialog_id):
    """Pure (tested): where a pick / text for `dialog_id` goes: [(pid, their dialog id)] and whether it is
    also used here (only for our own pop-up that others are showing too)."""
    try:
        did = int(dialog_id)
    except Exception:
        return [], True
    origin = _shown_remote.get(did)
    if origin is not None:
        return [origin], False
    return list(_linked.get(did, [])), True


_applying_extra = False     # a pick from another player being applied here: never sent on (no ping-pong)


def send_extra(call, dialog_id, kwargs):
    """True if this result belongs to someone else's pop-up (then it is not used here)."""
    if _applying_extra:
        return False
    targets, here = extra_targets(dialog_id)
    for pid, did in targets:
        _route({"type": "dialog_extra", "to": pid, "dialog_id": did, "call": call,
                "kw": {k: _plain(v) for k, v in kwargs.items()}})
    if targets:
        network._log("popups: {} for dialog {} sent to player(s) {}".format(call, dialog_id, [t[0] for t in targets]))
    return not here


def _apply_extra(msg):
    global _applying_extra
    call, kw = msg.get("call"), dict(msg.get("kw") or {})
    if call not in EXTRA_CALLS:
        return
    _applying_extra = True
    try:
        import services
        svc = services.ui_dialog_service()
        did = int(msg["dialog_id"])
        if call.startswith("multi_picker"):
            from protocolbuffers import Dialog_pb2
            from google.protobuf import text_format
            proto = (Dialog_pb2.MultiPickerResponse() if call == "multi_picker_result" else Dialog_pb2.MultiPickerResponseItem())
            text_format.Merge(kw.get("proto", ""), proto)
            dialog = svc.get_dialog(did)
            ok = getattr(dialog, call)(proto) if dialog is not None else None
        else:
            ok = getattr(svc, call)(did, **kw)
        network._log("popups: {} from another player applied to dialog {} -> {}".format(call, did, ok))
    except Exception as e:
        network._log("popups: applying {} failed: {}".format(call, e))
    finally:
        _applying_extra = False


class _RemoteDialog:
    """Stands in for a forwarded pop-up when the multi-picker commands look it up (get_dialog)."""

    def __init__(self, dialog_id):
        self.dialog_id = dialog_id

    def _send(self, call, proto):
        try:
            from google.protobuf import text_format
            text = text_format.MessageToString(proto)
        except Exception:
            text = str(proto)
        send_extra(call, self.dialog_id, {"proto": text})
        return True

    def multi_picker_result(self, proto):
        return self._send("multi_picker_result", proto)

    def multi_picker_selection_update(self, proto):
        return self._send("multi_picker_selection_update", proto)


def _show_back(msg):
    """Their game couldn't show the pop-up we sent: show it here, so it is still answered."""
    entry = _sent.pop(int(msg.get("dialog_id", 0)), None)
    if entry is None:
        network._log("popups: dialog {} came back but is gone here".format(msg.get("dialog_id")))
        return
    try:
        entry[1]()
        network._log("popups: dialog {} came back (their game couldn't show it): shown here".format(msg.get("dialog_id")))
    except Exception as e:
        network._log("popups: showing returned dialog {} failed: {}".format(msg.get("dialog_id"), e))


def incomplete(proto):
    """Pure-ish (tested): the missing required fields of a pop-up message, [] when it can be sent.
    12-06 (0.7.6.2): a forwarded pop-up arrived without dialog_type / choice names; the game kept
    it in its send queue and failed on it every tick (lastException every 5 s, 260 lines each)."""
    if not hasattr(proto, "IsInitialized"):
        return []
    try:
        if proto.IsInitialized():
            return []
        return list(proto.FindInitializationErrors()) or ["?"]
    except Exception as e:
        return ["check failed: {}".format(e)]


def plain_dialog(msg):
    """Pure (tested). Only a UiDialogMessage can be forwarded. 12-11 (players 250e5325 + 3ec79181): the
    travel map (UiMapViewPicker) builds a UI_pb2.ShowMapView and the game sends it as MSG_SHOW_MAP_VIEW;
    forwarded as a normal pop-up, the other game failed "Unable to merge from string" and nobody could
    answer it. Plex pickers do the same (ShowPlexView)."""
    return any(k.__name__ == "UiDialogMessage" for k in type(msg).__mro__)


def _fingerprint(msg_proto):
    try:
        return bytes(msg_proto.text.SerializeToString()) + bytes(msg_proto.title.SerializeToString())
    except Exception:
        return None


def maybe_forward(service, dialog, kwargs, show_here=None):
    """True when the dialog was sent to its owner instead of being shown here."""
    if not (in_session() and enabled()):
        return False
    me = 0 if network._is_host else network._my_player_id
    sid = owner_sim_id(dialog)
    pid = route_target(sid, me, _my_active_sim(), _allowed_pids(sid))
    if pid == me:
        return False
    try:
        if not dialog.has_responses():
            return False
        msg = dialog.build_msg(**kwargs)
        if not plain_dialog(msg):
            # The map / plex view: the owner's game runs the same interaction and shows its own map.
            # This copy is closed here (the mirrored interaction just ends) instead of being sent.
            network._log("popups: {} ({}) about sim of player {}: their own game shows it - closed here".format(
                type(dialog).__name__, type(msg).__name__, pid))
            try:
                from ui.ui_dialog import ButtonType
                dialog.respond(ButtonType.DIALOG_RESPONSE_CANCEL)
            except Exception as e:
                network._log("popups: closing {} failed: {}".format(type(dialog).__name__, e))
            return True
        missing = incomplete(msg)
        if missing:
            network._log("popups: dialog {} ({}) is incomplete ({}): shown here, not sent".format(
                dialog.dialog_id, type(msg).__name__, ", ".join(str(m) for m in missing[:4])))
            return False
        data = msg.SerializeToString()
        service._active_dialogs[dialog.dialog_id] = dialog        # still answerable here
        now = time.time()
        for k in [k for k, v in _sent.items() if now - v[0] > SENT_KEEP_SECONDS]:
            del _sent[k]
        if show_here is not None:
            _sent[int(dialog.dialog_id)] = (now, show_here)
        _route({"type": "dialog_fwd", "to": pid, "origin": me, "dialog_id": int(dialog.dialog_id),
                "msg_type": int(dialog.DIALOG_MSG_TYPE),
                "proto": base64.b64encode(data).decode("ascii")})
        network._log("popups: dialog {} ({}, {} bytes, type {}) about sim of player {} sent to them".format(
            dialog.dialog_id, type(dialog).__name__, len(data), int(dialog.DIALOG_MSG_TYPE), pid))
        return True
    except Exception as e:
        network._log("popups: forward failed, showing here: {}".format(e))
        return False


# ---------- receiving ----------
def _show_forwarded(msg):
    try:
        from protocolbuffers import Dialog_pb2
        from distributor.system import Distributor
        proto = Dialog_pb2.UiDialogMessage()
        proto.ParseFromString(base64.b64decode(msg["proto"]))
    except Exception as e:
        # sent back so the owner's game still shows it (older senders forwarded the travel map, see plain_dialog)
        network._log("popups: can't read forwarded dialog {} from player {}: {} - sent back".format(
            msg.get("dialog_id"), msg.get("origin"), e))
        _route({"type": "dialog_back", "to": int(msg.get("origin", 0)), "dialog_id": int(msg.get("dialog_id", 0))})
        return
    origin = (int(msg.get("origin", 0)), int(msg.get("dialog_id", 0)))
    fp = _fingerprint(proto)
    now = time.time()
    hit = _recent_local.get(fp) if fp else None
    if hit and now - hit[0] < DEDUPE_SECONDS:
        _linked.setdefault(hit[1], []).append(origin)     # we're already asking this question
        return
    fake = next(_fake_ids)
    proto.dialog_id = fake
    # Never hand the game a message it can't send: it stays in the send queue and fails every tick.
    missing = incomplete(proto)
    if not missing:
        try:
            proto.SerializeToString()
        except Exception as e:
            missing = [str(e)[:160]]
    if missing:
        network._log("popups: forwarded dialog {} from player {} can't be shown here ({}): sent back".format(
            origin[1], origin[0], ", ".join(str(m) for m in missing[:4])))
        _route({"type": "dialog_back", "to": origin[0], "dialog_id": origin[1]})
        return
    _shown_remote[fake] = origin
    Distributor.instance().add_event(int(msg.get("msg_type")), proto)


def _apply_answer(msg):
    try:
        import services
        services.ui_dialog_service().dialog_respond(int(msg["dialog_id"]), int(msg["response"]))
        network._log("popups: answer {} applied to dialog {}".format(msg["response"], msg["dialog_id"]))
    except Exception as e:
        network._log("popups: applying answer failed: {}".format(e))


def on_local_show(dialog, service, kwargs):
    """Remember questions our own game asks (for de-duplication)."""
    try:
        fp = _fingerprint(dialog.build_msg(**kwargs))
        if fp:
            _recent_local[fp] = (time.time(), int(dialog.dialog_id))
            for k in [k for k, v in _recent_local.items() if time.time() - v[0] > DEDUPE_SECONDS]:
                del _recent_local[k]
    except Exception:
        pass


def on_respond(dialog_id, response):
    """True if this answer belonged to a forwarded pop-up (then it's sent back, not applied here)."""
    origin = _shown_remote.pop(dialog_id, None)
    if origin is not None:
        _route({"type": "dialog_answer", "to": origin[0], "dialog_id": origin[1], "response": int(response)})
        return True
    for pid, did in _linked.pop(dialog_id, []):
        _route({"type": "dialog_answer", "to": pid, "dialog_id": did, "response": int(response)})
    return False


def install():
    global _installed
    if _installed:
        return True
    try:
        from ui.ui_dialog_service import UiDialogService
    except Exception:
        return False
    if getattr(UiDialogService, "_s4om_patched", False):        # module reloaded: already hooked
        _installed = True
        return True
    UiDialogService._s4om_patched = True
    orig_show, orig_respond = UiDialogService.dialog_show, UiDialogService.dialog_respond

    def dialog_show(self, dialog, phone_ring_type, *args, **kwargs):
        try:
            build_kwargs = {k: v for k, v in kwargs.items() if k not in ("auto_response", "caller_id", "immediate")}
            if maybe_forward(self, dialog, build_kwargs,
                             lambda: orig_show(self, dialog, phone_ring_type, *args, **kwargs)):
                return
            if in_session() and getattr(dialog, "has_responses", lambda: False)():
                on_local_show(dialog, self, build_kwargs)
        except Exception as e:
            network._log("popups hook error (shown here instead): {}".format(e))
        return orig_show(self, dialog, phone_ring_type, *args, **kwargs)

    def dialog_respond(self, dialog_id, response, *args, **kwargs):
        try:
            if on_respond(dialog_id, response):
                return True
        except Exception as e:
            network._log("popups respond hook error: {}".format(e))
        return orig_respond(self, dialog_id, response, *args, **kwargs)

    def _wrap_extra(name):
        orig = getattr(UiDialogService, name, None)
        if orig is None:
            return

        def wrapped(self, dialog_id, *args, **kwargs):
            try:
                if args:            # positional (game code): name them like the game's own signature
                    import inspect
                    names = [p for p in inspect.signature(orig).parameters][2:]
                    kwargs = dict(zip(names, args), **kwargs)
                    args = ()
                if send_extra(name, dialog_id, kwargs):
                    return True
            except Exception as e:
                network._log("popups {} hook error: {}".format(name, e))
            return orig(self, dialog_id, *args, **kwargs)
        setattr(UiDialogService, name, wrapped)

    for _n in ("dialog_pick_result", "dialog_pick_result_family_recipe", "dialog_pick_result_def_ids_and_counts",
               "dialog_text_input"):
        _wrap_extra(_n)
    orig_get = UiDialogService.get_dialog

    def get_dialog(self, dialog_id):
        d = orig_get(self, dialog_id)
        if d is None:
            try:
                if int(dialog_id) in _shown_remote:
                    return _RemoteDialog(int(dialog_id))
            except Exception:
                pass
        return d

    UiDialogService.get_dialog = get_dialog
    UiDialogService.dialog_show = dialog_show
    UiDialogService.dialog_respond = dialog_respond
    _installed = True
    network._log("popups: routing installed")
    return True


install()


# ---------- testing ----------
try:
    import sims4.commands

    @sims4.commands.Command('mp_popup_test', command_type=sims4.commands.CommandType.Live)
    def mp_popup_test(sim_id=None, _connection=None):
        """Testing: raise an OK/Cancel pop-up about a Sim (goes to whoever plays that Sim)."""
        import services
        from ui.ui_dialog import UiDialog, UiDialogResponse, ButtonType
        from sims4.localization import LocalizationHelperTuning
        raw = LocalizationHelperTuning.get_raw_text
        si = services.sim_info_manager().get(int(sim_id))
        dlg = UiDialog.TunableFactory().default(si, text=lambda *a, **k: raw("S4OM pop-up test about {}".format(si.first_name)),
                                                title=lambda *a, **k: raw("S4OM test"))
        dlg.set_responses((UiDialogResponse(dialog_response_id=ButtonType.DIALOG_RESPONSE_OK, sort_order=0,
                                            text=lambda *a, **k: raw("OK")),
                           UiDialogResponse(dialog_response_id=ButtonType.DIALOG_RESPONSE_CANCEL, sort_order=1,
                                            text=lambda *a, **k: raw("Cancel"))))
        dlg.show_dialog(on_response=lambda d: network._log("popup test: answered {}".format(getattr(d, "response", None))))
        network._log("popup test: raised dialog about {}".format(sim_id))
except Exception:
    pass
