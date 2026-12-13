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

# 12-13: S4OM build differences (hello/welcome "build")
B = lobby.build_note
check("same S4OM build -> silent", B("d6912244b187", "D6912244B187", "Ani") == "")
check("source tree / empty -> silent", B("d6912244b187", "", "Ani") == "" and B("", "abc123abc123", "Ani") == ""
      and B("", None, "Ani") == "")
o = B("d6912244b187", None, "Ani")
check("no build field = older than 0.7.6.68", "Ani runs an older S4OM (before 0.7.6.68)" in o and "s4om.gg" in o)
check("joiner: host older", B("d6912244b187", None, "the host", mine_is_joiner=True).startswith("The host runs an older S4OM"))
h = B("d6912244b187", "9a4e6ec16105", "Ani")
check("host told who differs, short ids", "Ani" in h and "9a4e6e" in h and "d69122" in h and "restart the game" in h)
j = B("9a4e6ec16105", "d6912244b187", "the host", mine_is_joiner=True)
check("joiner told the host differs", j.startswith("The host runs another S4OM build") and "d69122" in j)
r = B("9a4e6ec16105", "d6912244b187", "Ani", "0.7.6.68")
check("update already downloaded -> just restart", "0.7.6.68 is already downloaded here" in r)
from multimod import update_check
update_check._state.pop("installed", None)
check("nothing installed -> ''", update_check.installed_version() == "")
update_check._state["installed"] = "0.7.6.68"
check("installed version reported", update_check.installed_version() == "0.7.6.68" and lobby._restart_version() == "0.7.6.68")
update_check._state.pop("installed", None)
calls = []
def fake_installer(pending, log):
    return True
update_check._state["pending"] = ({"mod_version": "0.7.6.69"}, b"", "x")
update_check.clear_pending = lambda *a, **k: None
update_check.on_lot(lambda *a, **k: None, installer=fake_installer)
check("on_lot install records the version", update_check.installed_version() == "0.7.6.69")
update_check._state.pop("installed", None)
print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
