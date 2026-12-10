"""world_sync.is_holiday_node (12-10, Judith): holiday drama nodes are not mirrored."""
import importlib.util, os, sys, types
here = os.path.dirname(os.path.abspath(__file__))
pkg = types.ModuleType("multimod"); sys.modules["multimod"] = pkg
net = types.ModuleType("multimod.network"); net._log = lambda *a: None; sys.modules["multimod.network"] = net; pkg.network = net
spec = importlib.util.spec_from_file_location("multimod.world_sync", os.path.join(here, "..", "src", "multimod", "world_sync.py"))
ws = importlib.util.module_from_spec(spec); spec.loader.exec_module(ws)
ok = 0
def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name); ok += bool(cond)
    if not cond: sys.exit(1)
class BaseDramaNode: pass
class HolidayDramaNode(BaseDramaNode): pass
class MajorHolidayDramaNode(HolidayDramaNode): pass
class FestivalDramaNode(BaseDramaNode): pass
class DramaNodeHolidaySpecial(BaseDramaNode): pass
t("HolidayDramaNode is a holiday", ws.is_holiday_node(HolidayDramaNode))
t("a subclass of it too", ws.is_holiday_node(MajorHolidayDramaNode))
t("a class with Holiday in its name", ws.is_holiday_node(DramaNodeHolidaySpecial))
t("festivals and others are mirrored", not ws.is_holiday_node(FestivalDramaNode) and not ws.is_holiday_node(BaseDramaNode))
t("odd input -> not a holiday", not ws.is_holiday_node(None) and not ws.is_holiday_node(42))
print("%d/%d passed" % (ok, ok))
