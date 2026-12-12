# -*- coding: utf-8 -*-
"""S4OM looks: outfit changes and Create-a-Sim edits made mid-game show on every PC.

Before: a player changed their Sim's outfit or edited them in CAS and only their own screen
showed it. Now the PC that plays a Sim (sim_state_sync._sims_to_send: the joiner's Sim, or the
host's Sims) checks the look every few seconds; when it changed it sends the whole look - face,
body, skin, outfits, and which outfit is on - and the other PCs apply it with the same calls
the game uses to copy Gallery Sims (sim_info_base_wrapper: facial_attributes, physique, skin,
load_outfits, set_current_outfit, resend_physical_attributes).
"""
import base64
import hashlib
import time

from multimod import network

CHECK_EVERY = 4.0
_sent = {}          # sim id -> fingerprint we last sent
_last = 0.0


def read_look(si):
    outfits = si.save_outfits()
    cur = si.get_current_outfit()
    look = {"facial": bytes(si.facial_attributes or b""), "physique": str(si.physique or ""),
            "skin": int(si.skin_tone or 0), "skin_shift": float(getattr(si, "skin_tone_val_shift", 0) or 0),
            "outfits": outfits.SerializeToString(), "current": [int(cur[0]), int(cur[1])],
            "names": read_names(si)}
    return look


def read_names(si):
    """12-11: name, voice and pronouns (CAS / "Change Name") - they only changed on that player's PC."""
    out = [str(si.first_name or ""), str(si.last_name or ""), float(si.voice_pitch or 0),
           int(si.voice_actor or 0), int(si.voice_effect or 0)]
    try:
        pr = si.packed_pronouns
        out.append(base64.b64encode(pr).decode() if isinstance(pr, (bytes, bytearray)) else (pr or ""))
    except Exception:
        out.append("")
    return out


def apply_names(si, names):
    if not names or len(names) < 5:
        return False
    first, last, pitch, actor, effect = names[:5]
    changed = (str(si.first_name or ""), str(si.last_name or "")) != (first, last)
    si.first_name, si.last_name = first, last
    si.voice_pitch, si.voice_actor, si.voice_effect = float(pitch), int(actor), int(effect)
    if len(names) > 5 and names[5]:
        try:
            cur = si.packed_pronouns
            si.packed_pronouns = base64.b64decode(names[5]) if isinstance(cur, (bytes, bytearray)) else names[5]
        except Exception:
            pass
    return changed


def fingerprint(look):
    """Pure (tested)."""
    h = hashlib.sha1()
    for k in ("facial", "physique", "skin", "skin_shift", "outfits", "current", "names"):
        v = look.get(k)
        h.update(v if isinstance(v, bytes) else repr(v).encode())
    return h.hexdigest()


def tick(now=None):
    global _last
    now = now or time.time()
    if now - _last < CHECK_EVERY:
        return
    _last = now
    try:
        from multimod import sim_state_sync
        if not sim_state_sync._session():
            return
        for si in sim_state_sync._sims_to_send():
            look = read_look(si)
            fp = fingerprint(look)
            if _sent.get(int(si.id)) == fp:
                continue
            first = int(si.id) not in _sent
            _sent[int(si.id)] = fp
            if first:
                continue                    # everyone loaded the same save - only send changes
            msg = {"type": "sim_look", "sim_id": int(si.id), "fp": fp, "physique": look["physique"],
                   "skin": look["skin"], "skin_shift": look["skin_shift"], "current": look["current"],
                   "facial": base64.b64encode(look["facial"]).decode(),
                   "outfits": base64.b64encode(look["outfits"]).decode(), "names": look["names"]}
            network._broadcast(msg)
            network._log("look_sync: sent new look for sim {}".format(si.id))
    except Exception as e:
        network._log("look_sync tick error: {}".format(e))


def reset():
    """A player joined: they loaded the save as it was saved - send current looks again."""
    _sent.clear()


def process_message(data):
    try:
        import services
        si = services.sim_info_manager().get(int(data.get("sim_id", 0)))
        if si is None:
            return
        from multimod import sync
        if int(si.id) == (sync._get_my_sim_id() or 0):
            return
        if fingerprint(read_look(si)) == data.get("fp"):
            return
        si.facial_attributes = base64.b64decode(data.get("facial") or "")
        if data.get("physique"):
            si.physique = data["physique"]
        si.skin_tone = int(data.get("skin") or si.skin_tone)
        try:
            si.skin_tone_val_shift = float(data.get("skin_shift") or 0)
        except Exception:
            pass
        m = si.save_outfits()
        m.Clear()
        m.ParseFromString(base64.b64decode(data.get("outfits") or ""))
        si.load_outfits(m)
        cur = data.get("current")
        if cur:
            si.set_current_outfit((int(cur[0]), int(cur[1])))
        try:
            if apply_names(si, data.get("names")):
                network._log("look_sync: sim {} is now {} {}".format(si.id, si.first_name, si.last_name))
        except Exception as e:
            network._log("look_sync names error: {}".format(e))
        si.resend_physical_attributes()
        _sent[int(si.id)] = data.get("fp")      # don't send it back
        network._log("look_sync: applied new look for sim {}".format(si.id))
    except Exception as e:
        network._log("look_sync apply error: {}".format(e))


# ---------- testing ----------
try:
    import sims4.commands

    @sims4.commands.Command('mp_look_test', command_type=sims4.commands.CommandType.Live)
    def mp_look_test(category="2", _connection=None):
        """Testing: put the selected Sim into another outfit (2 = athletic) like spinning into it."""
        import services
        si = services.client_manager().get_first_client().active_sim.sim_info
        ok = si.set_current_outfit((int(category), 0))
        si.resend_physical_attributes()
        network._log("look test: outfit -> ({}, 0): {}".format(category, ok))
except Exception:
    pass
