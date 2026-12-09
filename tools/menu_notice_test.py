"""menu_notice (12-09, Ptitlu): a joiner left at the main menu gets one 'load the host's save' message."""
import os
import sys
import types

import importlib.util

here = os.path.dirname(os.path.abspath(__file__))
pkg = types.ModuleType("multimod")
sys.modules["multimod"] = pkg
fake = types.ModuleType("multimod.network")
fake._is_host = False
fake._log = lambda *a: None
sys.modules["multimod.network"] = fake
pkg.network = fake
spec = importlib.util.spec_from_file_location("multimod.menu_notice", os.path.join(here, "..", "src", "multimod", "menu_notice.py"))
mn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mn)

ok = 0


def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok += bool(cond)
    if not cond:
        sys.exit(1)


t("joiner at the main menu -> shown", mn.should_show(False, False, False, None, 1000.0))
t("host -> never", not mn.should_show(True, False, False, None, 1000.0))
t("already in a lot -> no", not mn.should_show(False, True, False, None, 1000.0))
t("once per game start", not mn.should_show(False, False, True, None, 1000.0))
t("auto-load opening a save right now -> no", not mn.should_show(False, False, False, {"ok": True, "at": 990.0}, 1000.0))
t("auto-load long ago -> shown", mn.should_show(False, False, False, {"ok": True, "at": 10.0}, 1000.0))
t("auto-load that failed -> shown", mn.should_show(False, False, False, {"ok": False, "at": 999.0}, 1000.0))
t("text says what to do", "Load Game" in mn.TEXT and "Re-sync save" in mn.TEXT)
calls = []
mn._message_box = lambda text, title: calls.append(title)
mn.at_main_menu = lambda: True
mn._state["shown"] = False
mn.on_joined(delay=0)
import time  # noqa: E402
time.sleep(0.3)
t("on_joined shows it once (joiner at the menu)", calls == [mn.TITLE] and mn._state["shown"])
mn.on_joined(delay=0)
time.sleep(0.3)
t("not twice", calls == [mn.TITLE])
mn._state["shown"] = False
fake._is_host = True
mn.on_joined(delay=0)
time.sleep(0.3)
t("host never sees it", calls == [mn.TITLE])
print("%d/%d passed" % (ok, ok))
