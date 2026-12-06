"""update_check: no-launcher players get one 'out of date' notice; launcher players and current builds don't."""
import os, sys
os.environ["S4OM_UPDATE_CHECK"] = "0"
import types, tempfile, importlib.util
sys.modules["multimod"] = types.ModuleType("multimod")
tmp = tempfile.mkdtemp()
ud = types.ModuleType("multimod.userdir"); ud.sims_path = lambda *a: os.path.join(tmp, *a)
sys.modules["multimod.userdir"] = ud; sys.modules["multimod"].userdir = ud
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("multimod.update_check", os.path.join(here, "..", "src", "multimod", "update_check.py"))
uc = importlib.util.module_from_spec(spec); spec.loader.exec_module(uc)

ok = 0
def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name); ok += bool(cond)
    if not cond: sys.exit(1)

REL = {"mod_version": "0.7.5.11", "mod_sha256": "ef84d591b3b3a4a1ece72e1e82cbf48d5dbb4cc71ad20e3caa20f7db53d7ea3e"}
TEST = {"mod_version": "0.7.6.0-test", "mod_sha256": "1234567890abcdef"}
logs = []
def fetch_ok(url, fb=None):
    return TEST if "latest-test" in url else REL

t("own_hash parses the build line", uc.own_hash("S4OM.ts4script sha256 aa09ba654d08") == "aa09ba654d08")
t("own_hash: source tree -> None", uc.own_hash("source tree") is None)
t("current release -> no message", uc.run("S4OM.ts4script sha256 ef84d591b3b3", logs.append, fetch_ok, lambda: False) is None)
t("current test build -> no message", uc.run("S4OM.ts4script sha256 1234567890ab", logs.append, fetch_ok, lambda: False) is None)
uc._state.update(message=None, told=False)
m = uc.run("S4OM.ts4script sha256 aa09ba654d08", logs.append, fetch_ok, lambda: False)
t("old build, no launcher -> message names latest version", m and "0.7.5.11" in m and "s4om.gg/download" in m)
uc._state.update(message=None, told=False)
t("old build WITH launcher -> no message (launcher updates it)", uc.run("S4OM.ts4script sha256 aa09ba654d08", logs.append, fetch_ok, lambda: True) is None)
t("offline -> no message", uc.run("S4OM.ts4script sha256 aa09ba654d08", logs.append, lambda u, f=None: None, lambda: False) is None)
t("source tree -> never checks", uc.run("source tree", logs.append, fetch_ok, lambda: False) is None)
uc.run("S4OM.ts4script sha256 aa09ba654d08", logs.append, fetch_ok, lambda: False)
notes = []
uc.on_lot(notes.append); uc.on_lot(notes.append)
t("shown once in a lot", len(notes) == 1)
print("%d/%d passed" % (ok, ok))
