# -*- coding: utf-8 -*-
"""A host's save never overwrites a different save of the same name on the joiner's PC."""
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


L = lobby.landing_name
check("nothing there -> same name", L("Slot_00000001.save", None, "aa", []) == "Slot_00000001.save")
check("different save, same name -> a free slot, never the same",
      L("Slot_00000001.save", "bb", "aa", ["Slot_00000001.save"]) == "Slot_00000100.save")
check("skips slots already taken",
      L("Slot_00000001.save", "bb", "aa", ["slot_00000100.save", "Slot_00000101.save"]) == "Slot_00000102.save")
check("identical save -> nothing to write", L("Slot_00000001.save", "aa", "aa", ["Slot_00000001.save"]) is None)
check("S4OM's own sync slot is replaced", L("Slot_0000ff40.save", "bb", "aa", []) == "Slot_0000ff40.save")
n1 = lobby.s4om_slot_name("Kam", "Slot_00000002.save")
check("host save gets an S4OM-only slot", lobby.is_s4om_slot(n1) and n1 != "Slot_00000002.save")
check("same host + save -> same slot (re-sync updates in place)", n1 == lobby.s4om_slot_name("kam", "slot_00000002.save"))
check("different host or save -> different slot",
      n1 != lobby.s4om_slot_name("Chaotic", "Slot_00000002.save") and n1 != lobby.s4om_slot_name("Kam", "Slot_00000003.save"))
check("the game's own sequential slots are not S4OM slots",
      not lobby.is_s4om_slot("Slot_00000001.save") and not lobby.is_s4om_slot("Slot_00000002.save"))
check("S4OM slot is updated in place, a player's own is not",
      L(n1, "bb", "aa", [n1]) == n1 and L("Slot_00000002.save", "bb", "aa", ["Slot_00000002.save"]) != "Slot_00000002.save")
print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
