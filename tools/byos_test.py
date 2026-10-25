# -*- coding: utf-8 -*-
"""Bring-your-own-Sim: reading a Library household (byos.py pure helpers).
Run:  python tools/byos_test.py   (Python 3.7)"""
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import byos  # noqa: E402

raw = open(os.path.join(HERE, "fixtures", "tray_french.householdbinary"), "rb").read()

print("-- a real Library household")
check("household name", byos.household_name(raw) == "French")
sims = byos.tray_sims(raw)
check("one Sim, with id + name", len(sims) == 1 and sims[0]["first"] == "jdjdjdjdjdj"
      and sims[0]["last"] == "French" and sims[0]["id"] == 855709555711934488)
check("family bytes found", len(byos.family_bytes(raw)) == 6603)

print("-- junk is refused, not crashed on")
for label, junk in (("empty", b""), ("tiny", b"\x02\x00"), ("random", os.urandom(300)),
                    ("cut short", raw[:2000])):
    try:
        byos.family_bytes(junk)
        bad = byos.tray_sims(junk) is None
    except ValueError:
        bad = True
    except Exception:
        bad = False
    check("{} -> ValueError".format(label), bad)

print("-- the Library listing")
d = tempfile.mkdtemp()
shutil.copy(os.path.join(HERE, "fixtures", "tray_french.householdbinary"), os.path.join(d, "0x0!0x1.householdbinary"))
open(os.path.join(d, "0x0!0x2.householdbinary"), "wb").write(b"broken")
lib = byos.library(d)
check("good household listed, broken one skipped", len(lib) == 1 and lib[0]["household"] == "French")

print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
