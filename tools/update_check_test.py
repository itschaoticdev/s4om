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
uc.launcher_cache_dir = lambda: os.path.join(tmp, "appcache")   # never the real %LOCALAPPDATA%\S4OM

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
m2 = uc.run("S4OM.ts4script sha256 aa09ba654d08", logs.append, fetch_ok, lambda: True)
t("old build WITH launcher config (game started without the app) -> told to start from the app", m2 and "S4OM app" in m2 and "0.7.5.11" in m2)
t("offline -> no message", uc.run("S4OM.ts4script sha256 aa09ba654d08", logs.append, lambda u, f=None: None, lambda: False) is None)
t("source tree -> never checks", uc.run("source tree", logs.append, fetch_ok, lambda: False) is None)
uc.run("S4OM.ts4script sha256 aa09ba654d08", logs.append, fetch_ok, lambda: False)
notes = []
uc.on_lot(notes.append); uc.on_lot(notes.append)
t("shown once in a lot", len(notes) == 1)

# 12-06 (0.7.6.3): self-update for players without the launcher
import hashlib, zipfile
NEW = b"new mod bytes"
SHA = hashlib.sha256(NEW).hexdigest()
LAT = {"mod_version": "9.9.9", "mod_url": "https://s4om.gg/download/S4OM-mod-9.9.9.ts4script", "mod_sha256": SHA}
arch = os.path.join(tmp, "Mods", "S4OM.ts4script")
os.makedirs(os.path.dirname(arch), exist_ok=True)
with zipfile.ZipFile(arch, "w") as z:
    z.writestr("multimod/__init__.pyc", b"x"); z.writestr("multimod/sync.pyc", b"x"); z.writestr("ctypes/util.pyc", b"x")
t("modules_in maps package + modules", sorted(uc.modules_in(arch)) == ["ctypes.util", "multimod", "multimod.sync"])
t("archive_path walks up from a module inside it", uc.archive_path(os.path.join(arch, "multimod", "x.pyc")) == arch)
t("download_verified: hash match", uc.download_verified(LAT["mod_url"], SHA, lambda u: NEW) == NEW)
t("download_verified: wrong bytes -> None", uc.download_verified(LAT["mod_url"], SHA, lambda u: b"evil") is None)
t("download_verified: short hash -> None", uc.download_verified(LAT["mod_url"], SHA[:12], lambda u: NEW) is None)
lg = []
t("bad hash -> nothing pending", uc.prepare_update(LAT, lg.append, arch, lambda u: b"evil") is None)
t("other host refused", uc.prepare_update(dict(LAT, mod_url="https://evil.example/x"), lg.append, arch, lambda u: NEW) is None)
pend = uc.prepare_update(LAT, lg.append, arch, lambda u: NEW)
t("verified download -> pending, file untouched", pend and pend[1] == NEW and zipfile.is_zipfile(arch))
part = {"multimod": 1}
imported = []
def imp(n):
    imported.append(n)
    part[n] = 1
t("install imports the modules not loaded yet, then replaces",
  uc.install_update(pend, lg.append, part, imp) and sorted(imported) == ["ctypes.util", "multimod.sync"]
  and open(arch, "rb").read() == NEW and not os.path.exists(arch + ".new"))
with zipfile.ZipFile(arch, "w") as z:
    z.writestr("multimod/__init__.pyc", b"x"); z.writestr("multimod/broken.pyc", b"x")
def bad_imp(n):
    raise ImportError("nope")
t("a module that won't import -> not replaced", not uc.install_update(pend, lg.append, {"multimod": 1}, bad_imp)
  and zipfile.is_zipfile(arch))
uc._state.update(message=None, told=False, pending=None)
m = uc.run("S4OM.ts4script sha256 aa09ba654d08", lg.append, lambda u, f=None: LAT, lambda: False, lambda l, log: (LAT, NEW, arch))
t("run: download pending, out-of-date notice set for now", uc._state["pending"] and "out of date" in m)
notes = []
uc.on_lot(notes.append, lambda p, log: True)
t("lot entry installs it and says so", notes == [uc.updated_message(LAT)] and uc._state["pending"] is None)
uc.on_lot(notes.append, lambda p, log: True)
t("not shown twice", len(notes) == 1)
uc._state.update(message="old notice", told=False, pending=(LAT, NEW, arch))
notes = []
uc.on_lot(notes.append, lambda p, log: False)
t("install failed -> the out-of-date notice instead", notes == ["old notice"])
called = []
uc.run("S4OM.ts4script sha256 aa09ba654d08", lg.append, lambda u, f=None: LAT, lambda: True,
       lambda l, log: called.append(1))
t("launcher config but game started without the app: self-update still runs (12-09)", called == [1])
# 12-10: the S4OM app reinstalled its own older mod at every start - the self-update now seeds the app's cache
import json as _j
cd = tempfile.mkdtemp()
L = {"mod_version": "0.7.6.16", "mod_sha256": "AB" * 32, "version": "0.7.6", "mod_min_launcher": "0.7.1"}
t("no app cache yet: written with latest.json's app version", uc.seed_launcher_cache(L, b"NEWMOD", logs.append, cd))
m = _j.load(open(os.path.join(cd, "mod.json")))
t("cache meta names the app version, the sha (lower case) and the version",
  m["launcher"] == "0.7.6" and m["sha256"] == ("ab" * 32) and m["mod_version"] == "0.7.6.16")
t("cache file is the new mod", open(os.path.join(cd, "S4OM.ts4script"), "rb").read() == b"NEWMOD")
_j.dump({"sha256": "x", "launcher": "0.7.5.2"}, open(os.path.join(cd, "mod.json"), "w"))
uc.seed_launcher_cache(L, b"NEWER", logs.append, cd)
t("an existing cache keeps ITS app version (the app checks it)", _j.load(open(os.path.join(cd, "mod.json")))["launcher"] == "0.7.5.2")
_j.dump({"sha256": "x", "launcher": "0.6.9"}, open(os.path.join(cd, "mod.json"), "w"))
t("an app older than mod_min_launcher: cache left alone", not uc.seed_launcher_cache(L, b"X", logs.append, cd)
  and open(os.path.join(cd, "S4OM.ts4script"), "rb").read() == b"NEWER")

# 12-12: a failed read says why and is tried again (24 sessions never checked again)
uc._last_error[0] = "https: timed out"
lg2 = []
uc.run("S4OM.ts4script sha256 aa09ba654d08", lg2.append, lambda u, f=None: None, lambda: False)
t("failed read: reason logged, marked for a retry", lg2 == ["update check: couldn't read latest.json (https: timed out)"]
  and uc._state["failed"] is True and uc._last_error[0] == "")
uc.run("S4OM.ts4script sha256 aa09ba654d08", lg2.append, lambda u, f=None: LAT, lambda: True, lambda l, log: None)
t("read OK afterwards: no more retries", uc._state["failed"] is False)
t("retries after 1 and 5 min", uc.RETRY_AFTER == (60, 300))
print("%d/%d passed" % (ok, ok))
