# -*- coding: utf-8 -*-
"""S4OM drop-in: someone asks to join a game that's already running (host's game).

The host's launcher sees the request in the room (relay/rooms.py) and hands it to the game:
mp_cmd "mp_join_request" {rid, name, sim, sim_name}. The game pauses and asks the host:

    "Ani wants to join as Jerry.  [Let in] [No]"

Let in -> Jerry moves into the household (living_world.py) FIRST, then the game saves - so the
save Ani loads already has Jerry in the household - and time stays paused until Ani's Sim is in
the lot (start_hold.hold_for). The answer goes back to the launcher in Mods\\mp_join_answer.json
{rid, allow, at, save}; the launcher tells the room (approve) and uploads the fresh save.
"""
import json
import os
import time

from multimod import network

_asked = set()


def _answer_path():
    return os.path.join(os.path.dirname(network.CMD_PATH), "mp_join_answer.json")


def write_answer(rid, allow, save=None, path=None):
    path = path or _answer_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"rid": str(rid), "allow": bool(allow), "at": time.time(), "save": save}, f)
    os.replace(tmp, path)


def text_for(name, sim_name, warnings=None):
    """The question the host sees. Pure."""
    t = "{} wants to join your game as {}.".format(name or "Someone", sim_name or "one of your Sims")
    if warnings:
        t += " " + " ".join(warnings)
    t += " Let them in? The game saves and stays paused until they've loaded in."
    return t


def _pause_now():
    try:
        from clock import ClockSpeedMode
        from multimod import clock_sync
        gcs = clock_sync._get_game_clock()
        if gcs is not None:
            gcs.set_clock_speed(ClockSpeedMode.PAUSED)
        network._send_clock_broadcast(0)
    except Exception as e:
        network._log("join request: pause error: {}".format(e))


def let_in(rid, name, sim):
    """Host said yes: move their Sim in, save, hold until they're here."""
    from multimod import living_world, resync, start_hold
    ok, msg = living_world.move_in(int(sim), name, str(rid))
    if not ok:
        network._notify("S4OM: couldn't let {} in - {}.".format(name, msg))
        write_answer(rid, False)
        return False
    slot_id, slot_name = resync._current_slot()
    save = None
    if slot_id:
        try:
            resync._start_save(slot_id, slot_name)
            save = "Slot_{:08x}.save".format(slot_id)
        except Exception as e:
            network._log("join request: save failed: {}".format(e))
    start_hold.hold_for([name], "is loading in")
    write_answer(rid, True, save)
    network._log("join request: let {} in as {} (save {})".format(name, sim, save))
    return True


def on_request(data):
    """mp_cmd from the host's launcher: show the question once per request."""
    rid = str(data.get("rid") or "")
    if not rid or rid in _asked or not network._is_host:
        return
    _asked.add(rid)
    name, sim, sim_name = str(data.get("name") or "")[:32], data.get("sim"), str(data.get("sim_name") or "")[:40]
    _pause_now()
    try:
        import services
        from ui.ui_dialog import UiDialog, UiDialogResponse, ButtonType
        from sims4.localization import LocalizationHelperTuning
        raw = LocalizationHelperTuning.get_raw_text
        client = services.client_manager().get_first_client()
        owner = client.active_sim_info if client is not None else None
        text = text_for(name, sim_name, data.get("warnings") or [])
        dlg = UiDialog.TunableFactory().default(owner, text=lambda *a, **k: raw(text),
                                                title=lambda *a, **k: raw("S4OM - someone wants to join"))
        dlg.set_responses((
            UiDialogResponse(dialog_response_id=ButtonType.DIALOG_RESPONSE_OK, sort_order=0,
                             text=lambda *a, **k: raw("Let in")),
            UiDialogResponse(dialog_response_id=ButtonType.DIALOG_RESPONSE_CANCEL, sort_order=1,
                             text=lambda *a, **k: raw("No"))))

        def on_response(d):
            if getattr(d, "response", None) == ButtonType.DIALOG_RESPONSE_OK:
                let_in(rid, name, sim)
            else:
                write_answer(rid, False)
                network._notify("S4OM: you didn't let {} in.".format(name))
        dlg.show_dialog(on_response=on_response)
    except Exception as e:
        network._log("join request dialog failed: {}".format(e))
        network._notify("S4OM: {} wants to join as {} - answer in the S4OM lobby window.".format(name, sim_name))
