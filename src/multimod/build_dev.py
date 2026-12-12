# -*- coding: utf-8 -*-
"""DEV ONLY (not imported by the mod; mp_hot build_dev): the reverse-engineering kit behind build_ops.py.

How the game builds (found 12-11 in Simulation_x64.dll, the in-process zone server):
  the build tools on the client side (TS4_x64.exe) send each edit - a wall drawn, a floor
  tile, a paint stroke - to the zone as ClientToZoneIFace::RequestBuildBuyOp(PkgRequestBuildBuyOpMsg).
  ZoneInstance's handler wraps the message in an event and posts it (id 0xD9C1DCC0) to the
  zone's message service; the zone's handler then reads the op from the message's byte buffer
  and runs it on the lot (and its undo stack).
So one edit = one byte string. Here:
  capture: the zone's message service gets a few bytes of machine code in front of its post()
           that copy the op bytes of every 0xD9C1DCC0 into a ring buffer (no Python on the game's
           threads); Python reads the ring.
  replay:  build the same event for this player's own zone session and post it - the zone runs
           the op as if this player's build tool had sent it.
"""
import struct
import time

from multimod import network

OP_MSG = 0xD9C1DCC0
CAP_N = 64                       # ring of captured ops (power of two)
CAP_STRIDE = 0x10000             # bytes per captured op (header 0x20 + up to 0xFFE0 of op)
CAP_MAX = CAP_STRIDE - 0x20
SIM_PREFERRED = 0x0F000000       # Simulation_x64.dll's preferred image base (addresses below)

# Simulation_x64.dll for Sims 4 1.130.84 (12-10 hotfix). name -> (address at the preferred base, first bytes)
SIM_KNOWN = {
    "svc_getter": (0x0FB03FE0, "488b05c94b4f00c3"),       # zone message service (mov rax,[rip+x]; ret)
    "alloc": (0x0F07F170, "488bd1488b0d"),                 # game allocator (size, 0, 0, 0, 0, 0)
    "msg_ctor": (0x0F606E50, "48894c240857"),              # PkgRequestBuildBuyOpMsg()
    "msg_copy": (0x0F0926C0, "48895c2408"),                # PkgRequestBuildBuyOpMsg(const&) - shallow buffer copy
    "event_vt": (0x0FC0BB88, None),                        # RequestBuildBuyOp event vtable (0x58-byte object)
    "zone_global": (0x0FFE8010, None),                     # current ZoneInstance + 0xB8
    "zone_vt": (0x0FC0BD18, None),                         # ZoneInstance vtable (to check the global)
    "area_vt": (0x0FBFCB80, None),                         # AreaInstance vtable (what the global's object has in SP)
    "stream_ctor": (0x0FAF2DA0, "48894c2408534883"),       # read stream(this, data, len, 1, 0, 0, 0) - 0x58 bytes
    "stream_vt": (0x0FBFDEC8, None),                       # its base vtable (set back before freeing)
    "stream_free": (0x0FAF3170, "40534883ec208b41"),       # frees the stream's buffer object ([stream+0x18])
    "reader_ctor": (0x0F895CE0, "40534883ec2048c7"),       # op reader(this, &stream, 1, 0) - 0x20 bytes
    "op_read": (0x0F9C9F60, "48895c2410488974"),           # read one op: (reader, &op) -> bool
    "op_exec": (0x0F8D1820, "4055565741564157"),           # run an op on the lot: (op, reason, validate) - what redo uses
}
ZONE_SUB = 0xB8                  # the global points this far into AreaInstance
OP_READY = 0x70                  # build op vtable: mark ready (state 2) - the executor wants it
AREA_ZONES = 0x288              # AreaInstance: eastl list of its ZoneInstances (node: next, prev, zone)
SESSIONS = 0xA0 + 0x168          # ZoneInstance: client sessions hash map (buckets ptr, then u32 count)

_st = globals().get("_st") or {"cap": False, "read": 0, "keep": []}     # survives a dev hot reload


# ---------- pure (tested) ----------
def capture_stub(counter, buf, orig):
    """x64 bytes for the zone message service's post(this, id, payload, x): when id is OP_MSG,
    copy the op's bytes into ring slot (counter++ % CAP_N); then jmp orig. Saves what it uses
    besides rax/r10/r11 (volatile, free at a function's first instruction)."""
    b = bytearray()
    b += b"\x81\xFA" + struct.pack("<I", OP_MSG)             # cmp edx, OP_MSG
    body = bytearray()
    body += b"\x56\x57\x51"                                  # push rsi; push rdi; push rcx
    body += b"\x49\xBB" + struct.pack("<Q", counter)         # mov r11, counter
    body += b"\x41\xBA\x01\x00\x00\x00"                      # mov r10d, 1
    body += b"\xF0\x4D\x0F\xC1\x13"                          # lock xadd [r11], r10
    body += b"\x49\x81\xE2" + struct.pack("<I", CAP_N - 1)   # and r10, CAP_N-1
    body += b"\x49\xC1\xE2\x10"                              # shl r10, 16      (CAP_STRIDE)
    body += b"\x49\xBB" + struct.pack("<Q", buf)             # mov r11, buf
    body += b"\x4D\x01\xDA"                                  # add r10, r11
    body += b"\x49\x8B\x70\x48"                              # mov rsi, [r8+0x48]   op bytes
    body += b"\x41\x8B\x48\x40"                              # mov ecx, [r8+0x40]   end
    body += b"\x41\x2B\x48\x3C"                              # sub ecx, [r8+0x3c]   - begin
    body += b"\x41\x8B\x40\x3C"                              # mov eax, [r8+0x3c]
    body += b"\x41\x89\x42\x04"                              # mov [r10+4], eax     begin
    body += b"\x41\x8B\x40\x20"                              # mov eax, [r8+0x20]
    body += b"\x41\x89\x42\x08"                              # mov [r10+8], eax     msg int
    body += b"\x4D\x89\x42\x10"                              # mov [r10+0x10], r8   event
    body += b"\x49\x8B\x40\x10"                              # mov rax, [r8+0x10]
    body += b"\x49\x89\x42\x18"                              # mov [r10+0x18], rax  session
    body += b"\x81\xF9" + struct.pack("<I", CAP_MAX)         # cmp ecx, CAP_MAX
    body += b"\x76\x05"                                      # jbe +5
    body += b"\xB9" + struct.pack("<I", CAP_MAX)             # mov ecx, CAP_MAX
    body += b"\x41\x89\x0A"                                  # mov [r10], ecx       length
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


SENT_MSG = 0x2C2                 # zone -> client "op ran" message: carries the op's serialized bytes


def sent_stub(counter, buf, orig):
    """x64 bytes for ZoneInstance+0xB8's send(this, key, msg_id, data, len): when msg_id is
    SENT_MSG copy len bytes of data into ring slot (counter++ % CAP_N); then jmp orig.
    len is the 5th argument: [rsp+0x28] at entry."""
    b = bytearray()
    b += b"\x41\x81\xF8" + struct.pack("<I", SENT_MSG)       # cmp r8d, SENT_MSG
    body = bytearray()
    body += b"\x56\x57\x51"                                  # push rsi; push rdi; push rcx  (rsp -= 0x18)
    body += b"\x49\xBB" + struct.pack("<Q", counter)         # mov r11, counter
    body += b"\x41\xBA\x01\x00\x00\x00"                      # mov r10d, 1
    body += b"\xF0\x4D\x0F\xC1\x13"                          # lock xadd [r11], r10
    body += b"\x49\x81\xE2" + struct.pack("<I", CAP_N - 1)   # and r10, CAP_N-1
    body += b"\x49\xC1\xE2\x10"                              # shl r10, 16
    body += b"\x49\xBB" + struct.pack("<Q", buf)             # mov r11, buf
    body += b"\x4D\x01\xDA"                                  # add r10, r11
    body += b"\x4C\x89\xCE"                                  # mov rsi, r9          data
    body += b"\x48\x8B\x4C\x24\x40"                          # mov rcx, [rsp+0x40]  len (0x28 + 0x18)
    body += b"\x49\x89\x52\x10"                              # mov [r10+0x10], rdx  key
    body += b"\x41\xC7\x42\x04\x00\x00\x00\x00"              # mov dword [r10+4], 0
    body += b"\x41\xC7\x42\x08" + struct.pack("<I", SENT_MSG)  # mov dword [r10+8], SENT_MSG
    body += b"\x49\xC7\x42\x18\x00\x00\x00\x00"              # mov qword [r10+0x18], 0
    body += b"\x48\x81\xF9" + struct.pack("<I", CAP_MAX)     # cmp rcx, CAP_MAX
    body += b"\x76\x05"                                      # jbe +5
    body += b"\xB9" + struct.pack("<I", CAP_MAX)             # mov ecx, CAP_MAX
    body += b"\x41\x89\x0A"                                  # mov [r10], ecx       length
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


def parse_capture(raw):
    """Pure (tested). One ring slot -> dict."""
    n, begin, ival = struct.unpack_from("<III", raw, 0)
    event, session = struct.unpack_from("<QQ", raw, 0x10)
    return {"len": n, "begin": begin, "int": ival, "event": event, "session": session,
            "op": bytes(raw[0x20:0x20 + min(n, CAP_MAX)])}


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


def addr(name):
    """Runtime address of a SIM_KNOWN entry, or (None, why) if its bytes don't match."""
    ctypes = _ct()
    base = sim_base()
    if not base:
        return None, "Simulation_x64.dll not loaded"
    va, sig = SIM_KNOWN[name]
    a = va - SIM_PREFERRED + base
    if sig and ctypes.string_at(a, len(sig) // 2).hex() != sig:
        return None, "{} not where expected (bytes {})".format(name, ctypes.string_at(a, 8).hex())
    return a, "ok"


def _svc():
    ctypes = _ct()
    g, why = addr("svc_getter")
    if not g:
        return None, why
    svc = ctypes.PYFUNCTYPE(ctypes.c_void_p)(g)()
    return (svc, "ok") if svc else (None, "zone message service not up")


def capture_on():
    if _st["cap"]:
        return True, "already on"
    ctypes = _ct()
    svc, why = _svc()
    if not svc:
        return False, why
    k32 = ctypes.windll.kernel32
    k32.VirtualAlloc.restype = ctypes.c_void_p
    k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32]
    vt = ctypes.c_void_p.from_address(svc).value
    n = 0
    base = sim_base()
    while n < 64:
        p = ctypes.c_void_p.from_address(vt + 8 * n).value or 0
        if not base <= p < base + 0x1100000:
            break
        n += 1
    if n < 7:
        return False, "zone message service has only {} methods".format(n)
    size = 0x2000 + CAP_N * CAP_STRIDE
    mem = k32.VirtualAlloc(None, size, 0x3000, 0x40)
    if not mem:
        return False, "VirtualAlloc failed"
    counter, newvt, code, buf = mem, mem + 0x100, mem + 0x1000, mem + 0x2000
    ctypes.memset(mem, 0, 0x2000)
    for i in range(-1, n):
        ctypes.c_void_p.from_address(newvt + 8 + 8 * i).value = ctypes.c_void_p.from_address(vt + 8 * i).value
    stub = capture_stub(counter, buf, ctypes.c_void_p.from_address(vt + 0x30).value)
    ctypes.memmove(code, stub, len(stub))
    k32.FlushInstructionCache(k32.GetCurrentProcess(), ctypes.c_void_p(code), len(stub))
    ctypes.c_void_p.from_address(newvt + 8 + 0x30).value = code
    ctypes.c_void_p.from_address(svc).value = newvt + 8
    _st.update(cap=True, svc=svc, vt=vt, counter=counter, buf=buf, read=0)
    network._log("build_ops: capture on (zone service {:x}, {} methods)".format(svc, n))
    return True, "on"


def capture_off():
    if not _st["cap"]:
        return True, "not on"
    ctypes = _ct()
    ctypes.c_void_p.from_address(_st["svc"]).value = _st["vt"]
    _st["cap"] = False                     # the stub memory stays: a call may still be inside it
    return True, "off"


def sent_on():
    """Hook the zone's send (ZoneInstance+0xB8 vtable slot 2) by vptr swap; ring like capture."""
    if _st.get("sent"):
        return True, "already on"
    ctypes = _ct()
    g, why = addr("zone_global")
    if not g:
        return False, why
    obj = ctypes.c_void_p.from_address(g).value
    if not obj:
        return False, "no zone"
    k32 = ctypes.windll.kernel32
    k32.VirtualAlloc.restype = ctypes.c_void_p
    k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32]
    vt = ctypes.c_void_p.from_address(obj).value
    base = sim_base()
    n = 0
    while n < 64 and base <= (ctypes.c_void_p.from_address(vt + 8 * n).value or 0) < base + 0x1100000:
        n += 1
    if n < 3:
        return False, "zone send vtable has {} methods".format(n)
    mem = k32.VirtualAlloc(None, 0x2000 + CAP_N * CAP_STRIDE, 0x3000, 0x40)
    if not mem:
        return False, "VirtualAlloc failed"
    counter, newvt, code, buf = mem, mem + 0x100, mem + 0x1000, mem + 0x2000
    ctypes.memset(mem, 0, 0x2000)
    for i in range(-1, n):
        ctypes.c_void_p.from_address(newvt + 8 + 8 * i).value = ctypes.c_void_p.from_address(vt + 8 * i).value
    stub = sent_stub(counter, buf, ctypes.c_void_p.from_address(vt + 0x10).value)
    ctypes.memmove(code, stub, len(stub))
    ctypes.c_void_p.from_address(newvt + 8 + 0x10).value = code
    ctypes.c_void_p.from_address(obj).value = newvt + 8
    _st.update(sent=True, sobj=obj, svt=vt, scounter=counter, sbuf=buf, sread=0)
    network._log("build_ops: sent-capture on ({:x}, {} methods)".format(obj, n))
    return True, "on"


def sent_off():
    if not _st.get("sent"):
        return True, "not on"
    ctypes = _ct()
    ctypes.c_void_p.from_address(_st["sobj"]).value = _st["svt"]
    _st["sent"] = False
    return True, "off"


def sent_ops():
    """Ops the zone told the client it ran, since the last call (oldest first)."""
    if not _st.get("sent"):
        return []
    ctypes = _ct()
    total = ctypes.c_uint64.from_address(_st["scounter"]).value
    out = []
    for k in range(max(_st["sread"], total - CAP_N), total):
        slot = _st["sbuf"] + (k % CAP_N) * CAP_STRIDE
        n = struct.unpack("<I", ctypes.string_at(slot, 4))[0]
        out.append(parse_capture(ctypes.string_at(slot, 0x20 + min(n, CAP_MAX))))
    _st["sread"] = total
    return out


def captured():
    """Ops captured since the last call (oldest first)."""
    if not _st["cap"]:
        return []
    ctypes = _ct()
    total = ctypes.c_uint64.from_address(_st["counter"]).value
    start = max(_st["read"], total - CAP_N)
    out = []
    for k in range(start, total):
        slot = _st["buf"] + (k % CAP_N) * CAP_STRIDE
        n = struct.unpack("<I", ctypes.string_at(slot, 4))[0]
        out.append(parse_capture(ctypes.string_at(slot, 0x20 + min(n, CAP_MAX))))
    _st["read"] = total
    return out


def zone_session():
    """This player's own client session in the zone (the one its build tool sends through)."""
    ctypes = _ct()
    g, _ = addr("zone_global")
    zvt, _ = addr("zone_vt")
    sub = ctypes.c_void_p.from_address(g).value if g else None
    if not sub:
        return None, "no zone"
    area = sub - ZONE_SUB                  # AreaInstance (the host); its zones: eastl list at +0x288
    head = area + AREA_ZONES
    zone, node, hops = None, ctypes.c_void_p.from_address(head).value, 0
    while node and node != head and hops < 64:
        z = ctypes.c_void_p.from_address(node + 0x10).value
        if z and ctypes.c_void_p.from_address(z).value == zvt:
            zone = z
            break
        node, hops = ctypes.c_void_p.from_address(node).value, hops + 1
    if not zone:
        return None, "no ZoneInstance in the area ({} hops, area vt {:x})".format(
            hops, ctypes.c_void_p.from_address(area).value or 0)
    buckets = ctypes.c_void_p.from_address(zone + SESSIONS).value
    count = ctypes.c_uint32.from_address(zone + SESSIONS + 8).value
    if not buckets or not 0 < count < 4096:
        return None, "no sessions (buckets {:x} count {})".format(buckets or 0, count)
    for i in range(count):
        node = ctypes.c_void_p.from_address(buckets + 8 * i).value
        while node:
            sess = ctypes.c_void_p.from_address(node + 8).value
            if sess:
                return sess, "ok"
            node = ctypes.c_void_p.from_address(node + 0x10).value
    return None, "no session found"


def replay(op, ival=0):
    """Run one captured op on this player's lot. Returns (ok, message)."""
    ctypes = _ct()
    svc, why = _svc()
    if not svc:
        return False, why
    sess, why = zone_session()
    if not sess:
        return False, why
    names = ("alloc", "msg_ctor", "msg_copy", "event_vt")
    got = {n: addr(n) for n in names}
    for n in names:
        if not got[n][0]:
            return False, got[n][1]
    data = ctypes.create_string_buffer(bytes(op), max(len(op), 1))
    msg = ctypes.create_string_buffer(0x40)
    ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p)(got["msg_ctor"][0])(ctypes.addressof(msg))
    m = ctypes.addressof(msg)
    ctypes.c_uint32.from_address(m + 8).value = int(ival) & 0xFFFFFFFF
    ctypes.c_uint32.from_address(m + 0x24).value = 0                 # begin
    ctypes.c_uint32.from_address(m + 0x28).value = len(op)           # end
    ctypes.c_uint32.from_address(m + 0x2C).value = len(op)           # capacity
    ctypes.c_void_p.from_address(m + 0x30).value = ctypes.addressof(data)
    ctypes.c_uint8.from_address(m + 0x38).value = 0                  # we own the bytes, not the game
    alloc = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_uint64, ctypes.c_uint64, ctypes.c_uint64,
                             ctypes.c_uint64, ctypes.c_uint64, ctypes.c_uint32)(got["alloc"][0])
    ev = alloc(0x58, 0, 0, 0, 0, 0)
    if not ev:
        return False, "allocation failed"
    ctypes.memset(ev, 0, 0x58)
    ctypes.c_void_p.from_address(ev).value = got["event_vt"][0]
    ctypes.c_void_p.from_address(ev + 0x10).value = sess
    ctypes.c_int32.from_address(sess + 8).value += 1                  # the event holds the session
    ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(got["msg_copy"][0])(ev + 0x18, m)
    vt = got["event_vt"][0]
    addref = ctypes.PYFUNCTYPE(None, ctypes.c_void_p)(ctypes.c_void_p.from_address(vt + 8).value)
    release = ctypes.PYFUNCTYPE(None, ctypes.c_void_p)(ctypes.c_void_p.from_address(vt + 0x10).value)
    svt = ctypes.c_void_p.from_address(svc).value
    post = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                            ctypes.c_void_p)(ctypes.c_void_p.from_address(svt + 0x30).value)
    addref(ev)
    post(svc, OP_MSG, ev, None)
    release(ev)
    _st["keep"] = (_st["keep"] + [data, msg])[-64:]                  # the zone reads the bytes later
    return True, "posted {} B".format(len(op))


def exec_op(sent):
    """Run an op the way redo does: sent = the bytes of a zone->client SENT_MSG
    (u64 reason, then the serialized op). Reads the op with the game's own reader and runs it
    through the zone's op executor (no client-request validation: composite ops are fine).
    Returns (ok, message)."""
    ctypes = _ct()
    if len(sent) < 12:
        return False, "too short"
    names = ("stream_ctor", "stream_vt", "stream_free", "reader_ctor", "op_read", "op_exec")
    got = {n: addr(n) for n in names}
    for n in names:
        if not got[n][0]:
            return False, got[n][1]
    reason = struct.unpack_from("<Q", sent, 0)[0]
    body = bytes(sent[8:])
    data = ctypes.create_string_buffer(body, len(body))
    stream = ctypes.create_string_buffer(0x80)
    reader = ctypes.create_string_buffer(0x40)
    vp, u8, u32, u64 = ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint32, ctypes.c_uint64
    ctypes.PYFUNCTYPE(vp, vp, vp, u32, u8, u8, u64, u64)(got["stream_ctor"][0])(
        ctypes.addressof(stream), ctypes.addressof(data), len(body), 1, 0, 0, 0)
    ctypes.PYFUNCTYPE(vp, vp, vp, u32, vp)(got["reader_ctor"][0])(
        ctypes.addressof(reader), ctypes.addressof(stream), 1, None)
    op = ctypes.c_void_p(0)
    ok_read = ctypes.PYFUNCTYPE(u8, vp, vp)(got["op_read"][0])(ctypes.addressof(reader), ctypes.addressof(op))
    ran = None
    if ok_read and op.value:
        scratch = ctypes.create_string_buffer(0x40)
        vt = ctypes.c_void_p.from_address(op.value).value
        ready = ctypes.c_void_p.from_address(vt + OP_READY).value      # state = 2, children too
        ctypes.PYFUNCTYPE(u8, vp, vp)(ready)(op.value, ctypes.addressof(scratch))
        ran = ctypes.PYFUNCTYPE(u8, vp, u64, u8)(got["op_exec"][0])(op.value, reason, 0)
        rc = ctypes.c_int32.from_address(op.value + 8)
        rc.value -= 1
        if rc.value == 0:                      # last reference: the op's deleting destructor
            rc.value = 1
            dtor = ctypes.c_void_p.from_address(ctypes.c_void_p.from_address(op.value).value).value
            ctypes.PYFUNCTYPE(None, vp, u32)(dtor)(op.value, 1)
    s = ctypes.addressof(stream)                # the stream's own cleanup, as the zone does it
    ctypes.c_void_p.from_address(s).value = got["stream_vt"][0]
    if ctypes.c_void_p.from_address(s + 0x18).value:
        ctypes.PYFUNCTYPE(None, vp)(got["stream_free"][0])(ctypes.c_void_p.from_address(s + 0x18).value)
    if not ok_read or not op.value:
        return False, "op not read ({} B, type {:x})".format(len(body), struct.unpack_from("<I", body, 0)[0])
    return bool(ran), "ran" if ran else "executor refused"


def veh_on():
    """Dev: a vectored exception handler (machine code) that records the address and the top
    of the stack of the last access violation, then lets the normal handling run."""
    if _st.get("veh"):
        return _st["veh"]
    ctypes = _ct()
    k32 = ctypes.windll.kernel32
    k32.VirtualAlloc.restype = ctypes.c_void_p
    k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32]
    k32.AddVectoredExceptionHandler.restype = ctypes.c_void_p
    k32.AddVectoredExceptionHandler.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    mem = k32.VirtualAlloc(None, 0x1000, 0x3000, 0x40)
    ctypes.memset(mem, 0, 0x1000)
    out, code = mem, mem + 0x200            # out: [addr, fault va, rsp, 16 stack qwords]
    stub = (b"\x48\x8B\x01" +                                    # mov rax, [rcx]   record
            b"\x81\x38\x05\x00\x00\xC0" +                        # cmp dword [rax], 0xC0000005
            b"\x75\x3C" +                                        # jne done
            b"\x49\xBB" + struct.pack("<Q", out) +              # mov r11, out
            b"\x48\x8B\x50\x10" +                                # mov rdx, [rax+0x10]  address
            b"\x49\x89\x13" +                                    # mov [r11], rdx
            b"\x48\x8B\x50\x28" +                                # mov rdx, [rax+0x28]  info[1] = fault va
            b"\x49\x89\x53\x08" +                                # mov [r11+8], rdx
            b"\x48\x8B\x51\x08" +                                # mov rdx, [rcx+8]     context
            b"\x48\x8B\x92\x98\x00\x00\x00" +                    # mov rdx, [rdx+0x98]  Rsp
            b"\x49\x89\x53\x10" +                                # mov [r11+0x10], rdx
            b"\x56\x57\x51" +                                    # push rsi; push rdi; push rcx
            b"\x48\x89\xD6" +                                    # mov rsi, rdx
            b"\x49\x8D\x7B\x18" +                                # lea rdi, [r11+0x18]
            b"\xB9\x80\x00\x00\x00" +                            # mov ecx, 0x80
            b"\xF3\xA4" +                                        # rep movsb
            b"\x59\x5F\x5E" +                                    # pop rcx; pop rdi; pop rsi
            b"\x31\xC0\xC3")                                     # done: xor eax, eax; ret
    ctypes.memmove(code, stub, len(stub))
    k32.AddVectoredExceptionHandler(1, code)
    _st["veh"] = out
    return out


def veh_last():
    ctypes = _ct()
    out = _st.get("veh")
    if not out:
        return None
    base = sim_base()
    vals = struct.unpack("<19Q", ctypes.string_at(out, 19 * 8))
    pref = lambda v: "{:x}{}".format(v - base + SIM_PREFERRED if base <= v < base + 0x1100000 else v,
                                     "*" if base <= v < base + 0x1100000 else "")
    return {"at": pref(vals[0]), "va": hex(vals[1]), "stack": [pref(v) for v in vals[3:]]}


_probes = globals().get("_probes") or {}


def probe(va_pref, slot_name):
    """Dev: count calls through one vtable slot of Simulation_x64.dll (address at the preferred
    base). Patches the slot in place (VirtualProtect). Returns the counter address."""
    ctypes = _ct()
    k32 = ctypes.windll.kernel32
    k32.VirtualAlloc.restype = ctypes.c_void_p
    k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32]
    k32.VirtualProtect.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
    slot = va_pref - SIM_PREFERRED + sim_base()
    if slot_name in _probes:
        unprobe(slot_name)
    orig = ctypes.c_void_p.from_address(slot).value
    mem = k32.VirtualAlloc(None, 0x1000, 0x3000, 0x40)
    counter, code, ring = mem, mem + 0x100, mem + 0x400     # ring: 32 x (rdx, r8, r9, caller)
    ctypes.memset(mem, 0, 0x1000)
    stub = (b"\x49\xBB" + struct.pack("<Q", counter) +          # mov r11, counter
            b"\x41\xBA\x01\x00\x00\x00" +                        # mov r10d, 1
            b"\xF0\x4D\x0F\xC1\x13" +                            # lock xadd [r11], r10
            b"\x49\x83\xE2\x1F" +                                # and r10, 31
            b"\x49\xC1\xE2\x05" +                                # shl r10, 5
            b"\x49\xBB" + struct.pack("<Q", ring) +             # mov r11, ring
            b"\x4D\x01\xDA" +                                    # add r10, r11
            b"\x49\x89\x12" +                                    # mov [r10], rdx
            b"\x4D\x89\x42\x08" +                                # mov [r10+8], r8
            b"\x4D\x89\x4A\x10" +                                # mov [r10+16], r9
            b"\x48\x8B\x04\x24" +                                # mov rax, [rsp]
            b"\x49\x89\x42\x18" +                                # mov [r10+24], rax
            b"\x48\xB8" + struct.pack("<Q", orig) + b"\xFF\xE0")  # mov rax, orig; jmp rax
    ctypes.memmove(code, stub, len(stub))
    _write_slot(slot, code)
    _probes[slot_name] = (counter, slot, orig)
    network._log("build_ops: probe {} on slot {:x} (was {:x})".format(slot_name, slot, orig))
    return counter


def _write_slot(slot, value):
    ctypes = _ct()
    k32 = ctypes.windll.kernel32
    k32.VirtualProtect.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
    old = ctypes.c_uint32()
    k32.VirtualProtect(slot, 8, 0x04, ctypes.byref(old))
    ctypes.c_void_p.from_address(slot).value = value
    k32.VirtualProtect(slot, 8, old.value, ctypes.byref(old))


def unprobe(slot_name):
    p = _probes.pop(slot_name, None)
    if p and len(p) > 3:                   # entry hook: put the original bytes back
        _write_code(p[1], p[2])
    elif p:
        _write_slot(p[1], p[2])


def _write_code(at, data):
    ctypes = _ct()
    k32 = ctypes.windll.kernel32
    k32.VirtualProtect.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
    old = ctypes.c_uint32()
    k32.VirtualProtect(at, len(data), 0x40, ctypes.byref(old))
    ctypes.memmove(at, bytes(data), len(data))
    k32.VirtualProtect(at, len(data), old.value, ctypes.byref(old))
    k32.FlushInstructionCache(k32.GetCurrentProcess(), ctypes.c_void_p(at), len(data))


def hook_entry(va_pref, n, sig, name, third_r9=False):
    """Dev: count calls to a function of Simulation_x64.dll by patching its first n bytes
    (position-independent instructions only, n >= 12, checked against sig) with
    mov rax, stub; jmp rax. The stub records rcx/rdx/r8/caller, runs the moved bytes, jumps back."""
    ctypes = _ct()
    k32 = ctypes.windll.kernel32
    k32.VirtualAlloc.restype = ctypes.c_void_p
    k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32]
    at = va_pref - SIM_PREFERRED + sim_base()
    if name in _probes:
        unprobe(name)
    orig = ctypes.string_at(at, n)
    if orig.hex() != sig or n < 12:
        return None
    mem = k32.VirtualAlloc(None, 0x1000, 0x3000, 0x40)
    counter, code, ring = mem, mem + 0x100, mem + 0x400
    ctypes.memset(mem, 0, 0x1000)
    stub = (b"\x49\xBB" + struct.pack("<Q", counter) +          # mov r11, counter
            b"\x41\xBA\x01\x00\x00\x00" +                        # mov r10d, 1
            b"\xF0\x4D\x0F\xC1\x13" +                            # lock xadd [r11], r10
            b"\x49\x83\xE2\x1F" +                                # and r10, 31
            b"\x49\xC1\xE2\x05" +                                # shl r10, 5
            b"\x49\xBB" + struct.pack("<Q", ring) +             # mov r11, ring
            b"\x4D\x01\xDA" +                                    # add r10, r11
            b"\x49\x89\x0A" +                                    # mov [r10], rcx
            b"\x49\x89\x52\x08" +                                # mov [r10+8], rdx
            (b"\x4D\x89\x4A\x10" if third_r9 else                # mov [r10+16], r9
             b"\x4D\x89\x42\x10") +                              # mov [r10+16], r8
            b"\x4C\x8B\x1C\x24" +                                # mov r11, [rsp]
            b"\x4D\x89\x5A\x18" +                                # mov [r10+24], r11
            orig +                                               # the moved instructions
            b"\x49\xBB" + struct.pack("<Q", at + n) +           # mov r11, at+n
            b"\x41\xFF\xE3")                                     # jmp r11
    ctypes.memmove(code, stub, len(stub))
    patch = b"\x48\xB8" + struct.pack("<Q", code) + b"\xFF\xE0" + b"\x90" * (n - 12)
    _write_code(at, patch)
    _probes[name] = (counter, at, orig, "entry")
    network._log("build_ops: entry hook {} at {:x}".format(name, at))
    return counter


def probe_counts():
    """{probe: (calls, ['rdx/r8/r9@caller' of the last up to 32 calls, oldest first])}"""
    ctypes = _ct()
    out = {}
    for k, v in _probes.items():
        n = ctypes.c_uint64.from_address(v[0]).value
        recs = []
        for i in range(max(0, n - 32), n):
            rdx, r8, r9, caller = struct.unpack("<QQQQ", ctypes.string_at(v[0] + 0x400 + (i % 32) * 32, 32))
            if len(v) > 3:                 # entry hook: rcx/rdx/r8 in full
                recs.append("{:x}/{:x}/{:x}@{:x}".format(rdx, r8, r9, caller))
            else:
                recs.append("{:x}/{:x}/{:x}@{:x}".format(rdx & 0xFFFFFFFF, r8 & 0xFFFFFFFF, r9, caller))
        out[k] = (n, recs)
    return out


def lot_state():
    """Dev: funds + wall contour points per level - to see a build op land without looking."""
    out = {}
    try:
        import services
        out["funds"] = int(services.active_household().funds.money)
    except Exception as e:
        out["funds"] = str(e)
    try:
        import build_buy
        import routing
        lot = services.active_lot()
        c = lot.center
        walls = {}
        for level in (0, 1):
            surf = routing.SurfaceIdentifier(services.current_zone_id(), level, routing.SurfaceType.SURFACETYPE_WORLD)
            try:
                cs = build_buy.get_wall_contours(c.x, c.z, surf, True)
                walls[level] = sum(len(x) for x in cs) if cs else 0
            except Exception as e:
                walls[level] = "err {}".format(e)
        out["walls"] = walls
    except Exception as e:
        out["walls"] = str(e)
    return out


try:
    import sims4.commands

    @sims4.commands.Command('mp_opsdev', command_type=sims4.commands.CommandType.Live)
    def mp_opsdev(what="list", arg=None, _connection=None):
        """Dev: mp_ops on | off | list | replay <n>  (n = index in the last list, from 0)."""
        out = sims4.commands.CheatOutput(_connection)
        try:
            if what == "on":
                res = capture_on()
            elif what == "off":
                res = capture_off()
            elif what == "state":
                res = (True, lot_state(), probe_counts())
            elif what == "probevt":                # mp_ops probevt <hex vtable at preferred base>:<slots>
                vt, n = arg.split(":")
                for i in range(int(n)):
                    probe(int(vt, 16) + 8 * i, "{}+{}".format(vt, i))
                res = (True, "probed {} slots".format(n))
            elif what == "unprobe":
                for k in list(_probes):
                    unprobe(k)
                res = (True, "all probes removed")
            elif what == "hook":                   # mp_ops hook <hex va>:<n>:<hex first n bytes>
                va, n, sig = arg.split(":")[:3]
                res = (True, hex(hook_entry(int(va, 16), int(n), sig, va, arg.endswith(":r9")) or 0))
            elif what == "probe":                  # mp_ops probe <hex slot address at preferred base>
                res = (True, hex(probe(int(arg, 16), arg)))
            elif what == "sent":                   # mp_ops sent on|off|list
                if arg == "on":
                    res = sent_on()
                elif arg == "off":
                    res = sent_off()
                else:
                    ops = sent_ops()
                    if ops:
                        _st["slast"] = ops
                    for i, o in enumerate(ops):
                        network._log("build_ops: sent {} len {} key {:x} | {}".format(
                            i, o["len"], o["event"], o["op"][:200].hex()))
                    res = (True, "{} sent ops".format(len(ops)))
            elif what == "autonomy":               # selected-Sim autonomy off must survive sync's restore
                import services as _sv
                from multimod import sync as _sy
                svc = _sv.autonomy_service()
                was = svc._selected_sim_autonomy_enabled
                svc.set_autonomy_for_active_sim(False)
                me = _sy._get_my_sim_id()
                sim = _sy._get_sim_by_id(me)
                a1 = _sy._autonomy_state_name(sim)
                _sy._disabled_autonomy_sims.add(me)
                _sy._last_autonomy_check = 0.0
                _sy.autonomy_tick(time.time() + 10)
                a2 = _sy._autonomy_state_name(sim)
                svc.set_autonomy_for_active_sim(was)
                res = (True, me, a1, a2, me in _sy._disabled_autonomy_sims, _sy._autonomy_state_name(sim))
            elif what == "mirror":                 # cmd_mirror: our wrapper is what the console runs now
                from multimod import cmd_mirror as _m
                n = _m.install(force=True)
                before = dict(_m.calls)
                sims4.commands.execute("dynasty.remove_heir 0", _connection)
                sims4.commands.execute("business.set_quality 1", _connection)
                _m.on_message({"name": "kingdom.set_default_pronouns", "args": []}, 9)
                res = (True, n, len(_m._funcs), sorted(_m._funcs)[:3], before, dict(_m.calls))
            elif what == "getaway":                # cmd_mirror getaway pieces against the real game
                import importlib, services as _sv
                from multimod import cmd_mirror as _m
                _m._methods_done = False
                _m.install_methods()
                from travel_group.travel_group import TravelGroup as _TG
                import custom_schedules.player_planned_getaway_drama_node as _g
                ids = {k: hasattr(importlib.import_module(v[0]), "id_generator") for k, v in _m.CREATE.items()}
                me = _sv.active_sim_info()
                real = _sv.active_sim_info
                _sv.active_sim_info = lambda: "THEM"
                swapped = _sv.active_sim_info()
                _sv.active_sim_info = real
                mod = importlib.import_module("drama_scheduler.drama_scheduler")
                r = mod.id_generator
                mod.id_generator = _m._ForcedId(r, 4242)
                a, b = mod.id_generator.generate_object_id(), mod.id_generator.generate_object_id()
                mod.id_generator = r
                res = (True, ids, swapped, _sv.active_sim_info() is me, bool(_TG.__dict__.get("_s4om_extend")),
                       getattr(_g, "_s4om_travel", False), a, b != 4242, _m._node_ids()[:3], _m._travel_groups(),
                       _m._zone(), _m._now() > 0, sorted(n for n in _m._funcs if "getaway" in n))
            elif what == "dig":                    # stair guard + club end hook + perk mirror in the real game
                from multimod import build_ops as _b, club_sync as _c, cmd_mirror as _m
                from routing.portals.portal_data_stairs import _PortalTypeDataStairs as _P
                from clubs.club_service import ClubService as _CS
                ok = _b.install_stair_guard()
                _c._installed = False
                _c.install()
                n = _m.install(force=True)
                res = (True, ok, bool(getattr(_P, "_s4om_stair_guard", False)), _CS.on_gathering_ended.__name__,
                       n, sorted(k for k in _m._funcs if k.startswith("bucks.")), _c._zone_closing())
            elif what == "holiday":                # custom holiday add through the mirror's remote path
                import importlib, services as _sv
                from multimod import cmd_mirror as _m
                _m.install(force=True)
                svc = _sv.holiday_service()
                mod = importlib.import_module("holidays.holiday_service")
                before = _m._holiday_ids()
                made = None
                if svc is not None and before:
                    from protocolbuffers import GameplaySaveData_pb2 as _g
                    from google.protobuf import text_format as _tf
                    src = svc._holidays[before[0]]
                    p = _g.Holiday()
                    src.save_holiday(p)
                    p.name = "S4OM test"
                    want = 0x5A0000000001
                    _m.on_message({"name": "holiday.add_holiday", "args": [_tf.MessageToString(p, as_one_line=True), "SPRING", "1"],
                                   "new_id": want}, 9)
                    made = want in _m._holiday_ids()
                    if made:
                        _m.on_message({"name": "holiday.remove_holiday", "args": [str(want)]}, 9)
                res = (True, svc is not None, len(before), made, len(_m._holiday_ids()) == len(before),
                       mod.generate_object_id.__name__, sorted(k for k in _m._funcs if k.startswith("holiday")))
            elif what == "savecheck":              # the game's ESC Save through cmd_mirror's wrapper still saves
                import os as _os
                from multimod import resync as _r, cmd_mirror as _m
                sid, sname = _r._current_slot()
                path = _os.path.join(_r._saves_dir(), "Slot_{:08x}.save".format(sid))
                before = _os.path.getmtime(path) if _os.path.exists(path) else 0
                n0 = _m.calls.get("persistence.override_save_slot", 0)
                sims4.commands.execute('persistence.override_save_slot {} "{}"'.format(sid, sname), _connection)
                _st["savecheck"] = (path, before)
                res = (True, sid, sname, path, before, _m.calls.get("persistence.override_save_slot", 0) - n0)
            elif what == "cheats":                 # cheat guard: hooks, modes, gate, and motherlode through the wrapper
                import services as _sv
                import sims4.commands as _sc
                from multimod import cheat_guard as _cg
                n = _cg.install(force=True)
                modes = []
                for m in ("off", "ask", "allow", ""):
                    _cg.set_mode(m or None)
                    modes.append(_cg.host_mode_now())
                hh = _sv.active_household()
                before = int(hh.funds.money) if hh is not None else None
                _cg._make_handler("motherlode")(_session_id=_connection)
                after = int(hh.funds.money) if hh is not None else None
                saved = (_cg._host_mode, _cg._pending.copy())
                _cg._host_mode = "off"
                g_off = _cg.gate(False, _cg._host_mode)
                _cg._host_mode = saved[0]
                network._log("opsdev cheats: hooked {} of {}, modes {}, in_session {}, motherlode {} -> {}, joiner-off gate {}".format(
                    n, len(_cg.CHEATS), modes, _cg.in_session(), before, after, g_off))
                if hh is not None and after is not None and before is not None and after > before:
                    hh.funds.try_remove(after - before, 0, None)
                res = {"hooked": n, "modes": modes, "money": [before, after], "off_gate": g_off}
            elif what == "branch":                 # career branch set straight (no picker), then undone
                import services as _sv
                import sims4.resources as _sr
                from multimod import sim_state_sync as _ss
                si = _sv.active_sim_info()
                mgr = _sv.get_instance_manager(_sr.Types.CAREER)
                had = set(si.career_tracker.careers)
                pick = None
                cands = []
                for ct in mgr.types.values():
                    st = getattr(ct, "start_track", None)
                    if st is not None and getattr(st, "branches", None) and ct.guid64 not in had:
                        cands.append(ct)
                cands.sort(key=lambda ct: (0 if "Adult" in ct.__name__ else 1, ct.__name__))
                pick = cands[0] if cands else None
                network._log("opsdev branch: {} careers with branches, e.g. {}".format(len(cands), [c.__name__ for c in cands[:6]]))
                info = {"career": None}
                if pick is not None:
                    si.career_tracker.add_career(pick(si), show_confirmation_dialog=False, give_skipped_rewards=False,
                                                 show_join_msg=False, show_icon_override_picker=False)
                    c = si.career_tracker.careers.get(pick.guid64)
                    br = pick.start_track.branches[-1]
                    user = len(pick.start_track.career_levels) + 2
                    before = (int(c.current_track_tuning.guid64), c.level, c.user_level)
                    ok = _ss.set_track(c, br, 1, user)
                    after = (int(c.current_track_tuning.guid64), c.level, c.user_level, bool(c._pending_promotion))
                    st = _ss.read_state(si)["tracks"].get(str(int(pick.guid64)))
                    si.career_tracker.remove_career(pick.guid64, post_quit_msg=False)
                    info = {"career": pick.__name__, "branch": br.__name__, "branch_id": int(br.guid64), "before": before,
                            "after": after, "ok": ok, "read": st, "removed": pick.guid64 not in si.career_tracker.careers}
                res = info
                network._log("opsdev branch: {}".format(info))
            elif what == "asp":                    # aspiration from another player's state applied here, then put back
                import services as _sv
                import sims4.resources as _sr
                from multimod import sim_state_sync as _ss
                me = _sv.active_sim_info()
                other = next((x for x in _sv.active_household().sim_info_gen() if x is not me and x.primary_aspiration), None)
                info = {"sim": None}
                if other is not None:
                    was = other.primary_aspiration
                    mgr = _sv.get_instance_manager(_sr.Types.ASPIRATION_TRACK)
                    new = next((t for t in mgr.types.values() if t is not was and not t.is_hidden_unlockable
                                and t.is_valid_for_sim(other)), None)
                    data = dict(_ss.read_state(other), type="sim_state", sim_id=int(other.id), asp=int(new.guid64))
                    _ss.process_message(data)
                    got = other.primary_aspiration
                    other.primary_aspiration = was
                    info = {"sim": other.full_name if hasattr(other, "full_name") else other.id, "was": was.__name__,
                            "sent": new.__name__, "now": got.__name__ if got else None, "ok": got is new,
                            "restored": other.primary_aspiration is was}
                res = info
                network._log("opsdev asp: {}".format(info))
            elif what == "branchguard":            # promotion at a branch: passes through alone, blocked for others' Sims in a session
                import services as _sv
                import sims4.resources as _sr
                from multimod import sim_state_sync as _ss
                _ss.tick()
                me = _sv.active_sim_info()
                other = next((x for x in _sv.active_household().sim_info_gen() if x is not me and x.is_young_adult_or_older), None)
                ct = _sv.get_instance_manager(_sr.Types.CAREER).get(next(
                    t.guid64 for t in _sv.get_instance_manager(_sr.Types.CAREER).types.values() if t.__name__ == "career_Adult_Athletic"))
                out_ = {}
                for label, si, fake in (("alone", me, False), ("their Sim in a session", other, True)):
                    if si is None or ct.guid64 in si.career_tracker.careers:
                        out_[label] = "skipped"
                        continue
                    si.career_tracker.add_career(ct(si), show_confirmation_dialog=False, give_skipped_rewards=False,
                                                 show_join_msg=False, show_icon_override_picker=False)
                    c = si.career_tracker.careers.get(ct.guid64)
                    n = len(ct.start_track.career_levels)
                    _ss.set_track(c, ct.start_track, n - 1, n)
                    real_session, real_host = _ss._session, network._is_host
                    try:
                        if fake:
                            _ss._session = lambda: True
                            network._is_host = False
                        c._promote(1)
                    finally:
                        _ss._session, network._is_host = real_session, real_host
                    out_[label] = {"pending_picker": bool(c._pending_promotion), "track": c.current_track_tuning.__name__,
                                   "user_level": c.user_level}
                    si.career_tracker.remove_career(ct.guid64, post_quit_msg=False)
                res = {"guard": _ss._branch_guard, **out_}
                network._log("opsdev branchguard: {}".format(res))
            elif what == "hhapi":                  # Household methods for adding a Sim (household.py didn't decompile)
                import inspect as _in
                import services as _sv
                hh = _sv.active_household()
                names = [n for n in dir(type(hh)) if "add" in n.lower() or "sim_info" in n.lower()]
                sigs = {}
                for n in names:
                    f = getattr(type(hh), n, None)
                    try:
                        sigs[n] = str(_in.signature(f))
                    except Exception:
                        sigs[n] = "?"
                res = sigs
                network._log("opsdev hhapi: {}".format(sigs))
            elif what in ("birth", "adoptrx"):     # real pregnancy baby -> message -> deleted -> rebuilt from the message
                import services as _sv
                from multimod import birth_sync as _b
                from sims.baby.baby_utils import create_and_place_baby
                _b.install()
                hh = _sv.active_household()
                adults = [x for x in hh.sim_info_gen() if x.is_young_adult_or_older and x.pregnancy_tracker is not None]
                network._log("opsdev birth: household babies now {}".format(
                    [(int(x.sim_id), x.first_name, str(x.age)) for x in hh.sim_info_gen() if x.is_baby]))
                info = {"step": "no adult"}
                if adults:
                    mother = adults[0]
                    partner = adults[1] if len(adults) > 1 else mother
                    tr = mother.pregnancy_tracker
                    tr.start_pregnancy(mother, partner, single_sim_is_allowed=True)
                    tr.create_offspring_data()
                    tr.assign_random_first_names_to_offspring_data()
                    off = next(iter(tr.get_offspring_data_gen()))
                    si = tr.create_sim_info(off)
                    ms = mother.get_sim_instance()
                    create_and_place_baby(si, position=ms.position if ms else None)
                    tr.clear_pregnancy()
                    sid = int(si.sim_id)
                    msg = _b.born_msg(sid, int(mother.sim_id), int(partner.sim_id))
                    if what == "adoptrx":
                        msg["adopted"] = True
                    name1, bass1 = (si.first_name, si.last_name), _sv.object_manager().get(sid) is not None
                    # delete it, as if this PC never had it
                    b = _sv.object_manager().get(sid)
                    if b is not None:
                        b.destroy(source=si, cause="opsdev birth test")
                    si.remove_permanently(household=hh)
                    gone = _sv.sim_info_manager().get(sid) is None
                    ok, why = _b.make_born(msg)
                    si2 = _sv.sim_info_manager().get(sid)
                    parents = []
                    try:
                        parents = [int(x) for x in si2.genealogy.get_parent_sim_ids_gen()]
                    except Exception as e:
                        parents = repr(e)
                    info = {"sent_bytes": len(msg["proto"]), "baby": msg["baby"], "pos": msg["pos"], "name": name1,
                            "bassinet_before": bass1, "deleted": gone, "make": [ok, why],
                            "same_name": si2 is not None and (si2.first_name, si2.last_name) == name1,
                            "in_household": si2 is not None and si2.household is hh,
                            "bassinet_after": _sv.object_manager().get(sid) is not None,
                            "parents": parents, "mother": int(mother.sim_id),
                            "again": _b.make_born(msg)}
                    b = _sv.object_manager().get(sid)
                    if b is not None:
                        b.destroy(source=si2, cause="opsdev birth test cleanup")
                    if si2 is not None:
                        si2.remove_permanently(household=hh)
                res = info
                network._log("opsdev birth: {}".format(info))
            elif what == "death":                  # throwaway Sims: A dies here -> message -> applied to B as another PC would
                import services as _sv
                from multimod import birth_sync as _b
                from sims.sim_spawner import SimSpawner, SimCreator
                from sims.sim_info_types import Age
                from sims.ghost import Ghost
                from interactions.utils.death_enums import DeathType
                from objects.components.types import STORED_SIM_INFO_COMPONENT
                _b.install()
                hh = _sv.active_household()
                me = _sv.active_sim_info()
                pos = me.get_sim_instance().position if me.get_sim_instance() else None
                made = []
                for _i in range(2):
                    infos, _h = SimSpawner.create_sim_infos((SimCreator(age=Age.ADULT),), household=hh, account=hh.account,
                                                           zone_id=_sv.current_zone_id(), creation_source="s4om test")
                    made.append(infos[0])
                a, b = made
                dt = next(t for t in DeathType if int(t) != 0)
                a.death_tracker.set_death_type(dt, process_inventory=False)
                urn = Ghost.create_urnstone(__import__("event_testing.resolver", fromlist=["SingleSimResolver"]).SingleSimResolver(a))
                if pos is not None:
                    urn.move_to(translation=pos)
                msg = _b.died_msg(int(a.sim_id))
                try:
                    network._log("opsdev death: urn {} def {} in_mgr {} stored {} tagged {} location {}".format(
                        urn.id, urn.definition.id, _sv.object_manager().get(urn.id) is not None, urn.get_stored_sim_id(),
                        [int(o.id) for o in _sv.object_manager().get_objects_with_tag_gen(Ghost.URNSTONE_TAG)][:5],
                        urn.position))
                except Exception as e:
                    network._log("opsdev death: urn debug {}".format(e))
                # as another PC: same death for B, B's urn made from A's urn data with a fresh id
                msg_b = dict(msg, sim=int(b.sim_id), urn=dict(msg["urn"], id=0) if msg.get("urn") else None)
                if msg_b["urn"]:
                    import id_generator
                    msg_b["urn"]["id"] = id_generator.generate_object_id()
                ok, why = _b.apply_died(msg_b)
                ub = _b._find_urn(int(b.sim_id))
                info = {"death_type": str(dt), "msg_urn": msg.get("urn"), "a_dead": bool(a.death_type),
                        "apply": [ok, why], "b_dead": bool(b.death_type), "b_in_household": b.household is hh,
                        "b_urn": ub is not None and int(ub.id) == int(msg_b["urn"]["id"]) if msg_b["urn"] else None,
                        "again": _b.apply_died(msg_b)}
                for x in (a, b):
                    u = _b._find_urn(int(x.sim_id))
                    if u is not None:
                        u.destroy(source=x, cause="opsdev death test cleanup")
                    try:
                        x.remove_permanently()
                    except Exception as e:
                        info["cleanup"] = repr(e)
                res = info
                network._log("opsdev death: {}".format(info))
            elif what == "traits":                 # lot traits: a message from another PC sets + applies them here
                import services as _sv
                import sims4.resources as _r
                from multimod import object_state_sync as _o
                zid = int(_sv.current_zone_id())
                before = _o.read_traits(zid)
                mgr = _sv.get_instance_manager(_r.Types.ZONE_MODIFIER)
                pick = next((m for m in mgr.types.values() if not getattr(m, "zone_modifier_locked", False)
                             and int(m.guid64) not in before), None)
                want = (list(before) + [int(pick.guid64)])[-3:]
                _o.on_traits({"zone": zid, "traits": want})
                zm = _sv.get_zone_modifier_service().get_zone_modifiers(zid)
                info = {"before": list(before), "pick": str(pick), "after": list(_o.read_traits(zid)),
                        "applied": pick in zm, "seen": list(_o._traits_seen.get(zid, ()))}
                _o.on_traits({"zone": zid, "traits": list(before)})
                info["restored"] = _o.read_traits(zid) == before and pick not in _sv.get_zone_modifier_service().get_zone_modifiers(zid)
                res = info
                network._log("opsdev traits: {}".format(info))
            elif what == "unlocks":                # a throwaway Sim learns another PC's recipe + named song through sim_state
                import services as _sv
                import sims4.resources as _r
                from multimod import sim_state_sync as _s
                from sims.sim_spawner import SimSpawner, SimCreator
                from sims.sim_info_types import Age
                hh = _sv.active_household()
                infos, _h = SimSpawner.create_sim_infos((SimCreator(age=Age.ADULT),), household=hh, account=hh.account,
                                                       zone_id=_sv.current_zone_id(), creation_source="s4om test")
                x = infos[0]
                info = {}
                try:
                    st = _s.read_state(x)
                    recipes = list(_sv.get_instance_manager(_r.Types.RECIPE).types.values())[:2]
                    extra = [[int(_r.Types.RECIPE), int(recipes[0].guid64), ""],
                             [int(_r.Types.RECIPE), int(recipes[1].guid64), "S4OM Song"]]
                    info.update(before=st.get("unl"), add=[str(r) for r in recipes])
                    _s.process_message(dict(st, unl=list(st.get("unl") or []) + extra, type="sim_state", sim_id=int(x.id)))
                    info["after"] = _s.read_unlocks(x)
                    info["known"] = [x.unlock_tracker.is_unlocked(r) for r in recipes]
                    info["again"] = _s.plan(_s.read_state(x), dict(st, unl=info["after"]))["unlocks"]
                finally:
                    try:
                        x.remove_permanently()
                    except Exception as e:
                        info["cleanup"] = repr(e)
                res = info
                network._log("opsdev unlocks: {}".format(info))
            elif what == "preg":                   # throwaway Sim gets another PC's pregnancy: start, progress, clear
                import services as _sv
                from multimod import sim_state_sync as _s
                from sims.sim_spawner import SimSpawner, SimCreator
                from sims.sim_info_types import Age, Gender
                hh = _sv.active_household()
                infos, _h = SimSpawner.create_sim_infos((SimCreator(age=Age.ADULT, gender=Gender.FEMALE),
                                                         SimCreator(age=Age.ADULT, gender=Gender.MALE)),
                                                        household=hh, account=hh.account,
                                                        zone_id=_sv.current_zone_id(), creation_source="s4om test")
                x, y = infos[0], infos[1]
                info = {}
                try:
                    st = _s.read_state(x)
                    info["before"] = st.get("preg")
                    P = [123456, int(x.id), int(y.id), 0, int(y.id), 6]
                    _s.process_message(dict(st, preg=P, type="sim_state", sim_id=int(x.id)))
                    tr = x.pregnancy_tracker
                    info["start"] = [tr.is_pregnant, _s.read_preg(x), x.has_trait(tr.PREGNANCY_TRAIT)]
                    _s.process_message(dict(st, preg=P[:5] + [10], type="sim_state", sim_id=int(x.id)))
                    info["progress"] = _s.read_preg(x)
                    _s.process_message(dict(st, preg=0, type="sim_state", sim_id=int(x.id)))
                    info["clear"] = [tr.is_pregnant, _s.read_preg(x), x.has_trait(tr.PREGNANCY_TRAIT)]
                finally:
                    for z in (x, y):
                        try:
                            z.remove_permanently()
                        except Exception as e:
                            info["cleanup"] = repr(e)
                res = info
                network._log("opsdev preg: {}".format(info))
            elif what == "life":                   # joiner world-life guard on the real services (joiner faked for one call)
                import services as _sv
                from multimod import session_tweaks as _t
                ok = _t.install_world_life()
                sps = _sv.get_story_progression_service()
                b0 = list(_t._life_blocked)
                old = (network._is_host, network._client_socket)
                try:
                    network._is_host, network._client_socket = False, object()
                    joiner = (sps.story_progression_enabled, )
                    sps.process_action_index(0)
                finally:
                    network._is_host, network._client_socket = old
                res = {"installed": ok, "joiner_enabled": joiner[0], "joiner_skipped": _t._life_blocked[0] - b0[0],
                       "host_enabled": sps.story_progression_enabled}
                network._log("opsdev life: {}".format(res))
            elif what == "hhinv":                  # probe: household inventory ids / data / copy keeps the id?
                import services as _sv
                import build_buy as _bb
                hh = _sv.active_household()
                ids = list(_bb.get_object_ids_in_household_inventory(hh.id) or [])
                info = {"n": len(ids), "ids": ids[:5]}
                if ids:
                    oid = ids[0]
                    d = _bb.get_object_data_from_household_inventory(oid, hh.id)
                    info["data"] = [d.object_id, d.guid, len(d.SerializeToString())] if d is not None else None
                    if d is not None and arg == "cycle":
                        r = _bb.remove_object_from_household_inventory(oid, hh, update_funds=False)
                        info["removed"] = [r, _bb.object_exists_in_household_inventory(oid, hh.id)]
                        c = _bb.copy_objectdata_to_household_inventory(d, hh)
                        ids2 = list(_bb.get_object_ids_in_household_inventory(hh.id) or [])
                        info["copied"] = [c, _bb.object_exists_in_household_inventory(oid, hh.id), len(ids2),
                                          [i for i in ids2 if i not in ids]]
                res = info
                network._log("opsdev hhinv: {}".format(info))
            elif what == "famrx":                  # family_inv receiver: another PC's add + remove of a real inventory object
                import base64 as _b64
                import services as _sv
                import build_buy as _bb
                from multimod import family_inv as _f
                hh = _sv.active_household()
                ids = sorted(_f._ids(hh))
                oid = ids[0]
                b64 = _b64.b64encode(_bb.get_object_data_from_household_inventory(oid, hh.id).SerializeToString()).decode()
                _bb.remove_object_from_household_inventory(oid, hh, update_funds=False)
                info = {"gone_first": oid not in _f._ids(hh)}
                _f.on_msg({"hh": int(hh.id), "add": {str(oid): b64}, "del": []}, 1)
                info["added"] = oid in _f._ids(hh)
                _f.on_msg({"hh": int(hh.id), "add": {str(oid): b64}, "del": []}, 1)
                info["twice_count"] = len(_f._ids(hh)) == len(ids)
                _f.on_msg({"hh": int(hh.id), "add": {}, "del": [oid]}, 1)
                info["removed"] = oid not in _f._ids(hh)
                _f.on_msg({"hh": 1, "add": {str(oid): b64}, "del": []}, 1)
                info["other_hh_ignored"] = oid not in _f._ids(hh)
                _f.on_msg({"hh": int(hh.id), "add": {str(oid): b64}, "del": []}, 1)
                info["restored"] = sorted(_f._ids(hh)) == ids
                res = info
                network._log("opsdev famrx: {}".format(info))
            elif what == "names":                  # throwaway Sim renamed + new voice through a sim_look message
                import base64 as _b64
                import services as _sv
                from multimod import look_sync as _l
                from sims.sim_spawner import SimSpawner, SimCreator
                from sims.sim_info_types import Age
                hh = _sv.active_household()
                infos, _h = SimSpawner.create_sim_infos((SimCreator(age=Age.ADULT),), household=hh, account=hh.account,
                                                       zone_id=_sv.current_zone_id(), creation_source="s4om test")
                x = infos[0]
                info = {}
                try:
                    look = _l.read_look(x)
                    info["before"] = look["names"]
                    names = ["S4OM", "Renamed", 0.25, int(look["names"][3]), 0] + look["names"][5:]
                    look2 = dict(look, names=names)
                    _l.process_message({"type": "sim_look", "sim_id": int(x.id), "fp": _l.fingerprint(look2),
                                        "physique": look["physique"], "skin": look["skin"], "skin_shift": look["skin_shift"],
                                        "current": look["current"], "facial": _b64.b64encode(look["facial"]).decode(),
                                        "outfits": _b64.b64encode(look["outfits"]).decode(), "names": names})
                    info["after"] = _l.read_names(x)
                    info["fp_match"] = _l.fingerprint(_l.read_look(x)) == _l.fingerprint(look2)
                finally:
                    try:
                        x.remove_permanently()
                    except Exception as e:
                        info["cleanup"] = repr(e)
                res = info
                network._log("opsdev names: {}".format(info))
            elif what == "objname":                # another PC renamed a lot object -> object_look with a name
                from multimod import buy_sync as _bs
                obj = next((o for o in _bs._iter_lot_objects() if getattr(o, "name_component", None) is not None), None)
                if obj is None:
                    res = "no object with a name component"
                else:
                    before = _bs._name(obj)
                    _bs.process_message({"type": "object_look", "obj_id": int(obj.id), "name": ["S4OM Name", "S4OM text"]})
                    after = _bs._name(obj)
                    st = _bs._obj_state(obj)
                    _bs.process_message({"type": "object_look", "obj_id": int(obj.id), "name": list(before or ("", ""))})
                    res = {"obj": str(obj), "before": before, "after": after, "state_has_name": st[8] if st else None,
                           "restored": _bs._name(obj) == before}
                network._log("opsdev objname: {}".format(res))
            elif what == "urns":                   # list urns on the lot + whose they are (test leftovers?)
                import services as _sv
                from multimod import buy_sync as _bs
                found = []
                for o in _bs._iter_lot_objects():
                    if "Urnstone" in type(o).__name__ or "urnstone" in str(o).lower():
                        sid = o.get_stored_sim_id() if hasattr(o, "get_stored_sim_id") else None
                        si = _sv.sim_info_manager().get(sid) if sid else None
                        found.append([int(o.id), str(o), sid, str(si) if si else None])
                        if arg == "clean" and sid and si is None:
                            o.destroy(source=o, cause="S4OM test leftover")
                res = found
                network._log("opsdev urns: {}".format(found))
            elif what == "collect":                # inventory_sync adds a collectible -> the family's collection counts it
                import services as _sv
                from multimod import inventory_sync as _iv
                from objects.collection_manager import ObjectCollectionData as _C
                hh = _sv.active_household()
                ct = hh.collection_tracker
                _C.initialize_collection_data()
                pick = next((d for d in _C._COLLECTION_DATA if d not in ct._collections), None)
                sim = _sv.active_sim_info().get_sim_instance()
                items = _iv.collect_inventory(sim)
                want = dict(items)
                want[int(pick)] = want.get(int(pick), 0) + 1
                _iv._apply_inventory(sim, want)
                got = int(pick) in ct._collections
                obj = next((o for o in sim.inventory_component if int(o.definition.id) == int(pick)), None)
                info = {"pick": pick, "in_bag": obj is not None, "collected": got,
                        "owner_ok": obj is not None and obj.household_owner_id == hh.id}
                _iv._apply_inventory(sim, items)                 # take it back out
                ct._collections.pop(int(pick), None)
                info["cleaned"] = _iv.collect_inventory(sim) == items
                res = info
                network._log("opsdev collect: {}".format(info))
            elif what == "itemdata":               # inventory item rebuilt from the owner's save data keeps its state
                import base64 as _b64
                import services as _sv
                from multimod import inventory_sync as _iv
                from objects.system import create_object
                from protocolbuffers import FileSerialization_pb2 as _fs

                def _states(o):
                    sc = getattr(o, "state_component", None)
                    return {type(s).__name__ if not hasattr(s, "__name__") else s.__name__:
                            (v.__name__ if hasattr(v, "__name__") else str(v)) for s, v in (sc.items() if sc else ())}
                sim = _sv.active_sim_info().get_sim_instance()
                before = _iv.collect_inventory(sim)
                src = create_object(int(arg or 33276))
                src.name_component.set_custom_name("S4OM item") if getattr(src, "name_component", None) else None
                sd = src.save_object(_fs.ObjectList().objects)
                b64 = _b64.b64encode(_iv.one_item(sd.SerializeToString())).decode()
                want = dict(before)
                want[int(src.definition.id)] = want.get(int(src.definition.id), 0) + 1
                _iv._apply_inventory(sim, want, {str(int(src.definition.id)): b64})
                copy = next((o for o in sim.inventory_component if int(o.definition.id) == int(src.definition.id)), None)
                info = {"def": str(src.definition), "added": copy is not None,
                        "same_states": copy is not None and _states(copy) == _states(src),
                        "name": getattr(copy, "custom_name", None) if copy else None,
                        "stack": _iv._stack(copy) if copy else None}
                if copy is not None and _states(copy) != _states(src):
                    info["diff"] = {k: (v, _states(copy).get(k)) for k, v in _states(src).items() if _states(copy).get(k) != v}
                _iv._apply_inventory(sim, before)
                src.destroy(source=src, cause="S4OM test")
                info["cleaned"] = _iv.collect_inventory(sim) == before
                res = info
                network._log("opsdev itemdata: {}".format(info))
            elif what == "itemsend":               # main_tick builds item data for a grown inventory
                import services as _sv
                from multimod import inventory_sync as _iv
                sim = _sv.active_sim_info().get_sim_instance()
                items = _iv.collect_inventory(sim)
                got = []
                orig = _iv._broadcast
                _iv._broadcast = lambda sid, it, fv=None, data=None: got.append((sid, sorted(it), sorted((data or {}).keys()),
                                                                               sum(len(v) for v in (data or {}).values())))
                try:
                    _iv._pending[int(sim.sim_info.id)] = (items, [], sorted(int(d) for d in items))
                    _iv.main_tick()
                finally:
                    _iv._broadcast = orig
                res = {"items": items, "sent": got}
                network._log("opsdev itemsend: {}".format(res))
            elif what == "objdata":                # another PC placed a crafted object: object_new + its save data
                import base64 as _b64
                import services as _sv
                import id_generator
                from multimod import buy_sync as _bs
                from protocolbuffers import FileSerialization_pb2 as _fs

                def _states(o):
                    sc = getattr(o, "state_component", None)
                    return {getattr(s, "__name__", str(s)): getattr(v, "__name__", str(v)) for s, v in (sc.items() if sc else ())}
                src = next((o for o in _bs._iter_lot_objects() if getattr(o, arg or "crafting_component", None) is not None), None)
                if src is None:
                    res = "no crafted object on the lot"
                else:
                    sd = src.save_object(_fs.ObjectList().objects)
                    rid = id_generator.generate_object_id()
                    p = src.position
                    _bs.process_message({"type": "object_new", "obj_id": rid, "def_id": int(src.definition.id),
                                         "x": p.x + 1.0, "y": p.y, "z": p.z, "rot": 0.0, "level": 0, "_waited": True,
                                         "data": _b64.b64encode(sd.SerializeToString()).decode()})
                    new = _bs._local_obj(rid)
                    cs, cn = _states(src), (_states(new) if new else {})
                    res = {"src": str(src), "made": new is not None, "same_states": cs == cn,
                           "diff": {k: (v, cn.get(k)) for k, v in cs.items() if cn.get(k) != v},
                           "crafter": [str(getattr(src.crafting_component, "_crafting_process", None) and
                                           src.crafting_component._crafting_process.crafter_sim_id)]
                           if hasattr(src.crafting_component, "_crafting_process") else None,
                           "pos_ok": new is not None and abs(new.position.x - (p.x + 1.0)) < 0.01}
                    if new is not None:
                        new.destroy(source=new, cause="S4OM test")
                    _bs._remote_ids.pop(rid, None)
                network._log("opsdev objdata: {}".format(res))
            elif what == "objinv":                 # fridge/bookcase: host contents applied on a (faked) joiner + a joiner's up on the host
                import base64 as _b64
                from multimod import obj_inv_sync as _o, inventory_sync as _iv
                from objects.system import create_object
                from protocolbuffers import FileSerialization_pb2 as _fs
                cons = list(_o._containers())
                wid, obj = next(((w, c) for w, c in cons if "fridge" in str(c).lower()), cons[0] if cons else (None, None))
                if obj is None:
                    res = "no container on the lot"
                else:
                    before = _iv.collect_inventory(obj)
                    src = create_object(int(arg or 33276))
                    d = int(src.definition.id)
                    b64 = _b64.b64encode(_iv.one_item(src.save_object(_fs.ObjectList().objects).SerializeToString())).decode()
                    src.destroy(source=src, cause="S4OM test")
                    more = dict(before)
                    more[d] = more.get(d, 0) + 1
                    old = network._is_host
                    try:
                        network._is_host = False
                        _o.on_msg({"obj": wid, "items": more, "data": {str(d): b64}})
                        j_add = _iv.collect_inventory(obj) == more
                        _o.on_msg({"obj": wid, "items": before, "data": {}})
                        j_back = _iv.collect_inventory(obj) == before
                    finally:
                        network._is_host = old
                    try:
                        network._is_host = True
                        _o.on_up({"obj": wid, "items": more, "data": {str(d): b64}}, 1)
                        h_up = _iv.collect_inventory(obj) == more
                        _o.on_up({"obj": wid, "items": before, "data": {}}, 1)
                    finally:
                        network._is_host = old
                    res = {"obj": str(obj), "n_containers": len(cons), "joiner_add": j_add, "joiner_back": j_back,
                           "host_up": h_up, "restored": _iv.collect_inventory(obj) == before}
                network._log("opsdev objinv: {}".format(res))
            elif what == "twins":                  # mirrored-interaction objects: link instead of copy, both orders
                import time as _t
                import id_generator
                from multimod import buy_sync as _bs
                from objects.system import create_object
                spot = next(iter(_bs._iter_lot_objects()))
                p = spot.position
                D = int(arg or 8493)                   # IngredientTray_Veg
                info = {}
                _bs.poll_once()                        # baseline
                _bs._baseline_done = True
                # A) ours first (our interaction made it), then the owner's object_new arrives
                a = create_object(D)
                a.location = _bs._location(p.x + 0.3, p.y, p.z, 0.0, 0)
                _bs.poll_once()
                info["A_born"] = int(a.id) in _bs._born
                ra = id_generator.generate_object_id()
                n0 = len(_bs._iter_lot_objects())
                _bs.process_message({"type": "object_new", "obj_id": ra, "def_id": D, "x": p.x + 0.5, "y": p.y,
                                     "z": p.z, "rot": 0.0, "level": 0, "_waited": True})
                info["A_linked"] = _bs._remote_ids.get(ra) == int(a.id)
                info["A_no_copy"] = len(_bs._iter_lot_objects()) == n0
                # B) the owner's object_new first (copy made), then our interaction makes ours
                rb = id_generator.generate_object_id()
                _bs.process_message({"type": "object_new", "obj_id": rb, "def_id": D, "x": p.x - 0.3, "y": p.y,
                                     "z": p.z, "rot": 0.0, "level": 0, "_waited": True})
                copy = _bs._local_obj(rb)
                info["B_copy"] = copy is not None and int(copy.id) in _bs._copies
                b = create_object(D)
                b.location = _bs._location(p.x - 0.5, p.y, p.z, 0.0, 0)
                _bs.poll_once()
                _bs.data_tick()
                info["B_relinked"] = _bs._remote_ids.get(rb) == int(b.id)
                cid = int(copy.id) if copy is not None else 0
                info["B_copy_gone"] = all(int(o.id) != cid for o in _bs._iter_lot_objects()) or copy is None
                _bs.poll_once()
                info["B_no_del_sent"] = cid not in _bs._suppress
                for o in (a, b):
                    o.destroy(source=o, cause="S4OM test")
                for r in (ra, rb):
                    _bs._remote_ids.pop(r, None)
                _bs.poll_once()
                res = info
                network._log("opsdev twins: {}".format(info))
            elif what == "slots":                  # object_new / object_pos with parent + slot land in that slot
                import id_generator
                from multimod import buy_sync as _bs, session_tweaks as _t
                from objects.system import create_object
                D = int(arg or 98932)                 # a fruit cake
                info = {}
                target = None
                for o in _bs._iter_lot_objects():
                    try:
                        for rs in o.get_runtime_slots_gen():
                            if rs.empty and not rs.decorative:
                                target = (o, rs)
                                break
                    except Exception:
                        continue
                    if target:
                        break
                if target is None:
                    res = "no empty slot on the lot"
                else:
                    par, rs = target
                    rid = id_generator.generate_object_id()
                    p = rs.position
                    _bs.process_message({"type": "object_new", "obj_id": rid, "def_id": D, "x": p.x, "y": p.y, "z": p.z,
                                         "rot": 0.0, "level": 0, "_waited": True, "parent": int(par.id),
                                         "slot": int(rs.slot_name_hash)})
                    o = _bs._local_obj(rid)
                    info["parent"] = str(par)
                    info["slotted"] = o is not None and o.parent is par
                    st = _bs._obj_state(o) if o is not None else None
                    info["state_slot"] = st[9] if st else None
                    info["moved_when_parent_moves"] = _bs._moved(st, (st[0] + 1.0,) + st[1:]) if st else None
                    if o is not None:
                        o.destroy(source=o, cause="S4OM test")
                    _bs._remote_ids.pop(rid, None)
                # spawner guard on a faked joiner
                _t.install_world_life()
                from objects.components.spawner_component import SpawnerComponent
                old = (network._is_host, network._client_socket)
                try:
                    network._is_host, network._client_socket = False, object()
                    b0 = _t._life_blocked[2]
                    SpawnerComponent._create_object_on_ground(None, None, 1, 0, False)
                    info["spawner_blocked"] = _t._life_blocked[2] - b0
                finally:
                    network._is_host, network._client_socket = old
                res = info
                network._log("opsdev slots: {}".format(info))
            elif what == "syncstart":              # a live session (any way it began) starts position/money/mood sync
                from multimod import money_sync as _m, sync as _sy, mood_sync as _mo
                import threading as _th, time as _t
                old = (network._is_host, network._clients, network._client_socket)
                before = (_sy._sync_running, _m._running, _mo._mood_sync_running)
                try:
                    network._is_host, network._clients = True, {}
                    network._ensure_sync()
                    alone = _sy._sync_running
                    network._clients = {99: None}
                    network._ensure_sync()
                    _t.sleep(0.3)
                    res = {"before": before, "host_alone": alone,
                           "with_joiner": (_sy._sync_running, _m._running, _mo._mood_sync_running),
                           "threads": len(_th.enumerate())}
                finally:
                    network._is_host, network._clients, network._client_socket = old
                    _sy._sync_running = False
                    _m._running = False
                    _mo._mood_sync_running = False
                network._log("opsdev syncstart: {}".format(res))
            elif what == "moneyloop":              # is the money send loop running (and position sync)
                from multimod import money_sync as _m, sync as _sy
                import threading as _th
                res = {"money_running": _m._running, "last": _m._last_funds, "sync_running": getattr(_sy, "_sync_running", None),
                       "threads": sorted({t.name for t in _th.enumerate()})[:20]}
                network._log("opsdev moneyloop: {}".format(res))
            elif what == "picks":                  # pick / text / multi-picker results of a forwarded pop-up go to its owner
                import services as _sv
                from multimod import dialog_router as _dr
                from protocolbuffers import Dialog_pb2 as _D
                sent = []
                old_route, old_ip = _dr._route, None
                _dr._route = lambda m: sent.append(m)
                svc = _sv.ui_dialog_service()
                if getattr(type(svc).dialog_text_input, "__name__", "") != "wrapped":   # mp_hot: hooks are from the old copy
                    type(svc)._s4om_patched = False
                    _dr._installed = False
                    _dr.install()
                try:
                    _dr._shown_remote[990001] = (5, 77)
                    a = svc.dialog_pick_result(990001, ("123", "456"), ingredient_check=None, prepped_ingredient_check=None)
                    import sims4.commands as _c
                    b = svc.dialog_text_input(990001, "name", "Bobby")
                    rd = svc.get_dialog(990001)
                    item = _D.MultiPickerResponse()
                    c = rd.multi_picker_result(item) if rd is not None else None
                    _dr._shown_remote.pop(990001, None)
                    d = svc.get_dialog(990001)
                    # applying one on this PC (no such dialog here): no error, not sent on
                    n = len(sent)
                    _dr._apply_extra({"call": "dialog_text_input", "dialog_id": 424242,
                                      "kw": {"text_input_name": "name", "text_input_value": "x"}})
                    res = {"pick": a, "text": b, "multi": c, "gone_after": d is None, "echo": len(sent) - n,
                           "sent": [(m["call"], m["to"], m["dialog_id"], m["kw"]) for m in sent],
                           "hooked": [getattr(type(svc), n_).__name__ for n_ in ("dialog_pick_result", "dialog_text_input", "get_dialog")]}
                finally:
                    _dr._route = old_route
                    _dr._shown_remote.pop(990001, None)
                network._log("opsdev picks: {}".format(res))
            elif what == "plainpop":               # which dialog messages can be forwarded
                from multimod import dialog_router as _dr
                from protocolbuffers import Dialog_pb2 as _D, UI_pb2 as _U
                from ui.ui_dialog_picker import UiMapViewPicker as _MV
                res = {"dialog": _dr.plain_dialog(_D.UiDialogMessage()), "mapview": _dr.plain_dialog(_U.ShowMapView()),
                       "plex": _dr.plain_dialog(_U.ShowPlexView()), "respond": callable(getattr(_MV, "respond", None))}
                network._log("opsdev plainpop: {}".format(res))
            elif what == "skewer":                 # Sims a joiner can be moved to (same-Sim fix)
                import services as _sv
                from multimod import desync_repair as _dsr
                hh = _sv.active_household()
                raw = [(str(si.sim_id)[-6:], si.is_instanced(), si.is_human, si.get_is_enabled_in_skewer(consider_active_sim=False))
                       for si in hh.sim_info_gen()]
                res = {"raw": raw, "order": [s[-6:] for s in _dsr._household_on_lot()]}
                network._log("opsdev skewer: {}".format(res))
            elif what == "affs":                   # why mirrored eat/read/throw-away/collect-dish fail (12-12)
                import services as _sv, sims4.resources as _r
                mgr = _sv.get_instance_manager(_r.Types.INTERACTION)
                names = ["generic_consume_food", "book_read", "Throw_Away_Indoor_DumpInto", "Throw_Away_Outdoor",
                         "Collect_Dish", "Collect_Dish_Continuation", "autonomous_ObjectPicker_CollectDishes",
                         "toilet-flush", "seating_Sit", "sim_Chat", "generic_food_Grab", "toilet-use-sitting",
                         "sink_washDish_After_Eat_Counter", "cake_Grab", "coffeeMaker_Grab"]
                found = {}
                for a in mgr.types.values():
                    if a.__name__ in names:
                        found[a.__name__] = a
                res = {}
                for n in names:
                    a = found.get(n)
                    if a is None:
                        res[n] = "missing"
                        continue
                    res[n] = {"mro": [k.__name__ for k in a.__mro__[:4]],
                              "user": getattr(a, "allow_user_directed", None), "auto": getattr(a, "allow_autonomous", None),
                              "carry": str(getattr(a, "carry_target", None))[:40],
                              "cont": bool(getattr(a, "_is_continuation", False)) if hasattr(a, "_is_continuation") else None,
                              "target_type": str(getattr(a, "target_type", ""))[:40],
                              "guid": getattr(a, "guid64", None)}
                for n, v in res.items():
                    network._log("opsdev affs: {} {}".format(n, v))
            elif what == "pushtest_clear":
                import services as _sv
                from interactions.interaction_finisher import FinishingType
                n = 0
                for s_ in _sv.active_household().instanced_sims_gen():
                    for si in list(s_.queue):
                        if getattr(si.affordance, "__name__", "") in ("generic_food_Grab", "generic_consume_food", "book_read",
                                                                      "Throw_Away_Indoor_DumpInto", "Collect_Dish", "toilet-flush"):
                            si.cancel(FinishingType.USER_CANCEL, cancel_reason_msg="S4OM rig test cleanup")
                            n += 1
                network._log("opsdev pushtest_clear: {} cancelled".format(n))
                res = None
            elif what == "tstates":                # receiver side of 'states with the action' on a real plate
                import services as _sv, sims4.resources as _r
                from interactions.context import InteractionContext, QueueInsertStrategy
                from interactions.priority import Priority
                from multimod import object_state_sync as _oss, interaction_sync as _isy
                mgr = _sv.get_instance_manager(_r.Types.INTERACTION)
                cons = next(a for a in mgr.types.values() if a.__name__ == "generic_consume_food")
                me = _sv.client_manager().get_first_client().active_sim
                other = [s for s in _sv.active_household().instanced_sims_gen() if s is not me][-1]
                bowl = next(o for o in _sv.object_manager().get_all() if "Food_PokeBowl" in str(o))
                before = _oss.all_states(bowl)
                cstate = next(st for st, v in bowl.state_component.items() if st.__name__ == "Consumable")
                full = next(v for v in cstate.values if "empty" not in v.__name__.lower())
                sender = dict(before)
                sender[str(int(cstate.guid64))] = int(full.guid64)
                ctx = InteractionContext(other, InteractionContext.SOURCE_SCRIPT, Priority.High, insert_strategy=QueueInsertStrategy.NEXT)
                t0 = cons.test(target=bowl, context=ctx)
                n = _oss.set_states(bowl, sender)
                t1 = cons.test(target=bowl, context=ctx)
                back = _oss.set_states(bowl, before)
                res = {"n_states": len(before), "refused_before": str(t0)[:90], "state_refusal": _isy.state_refusal(type("E", (), {"test_result": t0, "__bool__": lambda s: False})()),
                       "set": n, "after": str(t1)[:60], "full_value": full.__name__, "restored": back}
                network._log("opsdev tstates: {}".format(res))
            elif what == "contcheck":              # which running actions are the game's own follow-up steps
                import services as _sv
                from interactions.base.interaction import Interaction as _I
                res = {"cls": [n for n in dir(_I) if "contin" in n.lower() or "group" in n.lower()][:30]}
                for s_ in _sv.active_household().instanced_sims_gen():
                    for si in list(s_.si_state) + list(s_.queue):
                        res[str(getattr(si.affordance, "__name__", si))[:40] + "@" + str(s_.first_name)] = {
                            "id": si.id, "group": getattr(si, "group_id", None),
                            "cont_id": getattr(si, "continuation_id", None),
                            "is_cont": getattr(si, "is_continuation", None) if not callable(getattr(si, "is_continuation", None)) else "fn",
                            "src": str(getattr(getattr(si, "context", None), "source", ""))[:30]}
                for k, v in res.items():
                    network._log("opsdev contcheck: {} {}".format(k, v))
                res = None
            elif what == "dupcheck":               # a mirrored action the Sim already does here is skipped
                import services as _sv
                from multimod import interaction_sync as _isy
                me = _sv.client_manager().get_first_client().active_sim
                res = {}
                for s_ in _sv.active_household().instanced_sims_gen():
                    for si in list(s_.si_state):
                        res[str(si.affordance.__name__)[:30] + "@" + s_.first_name] = (
                            _isy.already_doing(s_, si.affordance, si.target), _isy.is_continuation(si))
                    if s_ is not me and "dup_sent" not in res:
                        si = next((x for x in s_.si_state if getattr(x.target, "id", 0) and not getattr(x.target, "is_sim", False)), None)
                        if si is not None:
                            res["dup_sent"] = si.affordance.__name__
                            _isy.process_message({"sim_id": int(s_.sim_info.id), "affordance": int(si.affordance.guid64),
                                                  "target_id": int(si.target.id), "cont": True})
                for k, v in res.items():
                    network._log("opsdev dupcheck: {} {}".format(k, v))
                res = None
            elif what == "relstuck":               # a relationship value the game won't keep is not set again and again
                import services as _sv
                from multimod import relationship_sync as _rs
                sims = list(_sv.active_household().sim_info_gen())
                a, b = sims[0], sims[1]
                tr = a.relationship_tracker
                tracks, bits = _rs._read_relationship(a, b)
                g = next(iter(tracks)) if tracks else None
                res = {"pair": (a.first_name, b.first_name), "track": g}
                if g is not None:
                    tt = _sv.get_instance_manager(__import__("sims4.resources").resources.Types.STATISTIC).get(int(g))
                    before = tr.get_relationship_score(b.sim_id, track=tt)
                    was_host = network._is_host
                    network._is_host = False
                    try:
                        _rs._stuck.pop((a.sim_id, b.sim_id, str(g)), None)
                        _rs.process_message({"sim_a": a.sim_id, "sim_b": b.sim_id, "tracks": {g: 1000.0}, "bits": list(bits)})
                        res["after_1"] = tr.get_relationship_score(b.sim_id, track=tt)
                        res["held"] = (a.sim_id, b.sim_id, str(g)) in _rs._stuck
                        _rs.process_message({"sim_a": a.sim_id, "sim_b": b.sim_id, "tracks": {g: 1000.0}, "bits": list(bits)})
                    finally:
                        network._is_host = was_host
                        tr.set_relationship_score(b.sim_id, float(before), track=tt)
                        _rs._stuck.pop((a.sim_id, b.sim_id, str(g)), None)
                    res["before"] = before
                    res["restored"] = tr.get_relationship_score(b.sim_id, track=tt)
                network._log("opsdev relstuck: {}".format(res))
                res = None
            elif what == "relbit":                 # bit removed + added through the joiner path; has_bit agrees
                import services as _sv, sims4.resources as _r
                from multimod import relationship_sync as _rs
                sims = list(_sv.active_household().sim_info_gen())
                a, b = sims[0], sims[1]
                tr = a.relationship_tracker
                tracks, bits = _rs._read_relationship(a, b)
                res = {"bits": list(bits)}
                if bits:
                    g = bits[0]
                    bit = _sv.get_instance_manager(_r.Types.RELATIONSHIP_BIT).get(int(g))
                    was_host = network._is_host
                    network._is_host = False
                    try:
                        _rs.process_message({"sim_a": a.sim_id, "sim_b": b.sim_id, "tracks": {}, "bits": [x for x in bits if x != g]})
                        res["removed"] = not tr.has_bit(b.sim_id, bit)
                        res["held_after_remove"] = (a.sim_id, b.sim_id, "-" + g) in _rs._stuck
                        _rs.process_message({"sim_a": a.sim_id, "sim_b": b.sim_id, "tracks": {}, "bits": list(bits)})
                        res["back"] = bool(tr.has_bit(b.sim_id, bit))
                    finally:
                        network._is_host = was_host
                        if not tr.has_bit(b.sim_id, bit):
                            tr.add_relationship_bit(b.sim_id, bit, force_add=True)
                    res["final_same"] = _rs._read_relationship(a, b)[1] == bits
                network._log("opsdev relbit: {}".format(res))
                res = None
            elif what == "srfcheck":               # 12-12 floors in positions: the game calls work (nothing moved)
                import services as _sv
                from multimod import walk as _w
                me = _sv.client_manager().get_first_client().active_sim
                cur = me.routing_surface
                k = _w.surface_key(cur)
                up = _w.surface_from_key([k[0] + 1, k[1]], cur)
                same = _w.surface_from_key(list(k), cur)
                loc = me.location.clone(translation=me.position, routing_surface=up)
                _log("srfcheck: mine {} | up {} -> {} ({}) | same is current {} | clone on up {}".format(
                    k, [k[0] + 1, k[1]], _w.surface_key(up), type(up).__name__, same is cur,
                    _w.surface_key(loc.routing_surface)))
                res = None
            elif what == "sittest":                # why a mirrored seating_Sit is refused (game test only, nothing runs)
                import services as _sv, sims4.resources as _r
                from interactions.context import InteractionContext, QueueInsertStrategy
                from interactions.priority import Priority
                mgr = _sv.get_instance_manager(_r.Types.INTERACTION)
                sit = next((a for a in mgr.types.values() if a.__name__ == "seating_Sit"), None)
                me = _sv.client_manager().get_first_client().active_sim
                others = [s for s in _sv.active_household().instanced_sims_gen() if s is not me]
                res = {"aff": str(sit), "sims": [str(s.first_name) for s in others]}
                seats = []
                for o in _sv.object_manager().get_all():
                    if getattr(o, "is_sim", False):
                        continue
                    try:
                        if sit is not None and sit in tuple(o.super_affordances()):
                            seats.append(o)
                    except Exception:
                        continue
                res["seats"] = len(seats)
                for s_ in others[:2]:
                    ctx = InteractionContext(s_, InteractionContext.SOURCE_SCRIPT, Priority.High, insert_strategy=QueueInsertStrategy.NEXT)
                    for o in seats[:6]:
                        r = sit.test(target=o, context=ctx)
                        res["{}@{}".format(s_.first_name, str(o)[:28])] = str(r)[:160]
                for k, v in res.items():
                    network._log("opsdev sittest: {} {}".format(k, v))
                res = None
            elif what == "clockcheck":
                import services as _sv
                ts = _sv.time_service()
                network._log("opsdev clockcheck: ticks {} speed {} paused {}".format(
                    ts.sim_now.absolute_ticks(), _sv.game_clock_service().clock_speed,
                    [str(r)[:70] for r in _sv.game_clock_service().game_speed_requests_gen()][:6]))
                res = None
            elif what.startswith("pushtest"):      # push a mirrored action on a non-active Sim, log the game's answer
                import services as _sv, sims4.resources as _r
                from interactions.context import InteractionContext, QueueInsertStrategy
                from interactions.priority import Priority
                mgr = _sv.get_instance_manager(_r.Types.INTERACTION)
                me = _sv.client_manager().get_first_client().active_sim
                _others = [s for s in _sv.active_household().instanced_sims_gen() if s is not me]
                other = (_others[-1] if what.endswith("2") else _others[0]) if _others else None
                what = what.rstrip("2")
                bymame = {a.__name__: a for a in mgr.types.values()}
                objs = list(_sv.object_manager().get_all())
                def _find(word):
                    return next((o for o in objs if word.lower() in str(getattr(o.definition, "name", "") or o).lower()), None)
                tests = [("generic_food_Grab", "Food_"), ("generic_consume_food", "Food_"), ("book_read", "book"),
                         ("Throw_Away_Indoor_DumpInto", "trash"), ("Collect_Dish", "Food_"), ("toilet-flush", "toilet")]
                res = {"sim": str(other)[:40]}
                for aname, word in tests:
                    a = bymame.get(aname)
                    tgt = _find(word)
                    if a is None or tgt is None or other is None:
                        res[aname] = "no aff/target ({}, {})".format(a is not None, tgt is not None)
                        continue
                    ctx = InteractionContext(other, InteractionContext.SOURCE_SCRIPT, Priority.High,
                                             insert_strategy=QueueInsertStrategy.NEXT)
                    try:
                        if what == "pushtest_test":
                            r = a.test(target=tgt, context=ctx)
                        elif what == "pushtest_exec":
                            from interactions.aop import AffordanceObjectPair
                            r = AffordanceObjectPair(a, tgt, a, None).execute(ctx)
                        elif what == "pushtest_state":
                            r = [str(getattr(si, "affordance", si).__name__) + ":" + str(getattr(si, "_finisher", "")) [:0]
                                 for si in list(other.si_state)] + ["queue:"] + [str(getattr(si, "affordance", si).__name__) for si in list(other.queue)]
                            res["state"] = r
                            break
                        else:
                            r = other.push_super_affordance(a, tgt, ctx)
                        res[aname] = "{} -> {}".format(str(tgt)[:30], str(r)[:220])
                    except Exception as e:
                        res[aname] = "error {}".format(e)
                for k, v in res.items():
                    network._log("opsdev {}: {} {}".format(what, k, v))
            elif what == "owner":                  # who a pop-up about an object goes to (drag-to-sell, inventory)
                import services as _sv
                from multimod import dialog_router as _dr
                me = _sv.client_manager().get_first_client().active_sim
                D = type("D", (), {})
                def _own(o):
                    d = D(); d.owner = o
                    return _dr.owner_sim_id(d)
                res = {"sim": _own(me) == me.sim_id, "none": _own(None)}
                lot_obj = next((o for o in _sv.object_manager().get_all()
                                if getattr(o, "live_drag_component", None) is not None and not getattr(o, "is_sim", False)
                                and o.inventoryitem_component is not None and not o.is_in_inventory()), None)
                if lot_obj is not None:
                    comp = lot_obj.live_drag_component
                    res["obj"] = str(lot_obj)[:60]
                    res["idle_by_id"] = _own(lot_obj) == lot_obj.id
                    from server.live_drag_tuning import LiveDragState as _LDS
                    old_state = comp._live_drag_state
                    try:
                        comp._live_drag_state = _LDS.LIVE_DRAGGING
                        res["dragging_here"] = _own(lot_obj) is None
                    finally:
                        comp._live_drag_state = old_state
                inv = me.inventory_component
                item = next(iter(inv), None) if inv is not None else None
                if item is not None:
                    res["inv_item"] = str(item)[:60]
                    res["inv_is_sims"] = _own(item) == me.sim_id
                    res["inv_owner"] = str(getattr(item.inventoryitem_component.get_inventory(), "owner", None))[:60]
                network._log("opsdev owner: {}".format(res))
            elif what == "cook":                   # mirrored cook start with a recipe that needs ingredients
                import services as _sv
                from multimod import interaction_sync as _is
                from crafting.crafting_interactions import StartCraftingMixin
                me = _sv.client_manager().get_first_client().active_sim
                pick = None
                for o in _sv.object_manager().get_valid_objects_gen():
                    if getattr(o, "is_sim", False):
                        continue
                    try:
                        affs = o.super_affordances()
                    except Exception:
                        continue
                    for a in affs:
                        if isinstance(a, type) and issubclass(a, StartCraftingMixin) and hasattr(a, "on_choice_selected"):
                            for r in getattr(a, "recipes", ()) or ():
                                if (arg and str(int(r.guid64)) == str(arg)) or (not arg and getattr(r, "use_ingredients", None)
                                                                                and getattr(r, "all_ingredients_required", False)):
                                    pick = r
                                    break
                        if pick:
                            break
                    if pick:
                        break
                if pick is None:
                    res = "no ingredient recipe on this lot"
                else:
                    _is._begin_craft(me.sim_info.id, int(pick.guid64))
                    q = [type(s_).__name__ for s_ in list(me.queue)] + [type(s_).__name__ for s_ in me.si_state.sis_actor_gen()]
                    res = {"recipe": pick.__name__, "queued": q[:6]}
                    from interactions.interaction_finisher import FinishingType as _FT
                    for s_ in list(me.queue) + list(me.si_state.sis_actor_gen()):
                        if "craft" in type(s_).__name__.lower() or "cook" in type(s_).__name__.lower() or "recipe" in type(s_).__name__.lower():
                            try:
                                s_.cancel(_FT.USER_CANCEL, "s4om test")
                            except Exception:
                                pass
                network._log("opsdev cook: {}".format(res))
            elif what == "defs":                   # names of definition ids (comma list in arg)
                import services as _sv
                names = {}
                for d in str(arg or "").split(","):
                    try:
                        df = _sv.definition_manager().get(int(d))
                        names[d] = (df.name if df else None, df.cls.__name__ if df else None)
                    except Exception as e:
                        names[d] = repr(e)
                res = names
                network._log("opsdev defs: {}".format(names))
            elif what == "staterefresh":           # joiner-only broken/dirty state put back by the host's minute refresh
                from multimod import object_state_sync as _o, buy_sync as _bs
                cand = None
                for o in _bs._iter_lot_objects():
                    st = _o.read_states(o)
                    sc = getattr(o, "state_component", None)
                    for sg in st:
                        state = next((s_ for s_ in sc.keys() if str(int(s_.guid64)) == sg), None) if sc else None
                        others = [v for v in getattr(state, "values", ()) if int(v.guid64) != st[sg]] if state else []
                        if others:
                            cand = (o, state, others[0], st)
                            break
                    if cand:
                        break
                if cand is None:
                    res = "no object with a changeable state"
                else:
                    o, state, other, st = cand
                    o.set_state(state, other)
                    drifted = _o.read_states(o) != st
                    _o.process_message({"type": "object_state", "batch": {str(int(o.id)): st}})
                    res = {"obj": str(o), "state": state.__name__, "drifted": drifted, "fixed": _o.read_states(o) == st,
                           "again_changes": _o._apply_states(int(o.id), st)}
                network._log("opsdev staterefresh: {}".format(res))
            elif what == "firehost":               # host: a fire sends fire_new, the list, and fire_out when it goes
                import services as _sv
                from multimod import fire_sync as _f, buy_sync as _bs
                _f.install()
                svc = _sv.get_fire_service()
                spot = next(iter(_bs._iter_lot_objects()))
                sent = []
                real_send = _f._send
                _f._send = lambda m: sent.append(m)
                old = (network._is_host, network._clients)
                try:
                    network._is_host, network._clients = True, {99: None}
                    svc.spawn_fire_at_object(spot)
                    _f._last_list = 0
                    _f.tick()
                    svc.kill()
                finally:
                    network._is_host, network._clients = old
                    _f._send = real_send
                res = {"sent": [(m["type"], m.get("id"), len(m.get("fires") or ())) for m in sent],
                       "after_kill": len(svc._fire_objects or ())}
                network._log("opsdev firehost: {}".format(res))
            elif what == "fire":                   # joiner: own fire -> request; host fire mirrored; out -> gone
                import services as _sv
                from multimod import fire_sync as _f, buy_sync as _bs
                _f.install()
                svc = _sv.get_fire_service()
                spot = next((o for o in _bs._iter_lot_objects() if "fridge" in str(o).lower()), None) or                     next(iter(_bs._iter_lot_objects()))
                sent = []
                real_send = _f._send
                _f._send = lambda m: sent.append(m)
                old = (network._is_host, network._client_socket)
                info = {}
                try:
                    network._is_host, network._client_socket = False, object()
                    svc.spawn_fire_at_object(spot)
                    info["joiner_own_fire"] = [len(svc._fire_objects or ()), [m["type"] for m in sent]]
                    req = next((m for m in sent if m["type"] == "fire_req"), None)
                    if req:
                        _f.on_msg(dict(req, type="fire_new", id=424242))
                        fires = list(svc._fire_objects or ())
                        info["mirrored"] = [len(fires), 424242 in _f._map,
                                            any(int(o.id) == _f._map.get(424242) for o in _bs._iter_lot_objects())]
                        _f.on_msg({"type": "fire_list", "fires": []})
                        info["list_empty_put_out"] = [len(svc._fire_objects or ()), 424242 in _f._map]
                finally:
                    network._is_host, network._client_socket = old
                    _f._send = real_send
                    svc.kill()
                info["after_kill"] = len(svc._fire_objects or ())
                res = info
                network._log("opsdev fire: {}".format(info))
            elif what == "deathguard":             # DeathSuperInteraction.test on a non-owned Sim, faked joiner -> refused
                import services as _sv
                from multimod import birth_sync as _b
                from interactions.utils.death_interactions import DeathSuperInteraction
                from interactions.context import InteractionContext
                from interactions.priority import Priority
                _b._install_death_guard()
                act = _sv.active_sim_info()
                other = next((x for x in _sv.active_household().sim_info_gen() if x is not act and x.is_instanced()), None)
                aff = next((a for a in _sv.get_instance_manager(__import__("sims4.resources", fromlist=["Types"]).Types.INTERACTION).types.values()
                            if isinstance(a, type) and issubclass(a, DeathSuperInteraction) and getattr(a, "death_info", None)), None)
                info = {"guard": getattr(DeathSuperInteraction, "_s4om_guard", False), "aff": str(aff), "other": str(other)}
                if other is not None and aff is not None:
                    sim = other.get_sim_instance()
                    ctx = InteractionContext(sim, InteractionContext.SOURCE_SCRIPT, Priority.High)
                    info["alone"] = str(aff.test(target=sim, context=ctx))[:80]
                    old = (network._is_host, network._client_socket)
                    try:
                        network._is_host, network._client_socket = False, object()
                        info["joiner"] = str(aff.test(target=sim, context=ctx))[:80]
                    finally:
                        network._is_host, network._client_socket = old
                res = info
                network._log("opsdev deathguard: {}".format(info))
            elif what == "sickguard":
                from multimod import sim_state_sync as _s
                _s._install_sick_guard()
                from sickness.sickness_service import SicknessService
                import services as _sv
                svc = _sv.get_sickness_service()
                act = _sv.active_sim_info()
                me = next((x for x in _sv.active_household().sim_info_gen() if x is not act), act)
                old = (network._is_host, network._client_socket)
                try:                                  # a joiner with nobody's Sim: host's Sim -> skipped
                    network._is_host, network._client_socket = False, object()
                    r = SicknessService.make_sick(svc, me) if not _s._owns_si(me) else "owned"
                finally:
                    network._is_host, network._client_socket = old
                res = {"guard": getattr(SicknessService.make_sick, "_s4om", False), "joiner_call": str(r),
                       "sick_after": me.current_sickness is not None if hasattr(me, "current_sickness") else None}
                network._log("opsdev sickguard: {}".format(res))
            elif what == "sick":                   # throwaway Sim gets another PC's illness + diagnosis, then cured; guard check
                import services as _sv
                from multimod import sim_state_sync as _s
                from sims.sim_spawner import SimSpawner, SimCreator
                from sims.sim_info_types import Age
                hh = _sv.active_household()
                infos, _h = SimSpawner.create_sim_infos((SimCreator(age=Age.ADULT),), household=hh, account=hh.account,
                                                       zone_id=_sv.current_zone_id(), creation_source="s4om test")
                x = infos[0]
                info = {}
                try:
                    st = _s.read_state(x)
                    allsk = list(_s._manager("SICKNESS").types.values())
                    info["n_sickness"] = len(allsk)
                    info["tracker"] = x.sickness_tracker is not None
                    network._log("opsdev sick kinds: {}".format([(k.__name__, bool(getattr(k, "symptoms", None))) for k in allsk][:30]))
                    sk = next((k for k in allsk if getattr(k, "symptoms", None) and k.__name__.lower().startswith("sickness")), None)                         or next((k for k in allsk if hasattr(k, "apply_to_sim_info") and not hasattr(k, "symptoms")), None)
                    sym = list(getattr(sk, "symptoms", ()) or ())[:1]
                    S = [int(sk.guid64), True, [int(y.guid64) for y in sym], [], [], []]
                    info.update(before=st.get("sick"), sickness=str(sk))
                    _s.process_message(dict(st, sick=S, type="sim_state", sim_id=int(x.id)))
                    info["set"] = _s.read_sick(x)
                    _s.process_message(dict(st, sick=0, type="sim_state", sim_id=int(x.id)))
                    info["clear"] = _s.read_sick(x)
                    _s._install_sick_guard()
                    from sickness.sickness_service import SicknessService
                    info["guard"] = getattr(SicknessService.make_sick, "_s4om", False)
                finally:
                    try:
                        x.remove_permanently()
                    except Exception as e:
                        info["cleanup"] = repr(e)
                res = info
                network._log("opsdev sick: {}".format(info))
            elif what == "work":                   # off-lot Sim follows another PC's go-to-work / back-home, no loop
                import services as _sv
                from multimod import sim_state_sync as _s
                from sims.sim_spawner import SimSpawner, SimCreator
                from sims.sim_info_types import Age
                hh = _sv.active_household()
                infos, _h = SimSpawner.create_sim_infos((SimCreator(age=Age.ADULT),), household=hh, account=hh.account,
                                                       zone_id=_sv.current_zone_id(), creation_source="s4om test")
                x = infos[0]
                info = {}
                try:
                    cm = _s._manager("CAREER")
                    ct = next((c for c in cm.types.values() if "adult_" in c.__name__.lower() and "career_adult" in c.__name__.lower()
                               and "freelance" not in c.__name__.lower() and "parttime" not in c.__name__.lower()
                               and "npc" not in c.__name__.lower() and (not arg or arg.lower() in c.__name__.lower())), None)
                    x.career_tracker.add_career(ct(x), show_confirmation_dialog=False, user_level_override=1,
                                                give_skipped_rewards=False, show_join_msg=False, show_icon_override_picker=False)
                    g = int(ct.guid64)
                    c = x.career_tracker.careers.get(g)
                    st = _s.read_state(x)
                    info.update(career=ct.__name__, before=st.get("at_work"))
                    _s._work_tries.clear()
                    _s.process_message(dict(st, at_work=[g], type="sim_state", sim_id=int(x.id)))
                    info["go"] = [_s.read_state(x).get("at_work"), bool(c.currently_at_work), getattr(c, "_rabbit_hole_id", None) is not None]
                    st2 = _s.read_state(x)
                    _s.process_message(dict(st2, at_work=[], type="sim_state", sim_id=int(x.id)))
                    info["back"] = [_s.read_state(x).get("at_work"), bool(c.currently_at_work)]
                    # a "back" that can't take (forced at work again) stops after WORK_TRIES
                    c._at_work = True
                    n = 0
                    for i in range(6):
                        c._at_work = True
                        before = len(_s._work_tries)
                        _s.process_message(dict(st2, at_work=[], type="sim_state", sim_id=int(x.id)))
                        n += 0 if c.currently_at_work else 1
                    info["back_tries_taken"] = n
                    c._at_work = False
                finally:
                    try:
                        x.remove_permanently()
                    except Exception as e:
                        info["cleanup"] = repr(e)
                res = info
                network._log("opsdev work: {}".format(info))
            elif what == "milestones":             # a throwaway Sim gets another PC's milestone through sim_state
                import services as _sv
                from multimod import sim_state_sync as _s
                from sims.sim_spawner import SimSpawner, SimCreator
                from sims.sim_info_types import Age
                hh = _sv.active_household()
                infos, _h = SimSpawner.create_sim_infos((SimCreator(age=Age.ADULT),), household=hh, account=hh.account,
                                                       zone_id=_sv.current_zone_id(), creation_source="s4om test")
                x = infos[0]
                info = {}
                try:
                    tr = x.developmental_milestone_tracker
                    st = _s.read_state(x)
                    mgr = _s._manager("DEVELOPMENTAL_MILESTONE")
                    pick = next((m for m in mgr.types.values() if tr is not None and not m.repeatable
                                 and tr.is_milestone_valid_for_sim(m) and not tr.is_milestone_unlocked(m)), None)
                    info.update(tracker=tr is not None, before=st.get("ms"), pick=str(pick))
                    if pick is not None:
                        _s.process_message(dict(st, ms=list(st.get("ms") or []) + [int(pick.guid64)],
                                                type="sim_state", sim_id=int(x.id)))
                        info["unlocked"] = tr.is_milestone_unlocked(pick)
                        info["after"] = _s.read_milestones(x)
                        info["again"] = _s.plan(_s.read_state(x), dict(st, ms=info["after"]))["milestones"]
                finally:
                    try:
                        x.remove_permanently()
                    except Exception as e:
                        info["cleanup"] = repr(e)
                res = info
                network._log("opsdev milestones: {}".format(info))
            elif what == "savecheck2":
                import os as _os
                path, before = _st.get("savecheck", (None, 0))
                res = (True, path, _os.path.getmtime(path) > before if path and _os.path.exists(path) else None)
            elif what == "clubs":                  # club_sync round trip: edit, members, create+delete, gathering
                from multimod import club_sync as _c
                svc = _c._svc()
                n0 = len(list(svc.clubs))
                club = next((c for c in svc.clubs if len(c.members) >= 2), None)
                if club is None:
                    res = (False, "no club with 2+ members", n0)
                else:
                    orig = _c._save(club)
                    d0 = _c._digest(orig)
                    p = _c._proto()
                    p.CopyFrom(orig)
                    p.name = "S4OM test club"
                    drop = p.members[-1]
                    del p.members[-1]
                    _c._apply_sets([p.SerializeToString()], svc)
                    edited = (str(club._name), len(club.members), drop in [m.sim_id for m in club.members])
                    _c._apply_sets([orig.SerializeToString()], svc)
                    back = (_c._digest(_c._save(club)) == d0, len(club.members))
                    q = _c._proto()
                    q.CopyFrom(orig)
                    q.club_id = orig.club_id + 7
                    q.name = "S4OM copy"
                    made = _c._apply_sets([q.SerializeToString()], svc)
                    n1 = len(list(svc.clubs))
                    gone = _c._apply_dels([q.club_id], svc)
                    g = None
                    if arg == "gather":
                        svc.start_gathering(club, zone_id=_c._zone(), ignore_zone_validity=True)
                        g1 = _c.gathering_ids()
                        gg = svc.clubs_to_gatherings_map.get(club)
                        if gg is not None:
                            gg._self_destruct()
                        g = (g1, _c.gathering_ids())
                    res = (True, int(club.club_id), n0, edited, back, made, n1, gone, len(list(svc.clubs)), g)
            elif what == "dust":
                from multimod import object_state_sync as _o
                res = (True, _o._dust_commodity(), _o.read_dust())
            elif what == "favs":                   # inventory favourites read/apply on the active Sim
                from multimod import inventory_sync as _inv
                sims = _inv._iter_sims()
                sim = next((s for s in sims if len(s.inventory_component)), None)
                if sim is None:
                    res = (False, "no Sim with items", len(sims))
                else:
                    first = next(iter(sim.inventory_component))
                    before = _inv.collect_favs(sim)
                    _inv._apply_favs(sim, before + [int(first.definition.id)])
                    mid = _inv.collect_favs(sim)
                    _inv._apply_favs(sim, before)
                    res = (True, sim.sim_info.id, before, mid, _inv.collect_favs(sim))
            elif what == "lamp":                   # read/set a real lamp's colour + intensity via buy_sync
                from multimod import buy_sync as _bs
                lamp = next((o for o in _bs._iter_lot_objects() if getattr(o, "lighting_component", None)), None)
                before = _bs._light(lamp) if lamp else None
                got = _bs._apply_look(lamp, None, None, (0xFF2040C0, 0.35)) if lamp else None
                res = (bool(lamp), getattr(lamp, "id", None), before, got, _bs._light(lamp) if lamp else None,
                       _bs._obj_state(lamp)[7:] if lamp else None)
            elif what == "loopgrab":               # production ring -> kept here (as a peer would get them)
                from multimod import build_ops as _bo
                ops, over = _bo.read_ring()
                _st["loop"] = _st.get("loop", []) + [(k, b) for c, k, b in ops if c]
                res = (True, "{} kept ({} total), overrun {}".format(len(ops), len(_st["loop"]), over))
            elif what == "loopapply":              # feed kept op <i> through build_ops.on_message
                from multimod import build_ops as _bo
                k, b = _st["loop"][int(arg or 0)]
                before = _bo._st["applied"], _bo._st["failed"]
                _bo.on_message({"type": "build_op", "op": b[8:], "zone": k, "seq": 1, "pid": 7}, 7)
                res = (True, "applied/failed {} -> {}".format(before, (_bo._st["applied"], _bo._st["failed"])),
                       lot_state())
            elif what == "unhookold":              # restore the dev sent-hook left in multimod.build_ops._st
                import sys as _sys
                old = getattr(_sys.modules.get("multimod.build_ops"), "_st", {})
                if old.get("sobj") and old.get("svt"):
                    _ct().c_void_p.from_address(old["sobj"]).value = old["svt"]
                    res = (True, "restored {:x}".format(old["sobj"]))
                else:
                    res = (False, "nothing to restore")
            elif what == "sess":
                s, why = zone_session()
                res = (bool(s), why, hex(s or 0),
                       hex(_ct().c_void_p.from_address(s).value - sim_base() + SIM_PREFERRED) if s else "")
            elif what == "veh":                    # mp_ops veh on | veh
                res = (True, hex(veh_on())) if arg == "on" else (True, veh_last())
            elif what == "xsent":                  # mp_ops xsent <n>: run a sent op like redo does
                ops = _st.get("slast") or []
                i = int(arg or 0)
                res = exec_op(ops[i]["op"]) if i < len(ops) else (False, "no op {}".format(i))
            elif what == "rsent":                  # mp_ops rsent <n>: replay a sent op as a request
                ops = _st.get("slast") or []
                i = int(arg or 0)
                res = replay(ops[i]["op"][8:], 0) if i < len(ops) else (False, "no op {}".format(i))
            elif what == "replay":
                ops = _st.get("last") or []
                i = int(arg or 0)
                res = replay(ops[i]["op"], ops[i]["int"]) if i < len(ops) else (False, "no op {}".format(i))
            else:
                ops = captured()
                if ops:
                    _st["last"] = ops
                for i, o in enumerate(ops):
                    network._log("build_ops: op {} len {} begin {} int {} session {:x} | {}".format(
                        i, o["len"], o["begin"], o["int"], o["session"], o["op"][:160].hex()))
                res = (True, "{} new ops".format(len(ops)))
            network._log("build_ops: {} -> {}".format(what, res))
            out(str(res))
        except Exception as e:
            network._log("build_ops: {} failed: {}".format(what, e))
            out("failed: {}".format(e))
except Exception:
    pass
