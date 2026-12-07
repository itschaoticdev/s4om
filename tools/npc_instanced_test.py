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
