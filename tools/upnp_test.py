# -*- coding: utf-8 -*-
"""upnp.py (12-12): pure helpers + the whole flow against a fake router on localhost
(SSDP search stubbed; description, GetExternalIPAddress and AddPortMapping over real HTTP)."""
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import two_process_test as t  # noqa: E402  (game stubs)
t._install_game_stubs()
sys.path.insert(0, t.SRC)
from multimod import network, upnp  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name)


DESC = """<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0"><device>
 <deviceType>urn:schemas-upnp-org:device:InternetGatewayDevice:1</deviceType>
 <serviceList><service><serviceType>urn:schemas-upnp-org:service:Layer3Forwarding:1</serviceType>
 <controlURL>/l3f</controlURL></service></serviceList>
 <deviceList><device><deviceList><device><serviceList>
  <service><serviceType>urn:schemas-upnp-org:service:WANPPPConnection:1</serviceType><controlURL>/ppp</controlURL></service>
  <service>
   <serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType>
   <serviceId>urn:upnp-org:serviceId:WANIPConn1</serviceId>
   <controlURL>/ctl/IPConn</controlURL>
  </service>
 </serviceList></device></deviceList></device></deviceList>
</device></root>"""

# ---- pure
check("ssdp: LOCATION read (any case)", upnp.ssdp_location(
    b"HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age=120\r\nLocation: http://192.168.1.1:5000/rootDesc.xml\r\n\r\n")
    == "http://192.168.1.1:5000/rootDesc.xml")
check("ssdp: no LOCATION -> None", upnp.ssdp_location("HTTP/1.1 200 OK\r\n\r\n") is None)
st, ctl = upnp.find_service(DESC, "http://192.168.1.1:5000/rootDesc.xml")
check("description: WANIPConnection preferred over PPP, control URL made absolute",
      st == "urn:schemas-upnp-org:service:WANIPConnection:1" and ctl == "http://192.168.1.1:5000/ctl/IPConn")
check("description: URLBase used when present", upnp.find_service(
    DESC.replace("<device>", "<URLBase>http://10.0.0.1:80/</URLBase><device>", 1), "http://x/d.xml")[1]
    == "http://10.0.0.1:80/ctl/IPConn")
check("description: no WAN service -> None", upnp.find_service("<root><service><serviceType>x</serviceType>"
                                                                "<controlURL>/a</controlURL></service></root>", "http://a/") is None)
body = upnp.soap_body("AddPortMapping", st, upnp.map_args(7655, "192.168.1.20", 7200))
check("soap: AddPortMapping carries port, client, lease", "<NewExternalPort>7655</NewExternalPort>" in body
      and "<NewInternalClient>192.168.1.20</NewInternalClient>" in body and "<NewLeaseDuration>7200<" in body
      and 'xmlns:u="urn:schemas-upnp-org:service:WANIPConnection:1"' in body)
check("soap fault read", upnp.soap_error("<s:Fault><detail><UPnPError><errorCode>725</errorCode>"
                                         "<errorDescription>OnlyPermanentLeasesSupported</errorDescription>"
                                         "</UPnPError></detail></s:Fault>") == (725, "OnlyPermanentLeasesSupported"))
check("address kinds", [upnp.address_kind(a) for a in ("8.8.8.8", "192.168.0.5", "10.1.1.1", "172.20.0.1",
                                                        "100.70.1.2", "100.128.0.1", "x", "")]
      == ["public", "private", "private", "private", "cgnat", "public", "bad", "bad"])
check("notice: public address shown to the host", "join you at 203.0.113.9" in upnp.outcome_notice("203.0.113.9", 7655))
check("notice: CGNAT says the relay / Hamachi", "relay" in upnp.outcome_notice("100.64.3.3", 7655))
check("notice: router gave nothing -> no notice", upnp.outcome_notice(None, 7655) is None)

# ---- whole flow against a fake router
calls = []
PERMANENT_ONLY = [False]


class Router(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        data = DESC.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/xml")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n).decode()
        action = self.headers.get("SOAPAction", "").strip('"').split("#")[-1]
        calls.append((self.path, action, body))
        if action == "AddPortMapping" and PERMANENT_ONLY[0] and "<NewLeaseDuration>0<" not in body:
            out, code = ("<s:Envelope><s:Body><s:Fault><detail><UPnPError><errorCode>725</errorCode>"
                         "<errorDescription>OnlyPermanentLeasesSupported</errorDescription></UPnPError>"
                         "</detail></s:Fault></s:Body></s:Envelope>"), 500
        elif action == "GetExternalIPAddress":
            out, code = ("<s:Envelope><s:Body><u:GetExternalIPAddressResponse><NewExternalIPAddress>203.0.113.9"
                         "</NewExternalIPAddress></u:GetExternalIPAddressResponse></s:Body></s:Envelope>"), 200
        else:
            out, code = "<s:Envelope><s:Body><u:AddPortMappingResponse/></s:Body></s:Envelope>", 200
        data = out.encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


srv = HTTPServer(("127.0.0.1", 0), Router)
threading.Thread(target=srv.serve_forever, daemon=True).start()
loc = "http://127.0.0.1:{}/rootDesc.xml".format(srv.server_address[1])
logs, notes = [], []
network._log = logs.append
network._notify = notes.append
network._load_launcher_config = lambda: {}
network._server_socket = None              # not hosting: no renew loop
upnp._discover = lambda: loc


def run():
    upnp._state.update(port=None, control=None, service=None, local_ip=None, external_ip=None, lease=None, thread=None)
    calls.clear(); logs.clear(); notes.clear()
    upnp._run(7655)


run()
adds = [c for c in calls if c[1] == "AddPortMapping"]
check("flow: external address asked, then port mapped on the WANIP control URL",
      [c[1] for c in calls] == ["GetExternalIPAddress", "AddPortMapping"] and adds[0][0] == "/ctl/IPConn")
check("flow: mapping points at this PC (127.0.0.1 towards the fake router), lease 7200",
      "<NewInternalClient>127.0.0.1</NewInternalClient>" in adds[0][2] and "<NewLeaseDuration>7200<" in adds[0][2])
check("flow: logged and the host told the public address", any("port 7655 open on the router" in l for l in logs)
      and notes and "203.0.113.9" in notes[0])

PERMANENT_ONLY[0] = True
run()
adds = [c for c in calls if c[1] == "AddPortMapping"]
check("router with permanent leases only: retried with lease 0", len(adds) == 2 and "<NewLeaseDuration>0<" in adds[1][2]
      and upnp._state["lease"] == 0)
PERMANENT_ONLY[0] = False

upnp._discover = lambda: None
run()
check("no router: no SOAP call, logged", not calls and any("no router answered" in l and "stays closed" in l
                                                             for l in logs))
check("no router: the host is told what friends can do", len(notes) == 1 and "did not open it" in notes[0]
      and "room code" in notes[0] and "mp_join" in notes[0])

# 12-14 dihandbawls: an OSError inside a step ([WinError 10022]) names the step and tells the host like the others.
def _boom():
    raise OSError(10022, "An invalid argument was supplied")
upnp._discover = _boom
run()
check("error in a step: step named in the log, port stays closed", any("router search failed" in l and "10022" in l
                                                                        and "stays closed" in l for l in logs))
check("error in a step: the host gets the closed-port notice", len(notes) == 1 and "did not open it" in notes[0])

# The notice: a home-network address is shown as is; anything else as a placeholder.
n = upnp.closed_notice(7655, "192.168.1.20")
check("closed notice: LAN join line + TCP port", "mp_join 192.168.1.20" in n and "TCP port 7655" in n)
check("closed notice: no LAN address", "mp_join followed by this PC's IP" in upnp.closed_notice(7655, None)
      and "mp_join followed by this PC's IP" in upnp.closed_notice(7655, "8.8.8.8"))

network._load_launcher_config = lambda: {"upnp": False}
check("upnp: false in the launcher config -> not started", upnp.start(7655) is False)
network._load_launcher_config = lambda: {"relay": "relay.s4om.gg:7656"}
check("relay set -> not started", upnp.start(7655) is False)

srv.shutdown()
print("{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if all(res) else 1)
