# 12-08: the host's address typed with a port (FedUpWizardPC: "192.168.1.158:7655" -> ":7655:7655").
import ast, os, sys
here = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(here, "..", "src", "multimod", "network.py"), encoding="utf-8").read()
fns = [n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef)
       and n.name in ("split_host_port", "lan_connect_timeout", "drop_failed_notices", "ip_typo_fix", "port_typed_as_host", "looks_like_room_code", "room_code_after_lookup_miss", "vpn_kind")]
ns = {"_pending_notifs": [], "_notif_q": []}
for n in ast.parse(src).body:
    if isinstance(n, ast.Assign) and any(getattr(t_, "id", "") == "_HOME_TYPOS" for t_ in n.targets):
        ns["_HOME_TYPOS"] = eval(compile(ast.Expression(n.value), "typos", "eval"), ns)
try:
    mod = ast.Module(fns, [])
except TypeError:
    mod = ast.Module(fns)
exec(compile(mod, "split_host_port", "exec"), ns)
S = ns["split_host_port"]
ok = 0
def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name); ok += bool(cond)
    if not cond: sys.exit(1)
t("plain IP keeps the default port", S("192.168.1.158", None, 7655) == ("192.168.1.158", 7655))
t("IP:port typed in the box", S("192.168.1.158:7655", None, 7655) == ("192.168.1.158", 7655))
t("IP:other port wins over the default", S("192.168.1.158:9000", None, 7655) == ("192.168.1.158", 9000))
t("explicit port argument wins", S("192.168.1.158:9000", "7700", 7655) == ("192.168.1.158", 7700))
t("spaces, scheme and slash", S("  tcp://192.168.1.158:7655/ ", None, 7655) == ("192.168.1.158", 7655))
t("[IPv6]:port", S("[fe80::1]:7655", None, 1) == ("fe80::1", 7655))
t("bare IPv6 untouched", S("fe80::1", None, 7655) == ("fe80::1", 7655))
t("name:port", S("myhost.local:7655", None, 1) == ("myhost.local", 7655))
t("garbage port ignored", S("1.2.3.4:abc", None, 7655) == ("1.2.3.4:abc", 7655))
L = ns["lan_connect_timeout"]
t("LAN 192.168 -> short connect wait", L("192.168.1.85") == 4.0)
t("LAN 10.x and 172.16-31 -> short", L("10.0.0.5") == 4.0 and L("172.20.1.1") == 4.0)
t("internet address -> OS default", L("26.186.193.161") is None and L("172.32.0.1") is None)
t("names and junk -> OS default", L("myhost.local") is None and L("") is None and L(None) is None)
pend = [(1.0, "Connection failed: [WinError 10060] ..."), (2.0, "Room code: ABC")]
q = ["Connection failed: x", "Connected to host 192.168.1.85:7655"]
ns["drop_failed_notices"](pend, q)
t("a held 'Connection failed' goes once connected, other notices stay",
  pend == [(2.0, "Room code: ABC")] and q == ["Connected to host 192.168.1.85:7655"])
F = ns["ip_typo_fix"]
t("198.168 typo -> 192.168 (12-13)", F("198.168.88.10") == "192.168.88.10")
t("192.186 / 129.168 swaps -> 192.168", F("192.186.1.5") == "192.168.1.5" and F("129.168.0.2") == "192.168.0.2")
t("a real home address: no hint", F("192.168.88.10") is None)
t("internet / Hamachi / names: no hint", F("25.23.196.185") is None and F("41.193.82.183") is None
  and F("myhost.local") is None and F("") is None and F(None) is None)
t("out-of-range parts: no hint", F("198.168.300.1") is None)
t("<ip> brackets typed from the help text (12-14)", S("<25.15.3.230>") == ("25.15.3.230", None)
  and S("<192.168.1.5:7655>") == ("192.168.1.5", 7655) and S('"10.0.0.2"', 7655) == ("10.0.0.2", 7655))
t("trailing full stop / comma off; [v6] untouched", S("192.168.1.5.") == ("192.168.1.5", None)
  and S("192.168.1.5,") == ("192.168.1.5", None) and S("[::1]:7700") == ("::1", 7700))
R = ns["looks_like_room_code"]
t("room code typed into mp_join (12-14 vta5zu)", R("vta5zu") and R("VTA5ZU") and R(" k7m2pq "))
t("not room codes: addresses, names, ports, I/O/0/1", not R("192.168.1.5") and not R("25.15.1.33") and not R("7655")
  and not R("GAMING") and not R("desktop") and not R("abc123") and not R("pc2024") and not R("288-780-276.local")
  and not R("ABCDEF") and not R("") and not R(None))
M = ns["room_code_after_lookup_miss"]
import socket as _sk
_miss = _sk.gaierror(11001, "getaddrinfo failed")
_refused = ConnectionRefusedError(10061, "refused")
t("lookup miss on a room code -> join the room", M(_miss, "vta5zu", False) == "VTA5ZU")
t("no fallback: found PCs, other errors, reached hosts, non-codes", M(_refused, "vta5zu", False) == ""
  and M(_miss, "vta5zu", True) == "" and M(_miss, "myhost", False) == "" and M(_miss, "192.168.1.5", False) == ""
  and M(TimeoutError("timed out"), "desk42", False) == "")
V = ns["vpn_kind"]
t("VPN addresses named (12-14)", V("25.15.3.230") == "Hamachi" and V("26.148.147.144") == "Radmin VPN")
t("not VPN: home, internet, names, junk", V("192.168.1.5") == "" and V("41.193.82.183") == "" and V("myhost") == ""
  and V("25.1.2") == "" and V("") == "" and V(None) == "")
P = ns["port_typed_as_host"]
t("port typed as address + one game found -> that game", P("7655", {"192.168.254.141": {}}) == "192.168.254.141")
t("port typed as address, no game found -> ''", P(" 7655 ", {}) == "" and P("7655", None) == "")
t("port typed as address, two games -> ''", P("7655", {"192.168.1.2": {}, "192.168.1.3": {}}) == "")
t("a real address -> None", P("192.168.1.5", {"192.168.1.9": {}}) is None and P("myhost", {}) is None and P("", {}) is None)
# 12-14 Damia: ERR AUTH right after signing in - the host waits for the app to write the new relay token.
_wf = [n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name in ("_wait_new_relay_token", "_relay_live")]
try:
    _wm = ast.Module(_wf, [])
except TypeError:
    _wm = ast.Module(_wf)
_wns = {"time": __import__("time"), "_is_host": True, "_relay_stop": False, "_relay_cfg": None, "_relay_gen": 1}
exec(compile(_wm, "wait_token", "exec"), _wns)
W = _wns["_wait_new_relay_token"]
_t = [0.0]
def _sl(x):
    _t[0] += x
_seq = iter([("h", 1, "old"), ("h", 1, "-"), ("h", 1, "NEW")])
t("ERR AUTH: a new relay token is picked up", W("old", 600, cfg=lambda: next(_seq), sleep=_sl, clock=lambda: _t[0]) == "NEW")
_t[0] = 0.0
t("ERR AUTH: no new token -> gives up after the wait", W("old", 60, cfg=lambda: ("h", 1, "old"), sleep=_sl,
  clock=lambda: _t[0]) is None and _t[0] >= 60)
# .87: a re-host during the wait (newer relay host thread) ends the older thread's wait.
_t[0] = 0.0
def _rehost(x):
    _t[0] += x
    _wns["_relay_gen"] = 2
t("ERR AUTH: re-hosted meanwhile -> the old thread stops waiting", W("old", 600, cfg=lambda: ("h", 1, "NEW"), sleep=_rehost,
  clock=lambda: _t[0], gen=1) is None)
t("ERR AUTH: the newest thread still picks the token up", W("old", 600, cfg=lambda: ("h", 1, "NEW"), sleep=_sl,
  clock=lambda: _t[0], gen=2) == "NEW")
_wns["_is_host"] = False
t("ERR AUTH: hosting stopped -> no wait", W("old", 60, cfg=lambda: ("h", 1, "NEW"), sleep=_sl, clock=lambda: 0.0) is None)
print("%d/%d passed" % (ok, ok))
