# -*- coding: utf-8 -*-
"""build_ops pure parts: byte patterns, address finding, the capture stub, ring reading, session rules."""
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402
t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import build_ops as b  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("{} {}".format("PASS" if ok else "FAIL", name))


rx = b.pattern_regex("4883..20c3")
check("pattern wildcard matches", rx.match(bytes.fromhex("4883ec20c3")) is not None)
check("pattern rejects other bytes", rx.match(bytes.fromhex("4883ec21c3")) is None)
check("pattern '..' matches a newline byte", rx.match(bytes.fromhex("48830a20c3")) is not None)
check("pattern length", b.pattern_len("4883..20c3") == 5)

# executor excerpt: mov rcx,[rip+0x7165c4] at va 0x1000 ... mov r8d,0x2c2
code = b"\x90" * 8 + b"\x48\x8b\x0d" + struct.pack("<i", 0x100) + b"\x90" * 6 + b"\x41\xb8\xc2\x02\x00\x00"
check("zone global from the 0x2C2 send", b.find_zone_global(code, 0x1000) == 0x1000 + 8 + 7 + 0x100)
check("no 0x2C2 -> None", b.find_zone_global(b"\x90" * 32, 0x1000) is None)

ctor = b"\x90" * 4 + b"\x48\x8d\x05" + struct.pack("<i", 0x10) + b"\x90" * 3 + b"\x48\x8d\x05" + struct.pack("<i", -0x20)
check("second vtable of the stream ctor", b.find_stream_vt(ctor, 0x2000) == 0x2000 + 14 + 7 - 0x20)

ex = b"\x90" * 0x45 + b"\xe8" + struct.pack("<i", 0x100) + b"\xe8" + struct.pack("<i", -0x50) + b"\x90" * 0x40
got = b.call_targets(ex, 0x3000)
check("call targets in the executor's head", got[:2] == [0x3000 + 0x4A + 0x100, 0x3000 + 0x4F - 0x50])

stub = b.sent_stub(0x1111, 0x22220000, 0x33333333)
check("stub filters on 0x2C2", stub.startswith(b"\x41\x81\xf8\xc2\x02\x00\x00\x0f\x85"))
check("stub jumps on to the original", stub.endswith(b"\x48\xb8" + struct.pack("<Q", 0x33333333) + b"\xff\xe0"))
body_len = struct.unpack_from("<i", stub, 9)[0]
check("jne skips exactly the copy", 13 + body_len == len(stub) - 12)

raw = struct.pack("<IIQQQ", 5, 5, 0xABC, 0, 0) + b"hello" + b"\0" * 10
check("slot parsed", b.parse_slot(raw) == (True, 0xABC, b"hello"))
raw = struct.pack("<IIQQQ", 3, 9, 1, 0, 0) + b"abc"
check("cut op = incomplete", b.parse_slot(raw)[0] is False)

r, over = b.ring_range(0, 10)
check("ring: all new", list(r) == list(range(10)) and not over)
r, over = b.ring_range(5, 5 + b.CAP_N + 3)
check("ring: overrun noticed, newest kept", over and len(r) == b.CAP_N)

b._st.update(streamed=3, dirty=False, peer_fail=False)
check("clean session", b.session_clean())
b._st["dirty"] = True
check("dirty session -> whole lot", not b.session_clean())
b._st.update(dirty=False, streamed=0)
check("nothing streamed -> whole lot", not b.session_clean())

from multimod import buy_sync  # noqa: E402
made = {11: (500, 1.0, 0.0, 2.0, 0), 12: (500, 9.0, 0.0, 9.0, 0), 13: (777, 1.1, 0.0, 2.0, 0)}
check("op-made door matched by def + spot", buy_sync.match_op_made(made, 500, 1.2, 0.0, 2.1) == 11)
check("other def never matched", buy_sync.match_op_made(made, 777, 9.0, 0.0, 9.0) is None)
check("too far -> no match (create it)", buy_sync.match_op_made(made, 500, 3.0, 0.0, 2.0) is None)
check("already mapped object skipped", buy_sync.match_op_made(made, 500, 1.0, 0.0, 2.0, taken={11: 1}) is None)

# 12-26: a whole lot already sent covers the ops before it - no second lot seconds later
check("op type for the log", b.op_type(bytes.fromhex("78563412ff")) == "12345678" and b.op_type(b"a") == "?")
check("covered: older or same op", b.fail_is_covered(6, 6) and b.fail_is_covered(5, 6))
check("not covered: later op / no number", not b.fail_is_covered(7, 6) and not b.fail_is_covered(None, 6))


class _Net:
    _my_player_id, _is_host, logs = 0, True, []

    @classmethod
    def _log(cls, m):
        cls.logs.append(m)


import time as _time  # noqa: E402
from multimod import lot_live as ll  # noqa: E402
real_net, real_send, real_conn, real_place = b.network, ll.send, b._connected, b._placing
sends = []
b.network = _Net
ll.send = lambda *a, **k: sends.append(1) or True
b._connected = lambda: True
b._placing = lambda: False


def fail(seq):
    b.on_message({"type": "build_op_fail", "builder": 0, "seq": seq, "why": "the game refused it"}, 1)


def fresh():
    del sends[:]
    b._st.update(sent=True, building=False, dirty=False, seq=6, streamed=6, covered=0, held=False,
                 peer_fail=False, last_stream=_time.time(), last_fallback=0.0, stair_guard=True)


b.read_ring = lambda: ([], False)
fresh(); fail(6); b.tick()
check("no whole lot went yet -> one is sent", len(sends) == 1)
fail(5); b._st["last_fallback"] = 0.0; b.tick()
check("a late fail of an op that lot has -> no second one", len(sends) == 1)
fresh(); fail(3); b.lot_sent(); b.tick()
check("fail before build exit, lot sent at exit -> not twice", not sends)
fresh(); b.lot_sent(); fail(6); b.tick()
check("fail after build exit, lot sent at exit -> not twice", not sends)
b._st["seq"] = 7; fail(7); b.tick()
check("an op after that lot fails -> sent", len(sends) == 1)
fresh(); fail(3); b.lot_sent(); b.lot_not_placed(); b.tick()
check("the lot was refused -> one more try", len(sends) == 1)
b.lot_not_placed(); b._st["last_fallback"] = 0.0; b.tick()
check("refused again -> no loop", len(sends) == 1)
fresh(); b.lot_sent(); b.lot_not_placed(); b.tick()
check("lot refused, no op had failed -> as before, nothing", not sends)
b.network, ll.send, b._connected, b._placing = real_net, real_send, real_conn, real_place

print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
