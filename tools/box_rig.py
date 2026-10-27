# -*- coding: utf-8 -*-
"""Drive the ONE real Sims 4 on the box for S4OM sync tests (with fake_peer.py as the 2nd player).

  python tools/box_rig.py start                 fresh game, loads the test save (Slot_0000ff41)
  python tools/box_rig.py console "cmd" ...     run console commands in the game
  python tools/box_rig.py send SECONDS "cmd"... game hosts; fake joins + records; commands run
                                                while recording -> tools/fake_peer_out.json
  python tools/box_rig.py apply SCRIPT.json SECONDS   fake hosts + replays SCRIPT; game joins
  python tools/box_rig.py log [N]               S4OM log lines since the last rig command
  python tools/box_rig.py stop                  close the game, restore the joiner config

Rules learned the hard way: one role per game start (hosting then joining closed the game);
never let test code touch the real Documents folder (fake_peer/two_process_test isolate it).
"""
import json
import io
import os
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
SIMS = os.path.join(os.path.expanduser("~"), "Documents", "Electronic Arts", "The Sims 4")
MODS = os.path.join(SIMS, "Mods")
LOG = os.path.join(MODS, "mp_debug.log")
CFG = os.path.join(MODS, "mp_launcher_config.json")
MARK = os.path.join(HERE, ".rig_mark")
BUILD = os.path.join(HERE, "..", "build", "S4OM.ts4script")
JOINER_CFG_BAK = os.environ.get("S4OM_RIG_CFG_BAK", "")
sys.path.insert(0, r"C:\simlink\tools")


def ui():
    import re_ui
    return re_ui


def game_running():
    out = subprocess.run(["tasklist"], capture_output=True, text=True).stdout
    return "TS4_x64.exe" in out


def log_lines():
    try:
        with open(LOG, encoding="utf-8", errors="replace") as f:
            return f.readlines()
    except OSError:
        return []


def mark():
    open(MARK, "w").write(str(len(log_lines())))


def since_mark():
    try:
        n = int(open(MARK).read())
    except (OSError, ValueError):
        n = 0
    return log_lines()[n:]


def wait_for(text, timeout, start=0):
    end = time.time() + timeout
    while time.time() < end:
        if any(text in l for l in log_lines()[start:]):
            return True
        time.sleep(3)
    return False


def start():
    if game_running():
        subprocess.run(["taskkill", "/IM", "TS4_x64.exe", "/F"], capture_output=True)
        time.sleep(8)
    import shutil
    shutil.copy2(BUILD, os.path.join(MODS, "S4OM.ts4script"))
    json.dump({"autoload_slot": 0xff41, "autoload_id": uuid.uuid4().hex, "name": "Claude",
               "dev_console": True}, open(CFG, "w"))
    n = len(log_lines())
    subprocess.run(["powershell", "-NoProfile", "-Command", "Start-Process 'steam://rungameid/1222670'"])
    end = time.time() + 150
    while not game_running() and time.time() < end:
        time.sleep(4)
    ok = wait_for("autoload: slot 65345 opened", 420, n)
    time.sleep(8)
    mark()
    print("game ready" if ok else "game did NOT load (check screen)")
    return ok


CMD = os.path.join(MODS, "mp_cmd.json")


def ensure():
    """Use the game that is already running (it has the mod loaded); start one only if there is none.
    Pair with hot() after changing source: no restart needed for code changes."""
    if game_running():
        mark()
        return True
    return start()


def hot(*modules):
    """Run the source-tree version of these multimod modules in the live game (mod command mp_hot)."""
    console(*["mp_hot " + m for m in modules], gap=2.0)


def console(*cmds, gap=2.0):
    """Run console commands through the mod's command file (no keypresses - typing into the game
    hit hotkeys and closed it). Needs "dev_console": true in the config (start() sets it)."""
    for c in cmds:
        tmp = CMD + ".tmp"
        json.dump({"cmd": "console", "line": c, "ts": time.time()}, open(tmp, "w"))
        os.replace(tmp, CMD)
        time.sleep(1.2)
        ok = any("console via file: " + c in l for l in log_lines()[-40:])
        print(c, "->", ok)
        time.sleep(max(0.0, gap - 1.2))


def fake(args):
    return subprocess.Popen([sys.executable, os.path.join(HERE, "fake_peer.py")] + args,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def send(seconds, *cmds):
    mark()
    console("mp_host 7799", "mp_sync")
    console("clock.setspeed one")
    p = fake(["join", "127.0.0.1", "7799", str(seconds)])
    time.sleep(8)
    console(*cmds, gap=6.0)
    out = p.communicate()[0]
    print(out.strip().splitlines()[-1] if out.strip() else "(fake peer printed nothing)")


def apply(script, seconds):
    mark()
    p = fake(["host", "7798", str(seconds), script])
    time.sleep(2)
    console("mp_join 127.0.0.1 7798")
    out = p.communicate()[0]
    print(out.strip().splitlines()[-1] if out.strip() else "(fake peer printed nothing)")


def stop():
    subprocess.run(["taskkill", "/IM", "TS4_x64.exe", "/F"], capture_output=True)
    if JOINER_CFG_BAK and os.path.exists(JOINER_CFG_BAK):
        import shutil
        shutil.copy2(JOINER_CFG_BAK, CFG)
    print("stopped")


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[0] == "start":
        start()
    elif a[0] == "console":
        console(*a[1:])
    elif a[0] == "send":
        send(int(a[1]), *a[2:])
    elif a[0] == "apply":
        apply(a[1], int(a[2]))
    elif a[0] == "log":
        lines = [l.rstrip() for l in since_mark() if "PING" not in l and "state refresh" not in l]
        print("\n".join(lines[-int(a[1]) if len(a) > 1 else -60:]))
    elif a[0] == "stop":
        stop()
