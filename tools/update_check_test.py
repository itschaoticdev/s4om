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
# 12-14: the game's own ctypes package (no util in it) shadows ours -> ctypes.util is skipped, not a blocker
import types as _types
with zipfile.ZipFile(arch, "w") as z:
    z.writestr("multimod/__init__.pyc", b"x"); z.writestr("ctypes/__init__.pyc", b"x"); z.writestr("ctypes/util.pyc", b"x")
game_ct = _types.ModuleType("ctypes"); game_ct.__path__ = [os.path.join(os.path.dirname(arch), "GamePython", "ctypes")]
ours_mm = _types.ModuleType("multimod"); ours_mm.__path__ = [os.path.join(arch, "multimod")]
t("shadowed: game's own ctypes -> True", uc.shadowed("ctypes.util", arch, {"ctypes": game_ct}))
t("shadowed: our package -> False", not uc.shadowed("multimod.sync", arch, {"multimod": ours_mm}))
t("shadowed: top not loaded -> False", not uc.shadowed("ctypes.util", arch, {}))
t("shadowed: no path info -> False", not uc.shadowed("multimod.x", arch, {"multimod": 1}))
tried = []
def imp_fail(n):
    tried.append(n); raise ImportError("No module named " + n)
t("install: shadowed ctypes.util skipped, file replaced",
  uc.install_update(pend, lg.append, {"multimod": ours_mm, "ctypes": game_ct}, imp_fail) and tried == []
  and open(arch, "rb").read() == NEW)
# 12-16: a Mac game has no _ctypes: our ctypes can never import there -> not a blocker
with zipfile.ZipFile(arch, "w") as z:
    z.writestr("multimod/__init__.pyc", b"x"); z.writestr("ctypes/__init__.pyc", b"x"); z.writestr("ctypes/_endian.pyc", b"x")
def mac_imp(n):
    if n.startswith("ctypes"):
        raise ModuleNotFoundError("No module named '_ctypes'", name="_ctypes")
    raise ImportError("nope")
names_ct = ["multimod", "ctypes", "ctypes._endian"]
t("cant_load_here: missing native module", uc.cant_load_here(ModuleNotFoundError("x", name="_ctypes"), names_ct))
t("cant_load_here: one of ours missing -> no", not uc.cant_load_here(ModuleNotFoundError("x", name="ctypes.util"), names_ct)
  and not uc.cant_load_here(ModuleNotFoundError("x", name="multimod.sync"), names_ct))
t("cant_load_here: plain error -> no", not uc.cant_load_here(ImportError("nope"), names_ct)
  and not uc.cant_load_here(ValueError("x"), names_ct))
t("install on a Mac: ctypes can't load there, file replaced",
  uc.install_update(pend, lg.append, {"multimod": ours_mm}, mac_imp) and open(arch, "rb").read() == NEW)
with zipfile.ZipFile(arch, "w") as z:
    z.writestr("multimod/__init__.pyc", b"x"); z.writestr("multimod/broken.pyc", b"x")
t("still waits for our own module that fails", not uc.install_update(pend, lg.append, {"multimod": ours_mm}, mac_imp))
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
_real_app = uc.installed_app_version
uc.installed_app_version = lambda: ""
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

# 12-12: the installed app's own version (uninstall entry) wins - a 0.7.5 app that never wrote mod.json
uc.installed_app_version = lambda: "0.7.5"
cd2 = tempfile.mkdtemp()
uc.seed_launcher_cache(L, b"NEW2", logs.append, cd2)
t("no cache meta, app 0.7.5 installed: labelled 0.7.5 (what that app accepts)", _j.load(open(os.path.join(cd2, "mod.json")))["launcher"] == "0.7.5")
_j.dump({"sha256": "x", "launcher": "0.7.4"}, open(os.path.join(cd2, "mod.json"), "w"))
uc.seed_launcher_cache(L, b"NEW3", logs.append, cd2)
t("stale meta from an older app: the installed app's version wins", _j.load(open(os.path.join(cd2, "mod.json")))["launcher"] == "0.7.5")
uc.installed_app_version = lambda: "0.6.9"
t("installed app older than mod_min_launcher: left alone", not uc.seed_launcher_cache(L, b"X", logs.append, cd2))
uc.installed_app_version = _real_app
t("installed_app_version returns a version string or empty", isinstance(uc.installed_app_version(), str))
t("uninstall key path", uc.APP_UNINSTALL_KEY.startswith("Software" + chr(92) + "Microsoft") and uc.APP_UNINSTALL_KEY.endswith("0001}_is1"))

# 12-12: a failed read says why and is tried again (24 sessions never checked again)
uc._last_error[0] = "https: timed out"
lg2 = []
uc.run("S4OM.ts4script sha256 aa09ba654d08", lg2.append, lambda u, f=None: None, lambda: False)
t("failed read: reason logged, marked for a retry", lg2 == ["update check: couldn't read latest.json (https: timed out)"]
  and uc._state["failed"] is True and uc._last_error[0] == "")
uc.run("S4OM.ts4script sha256 aa09ba654d08", lg2.append, lambda u, f=None: LAT, lambda: True, lambda l, log: None)
t("read OK afterwards: no more retries", uc._state["failed"] is False)
t("retries after 1 and 5 min", uc.RETRY_AFTER == (60, 300))

# 12-12: players who never reached a lot never installed: the file is kept and installed at the next main menu
import hashlib as _h
pc = tempfile.mkdtemp()
NEWB = b"NEW-MOD-BYTES"
LP = {"mod_version": "0.7.6.47", "mod_sha256": _h.sha256(NEWB).hexdigest()}
t("kept for the next start", uc.save_pending(LP, NEWB, "ce78f9d7cf78", logs.append, pc))
t("not kept without our own hash", not uc.save_pending(LP, NEWB, None, logs.append, tempfile.mkdtemp()))
arch2 = os.path.join(tempfile.mkdtemp(), "S4OM.ts4script")
pend2 = uc.load_pending("ce78f9d7cf78", arch2, pc)
t("loaded back for the same build", pend2 is not None and pend2[1] == NEWB and pend2[2] == arch2
  and pend2[0]["mod_version"] == "0.7.6.47")
t("a source tree (no archive) installs nothing", uc.load_pending("ce78f9d7cf78", None, pc) is None)
uc.save_pending(LP, NEWB, "ce78f9d7cf78", logs.append, pc)
t("another build running (updated by hand): nothing, and the kept file is removed",
  uc.load_pending("aaaaaaaaaaaa", arch2, pc) is None and not os.path.exists(os.path.join(pc, uc.PENDING_META)))
uc.save_pending(LP, NEWB, "ce78f9d7cf78", logs.append, pc)
open(os.path.join(pc, uc.PENDING_NAME), "wb").write(b"tampered")
t("file changed on disk: hash refused, removed", uc.load_pending("ce78f9d7cf78", arch2, pc) is None
  and not os.path.exists(os.path.join(pc, uc.PENDING_NAME)))
uc.save_pending(LP, NEWB, "ce78f9d7cf78", logs.append, pc)
inst = []
uc._state.update(pending=None, message=None, told=False, log=logs.append)
r = uc.on_menu("S4OM.ts4script sha256 ce78f9d7cf78", lambda p, log: inst.append(p[0]["mod_version"]) or True, pc, arch2)
t("main menu installs the kept update, then forgets it", r and inst == ["0.7.6.47"]
  and not os.path.exists(os.path.join(pc, uc.PENDING_META)) and "0.7.6.47" in (uc._state["message"] or ""))
t("main menu again: nothing left to install", not uc.on_menu("S4OM.ts4script sha256 ce78f9d7cf78", lambda p, log: True, pc, arch2))
uc._state["pending"] = (LP, NEWB, arch2)
inst = []
uc.on_menu("S4OM.ts4script sha256 ce78f9d7cf78", lambda p, log: inst.append("mem") or True, pc, arch2)
t("this session's download, if done by the main menu, goes in there", inst == ["mem"] and uc._state["pending"] is None)
uc.save_pending(LP, NEWB, "ce78f9d7cf78", logs.append, pc)
t("install refused (a module didn't import): kept for next time",
  not uc.on_menu("S4OM.ts4script sha256 ce78f9d7cf78", lambda p, log: False, pc, arch2)
  and os.path.exists(os.path.join(pc, uc.PENDING_META)))
uc._state["mine"] = "ce78f9d7cf78"
uc.launcher_cache_dir = lambda: pc
pd = uc.prepare_update(dict(LP, mod_url="https://s4om.gg/download/x"), logs.append, arch2, lambda u: NEWB)
t("prepare_update keeps the file with the build it replaces",
  pd is not None and _j.load(open(os.path.join(pc, uc.PENDING_META)))["replaces"] == "ce78f9d7cf78")
# 12-15: the bundled ctypes/util.py failed to import whenever the game's own ctypes won (31 sessions wrote an
# exception report at every start); nothing in S4OM uses it, so it must not come back into the ts4script.
t("ctypes/util.py not bundled", not os.path.exists(os.path.join(here, "..", "src", "ctypes", "util.py")))
# 12-15: a download cut part-way resumes with a Range request instead of failing the whole update
class _R:
    def __init__(self, status, headers, body, cut=None, boom=False):
        self.status, self.headers, self.boom = status, headers, boom
        self.left = body[:cut] if cut is not None else body
    def read(self, n):
        if not self.left and self.boom:
            raise OSError("timed out")
        c, self.left = self.left[:n], self.left[n:]
        return c
    def close(self):
        pass
BODY = bytes(range(256)) * 40          # 10240 bytes
def _server(cuts, honour_range=True):
    opened = []
    def open_at(off):
        opened.append(off)
        cut = cuts.pop(0) if cuts else None
        if off and honour_range:
            return _R(206, {"Content-Range": "bytes %d-%d/%d" % (off, len(BODY) - 1, len(BODY))}, BODY[off:], cut)
        return _R(200, {"Content-Length": str(len(BODY))}, BODY, cut)
    return open_at, opened
o, seen = _server([3000, 4000])
t("resume: cut twice -> whole file, Range from where it stopped",
  uc.read_resumable(o, chunk=512) == BODY and seen == [0, 3000, 7000])
o, seen = _server([3000], honour_range=False)
t("resume: server ignores Range -> starts over, still whole", uc.read_resumable(o, chunk=512) == BODY and seen == [0, 3000])
o, seen = _server([0, 0, 0, 0])
t("resume: no progress twice -> gives up", uc.read_resumable(o, chunk=512) is None and len(seen) == 2)
def _seq(*rs):
    it = iter(rs)
    return lambda off: next(it)
t("resume: timeout mid-read keeps what came",
  uc.read_resumable(_seq(_R(200, {"Content-Length": "10240"}, BODY, 5000, boom=True),
                         _R(206, {"Content-Range": "bytes 5000-10239/10240"}, BODY[5000:])), chunk=512) == BODY)
t("resume: wrong range back -> None",
  uc.read_resumable(_seq(_R(200, {"Content-Length": "10240"}, BODY, 5000),
                         _R(206, {"Content-Range": "bytes 0-10239/10240"}, BODY)), chunk=512) is None)
t("resume: no length + clean end -> body", uc.read_resumable(lambda off: _R(200, {}, b"abc"), chunk=2) == b"abc")
t("resume: open fails every time -> None", uc.read_resumable(lambda off: 1 / 0) is None)
# 12-17: the app is Windows-only - Mac/Linux players are pointed at the mod file
t("notice: windows no app -> install the app", "Install the S4OM app" in uc.message({"mod_version": "9"}, False, "win32"))
t("notice: mac -> download the mod file", "s4om.gg/download/S4OM.ts4script" in uc.message({"mod_version": "9"}, False, "darwin")
  and "S4OM app" not in uc.message({"mod_version": "9"}, False, "darwin"))
t("notice: launcher keeps its text", "Start the game from the S4OM app" in uc.message({"mod_version": "9"}, True, "darwin"))
print("%d/%d passed" % (ok, ok))
