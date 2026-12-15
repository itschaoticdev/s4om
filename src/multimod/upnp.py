# -*- coding: utf-8 -*-
"""S4OM UPnP: ask the host's home router to open the game port (12-12).

Almost every S4OM host plays without the relay (4 of 400 live logs used it): they listen on
TCP 7655 and friends join by IP - which only works on the same router, over Hamachi/Radmin
(25.x / 26.x addresses in the logs) or after forwarding the port by hand. Most home routers
take a UPnP request instead: SSDP search -> the router's description XML -> SOAP
AddPortMapping. The router also tells us the public address, so the host can be told the
address friends type.

  - Background thread, short timeouts, never blocks the game; any failure is one log line.
  - Lease LEASE_S, renewed every RENEW_S while S4OM hosts - the mapping lapses on its own
    after the game closes (S4OM has no "stop hosting" hook). Routers that only take permanent
    mappings (error 725) get lease 0 and are told to remove it themselves... they rarely do,
    but it only points at this PC's port 7655.
  - Not when a relay is set (friends join through it) or "upnp": false in the launcher config.
  - Public address that is itself private / CGNAT (100.64/10): opening the port can't help -
    the host is told to use the relay or Hamachi.

No xml.etree (the game's Python may lack pyexpat): the few fields are read with regexes.
"""
import re
import socket
import threading
import time

try:
    from urllib.parse import urljoin
except Exception:          # pragma: no cover
    urljoin = None

from multimod import network

SSDP_ADDR = ("239.255.255.250", 1900)
SEARCH_TARGETS = (
    "urn:schemas-upnp-org:device:InternetGatewayDevice:1",
    "urn:schemas-upnp-org:service:WANIPConnection:1",
    "urn:schemas-upnp-org:service:WANPPPConnection:1",
    "urn:schemas-upnp-org:device:InternetGatewayDevice:2",
)
SERVICE_TYPES = (
    "urn:schemas-upnp-org:service:WANIPConnection:2",
    "urn:schemas-upnp-org:service:WANIPConnection:1",
    "urn:schemas-upnp-org:service:WANPPPConnection:1",
)
SEARCH_WAIT = 3.0
HTTP_TIMEOUT = 4.0
LEASE_S = 7200
RENEW_S = 1800
DESCRIPTION = "S4OM (The Sims 4 multiplayer)"

_state = {"port": None, "control": None, "service": None, "local_ip": None, "external_ip": None,
          "lease": None, "thread": None}


# ---------- pure helpers (tested) ----------
def search_request(target):
    return ("M-SEARCH * HTTP/1.1\r\n"
            "HOST: 239.255.255.250:1900\r\n"
            "MAN: \"ssdp:discover\"\r\n"
            "MX: 2\r\n"
            "ST: {}\r\n\r\n").format(target).encode("ascii")


def ssdp_location(reply):
    """The LOCATION header of an SSDP reply (bytes or str), or None."""
    if isinstance(reply, bytes):
        reply = reply.decode("latin-1", "replace")
    m = re.search(r"^location:\s*(\S+)\s*$", reply, re.I | re.M)
    return m.group(1) if m else None


def _tag(text, name):
    m = re.search(r"<(?:\w+:)?{0}\b[^>]*>\s*(.*?)\s*</(?:\w+:)?{0}>".format(name), text, re.S | re.I)
    return m.group(1) if m else None


def find_service(desc, location):
    """(service type, absolute control URL) of the WAN connection service in a device
    description, preferring SERVICE_TYPES order, or None."""
    base = _tag(desc, "URLBase") or location
    found = {}
    for block in re.findall(r"<(?:\w+:)?service\b[^>]*>(.*?)</(?:\w+:)?service>", desc, re.S | re.I):
        st = _tag(block, "serviceType")
        ctl = _tag(block, "controlURL")
        if st and ctl and st in SERVICE_TYPES and st not in found:
            found[st] = urljoin(base, ctl) if urljoin else ctl
    for st in SERVICE_TYPES:
        if st in found:
            return st, found[st]
    return None


def soap_body(action, service, args):
    inner = "".join("<{0}>{1}</{0}>".format(k, v) for k, v in args)
    return ('<?xml version="1.0"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            '<s:Body><u:{0} xmlns:u="{1}">{2}</u:{0}></s:Body></s:Envelope>').format(action, service, inner)


def map_args(port, local_ip, lease):
    return [("NewRemoteHost", ""), ("NewExternalPort", int(port)), ("NewProtocol", "TCP"),
            ("NewInternalPort", int(port)), ("NewInternalClient", local_ip), ("NewEnabled", 1),
            ("NewPortMappingDescription", DESCRIPTION), ("NewLeaseDuration", int(lease))]


def soap_error(text):
    """(code, description) of a SOAP fault, or None."""
    code = _tag(text or "", "errorCode")
    if code is None:
        return None
    try:
        code = int(code)
    except ValueError:
        pass
    return code, _tag(text, "errorDescription") or ""


def address_kind(ip):
    """'public', 'private' (RFC 1918 / link-local / loopback), 'cgnat' (100.64/10) or 'bad'."""
    try:
        a = [int(x) for x in str(ip).split(".")]
        if len(a) != 4 or any(not 0 <= x <= 255 for x in a):
            return "bad"
    except Exception:
        return "bad"
    if a[0] == 10 or (a[0] == 172 and 16 <= a[1] <= 31) or (a[0] == 192 and a[1] == 168) \
            or a[0] == 127 or (a[0] == 169 and a[1] == 254) or a[0] == 0:
        return "private"
    if a[0] == 100 and 64 <= a[1] <= 127:
        return "cgnat"
    return "public"


def outcome_notice(external_ip, port):
    """What the host is told after the router opened the port."""
    kind = address_kind(external_ip)
    if kind == "public":
        return ("S4OM: your router opened port {0} - friends over the internet can join you at "
                "{1} (in the S4OM app's host IP box, or mp_join {1} in the cheat console)".format(port, external_ip))
    if kind in ("private", "cgnat"):
        return ("S4OM: your router opened port {}, but your connection sits behind another router or your "
                "internet provider's shared address ({}) - friends outside can't reach it. Use an S4OM room "
                "code (relay) or Hamachi/Radmin.".format(port, external_ip))
    return None


def closed_notice(port, lan_ip):
    """Pure (tested). What the host is told when the router did not open the port (12-12: they were told
    nothing, so a host who typed mp_host had no idea what to give a friend)."""
    home = "mp_join {}".format(lan_ip) if lan_ip and address_kind(lan_ip) == "private" else "mp_join followed by this PC's IP"
    return ("S4OM: hosting on port {0}, but your router did not open it (UPnP off or not supported). Friends on "
            "your home network join with {1}. Over the internet: use an S4OM room code (S4OM app), forward TCP "
            "port {0} on your router, or Hamachi/Radmin.".format(port, home))


def _lan_ip():
    """This PC's address on its network (no packet is sent), or None."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))   # TEST-NET: only picks the route
        return s.getsockname()[0]
    except Exception:
        return None
    finally:
        s.close()


def _closed(port, why):
    network._log("upnp: {} - port {} stays closed".format(why, port))
    network._notify(closed_notice(port, _state.get("local_ip") or _lan_ip()))


# ---------- network (background thread) ----------
def _discover():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.settimeout(0.5)
        for st in SEARCH_TARGETS:
            s.sendto(search_request(st), SSDP_ADDR)
        end = time.time() + SEARCH_WAIT
        while time.time() < end:
            try:
                data, _addr = s.recvfrom(4096)
            except socket.timeout:
                continue
            loc = ssdp_location(data)
            if loc:
                return loc
        return None
    finally:
        s.close()


def _http_get(url):
    import urllib.request
    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as r:
        return r.read(256 * 1024).decode("utf-8", "replace")


def _soap(control, service, action, args):
    import urllib.request
    import urllib.error
    body = soap_body(action, service, args).encode("utf-8")
    req = urllib.request.Request(control, data=body, headers={
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPAction": '"{}#{}"'.format(service, action)})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            return True, r.read(64 * 1024).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            return False, e.read(64 * 1024).decode("utf-8", "replace")
        except Exception:
            return False, str(e)


def _local_ip_towards(url):
    host = re.sub(r"^\w+://", "", url).split("/")[0].split(":")[0]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 1900))
        return s.getsockname()[0]
    finally:
        s.close()


def _add_mapping(port):
    ctl, st, ip = _state["control"], _state["service"], _state["local_ip"]
    for lease in ((LEASE_S, 0) if _state["lease"] is None else (_state["lease"],)):
        ok, text = _soap(ctl, st, "AddPortMapping", map_args(port, ip, lease))
        if ok:
            _state["lease"] = lease
            return True, None
        err = soap_error(text)
        if err and err[0] == 725:          # OnlyPermanentLeasesSupported
            continue
        return False, err or text[:120]
    return False, "the router refused every lease"


def _run(port):
    step = "router search"
    try:
        loc = _discover()
        if not loc:
            _closed(port, "no router answered (UPnP off or not supported)")
            return
        step = "reading the router's description"
        found = find_service(_http_get(loc), loc)
        if not found:
            _closed(port, "the router at {} has no WAN connection service".format(loc.split("/")[2]))
            return
        _state["service"], _state["control"] = found
        step = "finding this PC's address towards the router"
        _state["local_ip"] = _local_ip_towards(loc)
        step = "asking the router for its public address"
        ok, text = _soap(_state["control"], _state["service"], "GetExternalIPAddress", [])
        ext = _tag(text, "NewExternalIPAddress") if ok else None
        _state["external_ip"] = ext
        step = "opening the port"
        ok, err = _add_mapping(port)
        if not ok:
            _closed(port, "the router refused to open it: {}".format(err))
            return
        _state["port"] = port
        step = "keeping the port open"
        network._log("upnp: port {} open on the router -> {}:{} (lease {} s, public address {} = {})".format(
            port, _state["local_ip"], port, _state["lease"], ext, address_kind(ext)))
        note = outcome_notice(ext, port)
        if note:
            network._notify(note)
        while _state["lease"] and network._server_socket is not None:
            time.sleep(RENEW_S)
            if network._server_socket is None:
                break
            ok, err = _add_mapping(port)
            if not ok:
                network._log("upnp: renewing port {} failed: {}".format(port, err))
                break
    except Exception as e:
        # 12-14 dihandbawls: "upnp: [WinError 10022] An invalid argument was supplied" twice, no step named and no
        # port-closed notice. Say which step failed and tell the player like the other failures do.
        if step == "keeping the port open":
            network._log("upnp: {} failed: {}".format(step, e))
        else:
            _closed(port, "{} failed ({})".format(step, e))


def start(port):
    """Host: open `port` on the router in the background (once per game run)."""
    try:
        cfg = network._load_launcher_config() or {}
        if cfg.get("upnp") is False:
            network._log("upnp: off in the launcher config")
            return False
        if str(cfg.get("relay", "") or "").strip():
            return False           # friends join through the relay
    except Exception:
        pass
    t = _state.get("thread")
    if t is not None and t.is_alive():
        return False
    t = threading.Thread(target=_run, args=(int(port),), daemon=True)
    _state["thread"] = t
    t.start()
    return True
