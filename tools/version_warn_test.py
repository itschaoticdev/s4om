# -*- coding: utf-8 -*-
"""Mismatched Sims 4 builds get a plain warning (host and joiner)."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402
t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import lobby  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


N = lobby.game_version_note
check("same build -> silent", N("1.128.90.1030", "1.128.90.1030", "Ani") == "")
check("old mod sends no build -> silent", N("1.128.90.1030", None, "Ani") == "" and N("", "1.1.1.1", "Ani") == "")
h = N("1.128.90.1030", "1.127.1.1", "Ani")
check("host is told who is behind", "Ani" in h and "1.127.1.1" in h and "1.128.90.1030" in h)
j = N("1.127.1.1", "1.128.90.1030", "the host", mine_is_joiner=True)
check("joiner is told to update", "Update The Sims 4" in j and "1.128.90.1030" in j)

print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
