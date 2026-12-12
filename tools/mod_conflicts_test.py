# 12-06: other-multiplayer-mod detection (pure parts + a temp Mods folder).
import os, sys, tempfile, types
sys.modules["multimod"] = types.ModuleType("multimod")
logs, notes = [], []
net = types.ModuleType("multimod.network"); net._log = logs.append; net._notify = notes.append
tmp = tempfile.mkdtemp()
ud = types.ModuleType("multimod.userdir"); ud.sims_path = lambda *a: os.path.join(tmp, *a)
sys.modules["multimod.network"] = net; sys.modules["multimod.userdir"] = ud
sys.modules["multimod"].network = net; sys.modules["multimod"].userdir = ud
import importlib.util
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("multimod.mod_conflicts", os.path.join(here, "..", "src", "multimod", "mod_conflicts.py"))
mc = importlib.util.module_from_spec(spec); spec.loader.exec_module(mc)   # runs check() on an empty dir

ok = 0
def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name); ok += bool(cond)
    if not cond: sys.exit(1)

t("no Mods folder -> nothing, no notice", not notes)
for n in ("sims4multiplayer", "Sims4Multiplayer.ts4script", "S4MP", "sims4_multiplayer", "Sims4Multiplayer-v2.zip"):
    t("flags " + n, mc.is_other_mp(n))
for n in ("S4OM.ts4script", "multimod", "mp_cmd.json", "MCCC", "s4mpack_hair", "TwistedMexi_BetterExceptions.ts4script", "mp_debug.log"):
    t("ignores " + n, not mc.is_other_mp(n))
for n in ("Sims4Multiplayer.ts4script.disabled", "S4MP.ts4script.s4om-off"):
    t("ignores disabled file " + n, not mc.is_other_mp(n))
t("still flags a renamed FOLDER (game loads scripts inside it)", mc.is_other_mp("sims4multiplayer.bak", True))
mods = os.path.join(tmp, "Mods")
os.makedirs(os.path.join(mods, "sims4multiplayer", "lib", "google"))
os.makedirs(os.path.join(mods, "CC", "Hair"))
open(os.path.join(mods, "S4OM.ts4script"), "w").close()
open(os.path.join(mods, "CC", "S4MP.ts4script"), "w").close()
open(os.path.join(mods, "CC", "Hair", "sims4multiplayer.package"), "w").close()   # a FILE 3 levels deep: not looked at
# 12-07: loose scripts under <mod>/Scripts (folder 3 deep), and a renamed script archive holding the package
os.makedirs(os.path.join(mods, "Other", "Scripts", "sims4multiplayer", "lib"))
import zipfile
with zipfile.ZipFile(os.path.join(mods, "Multiplayer Core.ts4script"), "w") as z:
    z.writestr("sims4multiplayer/lib/__pycache__/six.cpython-312.pyc", b"x")
with zipfile.ZipFile(os.path.join(mods, "CC", "MCCC.ts4script"), "w") as z:
    z.writestr("mc_cmd_center/mc.pyc", b"x")
with zipfile.ZipFile(os.path.join(mods, "S4OM_extra.ts4script"), "w") as z:   # ours: never opened
    z.writestr("sims4multiplayer/x.pyc", b"x")
open(os.path.join(mods, "broken.ts4script"), "wb").write(b"not a zip")
t("archive check: renamed archive with the package", mc.archive_has_other_mp(os.path.join(mods, "Multiplayer Core.ts4script")))
t("archive check: another script mod is not", not mc.archive_has_other_mp(os.path.join(mods, "CC", "MCCC.ts4script")))
t("archive check: a broken archive is not", not mc.archive_has_other_mp(os.path.join(mods, "broken.ts4script")))
found = sorted(mc.find(mods))
t("finds folders (3 deep too), files 2 deep, renamed archives; not files 3 deep, not ours: %s" % found,
  found == sorted(["sims4multiplayer", os.path.join("CC", "S4MP.ts4script"),
                   os.path.join("Other", "Scripts", "sims4multiplayer"), "Multiplayer Core.ts4script"]))
os.makedirs(os.path.join(tmp, "S4OM disabled mods", "sims4multiplayer"))   # a copy moved earlier
got = mc.check()
t("check at the main menu logs, no pop-up yet (it can't be shown there)", not notes and any("another multiplayer mod" in l for l in logs))
dis = os.path.join(tmp, "S4OM disabled mods")
t("moved out of Mods: %s" % sorted(os.listdir(dis)),
  not os.path.exists(os.path.join(mods, "sims4multiplayer")) and not os.path.exists(os.path.join(mods, "CC", "S4MP.ts4script"))
  and sorted(os.listdir(dis)) == ["Multiplayer Core.ts4script", "S4MP.ts4script", "sims4multiplayer",
                                   "sims4multiplayer (2)", "sims4multiplayer (3)"])
t("inside of the moved folder kept", os.path.isdir(os.path.join(dis, "sims4multiplayer (2)", "lib", "google")))
t("S4OM and other files stay", os.path.exists(os.path.join(mods, "S4OM.ts4script")) and os.path.exists(os.path.join(mods, "CC", "Hair", "sims4multiplayer.package")))
mc.on_lot()
mc.on_lot()
t("first time in a lot: warned once, says it was moved", len(notes) == 1 and "Mods\\" in notes[0] and "moved it" in notes[0])
t("next start: nothing found", mc.find(mods) == [])
print("%d/%d passed" % (ok, ok))
# 12-08: moved out before and back again (sleep + Y: S4MP_release.ts4script came back every start)
open(os.path.join(mods, "S4MP.ts4script"), "w").close()
back = mc.came_back(["S4MP.ts4script"], dis)
t("came back: found again while a copy is in the disabled folder", back == ["S4MP.ts4script"])
t("came back: nothing when the disabled folder has no copy", mc.came_back(["Other.ts4script"], dis) == [])
m = mc.message(["S4MP.ts4script"], ["S4MP.ts4script"], back)
t("came-back notice says something puts it back and how to stop it", "puts it back" in m and "launcher" in m and "Mods\S4MP" in m)
# 12-12: two copies of S4OM itself (old download next to the app's S4OM.ts4script)
m2 = os.path.join(tmp, "Mods2"); os.makedirs(os.path.join(m2, "old", "deeper"))
def _s4(p):
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("multimod/__init__.pyc", b"x")
me = os.path.join(m2, "S4OM.ts4script"); _s4(me)
_s4(os.path.join(m2, "S4OM-mod-0.7.6.21.ts4script"))
_s4(os.path.join(m2, "old", "S4OM (1).ts4script"))
_s4(os.path.join(m2, "old", "deeper", "S4OM too deep.ts4script"))   # 3 levels: the game doesn't load it
with zipfile.ZipFile(os.path.join(m2, "MCCC.ts4script"), "w") as z:
    z.writestr("mc_cmd/__init__.pyc", b"x")
open(os.path.join(m2, "broken.ts4script"), "w").close()
cp = mc.other_s4om_copies(m2, me)
t("copies: finds the other S4OM archives, not the running one", cp == sorted(["S4OM-mod-0.7.6.21.ts4script", os.path.join("old", "S4OM (1).ts4script")]))
t("copies: none when only the running one", mc.other_s4om_copies(os.path.join(m2, "old", "deeper"), os.path.join(m2, "old", "deeper", "S4OM too deep.ts4script")) == [])
cm = mc.copies_message(cp, me)
t("copies notice names both files and what to do", "S4OM.ts4script" in cm and "S4OM-mod-0.7.6.21" in cm and "Delete" in cm and "+1 more" in cm)
print("%d/%d passed" % (ok, ok))
