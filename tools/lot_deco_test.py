# 12-22: lot decorations on every PC (lot_deco_sync, pure part + message wiring).
import os, sys, types
sys.modules["multimod"] = types.ModuleType("multimod")
logs, sent = [], []
net = types.ModuleType("multimod.network"); net._log = logs.append; net._is_host = True; net._client_socket = None
net._clients = {1: object()}; net._broadcast = sent.append; net.zone_ready = lambda: True
sys.modules["multimod.network"] = net; sys.modules["multimod"].network = net
import importlib.util
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("multimod.lot_deco_sync", os.path.join(here, "..", "src", "multimod", "lot_deco_sync.py"))
ld = importlib.util.module_from_spec(spec); spec.loader.exec_module(ld)

ok = 0
def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name); ok += bool(cond)
    if not cond: sys.exit(1)

K = ld.state_key
t("state key sorts spots", K(True, 5, [(3, 9), (1, 7)]) == (True, 5, ((1, 7), (3, 9))))
t("same state: nothing to do", ld.plan_heal(K(True, 5, [(1, 7)]), K(True, 5, [(1, 7)])) == [])
t("host decorated, we aren't: put up the host's set then its spots",
  ld.plan_heal(K(False, 0, []), K(True, 5, [(1, 7)])) == [("zone", 5), ("apply", 1, 7, 5)])
t("host took them down: take down",
  ld.plan_heal(K(True, 5, [(1, 7)]), K(False, 0, [])) == [("zone", None)])
t("one spot different + one extra here",
  ld.plan_heal(K(True, 5, [(1, 7), (2, 8)]), K(True, 5, [(1, 9)])) == [("remove", 2, 5), ("apply", 1, 9, 5)])
t("other holiday's set: switch first, spots from scratch",
  ld.plan_heal(K(True, 4, [(1, 7)]), K(True, 5, [(1, 7)])) == [("zone", 5), ("apply", 1, 7, 5)])
w = ld.wire_call("apply", 123, 5, 2, 999)
t("wire apply", w == {"type": "lot_deco", "op": "apply", "zone": 123, "holiday": 5, "loc": 2, "deco": 999, "preset": None})
t("wire take down keeps holiday None", ld.wire_call("zone", 1, None)["holiday"] is None)
t("host in a session", ld.in_session())
src = open(os.path.join(here, "..", "src", "multimod", "network.py"), encoding="utf-8").read()
t("network routes lot_deco + lot_deco_state", 'mtype in ("lot_deco", "lot_deco_state")' in src and "lot_deco_sync.tick()" in src)
t("joiner changes relay to other joiners", '"lot_deco",\n])' in src)
t("state only from the host", '"lot_deco_state",\n])' in src)
init = open(os.path.join(here, "..", "src", "multimod", "__init__.py"), encoding="utf-8").read()
t("module loaded with the mod", "from multimod import lot_deco_sync" in init)
print("ALL PASS ({})".format(ok))
