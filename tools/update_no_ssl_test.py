"""12-13 Willi: a game install with neither _ssl nor the idna codec still reads latest.json and the mod file.

Run: py -3.12 -I tools/update_no_ssl_test.py   (uses the live s4om.gg / relay.s4om.gg)
Blocks ssl/_ssl/encodings.idna before update_check is imported, like the broken installs, then checks:
  1. urllib really fails the same two ways (https: unknown url type; http: idna) - the test copies the bug
  2. _fetch() still returns latest.json (through the raw-socket fallback)
  3. _get_bytes() of the mod file returns bytes whose sha256 matches latest.json
"""
import hashlib
import importlib.abc
import os
import sys

BLOCK = {"ssl", "_ssl", "encodings.idna"}


class _Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name in BLOCK:
            raise ImportError("blocked for the test: " + name)
        return None


for m in list(BLOCK):
    sys.modules.pop(m, None)
sys.meta_path.insert(0, _Blocker())

import importlib.util  # noqa: E402
import tempfile  # noqa: E402
import types  # noqa: E402

# the same stubs as update_check_test.py (the real multimod package needs the game's sims4 modules)
sys.modules["multimod"] = types.ModuleType("multimod")
_tmp = tempfile.mkdtemp()
_ud = types.ModuleType("multimod.userdir")
_ud.sims_path = lambda *a: os.path.join(_tmp, *a)
sys.modules["multimod.userdir"] = _ud
sys.modules["multimod"].userdir = _ud
_spec = importlib.util.spec_from_file_location(
    "multimod.update_check", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "multimod", "update_check.py"))
uc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(uc)

fails = 0


def check(ok, what):
    global fails
    print(("PASS " if ok else "FAIL ") + what)
    fails += 0 if ok else 1


# 1. the bug is reproduced
try:
    uc._get(uc.URL_HTTPS)
    check(False, "https without _ssl fails")
except Exception as e:
    check("unknown url type" in str(e), "https without _ssl fails ({})".format(e))
try:
    uc._get(uc.URL_HTTP, uc.HOST_HEADER)
    check(False, "plain http without idna fails")
except Exception as e:
    check("idna" in str(e), "plain http without idna fails ({})".format(e))

# 2. latest.json still arrives
latest = uc._fetch(uc.URL_HTTPS, uc.URL_HTTP)
print("last error:", uc._last_error[0])
check(isinstance(latest, dict) and latest.get("mod_sha256"), "latest.json read through the raw fallback")

# 3. the mod file still arrives, intact
url = (latest or {}).get("mod_url") or ""
data = uc._get_bytes(url) if url else None
check(bool(data) and hashlib.sha256(data).hexdigest() == latest.get("mod_sha256"),
      "mod file {} downloaded and its sha256 matches ({} bytes)".format(url, len(data or b"")))

print("{} failed".format(fails) if fails else "all passed")
sys.exit(1 if fails else 0)
