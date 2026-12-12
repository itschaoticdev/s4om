"""S4OM live births: a newborn appears on every PC without everyone reloading the save.

Before: every PC ran the mother's "have baby" itself (each made its own random baby), and the
host then saw a new Sim in the household and sent everyone a full re-sync (all reload).

Now:
  - only the game that owns the mother (her player; the host for Sims nobody plays) makes the
    baby. Every other PC skips the delivery (its pregnancy still ends) and waits.
  - the owner sends the newborn's saved Sim data ("sim_born"). Every other PC creates the SAME
    Sim (same id, name, look, traits), adds it to the household with the same family links and
    puts it in a bassinet where the owner's is (the bassinet's object id is the baby's Sim id).
  - the host marks the newborn as expected, so no re-sync. If any PC fails to make the baby it
    tells the host ("born_fail") and the host falls back to the full re-sync as before.
"""
import base64
import time

from multimod import network

SEND_AFTER = 2.0          # owner: let naming, genetics and the bassinet finish first

_pending = {}             # owner: sim id -> (mother id, partner id, when made)
_installed = False


# ---------- pure (tested) ----------
def due(pending, now, wait=SEND_AFTER):
    return sorted(sid for sid, p in pending.items() if now - p[2] >= wait)


def what_to_do(exists, has_household, has_mother):
    """Receiver: 'skip' (already here), 'make', or 'fail' (can't - fall back to a re-sync)."""
    if exists:
        return "skip"
    if not has_household or not has_mother:
        return "fail"
    return "make"


# ---------- ownership ----------
def _session():
    return bool(network._clients) if network._is_host else network._client_socket is not None


def _owns(si):
    from multimod import sim_state_sync as ss, dialog_router
    mine = ss._my_sim_info()
    return ss.owns(network._is_host, network._my_player_id, dialog_router._owners.get(int(si.id)),
                   mine is not None and int(mine.id) == int(si.id))


# ---------- hooks ----------
def install():
    """Wrap the game's baby-making (owner: remember the newborn) and the delivery (other PCs: skip)."""
    global _installed
    if _installed:
        return True
    from sims.pregnancy.pregnancy_tracker import PregnancyTracker
    from interactions.utils.pregnancy_interactions import DeliverBabySuperInteraction
    real_create = PregnancyTracker.create_sim_info
    real_deliver = DeliverBabySuperInteraction._name_and_create_babies_gen

    def create_sim_info(self, offspring_data, *a, **kw):
        si = real_create(self, offspring_data, *a, **kw)
        try:
            if si is not None and _session() and not _owns(self._sim_info):
                # a delivery path the guard didn't catch: don't call it live - the host's household
                # check then re-syncs everyone as before, so no two PCs keep different babies
                network._log("birth: {} made here for someone else's Sim - left to the re-sync".format(si.sim_id))
            elif si is not None and _session():
                partner = self.get_partner()
                _pending[int(si.sim_id)] = (int(self._sim_info.sim_id), int(partner.sim_id) if partner else 0, time.time())
                if network._is_host:
                    from multimod import resync
                    resync.expect(si.sim_id)
                network._log("birth: {} born to {} here - sending to everyone".format(si.sim_id, self._sim_info.sim_id))
        except Exception as e:
            network._log("birth: couldn't note newborn: {}".format(e))
        return si

    def _name_and_create_babies_gen(self, timeline, *a, **kw):
        try:
            si = self.sim.sim_info
            if _session() and not _owns(si):
                network._log("birth: {} gives birth on her player's PC - the baby comes from there".format(si.sim_id))
                return False
        except Exception as e:
            network._log("birth: owner check failed: {}".format(e))
        result = yield from real_deliver(self, timeline, *a, **kw)
        return result

    PregnancyTracker.create_sim_info = create_sim_info
    DeliverBabySuperInteraction._name_and_create_babies_gen = _name_and_create_babies_gen
    _installed = True
    network._log("birth: live births on")
    return True


# ---------- owner: send ----------
def _send(msg):
    if network._is_host:
        network._broadcast(msg)
    elif network._client_socket is not None:
        network._send_json(network._client_socket, msg)


def _pos_of(obj):
    try:
        p = obj.position
        return [float(p.x), float(p.y), float(p.z), int(obj.routing_surface.secondary_id)]
    except Exception:
        return None


def send_born(sid):
    mother_id, partner_id, _ = _pending.pop(sid)
    msg = born_msg(sid, mother_id, partner_id)
    if msg is None:
        return False
    _send(msg)
    network._log("birth: sent {} ({})".format(sid, msg["name"]))
    return True


def born_msg(sid, mother_id, partner_id):
    import services
    si = services.sim_info_manager().get(sid)
    if si is None:
        return None
    si.save_sim()
    proto = services.get_persistence_service().get_sim_proto_buff(sid)
    if proto is None:
        network._log("birth: no saved data for {}".format(sid))
        return None
    holder = services.object_manager().get(sid) or si.get_sim_instance()
    mother = services.sim_info_manager().get(mother_id)
    pos = _pos_of(holder) if holder is not None else None
    if pos is None and mother is not None and mother.get_sim_instance() is not None:
        pos = _pos_of(mother.get_sim_instance())
    return ({"type": "sim_born", "sim": sid, "proto": base64.b64encode(proto.SerializeToString()).decode(),
           "mother": mother_id, "partner": partner_id, "household": int(si.household_id),
           "baby": bool(si.is_baby), "pos": pos, "name": "{} {}".format(si.first_name, si.last_name),
           "by": network._my_player_id, "ts": time.time()})


# ---------- everyone else: make the same baby ----------
def _location(pos):
    import services
    import routing
    import sims4.math
    surface = routing.SurfaceIdentifier(services.current_zone_id(), int(pos[3] or 0), routing.SurfaceType.SURFACETYPE_WORLD)
    return sims4.math.Vector3(pos[0], pos[1], pos[2]), surface


def make_born(data):
    """-> (ok, text)."""
    import services
    sid = int(data.get("sim") or 0)
    mgr = services.sim_info_manager()
    hh = services.household_manager().get(int(data.get("household") or 0))
    mother = mgr.get(int(data.get("mother") or 0))
    todo = what_to_do(mgr.get(sid) is not None, hh is not None, mother is not None)
    if network._is_host:
        from multimod import resync
        resync.expect(sid)
    if todo == "skip":
        return True, "already here"
    if todo == "fail":
        return False, "no household / mother here"
    import sims.sim_info
    from sims.household_enums import HouseholdChangeOrigin
    from sims.pregnancy.pregnancy_tracker import PregnancyTracker
    msg = services.get_persistence_service().add_sim_proto_buff(sid)
    msg.MergeFromString(base64.b64decode(str(data.get("proto") or "")))
    si = sims.sim_info.SimInfo(sim_id=sid, account=hh.account)
    si.load_sim_info(msg)
    mgr.add_sim_info_if_not_in_manager(si)
    si.assign_to_household(hh)
    hh.add_sim_info(si, reason=HouseholdChangeOrigin.BIRTH)
    partner = mgr.get(int(data.get("partner") or 0))
    PregnancyTracker.initialize_sim_info(si, mother, partner)
    si.save_sim()
    hh.save_data()
    try:
        si.push_to_relgraph()
        mgr.on_sim_info_created()
    except Exception as e:
        network._log("birth: relgraph/created event: {}".format(e))
    try:
        tracker = mother.pregnancy_tracker
        if tracker is not None and tracker.is_pregnant:
            tracker.clear_pregnancy()
    except Exception as e:
        network._log("birth: mother's pregnancy not cleared: {}".format(e))
    pos = data.get("pos")
    if services.current_zone_id() != hh.home_zone_id:
        return True, "made (bassinet appears when the home lot loads)"
    if si.is_baby:
        from sims.baby.baby_utils import create_and_place_baby
        if services.object_manager().get(sid) is None:
            if pos:
                p, surface = _location(pos)
                create_and_place_baby(si, position=p, routing_surface=surface)
            else:
                create_and_place_baby(si)
    else:
        try:
            from sims.sim_spawner import SimSpawner
            if pos:
                p, _ = _location(pos)
                SimSpawner.spawn_sim(si, sim_position=p)
            else:
                SimSpawner.spawn_sim(si)
        except Exception as e:
            network._log("birth: spawn of {} failed: {}".format(sid, e))
    return True, "made"


def on_born(data, sender_pid=None):
    try:
        ok, why = make_born(data)
    except Exception as e:
        ok, why = False, repr(e)
    name = str(data.get("name") or "a new baby")[:48]
    network._log("birth: {} {} -> {}".format(data.get("sim"), name, why))
    if ok:
        if why.startswith("made"):
            network._notify("S4OM: {} was born!".format(name))
        return
    if network._is_host:
        _resync("couldn't add {} here ({})".format(name, why))
    elif network._client_socket is not None:
        network._send_json(network._client_socket, {"type": "born_fail", "sim": data.get("sim"), "why": why,
                                                    "ts": time.time()})


def _resync(why):
    from multimod import resync
    ok, msg = resync.request("has a new Sim in the household", auto=True)
    network._log("birth: falling back to a re-sync ({}): {}".format(why, msg))


def on_fail(data, sender_pid=None):
    """Host: a joiner couldn't make the baby -> full re-sync, as before live births."""
    if network._is_host:
        _resync("a joiner couldn't add {}: {}".format(data.get("sim"), data.get("why")))


def tick(now=None):
    now = now or time.time()
    if not _installed:
        try:
            install()
        except Exception as e:
            network._log("birth: hooks not installed: {}".format(e))
            return
    for sid in due(_pending, now):
        try:
            send_born(sid)
        except Exception as e:
            network._log("birth: send {} failed: {}".format(sid, e))
            _pending.pop(sid, None)
            if network._is_host:
                _resync("couldn't send {}".format(sid))
            elif network._client_socket is not None:
                network._send_json(network._client_socket, {"type": "born_fail", "sim": sid, "why": "send failed",
                                                            "ts": time.time()})
