# 12-13: a stereo 'Listen' copied to a PC where that stereo is off has no station -> EA's
# ListenSuperInteraction raises "'NoneType' object has no attribute 'state'" (lastException, stereo.py).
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

class Listen: required_station = None            # stands in for objects.electronics.stereo.ListenSuperInteraction
KEY = "stereo"
OFF, JAZZ, CHAN = "off", "jazz", "channel"
Comp = lambda: types.SimpleNamespace(channel_state=CHAN, off_state=OFF)
class Stereo:
    def __init__(self, ch, comp=True): self.ch, self.comp = ch, (Comp() if comp else None)
    def get_component(self, k): return self.comp if k == KEY else None
    def get_state(self, s): return self.ch if s == CHAN else None
f = lambda aff, tgt: isync.listen_without_station(aff, tgt, listen_cls=Listen, stereo_key=KEY)

stereo_listen = type("stereo_listen", (Listen,), {})
t("listen on a stereo that is OFF here -> no station", f(stereo_listen, Stereo(OFF)))
t("listen on a stereo playing here -> fine", not f(stereo_listen, Stereo(JAZZ)))
t("listen with a tuned station -> fine even if off", not f(type("listen_Jazz", (Listen,), {"required_station": JAZZ}), Stereo(OFF)))
t("listen with no target -> no station", f(stereo_listen, None))
t("listen on an object without a stereo component -> no station", f(stereo_listen, Stereo(OFF, comp=False)))
t("not a listen (dance) -> never", not f(type("stereo_Dance", (), {}), Stereo(OFF)))
t("odd input -> False, no error", not f(None, None) and not f(42, Stereo(OFF)))
class Broken(Stereo):
    def get_component(self, k): raise RuntimeError("boom")
t("a target that raises -> False (push goes on as before)", not f(stereo_listen, Broken(OFF)))
print("%d/%d passed" % (ok, ok))
