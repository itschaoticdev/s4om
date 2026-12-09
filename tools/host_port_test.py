# 12-08: the host's address typed with a port (FedUpWizardPC: "192.168.1.158:7655" -> ":7655:7655").
import ast, os, sys
here = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(here, "..", "src", "multimod", "network.py"), encoding="utf-8").read()
fn = [n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "split_host_port"][0]
ns = {}
try:
    mod = ast.Module([fn], [])
except TypeError:
    mod = ast.Module([fn])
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
print("%d/%d passed" % (ok, ok))
