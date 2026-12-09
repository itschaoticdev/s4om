# 12-08: the host's address typed with a port (FedUpWizardPC: "192.168.1.158:7655" -> ":7655:7655").
import ast, os, sys
here = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(here, "..", "src", "multimod", "network.py"), encoding="utf-8").read()
fns = [n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef)
       and n.name in ("split_host_port", "lan_connect_timeout", "drop_failed_notices")]
ns = {"_pending_notifs": [], "_notif_q": []}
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
print("%d/%d passed" % (ok, ok))
