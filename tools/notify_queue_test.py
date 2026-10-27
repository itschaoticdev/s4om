# -*- coding: utf-8 -*-
"""Pop-ups are spaced out and repeats dropped (network.notif_enqueue / notif_next)."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402
t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import network as n  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


q, recent = [], {}
check("first text queued", n.notif_enqueue(q, recent, "A", 100.0))
check("same text again right away dropped", not n.notif_enqueue(q, recent, "A", 101.0) and q == ["A"])
check("same text after the window is queued again", n.notif_enqueue(q, recent, "A", 120.0))
q, recent = [], {}
for i, txt in enumerate("ABCDEFG"):
    n.notif_enqueue(q, recent, txt, 100.0 + i)
check("long backlog keeps only the latest few", q == ["D", "E", "F", "G"])
q = ["A", "B"]
check("shown at once when nothing was shown lately", n.notif_next(q, 0.0, 100.0) == "A")
check("the next one waits for the gap", n.notif_next(q, 100.0, 101.0) is None and q == ["B"])
check("...and comes after it", n.notif_next(q, 100.0, 102.6) == "B" and q == [])
check("empty -> nothing", n.notif_next([], 0.0, 999.0) is None)
from multimod import reload_service as rs  # noqa: E402
check("hot reload: only plain module names", rs.hot_source("lot_live", "C:/s") is not None
      and rs.hot_source("../x", "C:/s") is None and rs.hot_source("a.b", "C:/s") is None and rs.hot_source("", "C:/s") is None)
print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
