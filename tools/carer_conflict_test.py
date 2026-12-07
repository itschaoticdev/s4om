# 12-07 (ticket #6 ruzyqwerty): both players' Sims went to the crying baby. Exactly one keeps it, decided
# the same way on both machines.
import os, sys, types
for m in ("sims4", "sims4.commands", "sims4.resources", "multimod", "multimod.network"):
    sys.modules.setdefault(m, types.ModuleType(m))
sys.modules["sims4.commands"].Command = lambda *a, **k: (lambda f: f)
sys.modules["sims4.commands"].CommandType = types.SimpleNamespace(Live=0, Cheat=1, Automation=2, DebugOnly=3)
sys.modules["sims4"].commands = sys.modules["sims4.commands"]; sys.modules["sims4"].resources = sys.modules["sims4.resources"]
logs = []
sys.modules["multimod.network"]._log = logs.append
# fake game modules
class Age: BABY = 1; INFANT = 2; TODDLER = 4; CHILD = 8; ADULT = 32
sit = types.ModuleType("sims.sim_info_types"); sit.Age = Age
sys.modules["sims"] = types.ModuleType("sims"); sys.modules["sims.sim_info_types"] = sit
fin = types.ModuleType("interactions.interaction_finisher"); fin.FinishingType = types.SimpleNamespace(USER_CANCEL=1)
ctxm = types.ModuleType("interactions.context"); ctxm.InteractionContext = types.SimpleNamespace(SOURCE_AUTONOMY=1, SOURCE_PIE_MENU=2)
sys.modules["interactions"] = types.ModuleType("interactions"); sys.modules["interactions.interaction_finisher"] = fin
sys.modules["interactions.context"] = ctxm
import importlib.util
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("multimod.interaction_sync", os.path.join(here, "..", "src", "multimod", "interaction_sync.py"))
isync = importlib.util.module_from_spec(spec); spec.loader.exec_module(isync)
isync.network = sys.modules["multimod.network"]
ok = 0
def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name); ok += bool(cond)
    if not cond: sys.exit(1)

Y = isync.should_yield
t("both autonomous: higher id steps back", Y(9, 5, True, True) and not Y(5, 9, True, True))
t("player order beats autonomy (ours ordered: keep)", not Y(9, 5, False, True))
t("player order beats autonomy (theirs ordered: we step back)", Y(5, 9, True, False))
t("old sender (unknown) counts as autonomous", Y(9, 5, True, None) and not Y(5, 9, True, None))
for a in (True, False, None):
    for b in (True, False, None):
        # the same pair seen from both machines: never both step back when either is autonomous/unknown
        both = Y(9, 5, a, b) and Y(5, 9, b, a)
        t("never both step back (mine %s, theirs %s)" % (a, b), not both)

class SI:
    def __init__(self, target, auto): self.target, self.is_autonomous, self.cancelled = target, auto, False
    def cancel(self, *a, **k): self.cancelled = True
class Sim:
    def __init__(self, sid, age=Age.ADULT, sis=()):
        self.id = sid; self.sim_info = types.SimpleNamespace(id=sid, age=age); self.sis = list(sis)
        self.si_state = types.SimpleNamespace(sis_actor_gen=lambda: iter(self.sis)); self.queue = []
baby = Sim(100, Age.BABY); teen_target = Sim(101, Age.ADULT)
mine = SI(baby, True); me = Sim(9, sis=[mine]); gf = Sim(5)
t("we (id 9, autonomous) step back for theirs (id 5): ours cancelled, theirs pushed",
  isync.resolve_carer_conflict(gf, baby, True, me=me) == "push" and mine.cancelled)
mine2 = SI(baby, True); me2 = Sim(5, sis=[mine2]); them = Sim(9)
t("we (id 5) keep it: theirs not pushed here, ours kept",
  isync.resolve_carer_conflict(them, baby, True, me=me2) == "skip" and not mine2.cancelled)
mine3 = SI(baby, False); me3 = Sim(9, sis=[mine3])
t("player-ordered care is never cancelled", isync.resolve_carer_conflict(gf, baby, True, me=me3) == "skip" and not mine3.cancelled)
mine4 = SI(teen_target, True); me4 = Sim(9, sis=[mine4])
t("an adult target is not a carer conflict (chat etc.)", isync.resolve_carer_conflict(gf, teen_target, True, me=me4) == "push" and not mine4.cancelled)
mine5 = SI(Sim(102, Age.BABY), True); me5 = Sim(9, sis=[mine5])
t("ours is with another baby: no conflict", isync.resolve_carer_conflict(gf, baby, True, me=me5) == "push" and not mine5.cancelled)
t("toddler counts", isync.is_young(Sim(1, Age.TODDLER)) and isync.is_young(Sim(1, Age.INFANT)) and not isync.is_young(Sim(1, Age.CHILD)))
print("%d/%d passed" % (ok, ok))
