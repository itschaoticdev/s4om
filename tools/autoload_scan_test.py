"""autoload.find_prologue (12-10, Sims 4 1.130.84.1020): a game version not in KNOWN finds the load
function by its first bytes in the running game's code."""
import importlib.util, os, sys, types

here = os.path.dirname(os.path.abspath(__file__))
pkg = types.ModuleType("multimod"); sys.modules["multimod"] = pkg
net = types.ModuleType("multimod.network"); net._log = lambda *a: None; net.CMD_PATH = "x"
sys.modules["multimod.network"] = net; pkg.network = net
spec = importlib.util.spec_from_file_location("multimod.autoload", os.path.join(here, "..", "src", "multimod", "autoload.py"))
al = importlib.util.module_from_spec(spec); spec.loader.exec_module(al)

ok = 0
def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name); ok += bool(cond)
    if not cond: sys.exit(1)

t("every KNOWN build's signature starts with PROLOGUE",
  all(bytes.fromhex(sig).startswith(al.PROLOGUE) for _, sig in al.KNOWN.values()))
text = b"\xcc" * 100 + al.PROLOGUE + b"\x11\x77\x78\x02\x40" + b"\x90" * 50
addr, why = al.find_prologue(text, 0x140001000)
t("found once -> its address", addr == 0x140001000 + 100 and why == "ok")
t("not there -> None", al.find_prologue(b"\x90" * 500, 0x1000)[0] is None)
t("twice -> None (ambiguous)", al.find_prologue(text + text, 0x1000)[0] is None)
print("%d/%d passed" % (ok, ok))
