"""howto_tip: tell players without the S4OM app how to start co-op (12-12)."""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import two_process_test as t  # noqa: E402

t._install_game_stubs()
sys.path.insert(0, t.SRC)

from multimod import howto_tip as ht  # noqa: E402

res = []


def check(name, cond):
    res.append(bool(cond))
    if not cond:
        print("FAIL", name)


check("no app, not in session, never shown", ht.should_show(False, False, 0))
check("app used: never", not ht.should_show(True, False, 0))
check("in a session: never", not ht.should_show(False, True, 0))
check("third time still", ht.should_show(False, False, ht.MAX_SHOWN - 1))
check("after MAX_SHOWN: never", not ht.should_show(False, False, ht.MAX_SHOWN))
check("tip names both commands, the console keys and the app", all(k in ht.TIP for k in
      ("mp_host", "mp_join", "Ctrl+Shift+C", "s4om.gg")))
check("Mac console keys", ht.CONSOLE_KEYS in ("Ctrl+Shift+C", "Cmd+Shift+C") and ht.CONSOLE_KEYS in ht.TIP)
check("state file next to mp_debug.log", os.path.basename(ht.STATE_PATH) == "mp_tips_state.json")

logs, notes = [], []
ht.network._log = logs.append
ht.network._notify = notes.append
d = tempfile.mkdtemp()
try:
    path = os.path.join(d, "mp_tips_state.json")
    shown = 0
    for start in range(5):          # five game starts
        ht._done[0] = False
        if ht.on_lot(path, has_config=False, in_session=False):
            shown += 1
        ht.on_lot(path, has_config=False, in_session=False)   # second lot of the same start: nothing
    check("shown on the first 3 game starts only", shown == 3 and len(notes) == 3)
    check("logged with the count", any("howto tip: shown (3 of 3)" in l for l in logs))
    os.remove(path)
    notes.clear()
    ht._done[0] = False
    check("app config: not shown", not ht.on_lot(path, has_config=True, in_session=False) and not notes)
    ht._done[0] = False
    check("in session: not shown", not ht.on_lot(path, has_config=False, in_session=True) and not notes)
    check("not shown = not counted", not os.path.exists(path))
    with open(path, "w") as f:
        f.write("{broken")
    ht._done[0] = False
    check("broken state file = 0", ht.on_lot(path, has_config=False, in_session=False) and len(notes) == 1)
    ht._done[0] = False
    check("unwritable path: still shown, logged", ht.on_lot(os.path.join(d, "nope", "x.json"),
                                                            has_config=False, in_session=False)
          and any("could not save" in l for l in logs))
finally:
    shutil.rmtree(d, ignore_errors=True)

print("howto_tip_test: {}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
