# -*- coding: utf-8 -*-
"""S4OM clubs (Get Together) - S4MP parity 12-11: create / edit / delete a club, members, leader,
rules, hangout, and gatherings starting/ending, the same on every PC.

The host's game decides, like world_sync.py. Clubs are sent in the game's own save format
(GameplaySaveData_pb2.Club via club.save), so a club made on the host is created on the joiners
with the SAME club id (clubs/club_service.py create_club(club_data=...) keeps club_data.club_id).
  host:   every few seconds snapshots each club; changed/new ones go out as "club_state", deleted
          ids too, and the clubs gathering on its lot. A full set every minute heals anything missed.
  joiner: mirrors that - create / update_club_from_data / remove (from_stop=True: the game would
          otherwise make random new clubs to keep a minimum, which the host doesn't have). Its own
          player's edits (club UI) are sent up as "club_up" and come back from the host.
          Gatherings on the same lot as the host are started/ended to match; one this player
          starts goes to the host first.
Launcher config "world_sync": false turns it off (same switch as world_sync).
"""
import hashlib
import time

from multimod import network

SEND_EVERY = 5.0
FULL_EVERY = 60.0
# what update_club_from_data applies - the snapshot compares only these (club bucks etc. churn)
KEEP_FIELDS = ("club_id", "name", "description", "invite_only", "associated_color", "icon", "hangout_setting",
               "venue_type", "hangout_zone_id", "membership_criteria", "club_rules", "members", "leader")

_seen = {}                 # club id -> digest of our last look (host: sent; joiner: ours or applied)
_last = 0.0
_last_full = 0.0
_mirroring = False
_installed = False
_host_zone = 0             # joiner: the lot the host's last club_state came from


# ---------- pure (tested) ----------
def plan_clubs(host, local, full):
    """host / local: {club_id: digest}. -> (create ids, update ids, delete ids) for a joiner.
    Deletes only from a full set (a partial one just doesn't mention unchanged clubs)."""
    create = sorted(c for c in host if c not in local)
    update = sorted(c for c in host if c in local and local[c] != host[c])
    delete = sorted(c for c in local if c not in host) if full else []
    return create, update, delete


def plan_gatherings(host, local):
    """Club ids gathering on the host's lot vs here -> (start, end)."""
    return sorted(set(host) - set(local)), sorted(set(local) - set(host))


def should_send_end(is_host, mirroring, live, my_zone, host_zone, closing):
    """A joiner's gathering ended: tell the host only if it was the host's gathering (same lot) and the
    player ended it - not because they are leaving the lot / loading (closing) or because we mirrored it."""
    return (not is_host) and (not mirroring) and live and bool(my_zone) and my_zone == host_zone and not closing


def changed(prev, cur):
    """{id: digest} -> (ids new or changed, ids gone)."""
    return sorted(c for c, d in cur.items() if prev.get(c) != d), sorted(c for c in prev if c not in cur)


# ---------- the game ----------
def enabled():
    try:
        from multimod import world_sync
        return world_sync.enabled()
    except Exception:
        return True


def in_session():
    return (network._is_host and bool(network._clients)) or network._client_socket is not None


def _svc():
    try:
        import services
        return services.get_club_service()
    except Exception:
        return None


def _proto():
    from protocolbuffers import GameplaySaveData_pb2
    return GameplaySaveData_pb2.Club()


def _save(club):
    p = _proto()
    club.save(p)
    return p


def _digest(p):
    q = _proto()
    for fd, val in p.ListFields():
        if fd.name in KEEP_FIELDS:
            if fd.label == fd.LABEL_REPEATED:
                getattr(q, fd.name).extend(val) if fd.type != fd.TYPE_MESSAGE else [
                    getattr(q, fd.name).add().CopyFrom(v) for v in val]
            elif fd.type == fd.TYPE_MESSAGE:
                getattr(q, fd.name).CopyFrom(val)
            else:
                setattr(q, fd.name, val)
    return hashlib.md5(q.SerializeToString()).hexdigest()


def snapshot():
    """{club_id: (digest, serialized club)}"""
    svc = _svc()
    out = {}
    if svc is None:
        return out
    for club in list(svc.clubs):
        try:
            p = _save(club)
            out[int(club.club_id)] = (_digest(p), p.SerializeToString())
        except Exception as e:
            network._log("club_sync: couldn't read club {}: {}".format(getattr(club, "club_id", "?"), e))
    return out


def gathering_ids():
    svc = _svc()
    if svc is None:
        return []
    try:
        return sorted(int(c.club_id) for c in svc.clubs_to_gatherings_map)
    except Exception:
        return []


def _zone():
    try:
        import services
        return int(services.current_zone_id() or 0)
    except Exception:
        return 0


def _zone_closing():
    try:
        import services
        z = services.current_zone()
        return z is None or bool(getattr(z, "is_zone_shutting_down", False)) or not z.is_zone_running
    except Exception:
        return True


def _send(msg):
    try:
        if network._is_host:
            network._broadcast(msg)
        elif network._client_socket is not None:
            network._send_json(network._client_socket, msg)
    except Exception as e:
        network._log("club_sync: send failed: {}".format(e))


def tick(now=None):
    global _last, _last_full, _seen
    now = now or time.time()
    if now - _last < SEND_EVERY:
        return
    _last = now
    if not in_session() or not enabled() or _svc() is None:
        _seen = {}
        return
    install()
    snap = snapshot()
    cur = {c: d for c, (d, _b) in snap.items()}
    if not _seen:                                  # first look: everyone loaded the same save
        _seen = cur
        _last_full = now
        return
    ids, gone = changed(_seen, cur)
    _seen = cur
    if network._is_host:
        full = now - _last_full >= FULL_EVERY
        if full:
            _last_full = now
            ids = sorted(cur)
        if ids or gone or full:
            _send({"type": "club_state", "set": [snap[c][1] for c in ids], "del": gone if not full else [],
                   "full": full, "ids": sorted(cur) if full else None, "gather": gathering_ids(), "zone": _zone()})
            if ids or gone:
                network._log("club_sync: sent {} club(s), {} removed".format(len(ids) if not full else 0, len(gone)))
    elif ids or gone:
        _send({"type": "club_up", "set": [snap[c][1] for c in ids], "del": gone})
        network._log("club_sync: my club changes ({} changed, {} removed) -> host".format(len(ids), len(gone)))


def plan_members(want, have, want_leader, have_leader):
    """Member sim ids the host has vs here -> (add, remove, new leader id or None)."""
    add = [m for m in want if m not in have]
    remove = [m for m in have if m not in want]
    lead = want_leader if want_leader and want_leader != have_leader else None
    return add, remove, lead


def _members(club, p, svc):
    """update_club_from_data skips members + leader: do those by hand."""
    import services
    mgr = services.sim_info_manager()
    have = [int(m.sim_id) for m in club.members]
    have_lead = int(club.leader.sim_id) if club.leader is not None else 0
    add, remove, lead = plan_members([int(m) for m in p.members], have, int(p.leader), have_lead)
    for sid in remove:
        info = mgr.get(sid)
        if info is not None:
            club.remove_member(info, distribute=False, can_reassign_leader=False)
    for sid in add:
        info = mgr.get(sid)
        if info is not None and info not in club.members:
            club.add_member(info, distribute=False)
    if lead:
        info = mgr.get(lead)
        if info is not None and info in club.members:
            club.reassign_leader(new_leader=info, distribute=False)
    svc.distribute_club_update((club,))


def _apply_sets(blobs, svc):
    import services
    mgr = services.sim_info_manager()
    done = 0
    for blob in blobs or ():
        p = _proto()
        p.ParseFromString(blob)
        club = svc.get_club_by_id(p.club_id)
        if club is None:
            keep = [m for m in p.members if mgr.get(m) is not None]     # a Sim this PC doesn't have = None member
            del p.members[:]
            p.members.extend(keep)
            if p.leader not in keep:
                p.leader = keep[0] if keep else 0
            if keep and svc.create_club(club_data=p, from_load=False) is not None:
                done += 1
        elif _digest(_save(club)) != _digest(p):
            svc.update_club_from_data(p)
            _members(club, p, svc)
            done += 1
    return done


def _apply_dels(ids, svc):
    done = 0
    for cid in ids or ():
        club = svc.get_club_by_id(int(cid))
        if club is not None:
            gathering = svc.clubs_to_gatherings_map.get(club)
            if gathering is not None:
                gathering._self_destruct()
            svc.remove_club(club, from_stop=True)          # no random replacement clubs
            done += 1
    return done


def _mirror(fn):
    global _mirroring, _seen
    _mirroring = True
    try:
        return fn()
    finally:
        _mirroring = False
        _seen = {c: d for c, (d, _b) in snapshot().items()}    # what we applied isn't ours to send


def on_state(data):
    """Joiner: the host's clubs."""
    global _host_zone
    if network._is_host or not enabled():
        return
    svc = _svc()
    if svc is None:
        return
    _host_zone = int(data.get("zone") or 0)

    def run():
        made = _apply_sets(data.get("set"), svc)
        gone = _apply_dels(data.get("del"), svc)
        if data.get("full") and data.get("ids") is not None:
            host = set(int(i) for i in data["ids"])
            gone += _apply_dels([int(c.club_id) for c in list(svc.clubs) if int(c.club_id) not in host], svc)
        started = ended = 0
        if data.get("zone") and int(data["zone"]) == _zone():
            start, end = plan_gatherings(data.get("gather") or [], gathering_ids())
            for cid in start:
                club = svc.get_club_by_id(cid)
                if club is not None:
                    svc.start_gathering(club, zone_id=_zone(), ignore_zone_validity=True)
                    started += 1
            for cid in end:
                club = svc.get_club_by_id(cid)
                g = svc.clubs_to_gatherings_map.get(club) if club is not None else None
                if g is not None:
                    g._self_destruct()
                    ended += 1
        if made or gone or started or ended:
            network._log("club_sync: host's clubs applied ({} set, {} removed, gatherings +{} -{})".format(
                made, gone, started, ended))
    try:
        _mirror(run)
    except Exception as e:
        network._log("club_sync apply error: {}".format(e))


def on_up(data, sender_pid=None):
    """Host: a joiner's player changed clubs / wants a gathering."""
    if not network._is_host or not enabled():
        return
    svc = _svc()
    if svc is None:
        return
    try:
        _apply_sets(data.get("set"), svc)
        _apply_dels(data.get("del"), svc)
        end = data.get("end")
        if end:
            club = svc.get_club_by_id(int(end))
            g = svc.clubs_to_gatherings_map.get(club) if club is not None else None
            if g is not None:
                g._self_destruct()
        cid = data.get("gather")
        if cid:
            club = svc.get_club_by_id(int(cid))
            if club is not None and svc.clubs_to_gatherings_map.get(club) is None:
                svc.start_gathering(club, zone_id=_zone(), ignore_zone_validity=True)
        network._log("club_sync: player {}'s club change applied".format(sender_pid))
    except Exception as e:
        network._log("club_sync: player change failed: {}".format(e))
    # the host's own next tick sees the change and sends it to everyone (the joiner included)


def install():
    """A joiner's player starting a gathering asks the host (the host's lot decides)."""
    global _installed
    if _installed:
        return True
    try:
        from clubs.club_service import ClubService
    except Exception:
        return False
    if getattr(ClubService, "_s4om_club_patched", False):
        _installed = True
        return True
    ClubService._s4om_club_patched = True
    orig = ClubService.start_gathering

    def start_gathering(self, club, *args, **kwargs):
        try:
            if not network._is_host and not _mirroring and in_session() and enabled() and club is not None:
                _send({"type": "club_up", "gather": int(club.club_id)})
        except Exception as e:
            network._log("club_sync: gathering request failed: {}".format(e))
        return orig(self, club, *args, **kwargs)
    ClubService.start_gathering = start_gathering

    orig_end = ClubService.on_gathering_ended

    def on_gathering_ended(self, gathering, *args, **kwargs):
        try:
            club = getattr(gathering, "associated_club", None)
            if club is not None and should_send_end(network._is_host, _mirroring, in_session() and enabled(),
                                                    _zone(), _host_zone, _zone_closing()):
                _send({"type": "club_up", "end": int(club.club_id)})
        except Exception as e:
            network._log("club_sync: gathering end not sent: {}".format(e))
        return orig_end(self, gathering, *args, **kwargs)
    ClubService.on_gathering_ended = on_gathering_ended
    _installed = True
    return True
