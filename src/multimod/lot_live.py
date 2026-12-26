# -*- coding: utf-8 -*-
"""S4OM live building: the host's walls/floors/paint reach everyone in seconds, no reload.

The lot's structure lives in the game's C++ side; what the game CAN do is save a lot to My
Library and place a Library lot onto the current lot with the Sims still on it. Both are
done here without clicks (engine.py):
  host, leaving build mode after changing the structure (resync.py decides):
    save_lot -> the new Library files (Tray) -> "lot_live" message with the files, the
    household's funds and where every object is
  joiner:
    files into its Tray -> F2 (build mode) -> place the lot -> confirm -> leave build mode
    -> funds as on the host -> buy_sync learns the new object ids (it is held while the lot
    is replaced, or it would send every cleared object to the host as deleted)
Anything failing -> the old way: a full re-sync (host) / "lot_live_failed" to the host.

2026-12-11 every player builds (S4MP parity, step 1 - whole-lot, after leaving build mode):
  joiner, leaving build mode after changing the structure:
    save_lot -> "lot_live_up" (files + funds) to the host
  host:
    places it exactly like a joiner places the host's lot (same _place), then send(): its own
    copy goes to every OTHER player as "lot_live", and the builder gets "lot_rebase" (the host's
    object ids, so buy_sync keeps matching) - the host's game stays the one truth.
  One builder at a time: if the host is in build mode when a joiner's lot arrives it waits; when
  the host leaves build mode having changed the structure too, the host's lot wins and the joiner
  is told ("lot_live_refused"); if the host only looked, the joiner's lot is placed then.
"""
import base64
import os
import re
import threading
import time

from multimod import network

MAX_BYTES = 4 * 1024 * 1024
_TRAY_NAME = re.compile(r"^0x[0-9a-fA-F]{8}!0x([0-9a-fA-F]{16})\.(blueprint|bpi|trayitem)$")
_busy = False
_placed_at = 0.0               # when we last put another player's lot onto ours
PLACED_QUIET = 15.0            # build-mode exits this soon after are ours, not the player's
_pending_up = None             # host: (data, sender pid) - a joiner's build waiting for the host to leave build mode
FALLBACK_GAP = 60.0            # a player's "couldn't place it" can force a re-sync at most this often
_last_fallback = 0.0


def placing(now=None):
    """S4OM itself is (or just was) in build mode placing a lot - that build-mode exit isn't the
    player building, so it must not be sent anywhere."""
    now = time.time() if now is None else now
    return _busy or now - _placed_at < PLACED_QUIET


def may_fallback(last, now, gap=FALLBACK_GAP):
    """Pure (tested)."""
    return now - last >= gap


def _tray_dir():
    from multimod import lot_share
    return lot_share._tray_dir()


# ---------- pure (tested) ----------
def new_lot_files(names_before, names_after):
    """Tray file names of lots that appeared -> {tray_id_hex: [names]} (only complete lots:
    a .blueprint and a .trayitem)."""
    out = {}
    for n in set(names_after) - set(names_before):
        m = _TRAY_NAME.match(n)
        if m:
            out.setdefault(m.group(1).lower(), []).append(n)
    return {k: sorted(v) for k, v in out.items()
            if any(x.endswith(".blueprint") for x in v) and any(x.endswith(".trayitem") for x in v)}


def write_order(names):
    """Pure (tested). The game watches its Tray folder and registers an item the moment its
    .trayitem appears - so that file goes LAST, after everything it refers to (verified on the box:
    written in the middle, the game refuses to place the lot)."""
    return sorted(names, key=lambda n: (n.endswith(".trayitem"), n))


def safe_name(name):
    return bool(_TRAY_NAME.match(name or ""))


def match_objects(host_objs, local_objs, max_dist=0.6):
    """host_objs [(id, def, x, y, z)], local_objs [(id, def, x, y, z)] -> {host_id: local_id}:
    same object type, nearest spot, each local object used once."""
    used, out = set(), {}
    for hid, hdef, hx, hy, hz in host_objs:
        best, bd = None, max_dist
        for lid, ldef, lx, ly, lz in local_objs:
            if ldef != hdef or lid in used:
                continue
            d = abs(lx - hx) + abs(ly - hy) + abs(lz - hz)
            if d <= bd:
                best, bd = lid, d
        if best is not None:
            used.add(best)
            out[int(hid)] = int(best)
    return out


# ---------- host ----------
def _objs():
    from multimod import buy_sync
    out = []
    for o in buy_sync._iter_lot_objects():
        st = buy_sync._obj_state(o)
        if st:
            out.append((int(o.id), int(st[5]), round(st[0], 2), round(st[1], 2), round(st[2], 2)))
    return out


def _send_to(pid, msg):
    """Host: one message to one player."""
    try:
        with network._clients_lock:
            ent = network._clients.get(pid)
        if ent is not None:
            network._send_json(ent[0], msg)
            return True
    except Exception as e:
        network._log("lot_live: send to {} failed: {}".format(pid, e))
    return False


def _my_name():
    try:
        return str((network._load_launcher_config() or {}).get("name") or "A player")[:16]
    except Exception:
        return "A player"


def send(exclude=None, rebase_pid=None):
    """Save the lot and send it. Host: "lot_live" to everyone (but `exclude`), "lot_rebase" to
    `rebase_pid`. Joiner: "lot_live_up" to the host. Returns False if it can't start."""
    global _busy
    from multimod import engine
    if _busy:
        return False
    tray = _tray_dir()
    try:
        before = set(os.listdir(tray))
    except OSError:
        return False
    result = {}

    def save():
        try:
            result["save"] = engine.save_lot("S4OM build")
        except Exception as e:
            result["save"] = (False, str(e))
    if not engine.on_main_thread(save):
        return False
    _busy = True

    def wait_and_send():
        global _busy
        try:
            end = time.time() + 15
            lots = {}
            while time.time() < end:
                time.sleep(0.5)
                if result.get("save") and not result["save"][0]:
                    break
                lots = new_lot_files(before, os.listdir(tray))
                if lots:
                    time.sleep(1.0)            # let the thumbnails finish writing
                    lots = new_lot_files(before, os.listdir(tray))
                    break
            if not lots:
                network._log("lot_live: no Library lot appeared ({}) - full re-sync".format(result.get("save")))
                _fallback("the lot couldn't be saved for live building")
                return
            tid, names = sorted(lots.items())[0]
            files, total = {}, 0
            for n in names:
                with open(os.path.join(tray, n), "rb") as f:
                    raw = f.read()
                total += len(raw)
                files[n] = base64.b64encode(raw).decode()
            if total > MAX_BYTES:
                network._log("lot_live: lot too big ({} B) - full re-sync".format(total))
                _fallback("the lot is too big for live building")
                return
            funds = None
            try:
                import services
                funds = int(services.active_household().funds.money)
            except Exception:
                pass
            if network._is_host:
                objs = _objs()
                network._broadcast({"type": "lot_live", "tray_id": tid, "files": files, "funds": funds,
                                    "objs": objs, "ts": time.time()}, exclude=exclude)
                if rebase_pid is not None:
                    _send_to(rebase_pid, {"type": "lot_rebase", "objs": objs, "funds": funds, "ts": time.time()})
                network._log("lot_live: sent lot {} ({} files, {} B) to everyone{}".format(
                    tid, len(files), total, "" if exclude is None else " but player {}".format(exclude)))
            else:
                network._send_json(network._client_socket, {
                    "type": "lot_live_up", "tray_id": tid, "files": files, "funds": funds,
                    "name": _my_name(), "ts": time.time()})
                network._log("lot_live: sent my build {} ({} files, {} B) to the host".format(tid, len(files), total))
                network._notify("S4OM: your build is on its way to everyone.")
            _cleanup(tray, names)
        except Exception as e:
            network._log("lot_live: send failed: {} - full re-sync".format(e))
            _fallback("live building failed")
        finally:
            _busy = False
    threading.Thread(target=wait_and_send, daemon=True).start()
    return True


def _cleanup(tray, names, delay=20.0):
    """Our sync lots shouldn't pile up in the player's Library."""
    def later():
        time.sleep(delay)
        for n in names:
            try:
                os.remove(os.path.join(tray, n))
            except OSError:
                pass
    threading.Thread(target=later, daemon=True).start()


def _retry_if_op_failed():
    try:
        from multimod import build_ops
        build_ops.lot_not_placed()
    except Exception as e:
        network._log("lot_live: retry check: {}".format(e))


def _fallback(reason):
    global _last_fallback
    if not network._is_host:            # only the host can re-sync everyone
        network._log("lot_live: my build couldn't go out live ({})".format(reason))
        _retry_if_op_failed()
        network._notify("S4OM: your build couldn't be sent automatically ({}). Ask the host to press "
                        "Re-sync in the S4OM app.".format(reason))
        return
    if not may_fallback(_last_fallback, time.time()):
        network._log("lot_live: a re-sync was just started - not another ({})".format(reason))
        return
    _last_fallback = time.time()
    try:
        from multimod import resync
        ok, msg = resync.request(reason, auto=True)
        network._log("lot_live: fallback re-sync -> {}".format(msg))
    except Exception as e:
        network._log("lot_live: fallback failed: {}".format(e))


def lot_files_ok(data):
    """Pure (tested). A lot message's id + file names are safe to write into the Tray."""
    tid = str(data.get("tray_id") or "").lower()
    files = data.get("files") or {}
    return bool(re.match(r"^[0-9a-f]{16}$", tid)) and bool(files) and all(safe_name(n) for n in files)


def _write_files(files, tray):
    for n in write_order(files):
        tmp = os.path.join(tray, n + ".tmp")
        with open(tmp, "wb") as f:
            f.write(base64.b64decode(files[n]))
        os.replace(tmp, os.path.join(tray, n))       # appears complete or not at all


def _refuse(pid, why):
    network._log("lot_live: player {}'s build not placed: {}".format(pid, why))
    _send_to(pid, {"type": "lot_live_refused", "why": why[:160]})


def _host_building():
    try:
        from multimod import engine
        return bool(engine.in_build_mode())
    except Exception:
        return False


def on_up(data, sender_pid):
    """Host: a joiner's build arrived."""
    global _busy, _pending_up
    if not network._is_host:
        return
    if not lot_files_ok(data):
        network._log("lot_live: bad build message from player {}".format(sender_pid))
        return
    name = str(data.get("name") or "A player")[:16]
    if _busy:
        _refuse(sender_pid, "another build was being placed at that moment - leave build mode again to resend it")
        return
    if _host_building():
        if _pending_up is not None and _pending_up[1] != sender_pid:
            _refuse(_pending_up[1], "{} sent a build after yours while the host was building".format(name))
        _pending_up = (data, sender_pid)
        network._notify("S4OM: {} finished building. Their build goes in when you leave build mode - "
                        "if you change walls/floors too, yours is kept instead.".format(name))
        return
    _start_up(data, sender_pid)


def _start_up(data, sender_pid):
    global _busy
    tray = _tray_dir()
    files = data.get("files") or {}
    try:
        _write_files(files, tray)
    except Exception as e:
        _refuse(sender_pid, "the host couldn't write it: {}".format(e))
        return
    _busy = True
    tid = str(data.get("tray_id")).lower()
    threading.Thread(target=_place, args=(int(tid, 16), data, tray, sorted(files)),
                     kwargs={"origin": sender_pid}, daemon=True).start()


def on_host_build_exit(host_changed_structure):
    """Host left build mode (resync.py). True -> the caller may send the host's lot as usual."""
    global _pending_up
    pend, _pending_up = _pending_up, None
    if pend is None:
        return True
    data, pid = pend
    if host_changed_structure:
        _refuse(pid, "the host was building at the same time and their lot was kept - please redo your change")
        return True
    _start_up(data, pid)
    return False


def on_rebase(data):
    """Builder: the host placed our build; learn the host's ids for our objects."""
    if network._is_host:
        return
    try:
        from multimod import buy_sync
        n = buy_sync.rebaseline(data.get("objs") or [])
        network._log("lot_live: my build is placed at the host ({} objects matched)".format(n))
        network._notify("S4OM: your build is in everyone's game.")
    except Exception as e:
        network._log("lot_live: rebase failed: {}".format(e))


def on_refused(data):
    if not network._is_host:
        why = str(data.get("why") or "")[:160]
        network._log("lot_live: host refused my build: {}".format(why))
        _retry_if_op_failed()
        network._notify("S4OM: your build didn't go out - {}.".format(why))


def on_failed(data, sender_pid=None):
    """Host: a joiner couldn't place the lot."""
    if network._is_host:
        network._log("lot_live: player {} couldn't place the lot ({})".format(sender_pid, data.get("why")))
        _fallback("a player couldn't apply the build live")


# ---------- joiner ----------
def on_lot(data):
    global _busy
    if network._is_host or _busy:
        return
    if not lot_files_ok(data):
        network._log("lot_live: bad lot message")
        return
    tid = str(data.get("tray_id")).lower()
    files = data.get("files") or {}
    tray = _tray_dir()
    try:
        _write_files(files, tray)
    except Exception as e:
        _report_fail("couldn't write the lot: {}".format(e))
        return
    _busy = True
    threading.Thread(target=_place, args=(int(tid, 16), data, tray, sorted(files)), daemon=True).start()


def _report_fail(why):
    network._log("lot_live: " + why)
    try:
        network._send_json(network._client_socket, {"type": "lot_live_failed", "why": why[:120]})
    except Exception:
        pass


def _main_call(fn, timeout=15.0):
    """Run fn() on the game's main thread and wait for its (ok, message)."""
    from multimod import engine
    box = {}
    done = threading.Event()

    def job():
        try:
            box["r"] = fn()
        except Exception as e:
            box["r"] = (False, str(e))
        done.set()
    if not engine.on_main_thread(job):
        return False, "couldn't reach the game window"
    done.wait(timeout)
    return box.get("r", (False, "timed out"))


def swap_targets(host_names, own_names):
    """Pure (tested). {host file: our file} for the files that carry a lot's content (blueprint +
    bpi thumbnails) - matched by the part before the id ('0x00000003!') and the extension. The
    .trayitem stays ours: it is what the game has registered."""
    def key(n):
        return (n.split("!")[0], n.rsplit(".", 1)[-1]) if "!" in n else None
    mine = {key(n): n for n in own_names if key(n)}
    out = {}
    for n in host_names:
        k = key(n)
        if k and k[1] in ("blueprint", "bpi") and k in mine:
            out[n] = mine[k]
    return out


def _swap_in(files, tray):
    """The game refused the host's lot as unknown. Make the game register an item of its own (save
    the current lot - works at once), then put the host's lot CONTENT into that item's files.
    Returns (tray id as int, [file names]) or None."""
    from multimod import engine
    before = set(os.listdir(tray))
    res = _main_call(lambda: engine.save_lot("S4OM live"))
    network._log("lot_live: swap - own item saved -> {}".format(res))
    mine = {}
    end = time.time() + 12
    while time.time() < end and not mine:
        time.sleep(0.5)
        mine = new_lot_files(before, os.listdir(tray))
    if not mine:
        return None
    time.sleep(1.0)
    tid, own = sorted(new_lot_files(before, os.listdir(tray)).items())[0]
    pairs = swap_targets(list(files), own)
    for host_name, own_name in pairs.items():
        tmp = os.path.join(tray, own_name + ".tmp")
        with open(tmp, "wb") as f:
            f.write(base64.b64decode(files[host_name]))
        os.replace(tmp, os.path.join(tray, own_name))
    network._log("lot_live: swap - {} files of the host's lot put into our item {}".format(len(pairs), tid))
    return int(tid, 16), own


def _place(tray_id, data, tray, names, origin=None):
    """Put a lot from another player onto ours. origin=None: joiner placing the host's lot;
    origin=pid: host placing that joiner's build (then passes it on, see module doc)."""
    global _busy, _placed_at
    from multimod import engine, buy_sync
    t0 = time.time()
    passed_on = False
    if origin is not None:
        def _report_fail(why):                              # noqa: F811 - host: tell the builder
            network._notify("S4OM: a player's build couldn't be placed here ({}).".format(why))
            _refuse(origin, "the host's game couldn't place it ({})".format(why))
    else:
        _report_fail = globals()["_report_fail"]
    try:
        buy_sync.hold(True)
        time.sleep(2.0)                       # the game notices the new Library item
        engine._install_event_logs()
        engine._events.clear()
        if not engine.in_build_mode():
            engine.post_key()
            while not engine.in_build_mode() and time.time() - t0 < 12:
                time.sleep(0.25)
        if not engine.in_build_mode():
            _report_fail("build mode didn't open (game minimized?)")
            return
        time.sleep(2.5)                       # build mode's own setup finishes after the flag
        res = _main_call(lambda: engine.apply_lot(tray_id))
        network._log("lot_live: apply -> {}".format(res))
        if not res[0]:                        # the game doesn't know this lot - register one of ours
            swapped = _swap_in(data.get("files") or {}, tray)
            if swapped:
                names = list(names) + swapped[1]
                res = _main_call(lambda: engine.apply_lot(swapped[0]))
                network._log("lot_live: apply (swapped item) -> {}".format(res))
        if not res[0]:
            try:
                import build_buy
                import services
                build_buy.build_buy_force_exit(services.current_zone_id())
            except Exception:
                pass
            _report_fail("the game refused the lot")
            return
        time.sleep(2.0)
        network._log("lot_live: confirm -> {}".format(_main_call(lambda: engine.confirm_lot())))
        t1 = time.time()
        while "apply_blueprint_lot_end" not in engine._events and time.time() - t1 < 20:
            time.sleep(0.25)
        placed = "apply_blueprint_lot_end" in engine._events
        time.sleep(0.5)
        try:
            import build_buy
            import services
            build_buy.build_buy_force_exit(services.current_zone_id())
        except Exception as e:
            network._log("lot_live: leaving build mode failed: {}".format(e))
        if not placed:
            _report_fail("the game didn't place the lot")
            return
        time.sleep(1.5)
        if data.get("funds") is not None:
            try:
                from multimod import money_sync
                money_sync.process_message({"type": "money_sync", "funds": data["funds"]})
            except Exception as e:
                network._log("lot_live: funds failed: {}".format(e))
        if origin is not None:
            buy_sync.rebaseline([])                 # the host's ids are the reference: take the lot as it is
            name = str(data.get("name") or "A player")[:16]
            network._log("lot_live: placed player {}'s build in {:.1f}s - passing it on".format(origin, time.time() - t0))
            network._notify("S4OM: {}'s build is here.".format(name))
            buy_sync.hold(False)
            _busy = False
            passed_on = send(exclude=origin, rebase_pid=origin)     # sets _busy again while it saves
            if not passed_on:
                _refuse(origin, "the host couldn't pass it on")
            return
        mapped = buy_sync.rebaseline(data.get("objs") or [])
        network._log("lot_live: placed the host's lot in {:.1f}s ({} objects matched)".format(
            time.time() - t0, mapped))
        network._notify("The host's build is here.")
    except Exception as e:
        _report_fail("placing failed: {}".format(e))
    finally:
        _placed_at = time.time()
        if not passed_on:
            buy_sync.hold(False)
            _busy = False
        _cleanup(tray, names, delay=5.0)


try:
    import sims4.commands

    @sims4.commands.Command('mp_lot_live', command_type=sims4.commands.CommandType.Live)
    def mp_lot_live(_connection=None):
        """Testing (host): send the current lot to everyone like after building."""
        network._log("lot_live test: send -> {}".format(send()))
except Exception:
    pass
