# -*- coding: utf-8 -*-
"""Live log (multimod/live_log.py): reads only this session's lines, removes secrets, falls back
to HTTP, keeps lines while the server is down, obeys "live_log": false, picks up lastException."""
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["S4OM_LIVE_LOG"] = "0"   # the mod's own shipper must not send anything from a test
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402
t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import live_log as L  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


d = tempfile.mkdtemp()
try:
    log = os.path.join(d, "mp_debug.log")
    cfgp = os.path.join(d, "mp_launcher_config.json")
    with open(log, "w", encoding="utf-8") as f:
        f.write("[10:00:00] old session line\n")
    cfg = {"mode": "host", "name": "Kim", "room_code": "GN7RPT", "relay_token": "kody-6e6f04b528ad159f"}
    with open(cfgp, "w", encoding="utf-8") as f:
        json.dump(cfg, f)

    sent = []
    mode = {"https": "ok", "http": "ok"}

    def post(url, data, host=None):
        kind = "https" if url.startswith("https") else "http"
        if mode[kind] == "ssl":
            raise ImportError("No module named '_ssl'")
        if mode[kind] == "down":
            raise OSError("connection refused")
        sent.append((kind, host, json.loads(data.decode("utf-8"))))
        return 200

    clock = [1000.0]
    sh = L.Shipper(log_path=log, cfg_path=cfgp, sims_dir=d, post=post, now=lambda: clock[0])
    sh.started = time.time() - 5
    n0 = sh.tick()
    first = sent[-1][2]["lines"] if sent else []
    check("first run: earlier lines sent once, marked", n0 == 3 and first[1] == "[earlier] [10:00:00] old session line"
          and first[0].startswith("[earlier] ---- 1 lines") and first[2].startswith("[earlier] ---- end"))
    check("state saved after the backlog", json.load(open(os.path.join(d, "mp_live_log_state.json")))["sent_to"]
          == os.path.getsize(log))
    before0 = len(sent)
    check("nothing more to send", sh.tick() == 0 and len(sent) == before0)
    shx = L.Shipper(log_path=log, cfg_path=cfgp, sims_dir=d, post=post, now=lambda: clock[0])
    check("next start: nothing earlier left to send", shx.tick() == 0 and len(sent) == before0)

    with open(log, "a", encoding="utf-8") as f:
        f.write("[10:01:00] joined room GN7RPT with kody-6e6f04b528ad159f\n")
        f.write("[10:01:01] save at C:\\Users\\Jane Doe\\Documents\\Electronic Arts\n")
        f.write("[10:01:02] half a li")
    n = sh.tick()
    b = sent[-1][2] if sent else {}
    check("two complete lines sent over https", n == 2 and sent[-1][0] == "https")
    check("room code and token removed",
          "GN7RPT" not in json.dumps(b) and "6e6f04b528ad159f" not in json.dumps(b))
    check("user name in a path removed", "Jane Doe" not in json.dumps(b) and "C:\\Users\\<user>" in b["lines"][1])
    check("batch fields", b["session"] == sh.session and len(b["session"]) == 32 and b["role"] == "host"
          and b["name"] == "Kim")
    with open(log, "a", encoding="utf-8") as f:
        f.write("ne\n")
    sh.tick()
    check("unfinished line sent once complete", sent[-1][2]["lines"] == ["[10:01:02] half a line"])

    # HTTPS missing in the game's Python -> plain HTTP to the box, and it stays there.
    mode["https"] = "ssl"
    for i in range(4):
        with open(log, "a", encoding="utf-8") as f:
            f.write("[10:02:0{}] line {}\n".format(i, i))
        sh.tick()
    check("falls back to http with Host header", sent[-1][0] == "http" and sent[-1][1] == "s4om.gg")
    check("https given up once SSL is missing", sh.https_broken and sh.transport == "http")
    sh2 = L.Shipper(log_path=log, cfg_path=cfgp, sims_dir=d, post=post, now=lambda: clock[0])
    sh2.backlog = []
    mode["https"] = "down"
    with open(log, "a", encoding="utf-8") as f:
        f.write("[10:02:09] net blip\n")
    sh2.offset -= len("[10:02:09] net blip\n")
    sh2.tick()
    check("a network error on https falls back for that batch only", sent[-1][0] == "http" and not sh2.https_broken)
    mode["https"] = "ssl"
    sh.offset = os.path.getsize(log)   # the blip line was for sh2 only

    # Server down: lines kept, sent later in order.
    mode["http"] = "down"
    with open(log, "a", encoding="utf-8") as f:
        f.write("[10:03:00] while down A\n[10:03:01] while down B\n")
    before = len(sent)
    sh.tick()
    check("kept while the server is down", len(sent) == before and len(sh.queue) == 2 and sh.next_try > clock[0])
    mode["http"] = "ok"
    sh.tick()
    check("not retried before the backoff", len(sent) == before)
    clock[0] += 120
    sh.tick()
    check("sent after the backoff", sent[-1][2]["lines"] == ["[10:03:00] while down A", "[10:03:01] while down B"])

    # lastException written during the session.
    with open(os.path.join(d, "lastException.txt"), "w", encoding="utf-8") as f:
        f.write("<report>\nTraceback (most recent call last):\n  File x\nKeyError: 5\n</report>\n")
    sh.tick()
    lines = sent[-1][2]["lines"]
    check("lastException sent", any("the game wrote lastException.txt" in l for l in lines)
          and "[lastException] KeyError: 5" in lines)
    before = len(sent)
    sh.tick()
    check("same lastException not sent twice", len(sent) == before)

    # 12-12: the game appends to lastException.txt - only the new report goes, not the file again.
    with open(os.path.join(d, "lastException.txt"), "a", encoding="utf-8") as f:
        f.write("<report>\nValueError: 9\n</report>\n")
    st = os.stat(os.path.join(d, "lastException.txt"))
    os.utime(os.path.join(d, "lastException.txt"), (st.st_atime, st.st_mtime + 5))
    clock[0] += 120
    sh.tick()
    lines = sent[-1][2]["lines"]
    check("appended lastException: only the new lines go", "[lastException] ValueError: 9" in lines
          and "[lastException] KeyError: 5" not in lines and any("3 new lines, 8 in all" in l for l in lines))
    # 12-14: a rewrite that only adds a closing </root> is not a new report.
    with open(os.path.join(d, "lastException.txt"), "a", encoding="utf-8") as f:
        f.write("</root>\n")
    os.utime(os.path.join(d, "lastException.txt"), (st.st_atime, st.st_mtime + 7))
    clock[0] += 120
    before = len(sent)
    sh.tick()
    check("lone </root> added: nothing sent",
          not any("[lastException]" in l for x in sent[before:] for l in x[2]["lines"]))
    check("report_content drops xml wrapper lines",
          L.report_content(["<?xml version=\"1.0\" ?>", "<root>", " </root> ", "KeyError: 1"]) == ["KeyError: 1"])
    with open(os.path.join(d, "lastException.txt"), "w", encoding="utf-8") as f:
        f.write("<report>\nIndexError: 1\n</report>\n")
    os.utime(os.path.join(d, "lastException.txt"), (st.st_atime, st.st_mtime + 10))
    clock[0] += 120
    sh.tick()
    lines = sent[-1][2]["lines"]
    check("rewritten lastException: sent whole again", "[lastException] IndexError: 1" in lines
          and any("lastException.txt (3 lines)" in l for l in lines))
    from multimod import live_log as _ll
    check("new_exception_lines: none / grown / shorter / other start",
          _ll.new_exception_lines(None, ["a"]) == 0
          and _ll.new_exception_lines((1, 2, "a"), ["a", "b", "c"]) == 2
          and _ll.new_exception_lines((1, 5, "a"), ["a", "b"]) == 0
          and _ll.new_exception_lines((1, 1, "x"), ["a", "b"]) == 0)

    # A crash / error file from just before this session (the last game's end) is sent once;
    # an old one is not.
    recent = os.path.join(d, "lastCrash_2026.txt")
    with open(recent, "w", encoding="utf-8") as f:
        f.write("<crash>\nAccess violation\n</crash>\n")
    os.utime(recent, (sh.started - 120, sh.started - 120))
    old = os.path.join(d, "lastException_old.txt")
    with open(old, "w", encoding="utf-8") as f:
        f.write("<report>\nold one\n</report>\n")
    os.utime(old, (sh.started - 3 * 3600, sh.started - 3 * 3600))
    clock[0] += 120
    sh.tick()
    lines = sent[-1][2]["lines"]
    check("previous session's lastCrash sent, marked as before",
          any("the game wrote lastCrash_2026.txt" in l and "before this session started" in l for l in lines)
          and "[lastException] Access violation" in lines)
    check("an old lastException is not sent", not any("old one" in l for l in lines))
    before = len(sent)

    # Turned off in the launcher config.
    cfg["live_log"] = False
    with open(cfgp, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    with open(log, "a", encoding="utf-8") as f:
        f.write("[10:04:00] private\n")
    check("live_log false sends nothing", sh.tick() is None and len(sent) == before)
    sh3 = L.Shipper(log_path=log, cfg_path=cfgp, sims_dir=d, post=post, now=lambda: clock[0])
    cfg["live_log"] = True
    with open(cfgp, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    sh3.tick()
    check("lines written while off are never sent later",
          not any("private" in l for _, _, b in sent for l in b["lines"]))

    # Queue cap.
    cfg["live_log"] = True
    with open(cfgp, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    mode["http"] = "down"
    with open(log, "a", encoding="utf-8") as f:
        f.write("".join("[10:05:00] flood {}\n".format(i) for i in range(L.MAX_QUEUE + 50)))
    sh.tick()
    check("queue capped, dropped counted", len(sh.queue) == L.MAX_QUEUE and sh.dropped >= 50)

    check("backlog range: first run = last 1 MB", L.backlog_range(None, 5 * 1024 * 1024) == (4 * 1024 * 1024, 5 * 1024 * 1024))
    check("backlog range: from where we got to", L.backlog_range(300, 900) == (300, 900))
    check("backlog range: log cleared since", L.backlog_range(5000, 900) == (0, 900))
    check("batch by bytes", L.take_batch(["x" * 1000] * 800, 800, 10000) == 9 and L.take_batch(["y" * 99999], 800, 10) == 1)
    check("LAN room code removed", L.redact("discovered room at 192.168.1.2: PC (2 players) code=Q8KT4L") ==
          "discovered room at 192.168.1.2: PC (2 players) code=<room>" and L.redact("exit code 0") == "exit code 0")
    check("redact pure", L.redact("C:/Users/bob/x ab-0123456789abcdef", ["ZZZZ"]) == "C:/Users/<user>/x <token>")
    # 12-17: Mac and Linux home folders
    check("redact mac home", L.redact("S4OM folder: /Users/jane doe/Documents/Electronic Arts/The Sims 4")
          == "S4OM folder: /Users/<user>/Documents/Electronic Arts/The Sims 4")
    check("redact mac in json", L.redact('{"exe": "/Users/bob/Library/x"}') == '{"exe": "/Users/<user>/Library/x"}')
    check("redact linux home", L.redact("path=/home/alice/.steam/x") == "path=/home/<user>/.steam/x")
    check("redact line start", L.redact("/Users/bob/x") == "/Users/<user>/x")
    check("no redact mid-word", L.redact("api/Users/list") == "api/Users/list")
    check("role", L.role_of({"mode": "join"}) == "guest" and L.role_of({}) == "solo")
    rep = "<report><desyncdata>Exception (TypeError: x)&#13;&#10;Traceback:&#13;&#10;&#13;&#10;  File a.py&#13;&#10;  File " + "b" * 3000 + ".py</desyncdata></report>"
    ex = L.expand_report_lines(["<?xml?><root>", rep, "</root>"])
    check("game report: one line per traceback line", ex[1] == "<report><desyncdata>Exception (TypeError: x)" and
          ex[2] == "Traceback:" and ex[3] == "  File a.py" and ex[4].endswith(".py</desyncdata></report>"))
    check("game report: plain lines untouched", ex[0] == "<?xml?><root>" and ex[-1] == "</root>" and len(ex) == 6)
finally:
    shutil.rmtree(d, ignore_errors=True)

print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
