# 12-07: interactions aimed at a spot on the ground are skipped when they come with no target.
import os, sys, types
for m in ("sims4", "sims4.commands", "sims4.resources", "multimod", "multimod.network"):
    sys.modules.setdefault(m, types.ModuleType(m))
sys.modules["sims4.commands"].Command = lambda *a, **k: (lambda f: f)
sys.modules["sims4.commands"].CommandType = types.SimpleNamespace(Live=0, Cheat=1, Automation=2, DebugOnly=3)
sys.modules["sims4"].commands = sys.modules["sims4.commands"]
sys.modules["sims4"].resources = sys.modules["sims4.resources"]
import importlib.util
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("multimod.interaction_sync", os.path.join(here, "..", "src", "multimod", "interaction_sync.py"))
isync = importlib.util.module_from_spec(spec); spec.loader.exec_module(isync)
ok = 0
def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name); ok += bool(cond)
    if not cond: sys.exit(1)
T = lambda n: type(n, (), {})
t("terrain_putdown_wings is a ground interaction", isync.is_terrain_interaction(T("terrain_putdown_wings")))
t("Terrain-GoHere style too", isync.is_terrain_interaction(T("terrain-GoHere")))
for n in ("superInteraction_FairyOccult_Wings_HoldWingProxyObject_Back", "sim_Chat", "sit", "stereo_Dance"):
    t("not a ground interaction: " + n, not isync.is_terrain_interaction(T(n)))
t("odd input is not", not isync.is_terrain_interaction(None) and not isync.is_terrain_interaction(42))
# 12-14 Damian: mopping a puddle that isn't on this PC is skipped; other actions still go without a target
for n in ("Puddle_Mop_Small", "puddle_Mop_Large", "Puddle_Clean_Mop_Medium"):
    t("needs its object: " + n, isync.needs_object_target(T(n)))
for n in ("sim_Chat", "phone_Call", "sit", "stereo_Dance", "computer_PlayGame_Blicblock"):
    t("no object needed: " + n, not isync.needs_object_target(T(n)))
t("odd input: no", not isync.needs_object_target(None))
print("%d/%d passed" % (ok, ok))
# 12-07: the fairy's wing proxy is the game's own business on every machine
t("wing proxy hold is local only", isync.is_local_only(T("superInteraction_FairyOccult_Wings_HoldWingProxyObject_Back")))
t("putdown wings is local only", isync.is_local_only(T("terrain_putdown_wings")))
for n in ("sim_Chat", "sit", "fairy_FlyAround", "stereo_Dance"):
    t("synced: " + n, not isync.is_local_only(T(n)))
t("odd input is synced (no error)", not isync.is_local_only(None))
t("route-fail reaction is local only (12-12)", isync.is_local_only(T("route-fail")) and isync.is_local_only(T("route_fail_social")))
t("need failures still sync (owner's Sim really did it)", not isync.is_local_only(T("sim_HygieneFailure")))
print("%d/%d passed" % (ok, ok))
# 12-07: carry put-downs are the carry system's own (they need its arguments)
for n in ("put_down_anywhere", "putDown_CarriedSim", "carry_PutDown_Here"):
    t("local only: " + n, isync.is_local_only(T(n)))
class PutDownBase: pass
PutDownBase.__module__ = "carry.put_down_interactions"
t("local only: any class from carry.put_down_interactions", isync.is_local_only(type("someTuning", (PutDownBase,), {})))
for n in ("pickUp_Toddler", "carry_PickUp_Sim", "sim_Chat"):
    t("still synced: " + n, not isync.is_local_only(T(n)))
print("%d/%d passed" % (ok, ok))
# 12-17 (guest 936c61b3): a sit pushed onto a Sim with no posture made the game throw in
# should_replace_posture_source_interaction; posture actions wait, others don't
Sit = type("seating_Sit", (), {"provided_posture_type": object()})
Chat = type("sim_Chat", (), {"provided_posture_type": None})
no_posture, standing = types.SimpleNamespace(posture=None), types.SimpleNamespace(posture=object())
t("sit waits while the Sim has no posture", isync.posture_not_ready(no_posture, Sit))
t("sit goes once the Sim has one", not isync.posture_not_ready(standing, Sit))
t("chat never waits for a posture", not isync.posture_not_ready(no_posture, Chat))
t("affordance without the attribute: no wait", not isync.posture_not_ready(no_posture, T("old_tuning")))
class Boom:
    @property
    def posture(self): raise RuntimeError("mid-reset")
t("a Sim that raises on .posture: no wait, no error", not isync.posture_not_ready(Boom(), Sit))
print("%d/%d passed" % (ok, ok))
