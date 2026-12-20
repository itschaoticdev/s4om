# 12-20: SimInfo.client fallback for a Sim on this lot whose zone has not caught up (pure part).
import os, sys, types
sys.modules["multimod"] = types.ModuleType("multimod")
logs = []
net = types.ModuleType("multimod.network"); net._log = logs.append; net._is_host = False; net._client_socket = None; net._clients = {}
sys.modules["multimod.network"] = net; sys.modules["multimod"].network = net
import importlib.util
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("multimod.session_tweaks", os.path.join(here, "..", "src", "multimod", "session_tweaks.py"))
st = importlib.util.module_from_spec(spec); spec.loader.exec_module(st)   # install() fails quietly outside the game

ok = 0
def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name); ok += bool(cond)
    if not cond: sys.exit(1)

A, H = object(), object()
t("a client the game found is kept", st.pick_client(A, True, True, H) is A)
t("no session: None stays None (single player unchanged)", st.pick_client(None, False, True, H) is None)
t("off the lot: None stays None", st.pick_client(None, True, False, H) is None)
t("on the lot in a session: household client", st.pick_client(None, True, True, H) is H)
t("no household client here: None", st.pick_client(None, True, True, None) is None)
t("install outside the game logged, no crash", any("client fallback failed" in l for l in logs))
print("ALL PASS ({})".format(ok))
