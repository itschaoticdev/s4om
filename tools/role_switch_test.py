# 12-24: a host who typed mp_join kept hosting: both PCs hosted and joined each other, the two roles shared one key
# slot and ~1,650 frames were dropped as "HMAC mismatch". Real sockets, real mp_host / mp_join, one process.
import functools, os, socket, sys, threading, time
print = functools.partial(print, flush=True)
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, here)
import two_process_test as tp
tp._install_game_stubs()
sys.path.insert(0, tp.SRC)
from multimod import network, lobby
log = []
network._log = lambda m: log.append(str(m))
network._notify = lambda m: None
network._ensure_alarm = lambda: None
network._load_launcher_config = lambda: {"name": "me", "password": ""}
network._start_relay_host = lambda: False
network.start_client_discovery = lambda: None
network.ALLOW_SELF = True
try:
    from multimod import upnp
    upnp.start = lambda port: None
except Exception:
    pass
ok = 0


def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        print("\n".join(log[-15:]))
        os._exit(1)
    ok += 1


def wait(f, s=6.0):
    end = time.time() + s
    while time.time() < end:
        if f():
            return True
        time.sleep(0.02)
    return False


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def refused(port):
    s = socket.socket(); s.settimeout(2)
    try:
        s.connect(("127.0.0.1", port)); return False
    except Exception:
        return True
    finally:
        s.close()


mine = free_port()
network.mp_host(mine)
t("hosting", wait(lambda: any("server listening" in l for l in log)) and network._is_host)
guest = socket.create_connection(("127.0.0.1", mine)); guest.settimeout(5)
t("a player is connected to my room", wait(lambda: len(network._clients) == 1))
network._hmac_keys[1] = b"k" * 32

other = socket.socket(); other.bind(("127.0.0.1", 0)); other.listen(2)       # the other PC's room
theirs = other.getsockname()[1]
network.mp_join("127.0.0.1", theirs)
conn, _ = other.accept()
t("joined the other room", wait(lambda: network._client_socket is not None))
t("no longer hosting: room closed, players let go, keys gone", not network._is_host and network._server_socket is None
  and not network._clients and not network._hmac_keys)


def closed(s):
    try:
        while True:
            if not s.recv(4096):
                return True
    except socket.timeout:
        return False
    except OSError:
        return True


t("my player's link ended", closed(guest))
t("nobody can enter my old room", refused(mine))
t("its accept loop ended", wait(lambda: any("accept loop stopped" in l for l in log)))
t("still joined after that", network._client_socket is not None)

again = free_port()
network.mp_host(again)
t("mp_host while joined: hosts, and left the other game", wait(lambda: network._server_socket is not None and not refused(again))
  and network._is_host and network._client_socket is None and not network._want_session and closed(conn))
time.sleep(1.0)
t("no reconnect to the game we left", not any("scheduling reconnect" in l for l in log) and network._client_socket is None)
srv = network._server_socket
network.mp_host(again)
t("mp_host twice: same room stays", network._server_socket is srv)
print("%d/%d passed" % (ok, ok))
os._exit(0)
