# -*- coding: utf-8 -*-
"""S4OM wall-by-wall building (12-11, S4MP parity): each build-mode edit reaches the other players
as it happens - the game's own build op, run on their lot the way the game's redo runs it.

What the game does (Simulation_x64.dll = the zone server inside the game; found 12-11):
  every build op - a wall drawn, a floor tile, paint, undo, redo - ends in one function, the zone's
  op executor. After running an op it serializes it and sends it to the game's client half as
  message 0x2C2 = (u64 reason, the op's bytes); the client half redraws from it. Undo/redo run the
  ops kept on the undo stack through the same executor.
Here:
  capture: the zone's send() (a virtual call) gets a few bytes of machine code that copy every
           0x2C2 into a ring buffer - no Python on the game's threads. The 500 ms network tick
           reads the ring and, while this player is in build mode, sends each op as "build_op".
  apply:   the others read the op with the game's own reader, mark it ready and run it through
           the executor - what redo does. Their client half gets its 0x2C2 and redraws. That
           echo is not sent back.
  safety:  an op that couldn't be sent (bigger than a ring slot, ring overrun) or that a player
           couldn't run makes the whole-lot path (lot_live.py) run as before.
Addresses: matched by byte patterns in the loaded DLL (the 1.130.84 address is tried first, then a
scan), so after a game patch this either finds them again or switches itself off - it never calls
an address it hasn't matched. Dev kit used to find all this: build_dev.py.
"""
import re
import struct
import time

try:
    from multimod import network
except Exception:          # tests
    network = None

SENT_MSG = 0x2C2           # zone -> client "op ran": u64 reason + the op's serialized bytes
SEND_SLOT = 0x10           # that send(this, key, msg_id, data, len) is vtable+0x10 of the zone global's object
OP_READY = 0x70            # build op vtable: mark ready (state 2, children too) - the executor wants it
APPLY_REASON = 3           # what redo passes the executor
CAP_N = 64                 # ring slots (power of two)
CAP_STRIDE = 0x10000       # bytes per slot: 0x20 header + op
CAP_MAX = CAP_STRIDE - 0x20
SIM_PREFERRED = 0x0F000000
SIM_SPAN = 0x1100000       # the DLL's size, roughly - "is this pointer inside it"

# name -> (address at the preferred base in 1.130.84, byte pattern; ".." = any byte)
SIM_FUNCS = {
    "stream_ctor": (0x0FAF2DA0, "48894c2408534883ec4048c7442430feffffff488bd9488d05........"),
    "stream_free": (0x0FAF3170, "40534883ec208b4118488bd983f8017e0bffc88941184883c420"),
    "reader_ctor": (0x0F895CE0, "40534883ec2048c70100000000488bd94489411066c741140100"),
    "op_read": (0x0F9C9F60, "48895c2410488974241848897c242041564883ec40448b4110"),
    "op_exec": (0x0F8D1820, "4055565741564157488d6c24804881ec8001000048c7442458feffffff"),
}

_st = globals().get("_st") if "base" in (globals().get("_st") or {}) else {
    "addr": None, "why": "not looked up", "base": 0,
    "sent": False, "read": 0,
    "building": False, "dirty": False, "streamed": 0, "peer_fail": False, "last_stream": 0.0,
    "applied": 0, "failed": 0, "seq": 0, "last_fallback": 0.0, "last_applied": 0.0,
    "covered": 0, "held": False, "types": {},
}
for _k, _v in (("covered", 0), ("held", False), ("types", {})):    # hot reload over an older _st
    _st.setdefault(_k, _v)
FALLBACK_GAP = 60.0
PEER_FAIL_WINDOW = 120.0   # a player's "couldn't run your op" counts this long after we last sent one


# ---------- pure (tested) ----------
def pattern_regex(pat):
    """'48 8b ..' style hex (no spaces, '..' = any byte) -> compiled bytes regex."""
    parts = [pat[i:i + 2] for i in range(0, len(pat), 2)]
    return re.compile(b"".join(b"." if p == ".." else re.escape(bytes([int(p, 16)])) for p in parts), re.S)


def pattern_len(pat):
    return len(pat) // 2


def rip_target(code, at, insn_va, disp_off, insn_len):
    """Address a rip-relative instruction at code[at:] (at virtual address insn_va) points to."""
    return insn_va + insn_len + struct.unpack_from("<i", code, at + disp_off)[0]


def find_zone_global(code, va):
    """In the executor's code: the 'mov rcx, [rip+x]' right before 'mov r8d, 0x2C2' = the zone
    global whose object's send() carries the op. -> address or None."""
    m = code.find(b"\x41\xb8" + struct.pack("<I", SENT_MSG))
    if m < 0:
        return None
    at = code.rfind(b"\x48\x8b\x0d", max(0, m - 0x40), m)
    return rip_target(code, at, va + at, 3, 7) if at >= 0 else None


def call_targets(code, va, lo=0x40, hi=0x80):
    """Targets of the 'call rel32' (E8) in code[lo:hi]: one of the executor's first calls is the
    getter 'mov rax, [rip+x]; ret' of the build manager it then uses unchecked."""
    out, m = [], code.find(b"\xe8", lo, hi)
    while m >= 0:
        out.append(va + m + 5 + struct.unpack_from("<i", code, m + 1)[0])
        m = code.find(b"\xe8", m + 1, hi)
    return out


def find_stream_vt(code, va):
    """The read stream's constructor sets two vtables; the second (lea rax,[rip+x]) is the one
    the zone puts back before freeing it."""
    first = code.find(b"\x48\x8d\x05")
    second = code.find(b"\x48\x8d\x05", first + 1) if first >= 0 else -1
    return rip_target(code, second, va + second, 3, 7) if second >= 0 else None


def sent_stub(counter, buf, orig):
    """x64 bytes for send(this, key, msg_id, data, len): when msg_id is SENT_MSG copy up to
    CAP_MAX bytes of data into ring slot (counter++ % CAP_N): [len kept, len sent, key, 0, bytes].
    Then jmp orig. len is the 5th argument ([rsp+0x28] at entry). Uses rax/r10/r11 + saved regs."""
    b = bytearray()
    b += b"\x41\x81\xF8" + struct.pack("<I", SENT_MSG)       # cmp r8d, SENT_MSG
    body = bytearray()
    body += b"\x56\x57\x51"                                  # push rsi; push rdi; push rcx  (rsp -= 0x18)
    body += b"\x49\xBB" + struct.pack("<Q", counter)         # mov r11, counter
    body += b"\x41\xBA\x01\x00\x00\x00"                      # mov r10d, 1
    body += b"\xF0\x4D\x0F\xC1\x13"                          # lock xadd [r11], r10
    body += b"\x49\x81\xE2" + struct.pack("<I", CAP_N - 1)   # and r10, CAP_N-1
    body += b"\x49\xC1\xE2\x10"                              # shl r10, 16      (CAP_STRIDE)
    body += b"\x49\xBB" + struct.pack("<Q", buf)             # mov r11, buf
    body += b"\x4D\x01\xDA"                                  # add r10, r11
    body += b"\x4C\x89\xCE"                                  # mov rsi, r9          data
    body += b"\x48\x8B\x4C\x24\x40"                          # mov rcx, [rsp+0x40]  len (0x28 + 0x18)
    body += b"\x49\x89\x52\x08"                              # mov [r10+8], rdx     key
    body += b"\x41\x89\x4A\x04"                              # mov [r10+4], ecx     len sent
    body += b"\x48\x81\xF9" + struct.pack("<I", CAP_MAX)     # cmp rcx, CAP_MAX
    body += b"\x76\x05"                                      # jbe +5
    body += b"\xB9" + struct.pack("<I", CAP_MAX)             # mov ecx, CAP_MAX
    body += b"\x41\x89\x0A"                                  # mov [r10], ecx       len kept
    body += b"\x49\x8D\x7A\x20"                              # lea rdi, [r10+0x20]
    body += b"\x48\x85\xF6"                                  # test rsi, rsi
    body += b"\x74\x02"                                      # jz +2
    body += b"\xF3\xA4"                                      # rep movsb
    body += b"\x59\x5F\x5E"                                  # pop rcx; pop rdi; pop rsi
    b += b"\x0F\x85" + struct.pack("<i", len(body))          # jne past body
    b += body
    b += b"\x48\xB8" + struct.pack("<Q", orig)               # mov rax, orig
    b += b"\xFF\xE0"                                         # jmp rax
    return bytes(b)


def parse_slot(raw):
    """One ring slot -> (complete, key, bytes)."""
    kept, sent = struct.unpack_from("<II", raw, 0)
    key = struct.unpack_from("<Q", raw, 8)[0]
    return kept == sent, key, bytes(raw[0x20:0x20 + min(kept, CAP_MAX)])


def ring_range(read, total, n=CAP_N):
    """Ring indexes to read and whether some were overwritten before we got to them."""
    start = max(read, total - n)
    return range(start, total), start > read


# ---------- the game ----------
def _ct():
    from multimod import native
    ctypes, _how = native.load_ctypes()
    return ctypes


def sim_base():
    ctypes = _ct()
    k32 = ctypes.windll.kernel32
    k32.GetModuleHandleW.restype = ctypes.c_void_p
    return k32.GetModuleHandleW("Simulation_x64.dll") or 0


def _text(base):
    """(start, size) of the loaded DLL's .text section."""
    ctypes = _ct()
    pe = base + struct.unpack("<I", ctypes.string_at(base + 0x3C, 4))[0]
    nsec, optsz = struct.unpack("<H", ctypes.string_at(pe + 6, 2))[0], struct.unpack("<H", ctypes.string_at(pe + 20, 2))[0]
    sec = pe + 24 + optsz
    for i in range(nsec):
        h = ctypes.string_at(sec + 40 * i, 40)
        if h[:5] == b".text":
            vsize, rva = struct.unpack_from("<II", h, 8)
            return base + rva, vsize
    return None, 0


def resolve():
    """All addresses this needs, matched in the loaded DLL. -> (dict, why); cached per DLL base."""
    base = sim_base()
    if not base:
        return None, "Simulation_x64.dll not loaded"
    if _st["base"] == base and (_st["addr"] or _st["why"] != "not looked up"):
        return _st["addr"], _st["why"]
    ctypes = _ct()
    found, text = {}, None
    for name, (va, pat) in SIM_FUNCS.items():
        rx, n = pattern_regex(pat), pattern_len(pat)
        a = va - SIM_PREFERRED + base
        try:
            ok = rx.match(ctypes.string_at(a, n)) is not None
        except Exception:
            ok = False
        if not ok:
            if text is None:
                start, size = _text(base)
                text = (start, ctypes.string_at(start, size)) if start else (0, b"")
            hits = [m.start() for m in rx.finditer(text[1])]
            if len(hits) != 1:
                _st.update(base=base, addr=None, why="{} not found ({} matches) - game updated?".format(name, len(hits)))
                return None, _st["why"]
            a = text[0] + hits[0]
        found[name] = a
    ex = ctypes.string_at(found["op_exec"], 0x400)
    g = find_zone_global(ex, found["op_exec"])
    svt = find_stream_vt(ctypes.string_at(found["stream_ctor"], 0x40), found["stream_ctor"])
    mgr = None
    for t in call_targets(ex, found["op_exec"]):
        if base <= t < base + SIM_SPAN and ctypes.string_at(t, 3) == b"\x48\x8b\x05" \
                and ctypes.string_at(t + 7, 1) == b"\xc3":
            mgr = rip_target(ctypes.string_at(t, 7), 0, t, 3, 7)
            break
    for nm, v in (("zone_global", g), ("build_mgr", mgr), ("stream_vt", svt)):
        if not v or not base <= v < base + SIM_SPAN:
            _st.update(base=base, addr=None, why="{} not found - game updated?".format(nm))
            return None, _st["why"]
    found.update(zone_global=g, build_mgr=mgr, stream_vt=svt)
    _st.update(base=base, addr=found, why="ok")
    return found, "ok"


def _vp(addr):
    return _ct().c_void_p.from_address(addr).value or 0


def sent_on():
    """Hook the zone global's send() by giving its object a copied vtable (nothing in the DLL is
    written). Re-done when the object changes (another world)."""
    a, why = resolve()
    if not a:
        return False, why
    ctypes = _ct()
    obj = _vp(a["zone_global"])
    if not obj:
        return False, "no zone yet"
    if _st["sent"] and _st.get("obj") == obj and _vp(obj) == _st.get("newvt"):
        return True, "on"
    vt = _vp(obj)
    base = _st["base"]
    if not base <= vt < base + SIM_SPAN:
        return False, "zone object not recognised"
    n = 0
    while n < 64 and base <= _vp(vt + 8 * n) < base + SIM_SPAN:
        n += 1
    if n <= SEND_SLOT // 8:
        return False, "zone send not found"
    mem = _st.get("mem")
    if not mem:
        k32 = ctypes.windll.kernel32
        k32.VirtualAlloc.restype = ctypes.c_void_p
        k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32]
        mem = k32.VirtualAlloc(None, 0x2000 + CAP_N * CAP_STRIDE, 0x3000, 0x40)
        if not mem:
            return False, "VirtualAlloc failed"
        ctypes.memset(mem, 0, 0x2000)
        _st["mem"] = mem                      # kept for good: a call may be inside a stub
    counter, buf = mem, mem + 0x2000
    newvt = mem + 0x100 + (0x800 if _st.get("newvt") == mem + 0x108 else 0)   # never rewrite a live table
    for i in range(-1, n):
        ctypes.c_void_p.from_address(newvt + 8 + 8 * i).value = _vp(vt + 8 * i)
    code = newvt + 0x400
    stub = sent_stub(counter, buf, _vp(vt + SEND_SLOT))
    ctypes.memmove(code, stub, len(stub))
    ctypes.c_void_p.from_address(newvt + 8 + SEND_SLOT).value = code
    ctypes.c_void_p.from_address(obj).value = newvt + 8
    _st.update(sent=True, obj=obj, vt=vt, newvt=newvt + 8, counter=counter, buf=buf,
               read=ctypes.c_uint64.from_address(counter).value)
    _log("build_ops: capture on ({} methods)".format(n))
    return True, "on"


def sent_off():
    if _st["sent"] and _vp(_st["obj"]) == _st["newvt"]:
        _ct().c_void_p.from_address(_st["obj"]).value = _st["vt"]
    _st["sent"] = False
    return True, "off"


def read_ring():
    """New ops since the last read: ([(complete, key, bytes)], overrun)."""
    if not _st["sent"]:
        return [], False
    ctypes = _ct()
    total = ctypes.c_uint64.from_address(_st["counter"]).value
    idx, overrun = ring_range(_st["read"], total)
    out = []
    for k in idx:
        slot = _st["buf"] + (k % CAP_N) * CAP_STRIDE
        kept = struct.unpack("<I", ctypes.string_at(slot, 4))[0]
        out.append(parse_slot(ctypes.string_at(slot, 0x20 + min(kept, CAP_MAX))))
    _st["read"] = total
    return out, overrun


def exec_op(body, reason=APPLY_REASON):
    """Run one op (its serialized bytes) on this lot the way redo does. -> (ok, message).
    Main thread only. PYFUNCTYPE: the executor calls back into the game's Python, so the GIL
    must stay held (CFUNCTYPE releases it - that crashed python37.dll on the box)."""
    a, why = resolve()
    if not a:
        return False, why
    if len(body) < 4:
        return False, "too short"
    mgr = _vp(a["build_mgr"])
    if not mgr or not _vp(mgr + 0x38):
        return False, "build manager not up"
    ctypes = _ct()
    F = ctypes.PYFUNCTYPE
    vp, u8, u32, u64 = ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint32, ctypes.c_uint64
    data = ctypes.create_string_buffer(bytes(body), len(body))
    stream = ctypes.create_string_buffer(0x80)
    reader = ctypes.create_string_buffer(0x40)
    F(vp, vp, vp, u32, u8, u8, u64, u64)(a["stream_ctor"])(
        ctypes.addressof(stream), ctypes.addressof(data), len(body), 1, 0, 0, 0)
    F(vp, vp, vp, u32, vp)(a["reader_ctor"])(ctypes.addressof(reader), ctypes.addressof(stream), 1, None)
    op = ctypes.c_void_p(0)
    ran = None
    try:
        got = F(u8, vp, vp)(a["op_read"])(ctypes.addressof(reader), ctypes.addressof(op))
        if got and op.value:
            scratch = ctypes.create_string_buffer(0x40)
            F(u8, vp, vp)(_vp(_vp(op.value) + OP_READY))(op.value, ctypes.addressof(scratch))
            ran = F(u8, vp, u64, u8)(a["op_exec"])(op.value, reason, 0)
    finally:
        if op.value:                                   # drop our reference (the reader's)
            rc = ctypes.c_int32.from_address(op.value + 8)
            rc.value -= 1
            if rc.value == 0:
                rc.value = 1
                F(None, vp, u32)(_vp(_vp(op.value)))(op.value, 1)
        s = ctypes.addressof(stream)                   # the stream's own cleanup, as the zone does it
        ctypes.c_void_p.from_address(s).value = a["stream_vt"]
        if _vp(s + 0x18):
            F(None, vp)(a["stream_free"])(_vp(s + 0x18))
    if not op.value:
        return False, "op not read (type {:x}, {} B)".format(struct.unpack_from("<I", body, 0)[0], len(body))
    return bool(ran), "ran" if ran else "the game refused it"


def op_type(body):
    """Pure (tested): what kind of build op this is, for the log (its first 4 bytes)."""
    if len(body or b"") < 4:
        return "?"
    return "{:08x}".format(struct.unpack_from("<I", body, 0)[0])


# ---------- live sync ----------
def _log(msg):
    if network is not None:
        network._log(msg)


def enabled():
    try:
        from multimod import resync
        return resync._cfg_on("live_ops")
    except Exception:
        return True


def _connected():
    return network is not None and ((network._is_host and bool(network._clients)) or network._client_socket is not None)


def _placing():
    try:
        from multimod import lot_live
        return lot_live.placing()
    except Exception:
        return False


def _send(msg):
    try:
        if network._is_host:
            network._broadcast(msg)
        elif network._client_socket is not None:
            network._send_json(network._client_socket, msg)
    except Exception as e:
        _log("build_ops: send failed: {}".format(e))


def _drain(stream):
    """Read the ring; stream=True sends the ops (we're building), else they're dropped."""
    ops, overrun = read_ring()
    if not stream:
        return
    if overrun:
        _st["dirty"] = True
        _log("build_ops: more ops than the ring holds - the whole lot goes at build exit")
    for complete, key, body in ops:
        if not complete or len(body) < 12:
            _st["dirty"] = True
            _log("build_ops: an op too big to send ({} B kept) - the whole lot goes at build exit".format(len(body)))
            continue
        _st["seq"] += 1
        _st["streamed"] += 1
        kind = op_type(body[8:])
        _st["types"][kind] = _st["types"].get(kind, 0) + 1
        _st["last_stream"] = time.time()
        _send({"type": "build_op", "op": body[8:], "zone": key, "seq": _st["seq"],
               "pid": network._my_player_id, "ts": time.time()})


def on_build_enter():
    _st.update(building=True, dirty=False, streamed=0, peer_fail=False, held=False, types={})
    if not enabled() or not _connected():
        return
    ok, why = sent_on()
    if ok:
        read_ring()                                    # what ran before this session isn't ours to send
    else:
        _st["dirty"] = True
        _log("build_ops: live ops off this time ({}) - the whole lot goes at build exit".format(why))


def on_build_exit():
    if _st["building"] and _st["sent"]:
        try:
            _drain(stream=enabled() and _connected() and not _placing())
        except Exception as e:
            _st["dirty"] = True
            _log("build_ops: last ops: {}".format(e))
    if _st["building"] and _st["types"]:
        _log("build_ops: sent this time: {}".format(
            ", ".join("{} x{}".format(k, n) for k, n in sorted(_st["types"].items()))))
    _st["building"] = False


def lot_sent():
    """The whole lot is on its way: it holds every op up to now, so one of them failing at a player needs
    nothing more. Until 12-26 the lot went a second time seconds later (43 of 78 fallbacks in the live
    logs) and was refused with "another build was being placed at that moment"."""
    _st.update(covered=_st["seq"], held=bool(_st["peer_fail"]), peer_fail=False)


def lot_not_placed():
    """That whole lot didn't arrive. If it stood in for a failed op, send it once more."""
    if _st["held"]:
        _st.update(held=False, peer_fail=True)


def fail_is_covered(seq, covered):
    """Pure (tested): the op that failed was already in the whole lot we sent after it."""
    try:
        return int(seq) <= int(covered)
    except (TypeError, ValueError):
        return False


def session_clean():
    """Build exit: everything this player changed already reached everyone op by op, so the
    whole lot doesn't need to go (the old path stays for anything else)."""
    return enabled() and _st["streamed"] > 0 and not _st["dirty"] and not _st["peer_fail"]


STAIR_ERR = "Unable to acquire stair data"
_stair_warned = set()


def stair_error_skippable(exc):
    """Pure (tested). Stairs that reached this PC as a build op (or a lot hand-off) can be routed on before the
    engine has built their stair data; the game then raises for every route that looks at them. Only that
    error is swallowed - the stairs simply aren't used for routing until the data exists."""
    return isinstance(exc, RuntimeError) and STAIR_ERR in str(exc)


def install_stair_guard():
    try:
        from routing.portals.portal_data_stairs import _PortalTypeDataStairs as P
    except Exception:
        return False
    if getattr(P, "_s4om_stair_guard", False):
        return True
    orig = P.get_portal_locations

    def get_portal_locations(self, obj, *a, **kw):
        try:
            return orig(self, obj, *a, **kw)
        except RuntimeError as e:
            if not stair_error_skippable(e):
                raise
            oid = getattr(obj, "id", None)
            if oid not in _stair_warned:
                _stair_warned.add(oid)
                _log("build_ops: stairs {} have no stair data here yet - skipped for routing".format(oid))
            return ()
    P.get_portal_locations = get_portal_locations
    P._s4om_stair_guard = True
    return True


def tick():
    if not _st.get("stair_guard"):
        _st["stair_guard"] = install_stair_guard()
    try:
        from multimod import buy_sync
        if buy_sync._deferred:
            buy_sync.flush_deferred()
    except Exception as e:
        _log("build_ops: deferred objects: {}".format(e))
    if not _st["sent"]:
        return
    if not _connected():
        if not _st["building"]:
            sent_off()
        return
    _drain(stream=_st["building"] and enabled() and not _placing())
    if _st["peer_fail"] and not _st["building"] and not _placing():
        now = time.time()
        if now - _st["last_fallback"] >= FALLBACK_GAP:
            _st.update(peer_fail=False, last_fallback=now)
            _log("build_ops: a player couldn't run one of my ops - sending the whole lot")
            try:
                from multimod import lot_live
                if lot_live.send():
                    _st["covered"] = _st["seq"]
                else:
                    lot_live._fallback("live ops failed and the lot couldn't be saved")
            except Exception as e:
                _log("build_ops: whole-lot fallback failed: {}".format(e))


def _current_zone():
    try:
        import services
        return int(services.current_zone_id() or 0)
    except Exception:
        return 0


def on_message(data, sender_pid=None):
    """"build_op" from another player (main thread, via network's queue)."""
    if data.get("type") == "build_op_fail":
        if data.get("builder") == network._my_player_id and time.time() - _st["last_stream"] < PEER_FAIL_WINDOW:
            covered = fail_is_covered(data.get("seq"), _st["covered"])
            _st["held" if covered else "peer_fail"] = True
            _log("build_ops: {} couldn't run my op {} ({}){}".format(
                "the host" if sender_pid is None else "player {}".format(sender_pid), data.get("seq"),
                data.get("why"), " - the whole lot sent after it has it" if covered else ""))
        return
    if not enabled() or _placing():
        return
    zone = data.get("zone") or 0
    here = _current_zone()
    if zone and here and zone != here:
        return                                         # another lot's op
    body = data.get("op") or b""
    if _st["sent"]:
        _drain(stream=_st["building"] and enabled() and not _placing())    # ours first, then theirs
    try:
        ok, why = exec_op(body)
    except Exception as e:
        ok, why = False, "error {}".format(e)
    if _st["sent"]:
        read_ring()                                    # the 0x2C2 that run produced = their op, not ours
    if ok:
        _st["applied"] += 1
        _st["last_applied"] = time.time()
        try:
            from multimod import buy_sync
            buy_sync.absorb_build_op()             # doors/windows it made are the builder's
        except Exception as e:
            _log("build_ops: absorb: {}".format(e))
        return
    _st["failed"] += 1
    why = "{} [{}, {} B]".format(why, op_type(body), len(body))
    _log("build_ops: op {} from player {} not run: {}".format(data.get("seq"), data.get("pid"), why))
    _send({"type": "build_op_fail", "builder": data.get("pid"), "seq": data.get("seq"), "why": why[:120]})


def status():
    a, why = resolve()
    return {"found": why, "capture": _st["sent"], "building": _st["building"], "streamed": _st["streamed"],
            "dirty": _st["dirty"], "peer_fail": _st["peer_fail"], "applied": _st["applied"],
            "failed": _st["failed"], "zone": hex(_current_zone())}


try:
    import sims4.commands

    @sims4.commands.Command('mp_ops', command_type=sims4.commands.CommandType.Live)
    def mp_ops(what="status", _connection=None):
        """mp_ops [status | on | off] - live build ops (each wall/floor/paint as it happens)."""
        out = sims4.commands.CheatOutput(_connection)
        try:
            if what == "on":
                res = sent_on()
            elif what == "off":
                res = sent_off()
            else:
                res = status()
            _log("build_ops: {} -> {}".format(what, res))
            out(str(res))
        except Exception as e:
            _log("build_ops: {} failed: {}".format(what, e))
            out("failed: {}".format(e))
except Exception:
    pass
