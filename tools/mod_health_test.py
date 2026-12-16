"""mod_health: script mods that failed to load (12-12). Report lines copied from live logs."""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import two_process_test as t  # noqa: E402

t._install_game_stubs()
sys.path.insert(0, t.SRC)

from multimod import mod_health as mh  # noqa: E402

PASS = FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", name)


def rep(sid, path, msg, exc):
    return ("<report><version>2</version><sessionid>{0}</sessionid><type>desync</type><categoryid>utils.py:120"
            "</categoryid><desyncid>{0}</desyncid><desyncdata>  Failure: '{1}' ({2}) &#13;&#10;     {3} ({4}: {3})"
            "&#13;&#10;Traceback (most recent call last):&#13;&#10;  File \"T:\\InGame\\Gameplay\\Scripts\\Core\\"
            "sims4\\importer\\utils.py\", line 120, in import_modules_by_path</desyncdata></report>").format(
        sid, path, path.replace("/", "."), msg, exc)


S4CL = rep("A1", "tfl_travel_mod_scripts/interactions/arrival_scenario_events",
           "No module named 'sims4communitylib'", "ModuleNotFoundError")
S4CL2 = rep("A1", "other_mod/main", "No module named 'sims4communitylib.utils.common_log_registry'",
            "ModuleNotFoundError")
MCCC = rep("A1", "mc_career", "cannot import name 'genealogy_caching' from 'sims.genealogy_tracker' "
           "(C:\\Program Files\\EA Games\\The Sims 4\\Data\\Simulation\\Gameplay\\simulation.zip\\sims\\"
           "genealogy_tracker.pyc)", "ImportError")
OWN = rep("A1", "midnitetech_careers/Career_Tags", "No module named 'midnitetech_careers.Career_Tags'",
          "ModuleNotFoundError")
OWN2 = rep("A1", "midnitetech_careers/Career_Uniforms", "No module named 'midnitetech_careers.Career_Uniforms'",
           "ModuleNotFoundError")
JUNK = rep("A1", "sims4multiplayer/lib/google/protobuf/internal/__pycache__/encoder.cpython-312",
           "No module named 'sims4multiplayer.lib.google'", "ModuleNotFoundError")
S4MP = rep("A1", "sims4multiplayer/main", "boom", "RuntimeError")
MACJUNK = rep("A1", "__MACOSX/MyMod/._main", "No module named '__MACOSX'", "ModuleNotFoundError")
WW = rep("A1", "wickedwhims_extra/x", "No module named 'wickedwhims.nudity.business'", "ModuleNotFoundError")
BAD = rep("A1", "weird_mod/core", "division by zero", "ZeroDivisionError")
OLD = rep("OLD", "stale_mod/x", "No module named 'sims4communitylib'", "ModuleNotFoundError")
NOT_IMPORT = ("<report><sessionid>A1</sessionid><categoryid>state.py:3005</categoryid><desyncdata>Exception "
              "while running a tick (ValueError: bad)</desyncdata></report>")

# 1. Parsing
f = mh.failures([S4CL, MCCC, NOT_IMPORT, "<?xml version=\"1.0\" ?><root>", "</root>"])
check("two failures parsed", len(f) == 2)
check("session id", f and f[0][0] == "A1")
check("path", f and f[0][1] == "tfl_travel_mod_scripts/interactions/arrival_scenario_events")
check("message", f and f[0][2] == "No module named 'sims4communitylib'")
check("exc type", f and f[0][3] == "ModuleNotFoundError")
check("ImportError message keeps its path parens", len(f) == 2 and f[1][3] == "ImportError"
      and "genealogy_caching" in f[1][2])
# Entities written as "&#13; &#10;" (seen in some logs) parse too.
check("spaced entities", len(mh.failures([S4CL.replace("&#13;&#10;", "&#13; &#10;")])) == 1)

# 2. Classify
check("needs S4CL", mh.classify("tfl/x", "No module named 'sims4communitylib'", "ModuleNotFoundError")
      == (mh.NEEDS, "sims4communitylib"))
check("needs WW", mh.classify("wickedwhims_extra/x", "No module named 'wickedwhims.nudity.business'",
                              "ModuleNotFoundError") == (mh.NEEDS, "wickedwhims"))
check("own part missing", mh.classify("midnitetech_careers/Career_Tags",
                                      "No module named 'midnitetech_careers.Career_Tags'",
                                      "ModuleNotFoundError") == (mh.MISSING, ""))
check("outdated", mh.classify("mc_career", "cannot import name 'x' from 'sims.y'", "ImportError")
      == (mh.OUTDATED, ""))
check("broken", mh.classify("weird_mod/core", "division by zero", "ZeroDivisionError") == (mh.BROKEN, ""))

# 3. Summarize
check("__MACOSX leftovers are not a failed mod", mh.summarize(mh.failures([MACJUNK])) == {})
fails = mh.failures([OLD, S4CL, S4CL2, MCCC, OWN, OWN2, JUNK, S4MP, WW, BAD])
sid = mh.current_session(fails)
check("current session = last report's", sid == "A1")
s = mh.summarize(fails, sid)
check("old run's report left out", "stale_mod" not in s)
check("pycache junk + other MP left out", not any("sims4multiplayer" in k for k in s))
check("one entry per mod", list(s.keys()) == ["tfl_travel_mod_scripts", "other_mod", "MC Command Center",
                                              "midnitetech_careers", "WickedWhims", "weird_mod"])
check("kinds", s["MC Command Center"] == (mh.OUTDATED, "") and s["midnitetech_careers"] == (mh.MISSING, "")
      and s["other_mod"] == (mh.NEEDS, "sims4communitylib") and s["WickedWhims"] == (mh.MISSING, "") and s["weird_mod"] == (mh.BROKEN, ""))
check("no session filter keeps old", "stale_mod" in mh.summarize(fails))
check("empty", mh.summarize([]) == {} and mh.current_session([]) is None)

own = mh.failures([rep("A1", "ctypes/macholib/dyld", "No module named 'ctypes.macholib'", "ModuleNotFoundError"),
                   rep("A1", "multimod/x", "boom", "RuntimeError")])
check("S4OM's own packages never blamed", mh.summarize(own, "A1") == {})

mc = mh.failures([rep("A1", n, "cannot import name 'x' from 'sims.y'", "ImportError")
                  for n in ("mc_career", "mc_cas_dlg", "mc_cmd_center")])
check("MCCC parts = one mod", mh.summarize(mc, "A1") == {"MC Command Center": (mh.OUTDATED, "")})
check("mod names", mh.mod_name("WickedWhims_v172") == "WickedWhims" and mh.mod_name("turbolib2") == "TurboLib"
      and mh.mod_name("my_mod") == "my_mod")

# 3b. Loose .py mods: the game names them by full path (12-15: mod health said "C: (needs Utilities)")
base = r"C:\Users\<user>\Documents\Electronic Arts\De Sims 4\Mods\Sims4CommunityLibrary-3.23\Scripts"
loose = mh.failures([rep("L1", base + r"\compile\compile", "No module named 'Utilities'", "ModuleNotFoundError"),
                     rep("L1", base + r"\__init__", "No module named 'Scripts'", "ModuleNotFoundError")])
check("loose path from Mods", mh.loose_path("C:/x/The Sims 4/Mods/A/b/c") == ("A/b/c", True)
      and mh.loose_path("mymod/core") == ("mymod/core", False) and mh.loose_path("D:/a/b/c")[1])
check("source folder spotted", mh.is_source("S4CL-3.23/Scripts/compile/compile") and mh.is_source("x-master/y")
      and not mh.is_source("my_mod/core"))
ls = mh.summarize(loose, "L1")
check("loose source: named by its folder, not 'C:'", ls == {"Sims 4 Community Library": (mh.SOURCE, "")})
check("loose source wording", "source code, not the mod" in mh.message(ls) and "C:" not in mh.message(ls))
plain = mh.summarize(mh.failures([rep("L2", r"D:\Games\Mods\cool_mod\main", "division by zero", "ZeroDivisionError")]), "L2")
check("loose plain mod keeps normal kind", plain == {"cool_mod": (mh.BROKEN, "")})

# 4. Message
msg = mh.message(s)
print(msg)
check("count", msg.startswith("S4OM: 6 script mods did not load"))
check("S4CL grouped once", msg.count("Sims 4 Community Library") == 1
      and "tfl_travel_mod_scripts, other_mod: needs Sims 4 Community Library" in msg)
check("outdated wording", "MC Command Center: made for another game patch" in msg)
check("capped with 'and N more'", "; and 1 more." in msg)
check("not ours, co-op reason", "not S4OM's doing" in msg and "co-op" in msg)
check("empty message", mh.message({}) == "")
one = mh.message({"mc_career": (mh.OUTDATED, "")})
check("singular", one.startswith("S4OM: 1 script mod did not load"))
many = {"m{}".format(i): (mh.NEEDS, "sims4communitylib") for i in range(6)}
check("many needing one library", "m0, m1, m2 and 3 more: needs Sims 4 Community Library" in mh.message(many))

# 5. scan(): only files of this run, the current session, bounded
d = tempfile.mkdtemp()
try:
    def write(name, lines, age):
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("<?xml version=\"1.0\" ?><root>\n" + "\n".join(lines) + "\n</root>\n")
        m = mh.LOADED_AT - age
        os.utime(p, (m, m))

    write("lastException.txt", [S4CL, MCCC], 30)
    write("lastException_old.txt", [OLD], 5 * 3600)          # last week's run: too old
    write("lastUIException.txt", [WW], 10)                    # UI exceptions are not imports
    write("notes.txt", [BAD], 10)
    got = mh.scan(d)
    check("scan finds this run", list(got.keys()) == ["tfl_travel_mod_scripts", "MC Command Center"])
    check("missing dir", mh.scan(os.path.join(d, "nope")) == {})
    # A huge file: only its last MAX_BYTES are read.
    old_max = mh.MAX_BYTES
    mh.MAX_BYTES = 4096
    write("lastException.txt", ["x" * 300] * 100 + [S4CL], 30)
    check("big file tail read", list(mh.scan(d).keys()) == ["tfl_travel_mod_scripts"])
    mh.MAX_BYTES = old_max
finally:
    import shutil
    shutil.rmtree(d, ignore_errors=True)

# 6. on_lot: once, logs + notifies
logged, told = [], []
mh.network._log = logged.append
mh.network._notify = told.append
orig_scan = mh.scan
mh.scan = lambda: {"mc_career": (mh.OUTDATED, "")}
mh._told[0], mh._found[0] = False, None
mh.on_lot()
mh.on_lot()
check("notified once", len(told) == 1 and "mc_career" in told[0])
check("logged", any("mod health: 1 script mod(s) failed to load" in l and "mc_career (outdated)" in l
                    for l in logged))
mh.scan = lambda: {}
mh._told[0], mh._found[0] = False, None
told.clear()
mh.on_lot()
check("nothing failed: no notice", not told and any("no script mod failed" in l for l in logged))
# 7. 12-12: a lot that never finished loading -> log only (no UI), the later lot load still shows it once
scans = []
mh.scan = lambda: scans.append(1) or {"mc_career": (mh.OUTDATED, "")}
mh._told[0], mh._found[0] = False, None
told.clear()
logged.clear()
mh.on_failed_load()
check("failed load: logged, no notice", not told and any("1 script mod(s) failed" in l for l in logged))
mh.on_failed_load()
mh.on_lot()
check("later lot load: notice once, no second scan", len(told) == 1 and scans == [1])
mh.scan = orig_scan

print("mod_health_test: {}/{} passed".format(PASS, PASS + FAIL))
sys.exit(1 if FAIL else 0)
