# 12-07: a hidden Sim (rabbit hole, abduction) counts as on the lot, so npc_sync doesn't spawn them again.
import os, sys, types
for m in ("multimod", "multimod.network"):
    sys.modules.setdefault(m, types.ModuleType(m))
sys.modules["multimod.network"]._log = lambda *a: None
objs = types.ModuleType("objects"); objs.ALL_HIDDEN_REASONS = 0xFF; sys.modules["objects"] = objs
import importlib.util
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("multimod.npc_sync", os.path.join(here, "..", "src", "multimod", "npc_sync.py"))
ns = importlib.util.module_from_spec(spec); spec.loader.exec_module(ns)
class SI:
    def __init__(self, visible, hidden): self.v, self.h = visible, hidden
    def get_sim_instance(self, allow_hidden_flags=0):
        return object() if (self.v or (allow_hidden_flags and self.h)) else None
ok = 0
def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name); ok += bool(cond)
    if not cond: sys.exit(1)
t("visible Sim is instanced", ns.instanced(SI(True, False)))
t("hidden Sim (rabbit hole / abduction) is instanced", ns.instanced(SI(False, True)))
t("absent Sim is not", not ns.instanced(SI(False, False)))
print("%d/%d passed" % (ok, ok))
# 12-17 (USER111): another mod wrapped SimSpawner.spawn_sim over ours with a plain function; install() then
# failed every 3 s ("'function' object has no attribute '__func__'"). Ours stays; one log line, no retry error.
logs = []
sys.modules["multimod.network"]._log = logs.append
class SimSpawner:
    @classmethod
    def spawn_sim(cls, sim_info, **kw): return "spawned"
simsmod = types.ModuleType("sims"); sp = types.ModuleType("sims.sim_spawner"); sp.SimSpawner = SimSpawner
sys.modules["sims"] = simsmod; sys.modules["sims.sim_spawner"] = sp
t("guard installs", ns.install() and logs[-1] == "npc_sync: spawn guard installed")
ours = SimSpawner.spawn_sim
def other_mods_wrapper(sim_info, **kw): return ours(sim_info, **kw)
SimSpawner.spawn_sim = other_mods_wrapper
n = len(logs)
t("wrapped over by another mod: still counts as installed", ns.install() and ns.install() and ns.install())
t("... said once, no failure lines", len(logs) == n + 1 and "ours still runs" in logs[-1] and not any("failed" in l for l in logs))
ns._guard.update(installed=False, told=False)
t("another mod's plain function before ours: not installed, said once", not ns.install() and not ns.install()
  and sum("not installed" in l for l in logs) == 1)
print("%d/%d passed" % (ok, ok))
# 12-24: the game's "leave" situation sent the host's visitors home on every joiner (spawned again every ~10 s).
class Leave:
    def __init__(self): self.leave_enabled, self.calls = True, []
    def set_leave_enabled(self, on): self.leave_enabled = on; self.calls.append(on)
class Mgr:
    def __init__(self): self._leave_situation_id, self.s = 9, Leave()
    def get(self, i): return self.s if i == 9 else None
mgr = [Mgr()]
sv = types.ModuleType("services"); sv.get_zone_situation_manager = lambda: mgr[0]; sys.modules["services"] = sv
t("never joined: the game's switch isn't touched", not ns.keep_visitors(False) and mgr[0].s.calls == [])
t("joined: off, once", ns.keep_visitors(True) and not ns.keep_visitors(True) and mgr[0].s.calls == [False])
t("left the game: on again, once", ns.keep_visitors(False) and not ns.keep_visitors(False) and mgr[0].s.calls == [False, True])
ns.keep_visitors(True); first = mgr[0]; mgr[0] = Mgr()
t("a new lot while joined: off there too", ns.keep_visitors(True) and mgr[0].s.calls == [False])
mgr[0] = Mgr()
t("left on another lot: that lot's switch isn't touched", not ns.keep_visitors(False) and mgr[0].s.calls == [])
mgr[0] = None
t("no lot: no error", not ns.keep_visitors(True))
print("%d/%d passed" % (ok, ok))
