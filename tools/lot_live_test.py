# -*- coding: utf-8 -*-
"""lot_live pure parts: which Tray files are a new lot, file-name safety, object matching."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402
t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import lot_live  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("{} {}".format("PASS" if ok else "FAIL", name))


A = "0x0fac17625ffa0022"
before = ["0x00000000!0x0acc174eb8ae01dc.blueprint", "0x00000002!0x0acc174eb8ae01dc.trayitem"]
after = before + ["0x00000000!%s.blueprint" % A, "0x00000002!%s.trayitem" % A, "0x00000003!%s.bpi" % A,
                  "notes.txt"]
got = lot_live.new_lot_files(before, after)
check("new lot found by its tray id", list(got) == [A[2:]] and len(got[A[2:]]) == 3)
check("half-written lot (no trayitem yet) ignored",
      lot_live.new_lot_files(before, before + ["0x00000000!%s.blueprint" % A]) == {})
check("nothing new -> nothing", lot_live.new_lot_files(before, before) == {})
check("safe name", lot_live.safe_name("0x00000003!%s.bpi" % A))
check("path tricks refused", not lot_live.safe_name("..\..\Mods\evil.ts4script")
      and not lot_live.safe_name("0x00000003!%s.bpi/../x" % A) and not lot_live.safe_name(None))
host = [(1, 50, 0.0, 0.0, 0.0), (2, 50, 3.0, 0.0, 0.0), (3, 77, 1.0, 0.0, 1.0)]
local = [(91, 50, 3.02, 0.0, 0.0), (92, 50, 0.01, 0.0, 0.0), (93, 77, 1.0, 0.0, 1.0), (94, 77, 9.0, 0.0, 9.0)]
m = lot_live.match_objects(host, local)
check("same type + nearest spot", m == {1: 92, 2: 91, 3: 93})
check("too far -> not matched", lot_live.match_objects([(5, 77, 50.0, 0, 50.0)], local) == {})
check("each local object used once",
      lot_live.match_objects([(1, 50, 0, 0, 0), (2, 50, 0, 0, 0)], [(9, 50, 0, 0, 0)]) == {1: 9})
check("the .trayitem is written last",
      lot_live.write_order(["0x00000002!%s.trayitem" % A, "0x00000000!%s.blueprint" % A, "0x00000003!%s.bpi" % A])[-1]
      .endswith(".trayitem"))
check("others keep a stable order",
      lot_live.write_order(["b.bpi", "a.bpi", "c.trayitem"]) == ["a.bpi", "b.bpi", "c.trayitem"])
check("a player can't force re-syncs back to back",
      lot_live.may_fallback(0.0, 100.0) and not lot_live.may_fallback(100.0, 130.0) and lot_live.may_fallback(100.0, 161.0))
own = ["0x00000000!0xAAAAAAAAAAAAAAAA.blueprint", "0x00000002!0xAAAAAAAAAAAAAAAA.bpi",
       "0x00000002!0xAAAAAAAAAAAAAAAA.trayitem", "0x00000003!0xAAAAAAAAAAAAAAAA.bpi"]
host = ["0x00000000!0xBBBBBBBBBBBBBBBB.blueprint", "0x00000002!0xBBBBBBBBBBBBBBBB.bpi",
        "0x00000002!0xBBBBBBBBBBBBBBBB.trayitem", "0x00000003!0xBBBBBBBBBBBBBBBB.bpi", "0x00000103!0xBBBBBBBBBBBBBBBB.bpi"]
sw = lot_live.swap_targets(host, own)
check("swap: blueprint + bpi content goes into our item's files",
      sw == {"0x00000000!0xBBBBBBBBBBBBBBBB.blueprint": "0x00000000!0xAAAAAAAAAAAAAAAA.blueprint",
             "0x00000002!0xBBBBBBBBBBBBBBBB.bpi": "0x00000002!0xAAAAAAAAAAAAAAAA.bpi",
             "0x00000003!0xBBBBBBBBBBBBBBBB.bpi": "0x00000003!0xAAAAAAAAAAAAAAAA.bpi"})
check("swap: our .trayitem is never overwritten, unmatched files skipped",
      not any(v.endswith(".trayitem") for v in sw.values()) and "0x00000103!0xBBBBBBBBBBBBBBBB.bpi" not in sw)
print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
