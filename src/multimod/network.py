# -*- coding: utf-8 -*-
"""Sims4Multiplayer M1 - 调试版网络层

修复目标 (2026-08-03 第二轮):
1. 命令参数不带默认值（游戏命令系统解析可能失败）
2. 用 Cheat 类型（Live 在某些版本不可用）
3. 所有命令写文件日志（不依赖控制台输出，方便排障）
"""

import sims4.commands
from multimod import userdir as _userdir   # real Sims 4 folder (ticket #4)
from multimod import capture as _cap       # 12-15: capture on request (records only when support asked)
import threading
import socket
import json
import queue
import collections
import os
import time
import io
import pickle  # v9.23: _SafeUnpickler 基类
import binascii  # v9.15: CRC32 帧校验（Ethernet FCS 标准）
import hmac as _hmac_mod  # v9.16: HMAC 消息签名（RFC 2104——跨网防伪造/篡改）
import hashlib


# ============ v9.23: 安全反序列化（防 pickle RCE） ============
class _SafeUnpickler(pickle.Unpickler):
    """限制 pickle 只能加载基础数据类型（str/dict/list/int/float/bool/None/tuple/bytes）。
    恶意 payload 无法通过 __reduce__ 加载 os.system 等任意类 → RCE 消除。
    协议保持兼容（帧格式不变），性能几乎无损耗。
    v9.23-fix: 子类重写 find_class（Python 3.11 禁止对实例属性赋值）。"""

    _ALLOWED = {
        "builtins": {
            "str", "dict", "list", "int", "float", "bool",
            "NoneType", "tuple", "bytes", "set", "frozenset",
        }
    }

    def find_class(self, module, name):
        if module in self._ALLOWED and name in self._ALLOWED[module]:
            return getattr(__import__(module), name)
        raise pickle.UnpicklingError(
            "forbidden class in frame: {}.{}".format(module, name))


def _safe_loads(data):
    """安全反序列化（v9.23: 替代裸 pickle.loads——防 RCE）"""
    return _SafeUnpickler(io.BytesIO(data)).load()

# ============ 配置 ============
DEFAULT_PORT = 7655
BUF_SIZE = 4096
LOG_PATH = _userdir.sims_path("Mods", "mp_debug.log")


FOLD_WINDOW = 60.0
_fold_state = {}


def fold_line(msg, now, state, window=FOLD_WINDOW):
    """Pure (tested). 12-11 live logs: a joiner sitting at the main menu wrote "get_sim_by_id error: ..."
    1584 times in 23 minutes (3135 across real players in 2 days), burying the lines that matter and
    filling the uploaded live log. An error/failed line identical to one written less than `window`
    seconds ago is counted, not written; the next copy after the window carries the count.
    Returns the text to write, or None to skip."""
    text = str(msg)
    low = text.lower()
    if "error" not in low and "failed" not in low:
        return text
    seen = state.get(text)
    if seen is not None and now - seen[0] < window:
        seen[1] += 1
        return None
    if len(state) > 300:
        state.clear()
    state[text] = [now, 0]
    if seen is not None and seen[1]:
        return "{} (x{} more in the last {:.0f}s)".format(text, seen[1], now - seen[0])
    return text


def _log(msg):
    """写调试日志到 Mods 目录（游戏内 print 不可见，文件最可靠）"""
    try:
        msg = fold_line(msg, time.time(), _fold_state)
        if msg is None:
            return
    except Exception:
        pass
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[{}] {}\n".format(time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass
    try:
        print("[MP]", msg)
    except Exception:
        pass


_log("=== mod loaded ===")

# ============ 全局状态 ============
_network_thread = None
_is_host = False
_peer_address = None
_client_socket = None        # 客户端模式：本机到主机的连接
_server_socket = None
_my_player_id = 0            # 本机 player_id（主机=0，客机=主机分配）
_clients = {}                # 主机模式：player_id -> (sock, addr) 多客户端管理
_clients_lock = threading.Lock()  # v9.3: 多客户端共享状态锁（研究: 并发连接需 Lock）
_sock_pid_index = {}        # v9.22: id(sock) -> player_id 反向索引（_sock_to_pid
                            # 原实现每次发帧线性扫描 _clients——多客机高频广播时
                            # O(N) 每帧 × N 客机 = O(N²)；改哈希查 O(1)）
_conn_nonces = {}           # v9.22: pid -> 本连接 host_nonce（每连接独立）。
                            # 原实现用模块级全局 _my_nonce：两客机并发握手时后一个
                            # 连接线程覆盖前一个的 nonce → 先完成握手的客机派生出
                            # 错误 key → HMAC mismatch 静默丢帧（并发加入即中招）。

# v9.22 P1: 握手前（会话密钥派生前）帧大小上限——未认证连接只接受 ≤4KB 的帧
_PRE_AUTH_MAX_FRAME = 4 * 1024
_client_connect_lock = threading.Lock()  # fork 2026-11-27: guards _client_connecting
_client_connecting = False   # v9.20.4: 客机防双连接——mp_join/auto-apply 双触发竞态
_next_player_id = 1          # 主机分配 player_id（0 = 房主自己）
_released_pids = []          # v9.12: 释放的 player_id 复用池（防重连 ID 递增→KeyError）

# v9.21 P0-1: 每 socket 发送锁——_send_json 用两次 sendall（帧头+数据）发一帧，
# 多线程（_sync_loop/_money_loop/_mood_loop/主线程/心跳）并发发往同一 socket 时
# 两次 sendall 可能交错 → 帧头 A + 数据 B 拼成撕裂帧 → 收端 CRC/HMAC 失败丢帧
# （表现为随机丢消息/位置卡顿，极难定位）。按 socket 粒度加锁串行化整帧写入。
_send_locks = {}                       # id(sock) → threading.Lock
_send_locks_guard = threading.Lock()   # 保护 _send_locks 自身

# v9.21 P1: pid 复用池上限——异常场景（大量短连接）下无界增长会占内存
MAX_RELEASED_PIDS = 64

# v9.21 P0-3: batch 防护——恶意/异常对端可发嵌套 batch 或超长 msgs 列表
# 导致 _process_incoming 无限展开（队列爆炸 / 主线程卡死）
MAX_BATCH_MSGS = 256

# v9.21 P0-4: 入站队列上限——洪泛攻击/对端异常高频发送时队列无界增长 → 内存耗尽
MAX_INCOMING_QUEUE = 4096

# v9.23: 每 tick 消息处理预算——主线程 alarm 每 500ms 消费一次队列，原实现
# 一次性排空全部；对端突发 4096 条时这一 tick 会卡游戏帧（真实游戏引擎的
# fixed budget 模式：每 tick 固定工作量，余量顺延下一 tick）。
MAX_MSGS_PER_TICK = 200
# 12-06: messages that need a loaded lot. A guest still loading the host's lot got 600+ a minute and
# every one failed ('NoneType' ... 'sim_info_manager'; live log moomi 06:53). Streams repeat every few
# seconds, so they are skipped while loading; one-off changes wait and run once the lot is up.
ZONE_STREAM_TYPES = frozenset(("sim_pos", "sim_state", "mood", "activity", "interaction", "clock",
                               "money_sync", "stats_sync", "state_check"))
ZONE_EVENT_TYPES = frozenset(("object_state", "sim_look", "inventory", "relationship", "world_state",
                              "event_start", "event_end", "object_pos", "object_new", "object_del", "object_look", "npc_data",
                              "build_op", "lot_dust", "lot_traits", "club_state", "cmd_mirror", "family_inv", "obj_inv", "obj_inv_up", "fire_new", "fire_out", "fire_list", "fire_req",
                              "lot_deco", "lot_deco_state"))
MAX_LOT_HELD = 3000
_lot_held = []             # (msg, sender_pid) waiting for the lot
_lot_held_stats = [0, 0]   # held, skipped - this loading

# v9.23: 周期性状态刷新（研究: authoritative periodic snapshot / eventual
# consistency——OneUptime 游戏状态同步 + GamedevSE full-vs-delta 讨论）。
# 主机每 30s 重播权威时钟速度：任何丢失的 clock 更新在下一周期自愈
# （客机 apply 幂等，速度一致时 no-op）。
STATE_REFRESH_INTERVAL = 30.0
_last_state_refresh = 0.0

# v9.21 P0-5: 房主专属消息白名单——这些消息只能由房主(pid=0)下发，
# 客机发来即丢弃（防恶意客机冒充房主踢人/改时钟/强制开始游戏）
# v9.22 修复: 原列表里是 "clock_sync" 而线上消息类型是 "clock"——白名单从未
# 生效，恶意客机仍可下发 clock 改主机时间。按实际消息名修正。
HOST_ONLY_TYPES = frozenset([
    "welcome", "kicked", "start_game", "clock", "save_sync_req",
    "save_chunk", "save_chunk_done", "save_sync_done", "travel_go",
    "travel_all_arrived", "travel_missing", "host_migrated",
    "version_mismatch", "join_rejected", "world_snapshot",
    "travel_follow", "state_check", "obj_list",
    "challenge_start", "challenge_update", "challenge_end",
    "resync_start", "resync_ready", "resync_failed", "sim_owners", "world_state",
    "host_left", "host_back", "start_hold", "control_rules", "world_move", "byos_import", "object_state", "npc_data",
    "lot_live", "lot_rebase", "lot_live_refused", "club_state", "cheat_rules", "cheat_answer", "obj_inv", "fire_new", "fire_out", "fire_list",
    "lot_deco_state",
])

# fork: state a joiner sends about their own Sim/lot. The host applies it AND forwards it to
# every other joiner - before this, in rooms of 3+ joiners never saw each other move.
PEER_RELAY_TYPES = frozenset([
    "sim_pos", "mood", "interaction", "inventory", "relationship", "object_pos",
    "stats_sync", "money_sync", "object_new", "object_del", "object_look", "sim_state", "event_start", "event_end", "sim_look", "object_state", "activity",
    "build_lock", "player_left_lot", "build_op", "build_op_fail", "lot_dust", "lot_traits", "cmd_mirror", "sim_born", "sim_died", "family_inv",
    "lot_deco",
])

# v9.12: 协议版本协商（研究: MCP handshake / QUIC RFC 9368 兼容协商）
# 握手时客户端发 PROTO_VERSION，host 校验：不兼容 → version_mismatch 拒绝（防旧 mod 连新 host 错乱）
PROTO_VERSION = 2            # 协议版本：1=JSON行协议时代, 2=pickle帧协议(当前)

_incoming_queue = queue.Queue()
# v9.3: 帧大小上限（研究: websockets max_payload——防恶意超大帧内存 DoS）
# pickle 帧长度前缀是 8 字节，恶意对端可声明 2^64 长度导致内存耗尽；
# 正常消息 < 4MB（存档块 64KB×分块），8MB 上限足够且安全
MAX_FRAME_SIZE = 8 * 1024 * 1024
LOBBY_STATE_PATH = _userdir.sims_path("Mods", "mp_lobby_state.json")


class _AlarmOwner(object):
    """alarm owner 需要可弱引用的对象（str 不可弱引用）"""
    pass


_ALARM_OWNER = _AlarmOwner()


def _member_name(player_id):
    """Display name for a lobby member (host side); falls back to P<id>."""
    try:
        from multimod import lobby
        m = lobby._members.get(player_id)
        if m and m.get("name"):
            return str(m["name"])[:16]
    except Exception:
        pass
    return "P{}".format(player_id)


# ============ fork: S4OM relay (join by room code, no port forwarding) ============
# Host and joiners both connect OUT to the relay (relay/relay.py), which pipes
# raw bytes. Each joiner arrives at the host as a separate DATA link that is fed
# to _handle_client exactly like a LAN accept, so the game protocol is unchanged.
RELAY_DEFAULT_PORT = 7656
_relay_join = None   # (relay_host, relay_port, token, room_code) while joining via relay
_dial_host = None      # 12-12: the address _client_thread is dialling (direct joins)
_reached_hosts = set() # direct hosts that welcomed us at least once this game run
_unreached_fails = {}  # host -> failed dials before it ever answered
UNREACHED_MAX_TRIES = 5
_relay_stop = False
_relay_gen = 0     # 12-14 (.87): bumped per relay host start - an older host thread sees it is stale and ends
                   # (a re-host during the ERR AUTH token wait left two threads opening rooms)


def _relay_cfg():
    """(host, port, token) from launcher config "relay"/"relay_token", or None."""
    cfg = _load_launcher_config() or {}
    relay = str(cfg.get("relay", "") or "").strip()
    if not relay:
        return None
    host, _, port = relay.partition(":")
    try:
        port = int(port) if port else RELAY_DEFAULT_PORT
    except Exception:
        port = RELAY_DEFAULT_PORT
    return host, port, str(cfg.get("relay_token", "") or "-")


def _relay_readline(sock, limit=256):
    """Read one handshake line byte-by-byte so no game bytes are consumed."""
    buf = b""
    while len(buf) < limit:
        c = sock.recv(1)
        if not c or c == b"\n":
            break
        buf += c
    return buf.decode("ascii", "replace").strip()


RELAY_ERRORS = {
    "ERR AUTH": "S4OM: your token wasn't accepted - check it in the S4OM launcher (or get one at s4om.gg)",
    "ERR TOKEN_IN_USE": "S4OM: this token is already being used by someone else. Each player needs their own "
                        "token - Duo and Household Party members can hand out friend tokens.",
    "ERR NOT_ALLOWED": "S4OM: you can't join this game - it has already started, or the host didn't let you in",
    "ERR NO_ROOM": "S4OM: that room isn't open yet - S4OM keeps checking for 10 minutes and joins as soon as "
                   "the host opens it. If it never does, check the code with the host.",
    "ERR ROOM_FULL": "S4OM: that room is full (12 players)",
    "ERR ROOM_TAKEN": "S4OM: that room code is already in use - pick a new code in the launcher",
    "ERR HOST_TIMEOUT": "S4OM: the host didn't answer - they may be loading; trying again",
}
_relay_error_seen = {}
_last_refusal = ""   # 12-12: the relay's last refusal on a join ("" after a good connect)
NO_ROOM_TRIES = 120  # ~10 min at ~5 s: join a room that is not open yet as soon as it opens


def reconnect_plan(delay, refusal):
    """Pure (tested): (next delay before jitter, try limit) for the reconnect loop. A joiner whose room
    is not open yet (the host still loading) checks every ~5 s for 10 minutes and joins the moment it
    opens (idea from ts4-together's join-when-open); before, the backoff grew to 60 s, so a joiner sat up
    to a minute after the host opened, and the notice told them to check the code."""
    if str(refusal or "").startswith("ERR NO_ROOM"):
        return 5.0, NO_ROOM_TRIES
    return min(delay * 2, 60.0), 20


def _relay_error_notice(reply):
    """One friendly in-game message per kind of relay refusal (reconnect loops retry quietly)."""
    key = next((k for k in RELAY_ERRORS if reply.startswith(k)), None)
    if key is None:
        return
    now = time.time()
    # the room-not-open one would repeat every minute of the 10-minute wait
    if now - _relay_error_seen.get(key, 0) > (600 if key == "ERR NO_ROOM" else 60):
        _relay_error_seen[key] = now
        _notify(RELAY_ERRORS[key])


def _relay_connect(host, port, line):
    sock = socket.create_connection((host, port), timeout=10)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except Exception:
        pass
    sock.sendall((line + "\n").encode("ascii"))
    reply = _relay_readline(sock)
    global _last_refusal
    _last_refusal = "" if reply.startswith("OK") else (reply or "")
    if not reply.startswith("OK"):
        sock.close()
        _relay_error_notice(reply or "")
        raise RuntimeError(reply or "relay closed the connection")
    sock.settimeout(None)
    return sock


def _relay_accept(host, port, code, cid):
    try:
        sock = _relay_connect(host, port, "S4OM DATA {} {}".format(code, cid))
    except Exception as e:
        _log("relay data link {} failed: {}".format(cid, e))
        return
    _handle_client(sock, ("relay:" + cid, 0))


def _stop_hosting(reason):
    """12-24: a host who typed mp_join kept their own room open. Both PCs then hosted and joined each other, and
    the two roles share the key slot for player 1: 1,650 frames were dropped as "HMAC mismatch" in one evening.
    Close the room (listener, relay link, players) before joining someone else's."""
    global _is_host, _server_socket, _relay_gen
    if not _is_host and _server_socket is None:
        return False
    _is_host = False
    _relay_gen += 1
    srv, _server_socket = _server_socket, None
    with _clients_lock:
        socks = [c[0] for c in _clients.values()]
        _clients.clear()
        _sock_pid_index.clear()
        _conn_nonces.clear()
        del _released_pids[:]
    _hmac_keys.clear()
    for s in [srv] + socks:
        _close_socket(s)
    try:
        from multimod import lobby
        lobby.reset_room_state()
    except Exception as e:
        _log("stop hosting: room reset failed: {}".format(e))
    _log("own room closed ({}), {} player link(s) ended".format(reason, len(socks)))
    return True


def _stop_joining(reason):
    """The other way round: starting to host while still in (or still dialling) someone's game leaves that game."""
    global _client_socket, _want_session, _my_player_id
    _want_session = False
    try:
        from multimod import lobby
        lobby.cancel_reconnect()
    except Exception as e:
        _log("cancel reconnect failed: {}".format(e))
    sock, _client_socket = _client_socket, None     # cleared first: its receive loop then doesn't reconnect
    if sock is None:
        return False
    _hmac_keys.clear()
    _my_player_id = 0
    _close_socket(sock)
    _log("left the game we had joined ({})".format(reason))
    return True


def _close_socket(sock):
    if sock is None:
        return
    for f in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
        try:
            f()
        except Exception:
            pass


def _relay_live(gen):
    """This relay host thread should keep going: still hosting, not stopped, and no newer host thread started."""
    return _is_host and not _relay_stop and (gen is None or gen == _relay_gen)


def _relay_host_thread(host, port, token, code, gen=None):
    """Keep the host's control link to the relay open; spawn a DATA link per joiner."""
    backoff = 2
    announced = False
    while _relay_live(gen):
        try:
            ctl = _relay_connect(host, port, "S4OM HOST {} {}".format(code, token))
            _log("relay: room {} open on {}:{}".format(code, host, port))
            if not announced:
                _notify("S4OM online room code: {}".format(code))
                announced = True
            backoff = 2
            ctl.settimeout(PING_TIMEOUT_RELAY)
            try:   # OS-level keepalive as well, like the LAN sockets
                ctl.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 10000, 3000))
            except Exception:
                pass
            last_stat = 0
            while not _relay_stop and (gen is None or gen == _relay_gen):
                line = _relay_readline(ctl)
                if not line:
                    raise RuntimeError("relay control link closed")
                if time.time() - last_stat > SESSION_STAT_EVERY:
                    last_stat = time.time()
                    stat = _session_stat()
                    if stat:
                        ctl.sendall((stat + "\n").encode("utf-8"))
                if line == "PING":
                    # Answer every ping. With traffic flowing only relay -> host, home routers
                    # and ISP NATs dropped the link roughly every 2 minutes (WinError 10054).
                    ctl.sendall(b"PONG\n")
                    continue
                if line.startswith("CONN "):
                    cid = line.split(" ", 1)[1].strip()
                    threading.Thread(target=_relay_accept, args=(host, port, code, cid), daemon=True).start()
            if gen is not None and gen != _relay_gen:   # a newer host thread took over: let go of this room
                _log("relay: room {} handed to a newer host link".format(code))
                try:
                    ctl.close()
                except Exception:
                    pass
                return
        except Exception as e:
            msg = str(e)
            _log("relay host error: {}".format(msg))
            if msg.startswith("ERR AUTH"):
                # 12-14 Damia: hosted 2 min after signing in to the free trial, before the S4OM app had written
                # the new relay token (17:04:45); the room stayed closed until they hosted again. Wait for it.
                newtok = _wait_new_relay_token(token, RELAY_TOKEN_WAIT_S, gen=gen)
                if newtok:
                    _log("relay: a new relay token arrived - opening room {} again".format(code))
                    token = newtok
                    continue
                return
            if msg.startswith(("ERR ROOM_TAKEN", "ERR TOKEN_IN_USE")):
                return              # _relay_connect already told the player why
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)


RELAY_TOKEN_WAIT_S = 600  # after ERR AUTH: how long the host waits for the app to write a new relay token


def _wait_new_relay_token(old, wait_s, every_s=10.0, cfg=None, sleep=None, clock=None, gen=None):
    """The launcher config's relay token once it differs from old (signed in / renewed meanwhile), or None after
    wait_s or when hosting stopped. cfg/sleep/clock are for the test."""
    cfg = cfg or _relay_cfg
    sleep = sleep or time.sleep
    clock = clock or time.time
    end = clock() + wait_s
    while _relay_live(gen) and clock() < end:
        sleep(every_s)
        if not _relay_live(gen):
            return None
        rc = cfg()
        tok = rc[2] if rc else ""
        if tok and tok not in ("-", old):
            return tok
    return None


PING_TIMEOUT_RELAY = 60   # relay pings every 20s
SESSION_STAT_EVERY = 300  # seconds between session summaries sent to the relay (Discord recap)


def _session_funds():
    """Household funds for the session recap, or None."""
    try:
        import services
        hh = services.active_household()
        if hh is not None and getattr(hh, "funds", None) is not None:
            f = hh.funds
            return int(getattr(f, "money", f))
    except Exception:
        pass
    try:
        from multimod import money_sync
        return money_sync._get_funds()
    except Exception:
        return None


def _session_stat():
    """'STAT {json}' line for the relay - names and household money only. None when the host
    turned recaps off in the launcher (config "session_recap": false)."""
    cfg = _load_launcher_config() or {}
    if cfg.get("session_recap", True) is False:
        return None
    try:
        from multimod import lobby
        names = [str(m.get("name", ""))[:24] for m in lobby._members.values() if m.get("online", True)]
    except Exception:
        names = []
    stat = {"host": str(cfg.get("name", ""))[:24], "players": names[:12], "funds": _session_funds()}
    try:
        from multimod import party_games
        stat["challenges"] = party_games.recap_results()
    except Exception:
        pass
    return "STAT " + json.dumps(stat, separators=(",", ":"))


def _start_relay_host():
    """Start the relay control thread if the launcher config names a relay."""
    rc = _relay_cfg()
    if rc is None:
        return False
    try:
        from multimod import lobby
        code = lobby.ROOM_CODE
    except Exception:
        code = ""
    if not code:
        _log("relay: no room code yet, not starting")
        return False
    global _relay_gen
    _relay_gen += 1
    threading.Thread(target=_relay_host_thread, args=(rc[0], rc[1], rc[2], code, _relay_gen), daemon=True).start()
    return True


_pending_notifs = []          # (time, text) said before there was a Sim to show them on
PENDING_NOTIF_MAX = 5
PENDING_NOTIF_TTL = 600


def _queue_notify(text):
    """Main menu / loading screen: keep the message (e.g. the room code) and show it once
    the player is in a lot, instead of dropping it."""
    if any(t == text for _, t in _pending_notifs):
        return
    _pending_notifs.append((time.time(), text))
    del _pending_notifs[:-PENDING_NOTIF_MAX]
    _log("notify queued until in game: {}".format(text[:40]))


def vpn_kind(host):
    """Pure (tested). "Hamachi" for a 25.x address, "Radmin VPN" for 26.x (the ranges those VPNs hand out), else "".
    12-14: joins to these timed out 3 times in 5 days with the generic "that PC didn't answer" hint."""
    p = str(host or "").strip().split(".")
    if len(p) != 4 or not all(x.isdigit() for x in p):
        return ""
    return {"25": "Hamachi", "26": "Radmin VPN"}.get(p[0], "")


def lan_connect_timeout(host):
    """Pure (tested). Seconds to wait for a TCP connect: short for a home-network address, None (the OS
    default) for anything else."""
    p = str(host or "").split(".")
    if len(p) != 4 or not all(x.isdigit() for x in p):
        return None
    a, b = int(p[0]), int(p[1])
    if a == 10 or (a == 192 and b == 168) or (a == 172 and 16 <= b <= 31) or a == 127:
        return 4.0
    return None


# 12-13: a joiner typed 198.168.88.10 for their host's 192.168.88.10 and waited out a 21 s timeout with no clue.
_HOME_TYPOS = {(198, 168), (192, 186), (129, 168), (912, 168), (168, 192), (192, 169), (193, 168), (191, 168),
               (19, 168), (92, 168), (192, 16), (192, 1680)}


def port_typed_as_host(host, rooms):
    """Pure (tested). 12-14 (a LAN joiner typed 7655 into the address box: 20 reconnects to "7655:7655" while
    the host's game had already been found on the same network): None when host is not a bare number, else
    the one home-network game found (its address), or "" when there isn't exactly one."""
    h = str(host or "").strip()
    if not h.isdigit():
        return None
    ips = sorted((rooms or {}).keys())
    return ips[0] if len(ips) == 1 else ""


def _tell_lan_rooms_later(typed, wait_s=30):
    """After a port was typed as the address: watch for home-network games and say where they are."""
    def _watch():
        end = time.time() + wait_s
        while time.time() < end:
            rooms = get_discovered_rooms()
            if rooms:
                found = ", ".join(sorted(rooms))
                msg = ("S4OM found a game on your home network at {} - join with that address "
                       "(not {}, that is the port).".format(found, typed))
                _log(msg)
                _notify(msg)
                return
            time.sleep(1.0)
        _log("mp_join: no game found on the home network in {} s".format(wait_s))
    threading.Thread(target=_watch, daemon=True).start()


def ip_typo_fix(host):
    """Pure (tested): the home-network address a mistyped one most likely meant (198.168.1.5 -> 192.168.1.5),
    or None. Only for digit-swaps of 192.168 - every other address is left alone."""
    p = str(host or "").strip().split(".")
    if len(p) != 4 or not all(x.isdigit() for x in p):
        return None
    a, b = int(p[0]), int(p[1])
    if (a, b) not in _HOME_TYPOS:
        return None
    if int(p[2]) > 255 or int(p[3]) > 255:
        return None
    return "192.168.{}.{}".format(int(p[2]), int(p[3]))


def drop_failed_notices(pending=None, queue=None):
    """12-09 (Ptitlu): the first port timed out, the next one connected, and the player still got
    "Connection failed" (held until they were in a lot) next to "Connected". Once connected, a held
    failure is old news."""
    pending = _pending_notifs if pending is None else pending
    queue = _notif_q if queue is None else queue
    pending[:] = [(ts, t) for ts, t in pending if not str(t).startswith("Connection failed")]
    queue[:] = [t for t in queue if not str(t).startswith("Connection failed")]


def _flush_pending_notifs():
    now = time.time()
    items = [t for ts, t in _pending_notifs if now - ts <= PENDING_NOTIF_TTL]
    del _pending_notifs[:]
    for text in items:
        _notif_recent.pop(text, None)      # it was held back, not shown - don't treat it as a repeat
        _notify(text)


NOTIF_GAP = 2.5            # seconds between pop-ups: a burst used to stack on top of itself
NOTIF_DEDUPE = 12.0        # the same text again within this long is dropped
NOTIF_MAX_WAITING = 4
_notif_q = []              # texts waiting their turn
_notif_recent = {}         # text -> when it was shown/queued
_notif_last = 0.0


def notif_enqueue(queue, recent, text, now, dedupe=NOTIF_DEDUPE, max_waiting=NOTIF_MAX_WAITING):
    """Pure (tested). Queue a pop-up unless the same text was shown/queued a moment ago."""
    if now - recent.get(text, -1e9) < dedupe:
        return False
    recent[text] = now
    queue.append(text)
    del queue[:-max_waiting]          # a long backlog is stale news - keep the latest few
    return True


def notif_next(queue, last_shown, now, gap=NOTIF_GAP):
    """Pure (tested). The next text to show now, or None (nothing waiting / shown too recently)."""
    if queue and now - last_shown >= gap:
        return queue.pop(0)
    return None


def _notify(text):
    """Pop-up for the player, spaced out (see notif_next). Shown by _drain_notifs on the game tick."""
    notif_enqueue(_notif_q, _notif_recent, text, time.time())


def _drain_notifs():
    global _notif_last
    now = time.time()
    text = notif_next(_notif_q, _notif_last, now)
    if text is not None:
        _notif_last = now
        _notify_now(text)


def _notify_now(text):
    """游戏内弹通知（S4MP 同款: sim_info + distributor 直发）"""
    try:
        import services
        try:
            cm = services.client_manager()
        except Exception:       # 12-06: raises at the main menu (no zone) - the text was lost ("notify failed")
            cm = None
        client = cm.get_first_client() if cm is not None else None
        if client is None or client.active_sim_info is None:
            _queue_notify(text)
            return
        sim_info = client.active_sim_info
        from sims4.localization import LocalizationHelperTuning
        import ui.ui_dialog_notification as notif
        dialog = notif.UiDialogNotification.TunableFactory().default(
            sim_info,
            title=lambda *args, **kwargs: LocalizationHelperTuning.get_raw_text(text),
        )
        import omega
        from distributor.ops import GenericProtocolBufferOp
        from protocolbuffers import Distributor_pb2, DistributorOps_pb2, Consts_pb2
        from protocolbuffers.DistributorOps_pb2 import Operation
        msg = dialog.build_msg(icon_override=None)
        op = GenericProtocolBufferOp(Operation.UI_NOTIFICATION_SHOW, msg)
        view = Distributor_pb2.ViewUpdate()
        entry = view.entries.add()
        entry.primary_channel.id.manager_id = 0
        entry.primary_channel.id.object_id = 0
        op_msg = DistributorOps_pb2.Operation()
        op.write(op_msg)
        entry.operation_list.operations.append(op_msg)
        omega.send(services.get_first_client().id, Consts_pb2.MSG_OBJECTS_VIEW_UPDATE, view.SerializeToString())
        _log("notify sent: {}".format(text[:80]))
    except Exception as e:
        _log("notify failed: {}".format(e))


def zone_ready():
    """True once the lot is running (False at the main menu and while a lot loads). Builds / test fakes
    without services.current_zone count as ready, so nothing is held back there."""
    try:
        import services
    except Exception:
        return True
    cz = getattr(services, "current_zone", None)
    if cz is None or not callable(cz):
        return True
    try:
        z = cz()
    except Exception:
        return False
    if z is None:
        return False
    r = getattr(z, "is_zone_running", None)
    if r is None:
        return True
    try:
        return bool(r() if callable(r) else r)
    except Exception:
        return True


def hold_message(held, stats, item, mtype, max_held=MAX_LOT_HELD):
    """Pure (tested). Keeps a one-off change for later, counts a skipped stream message. -> first of this loading?"""
    first = stats[0] + stats[1] == 0
    if mtype in ZONE_STREAM_TYPES:
        stats[1] += 1
    else:
        held.append(item)
        stats[0] += 1
        if len(held) > max_held:
            del held[:len(held) - max_held]
            stats[1] += 1
    return first


def _release_held():
    items = _lot_held[:]
    del _lot_held[:]
    skipped = _lot_held_stats[1]
    _lot_held_stats[0] = _lot_held_stats[1] = 0
    for it in items:
        if _incoming_queue.qsize() >= MAX_INCOMING_QUEUE:
            break
        _incoming_queue.put(it)
    _log("lot loaded: {} world updates that came while loading applied now ({} position/state updates skipped)".format(
        len(items), skipped))


def _process_incoming():
    """处理收到的消息（游戏主线程调用）

    v9.23: 每 tick 最多处理 MAX_MSGS_PER_TICK 条——防突发洪泛卡死游戏帧，
    余量顺延下一 tick（500ms 后），队列上限 4096 仍兜底内存。
    """
    if (_lot_held or _lot_held_stats[1]) and zone_ready():
        _release_held()
    for _ in range(MAX_MSGS_PER_TICK):
        try:
            item = _incoming_queue.get_nowait()
        except queue.Empty:
            break
        try:
            if isinstance(item, tuple):
                msg, sender_pid = item
            else:
                msg, sender_pid = item, None
            # v7.2: pickle 协议直接给 dict（不再是 JSON 字符串）
            data = msg if isinstance(msg, dict) else json.loads(msg)
            mtype = data.get("type")
            if _cap.active:
                _cap.on_msg("in", data, None, sender_pid)
            # v9.20: 消息对账日志（借鉴 S4MP RECV/DONE 成对模式——调试时能精确对账
            # 每条消息的到达与处理完成；默认关闭防刷屏）
            if TRACE_MESSAGES:
                _log("RECV - {} from Player#{}".format(mtype, sender_pid))
            # v9.21 P0-5: 房主专属消息权限校验——客机(pid!=0)不得下发房主指令。
            # 原实现任何对端都能发 kicked/start_game/clock_sync 等，恶意客机可
            # 踢人/强改时钟/伪造存档同步完成。房主视角下 sender_pid 是客机 pid，
            # 收到白名单内消息即丢弃；客机视角只连房主，sender_pid 为 None/0 放行。
            if _is_host and mtype in HOST_ONLY_TYPES and sender_pid not in (None, 0):
                _log("dropped host-only msg {} from client pid={}".format(mtype, sender_pid))
                continue
            # v9.13: batch 帧拆开逐个处理（研究: 消息合并——TCP 小消息批处理）
            # v9.21 P0-3: 防 batch 炸弹——① 拒绝嵌套 batch（否则可指数展开）
            # ② msgs 条数上限 ③ 展开时尊重队列上限（防单帧把队列打爆）
            if mtype == "batch":
                subs = data.get("msgs", [])
                if not isinstance(subs, list):
                    _log("batch msgs not a list, dropped")
                    continue
                if len(subs) > MAX_BATCH_MSGS:
                    _log("batch too large ({} msgs), truncating to {}".format(
                        len(subs), MAX_BATCH_MSGS))
                    subs = subs[:MAX_BATCH_MSGS]
                for sub in subs:
                    if not isinstance(sub, dict):
                        continue
                    if sub.get("type") == "batch":
                        _log("nested batch rejected")  # 防指数展开
                        continue
                    if _incoming_queue.qsize() >= MAX_INCOMING_QUEUE:
                        _log("queue full while expanding batch, rest dropped")
                        break
                    _incoming_queue.put((sub, sender_pid))
                continue
            if _is_host and sender_pid not in (None, 0) and mtype in PEER_RELAY_TYPES:
                _broadcast(data, exclude=sender_pid)
                if mtype in ("sim_pos", "sim_state"):
                    try:
                        from multimod import dialog_router
                        dialog_router.note_owner(data.get("sim_id"), sender_pid)
                    except Exception:
                        pass
            if (mtype in ZONE_STREAM_TYPES or mtype in ZONE_EVENT_TYPES) and not zone_ready():
                if hold_message(_lot_held, _lot_held_stats, (data, sender_pid), mtype):
                    _log("lot not loaded yet: world updates wait until it is (positions and states are skipped, they repeat)")
                continue
            if mtype == "byos_import" and sender_pid in (None, 0):
                try:
                    from multimod import byos
                    byos.on_byos_import(data)
                except Exception as e:
                    _log("byos import err: {}".format(e))
            if mtype == "world_move" and sender_pid in (None, 0):
                try:
                    from multimod import living_world
                    living_world.on_world_move(data)
                except Exception as e:
                    _log("world move err: {}".format(e))
            if mtype == "control_rules" and sender_pid in (None, 0):
                try:
                    from multimod import control
                    control.on_rules(data)
                except Exception as e:
                    _log("control rules err: {}".format(e))
            if mtype in ("dialog_fwd", "dialog_answer", "dialog_back", "dialog_extra", "sim_owners"):
                # fork: pop-ups go to the player whose Sim they're about (dialog_router.py)
                try:
                    from multimod import dialog_router
                    if mtype == "sim_owners":
                        dialog_router.on_owners(data)
                    else:
                        dialog_router.handle(data)
                except Exception as e:
                    _log("popup routing err: {}".format(e))
                continue
            if mtype == "chat":
                # fork: host stamps the real sender name (clients sent "me") and
                # relays to the other clients - previously a client's chat only
                # reached the host in rooms of 3+.
                if _is_host and sender_pid is not None:
                    data = dict(data, **{"from": _member_name(sender_pid)})
                    _broadcast({"type": "chat", "from": data["from"],
                                "text": str(data.get("text", ""))[:500]},
                               exclude=sender_pid)
                _notify("[{}] {}".format(data.get("from", "peer"), data.get("text", "")))
                # v9.0: 写入 lobby state → 启动器聊天页显示
                try:
                    from multimod import lobby
                    lobby.add_chat(data.get("from", "?"), data.get("text", ""))
                except Exception:
                    pass
                _log("chat from {}: {}".format(data.get("from"), data.get("text")))
            elif mtype == "plugin":
                # 12-16: other mods' messages (plugin API, api.py) - signed frames like everything else
                try:
                    from multimod import api as _api
                    _api.deliver(data, sender_pid)
                except Exception as e:
                    _log("plugin message error: {}".format(e))
            elif mtype == "ping":
                # v9.14: 应用层 ping（研究: 游戏 RTT 测量——ping 回 pong 带时间戳）
                try:
                    ts = data.get("ts")
                    if ts:
                        # 回 pong：host 回给对应 client / client 回给 host
                        if _is_host and sender_pid is not None and sender_pid in _clients:
                            _send_json(_clients[sender_pid][0], {"type": "pong", "ts": ts})
                        elif not _is_host and _client_socket is not None:
                            _send_json(_client_socket, {"type": "pong", "ts": ts})
                    _log("PING received")
                except Exception:
                    pass
            elif mtype == "pong":
                # v9.14: 收到 pong → 计算 RTT（滚动平均）
                try:
                    ts = data.get("ts")
                    if ts:
                        rtt = (time.time() - ts) * 1000.0  # ms
                        if 0 < rtt < 5000:
                            _record_rtt(rtt)
                except Exception:
                    pass
            elif mtype == "sim_pos":
                # 位置同步消息：交给 sync 模块处理（延迟导入避免循环依赖）
                try:
                    from multimod import sync
                    sync.process_message(data)
                except Exception as e:
                    _log("sync process error: {}".format(e))
            elif mtype == "money_sync":
                # v8.2: 金钱同步（研究: household.funds API）
                try:
                    from multimod import money_sync
                    money_sync.process_message(data)
                except Exception as e:
                    _log("money sync err: {}".format(e))
            elif mtype == "stats_sync":
                # v8.4: 需求/技能同步（研究: commodity_tracker API）
                try:
                    from multimod import stats_sync
                    stats_sync.process_message(data)
                except Exception as e:
                    _log("stats sync err: {}".format(e))
            elif mtype in ("travel_req", "travel_ack", "travel_go",
                           "travel_arrived", "travel_all_arrived", "travel_missing",
                           "travel_follow"):
                # v8.3 + v9.11 + v9.24: 旅行双端确认 + 场景切换抵达报告 + 游戏内旅行跟随
                # (研究: S4MP 0.5.2 无限加载修复 / SimSync travel together)
                try:
                    from multimod import lobby
                    if mtype == "travel_req":
                        lobby.on_travel_req(data)
                    elif mtype == "travel_ack":
                        lobby.on_travel_ack(sender_pid)
                    elif mtype == "travel_go":
                        lobby.on_travel_go(data)
                    elif mtype == "travel_arrived":
                        lobby.on_travel_arrived(sender_pid, data.get("zone_id"))
                    elif mtype == "travel_all_arrived":
                        lobby.on_travel_all_arrived(data)
                    elif mtype == "travel_follow":
                        lobby.on_travel_follow(data)
                    else:
                        lobby.on_travel_missing(data)
                except Exception as e:
                    _log("travel err: {}".format(e))
            elif mtype == "start_hold":
                try:
                    from multimod import start_hold
                    start_hold.on_message(data)
                except Exception as e:
                    _log("start hold msg err: {}".format(e))
            elif mtype == "clock":
                # 时间同步消息（M3c）：主机广播速度 → 客机应用
                try:
                    from multimod import clock_sync
                    clock_sync.process_message(data)
                except Exception as e:
                    _log("clock process error: {}".format(e))
            elif mtype == "mood":
                # 心情同步消息（v7.1）：广播 mood → 接收端应用
                try:
                    from multimod import mood_sync
                    mood_sync.process_message(data)
                except Exception as e:
                    _log("mood process error: {}".format(e))
            elif mtype in ("lot_live", "lot_live_failed", "lot_live_up", "lot_rebase", "lot_live_refused"):
                # fork 2026-10-26: the host's build placed live, no reload (lot_live.py)
                # 2026-12-11: joiners' builds too (lot_live_up -> host -> everyone)
                try:
                    from multimod import lot_live
                    if mtype == "lot_live":
                        lot_live.on_lot(data)
                    elif mtype == "lot_live_failed":
                        lot_live.on_failed(data, sender_pid)
                    elif mtype == "lot_live_up":
                        lot_live.on_up(data, sender_pid)
                    elif mtype == "lot_rebase":
                        lot_live.on_rebase(data)
                    else:
                        lot_live.on_refused(data)
                except Exception as e:
                    _log("lot_live err: {}".format(e))
            elif mtype in ("npc_req", "npc_data"):
                # fork 2026-10-26: Sims generated during play on the host (npc_sync.py)
                try:
                    from multimod import npc_sync
                    (npc_sync.on_request(data, sender_pid) if mtype == "npc_req" else npc_sync.on_data(data))
                except Exception as e:
                    _log("npc err: {}".format(e))
            elif mtype == "activity":
                # fork 2026-10-26: what each Sim is doing right now - reconcile (activity_sync.py)
                try:
                    from multimod import activity_sync
                    activity_sync.process_message(data)
                except Exception as e:
                    _log("activity err: {}".format(e))
            elif mtype == "object_state":
                try:
                    from multimod import object_state_sync
                    object_state_sync.process_message(data)
                except Exception as e:
                    _log("object state err: {}".format(e))
            elif mtype == "sim_look":
                # fork 2026-10-26: outfit changes / CAS edits mid-game (look_sync.py)
                try:
                    from multimod import look_sync
                    look_sync.process_message(data)
                except Exception as e:
                    _log("look sync err: {}".format(e))
            elif mtype == "interaction":
                # v9.17: 交互队列事件同步（🥇 一起生活的核心体验）
                # (研究: si_state.pyc 反编译确认 push_super_affordance)
                try:
                    from multimod import interaction_sync
                    interaction_sync.process_message(data)
                except Exception as e:
                    _log("interaction sync err: {}".format(e))
            elif mtype == "inventory":
                # v9.17: 背包同步（🥈 摸对方背包/共享物品）
                try:
                    from multimod import inventory_sync
                    inventory_sync.process_message(data)
                except Exception as e:
                    _log("inventory sync err: {}".format(e))
            elif mtype == "relationship":
                # v9.17: 关系同步（🥉 双方看到的关系一致）
                # (研究: relationship_tracker.pyc 反编译确认 API)
                try:
                    from multimod import relationship_sync
                    relationship_sync.process_message(data)
                except Exception as e:
                    _log("relationship sync err: {}".format(e))
            elif mtype in ("world_state", "world_req", "event_start", "event_end"):
                # fork: calendar / holidays / action plans / businesses / social events (world_sync.py)
                try:
                    from multimod import world_sync
                    if mtype == "world_state":
                        world_sync.apply_world(data)
                    elif mtype == "world_req":
                        world_sync.on_request(sender_pid, data)
                    elif mtype == "event_start":
                        world_sync.on_event_start(data)
                    else:
                        world_sync.on_event_end(data)
                except Exception as e:
                    _log("world_sync err: {}".format(e))
            elif mtype == "sim_state":
                # fork: traits / careers / satisfaction points (sim_state_sync.py)
                try:
                    from multimod import sim_state_sync
                    sim_state_sync.process_message(data)
                except Exception as e:
                    _log("sim_state err: {}".format(e))
            elif mtype == "lot_dust":
                try:
                    from multimod import object_state_sync
                    object_state_sync.on_dust(data)
                except Exception as e:
                    _log("lot_dust err: {}".format(e))
            elif mtype == "lot_traits":
                try:
                    from multimod import object_state_sync
                    object_state_sync.on_traits(data)
                except Exception as e:
                    _log("lot_traits err: {}".format(e))
            elif mtype == "save_req":
                # 12-11: a joiner pressed Save -> the host saves the shared world (cmd_mirror.py)
                try:
                    from multimod import cmd_mirror
                    cmd_mirror.on_save_req(data, sender_pid)
                except Exception as e:
                    _log("save_req err: {}".format(e))
            elif mtype in ("cheat_rules", "cheat_req", "cheat_answer"):
                # 12-11: host setting for joiners' cheats - allow / ask / off (cheat_guard.py)
                try:
                    from multimod import cheat_guard
                    if mtype == "cheat_req":
                        cheat_guard.on_request(data, sender_pid)
                    elif sender_pid in (None, 0):
                        (cheat_guard.on_rules if mtype == "cheat_rules" else cheat_guard.on_answer)(data)
                except Exception as e:
                    _log("cheat_guard err: {}".format(e))
            elif mtype in ("fire_new", "fire_out", "fire_list", "fire_req"):
                try:
                    from multimod import fire_sync
                    fire_sync.on_msg(data, sender_pid)
                except Exception as e:
                    _log("fire err: {}".format(e))
            elif mtype in ("obj_inv", "obj_inv_up"):
                # 12-11: fridge / bookcase / toy box contents (obj_inv_sync.py)
                try:
                    from multimod import obj_inv_sync
                    (obj_inv_sync.on_msg if mtype == "obj_inv" else obj_inv_sync.on_up)(data, sender_pid)
                except Exception as e:
                    _log("obj_inv err: {}".format(e))
            elif mtype == "family_inv":
                try:
                    from multimod import family_inv
                    family_inv.on_msg(data, sender_pid)
                except Exception as e:
                    _log("family_inv err: {}".format(e))
            elif mtype in ("lot_deco", "lot_deco_state"):
                # 12-22: holiday / everyday lot decorations (lot_deco_sync.py)
                try:
                    from multimod import lot_deco_sync
                    (lot_deco_sync.on_msg if mtype == "lot_deco" else lot_deco_sync.on_state)(data, sender_pid)
                except Exception as e:
                    _log("lot_deco err: {}".format(e))
            elif mtype in ("sim_born", "born_fail", "sim_died"):
                # 12-11: live births / adoptions / deaths - from the Sim's own player (birth_sync.py)
                try:
                    from multimod import birth_sync
                    {"sim_born": birth_sync.on_born, "born_fail": birth_sync.on_fail,
                     "sim_died": birth_sync.on_died}[mtype](data, sender_pid)
                except Exception as e:
                    _log("birth err: {}".format(e))
            elif mtype == "cmd_mirror":
                # 12-11: dynasties / kingdom / small business panels (cmd_mirror.py)
                try:
                    from multimod import cmd_mirror
                    cmd_mirror.on_message(data, sender_pid)
                except Exception as e:
                    _log("cmd_mirror err: {}".format(e))
            elif mtype in ("club_state", "club_up"):
                # 12-11: clubs + gatherings (club_sync.py)
                try:
                    from multimod import club_sync
                    if mtype == "club_state":
                        club_sync.on_state(data)
                    else:
                        club_sync.on_up(data, sender_pid)
                except Exception as e:
                    _log("club_sync err: {}".format(e))
            elif mtype in ("build_op", "build_op_fail"):
                # 12-11: wall-by-wall building - each build op as it happens (build_ops.py)
                try:
                    from multimod import build_ops
                    build_ops.on_message(data, sender_pid)
                except Exception as e:
                    _log("build_ops err: {}".format(e))
            elif mtype in ("object_pos", "object_new", "object_del", "object_look"):
                # v9.17: Buy 家具同步（阶段 5 后半——家具放置/旋转/移动）
                # (竞品 S4MP/SimSync 均确认 buy mode 可同步、build mode 不做)
                try:
                    from multimod import buy_sync
                    buy_sync.process_message(data)
                except Exception as e:
                    _log("buy_sync err: {}".format(e))
            elif mtype in ("host_left", "host_back", "player_left_lot"):
                # fork: Manage Worlds / main menu / leaving the lot (world_flow.py)
                try:
                    from multimod import world_flow
                    world_flow.handle(mtype, data)
                except Exception as e:
                    _log("world_flow err: {}".format(e))
            elif mtype == "build_lock":
                # fork: "<name> is building" (lot_share.py - Library lot sharing)
                try:
                    from multimod import lot_share
                    lot_share.on_lock(data)
                except Exception as e:
                    _log("lot_share err: {}".format(e))
            elif mtype in ("resync_start", "resync_ready", "resync_failed"):
                # fork: Quick Save Re-sync (resync.py) - build mode, newborns, big changes
                try:
                    from multimod import resync
                    {"resync_start": resync.on_start, "resync_ready": resync.on_ready,
                     "resync_failed": resync.on_failed}[mtype](data)
                except Exception as e:
                    _log("resync err: {}".format(e))
            elif mtype in ("challenge_start", "challenge_update", "challenge_end", "challenge_progress"):
                # fork: party games / shared challenges (party_games.py)
                try:
                    from multimod import party_games
                    if mtype == "challenge_start":
                        party_games.on_start(data)
                    elif mtype == "challenge_update":
                        party_games.on_update(data)
                    elif mtype == "challenge_end":
                        party_games.on_end(data)
                    elif _is_host and sender_pid not in (None, 0):
                        party_games.on_progress(sender_pid, data)
                except Exception as e:
                    _log("party game err: {}".format(e))
            elif mtype in ("state_check", "obj_list", "obj_list_req"):
                # fork: desync auto-repair (desync_repair.py)
                try:
                    from multimod import desync_repair
                    if mtype == "state_check":
                        desync_repair.on_state_check(data)
                    elif mtype == "obj_list":
                        desync_repair.on_obj_list(data)
                    else:
                        desync_repair.on_obj_list_req(sender_pid)
                except Exception as e:
                    _log("desync repair err: {}".format(e))
            elif mtype == "world_snapshot":
                # v9.17: 登录全量快照——加入时立即对齐世界状态
                try:
                    _log("world snapshot received ({} fields)".format(len(data)))
                    if "clock_speed" in data:
                        from multimod import clock_sync
                        clock_sync.apply_remote_clock(int(data["clock_speed"]))
                    if "positions" in data:
                        from multimod import sync
                        sync.process_snapshot(data["positions"])
                    if "funds" in data:
                        from multimod import money_sync
                        money_sync.process_message({"type": "money_sync", "funds": data["funds"]})
                    if isinstance(data.get("challenge"), dict):
                        from multimod import party_games
                        party_games.on_start({"ch": data["challenge"]})
                except Exception as e:
                    _log("world_snapshot err: {}".format(e))
            elif mtype in ("hello", "welcome", "lobby", "ready", "in_lot",
                           "save_sync_req", "save_sync_ack", "save_sync_done",
                           "game_start", "members", "members_ack", "start_game",
                           "lobby_join", "heartbeat", "leave", "kicked",
                           "join_rejected", "version_mismatch", "save_chunk",
                           "save_chunk_done", "save_resend_req"):
                # 房间系统消息（M3d）：交给 lobby 模块处理
                try:
                    from multimod import lobby
                    lobby.process_message(data, sender_pid)
                except Exception as e:
                    _log("lobby process error: {}".format(e))
            elif mtype not in ("world_move", "control_rules", "byos_import"):   # handled above
                _log("unknown message: {}".format(data))
            if TRACE_MESSAGES:
                _log("DONE - {} from Player#{}".format(mtype, sender_pid))
        except Exception as e:
            _log("process error: {}".format(e))


# ============ v9.16: HMAC 消息签名（研究: RFC 2104 / HKDF RFC 5869） ============
# 跨网场景（UPnP/STUN）防伪造/篡改：握手 nonce 交换 → 派生会话密钥 → 帧带 HMAC
# 帧格式: [8长度][4CRC32][32 HMAC-SHA256][pickle]（44 字节头）
# 安全: Encrypt-then-MAC 顺序（先算 pickle 数据 → HMAC → 发送；接收端先验 HMAC 再反序列化）
_hmac_keys = {}        # pid → 会话密钥（per-client，多客户端各自独立）

# v9.19.1: 调试开关——允许本机 127.0.0.1 多客户端连接（虚拟测试用）。
# 真实游戏场景保持默认关闭（防 auto-apply 自连接风暴）。
ALLOW_SELF = bool(os.environ.get("SIMSYNC_ALLOW_SELF"))

# v9.20: 消息对账日志开关（借鉴 S4MP RECV/DONE 成对模式）。
# 设为 True 时每条消息打 RECV/DONE 两行（调试对账用，默认关防刷屏）。
TRACE_MESSAGES = os.environ.get("SIMSYNC_TRACE_MESSAGES") == "1"
_my_nonce = b""        # 本端 nonce（握手时生成）
_session_password = ""  # fork: password this joiner sent in its hello (client-side key)
_peer_nonce = b""      # 对端 nonce


def _gen_nonce():
    """生成握手 nonce（随机 16 字节 hex）"""
    return os.urandom(16).hex().encode()


def client_key_password(welcome):
    """Joiner: the password the host mixed into the session key. The host says so in its welcome
    ("pw"); an older host doesn't, and then it's "" (what joiners always used)."""
    return _session_password if (welcome or {}).get("pw") else ""


def _derive_hmac_key(room_password, client_nonce, host_nonce):
    """派生会话密钥（研究: HKDF RFC 5869——主密钥 → 会话密钥）

    key = HMAC-SHA256(room_password, client_nonce + host_nonce)
    双方用相同输入 → 相同 key（无需传输密钥，防中间人伪造）
    """
    secret = str(room_password).encode("utf-8") if room_password else b""
    material = client_nonce + host_nonce
    return _hmac_mod.new(secret, material, hashlib.sha256).digest()


def _sock_to_pid(sock):
    """反查 socket → player_id（v9.22: 反向索引 O(1)，随 _clients 同锁维护）"""
    with _clients_lock:
        return _sock_pid_index.get(id(sock))


def _sign_frame(payload_data, key=None):
    """对帧数据签名（无 key 返回 32 字节零签名占位——帧头恒 44 字节）

    v9.16 修正: 无 key 也填满 32 字节（hello/welcome 握手阶段），
    否则帧头长度不固定 → 收端固定偏移解析错位
    """
    if not key:
        return b"\x00" * 32
    return _hmac_mod.new(key, payload_data, hashlib.sha256).digest()


def _verify_frame(payload_data, signature, key=None):
    """验签（无 key 或签名空 → 通过；有 key 必须匹配）"""
    if not key:
        return True  # 未握手（hello/welcome 阶段）
    if not signature:
        return False  # 有 key 但消息无签名 → 拒绝
    expected = _sign_frame(payload_data, key)
    return _hmac_mod.compare_digest(signature, expected)


# ============ v9.14: 连接健康监控（研究: RTT 测量 / Cloudflare 质量评分） ============
# 应用层 ping/pong 测 RTT → 滚动平均 → 健康评分（0-100）
_rtt_samples = []            # 最近 RTT 样本（ms）
_rtt_lock = threading.Lock()
_last_ping_ts = 0            # 上次主动 ping 时间
PING_INTERVAL = 3.0          # 主动 ping 间隔（秒）


def _record_rtt(rtt_ms):
    """记录 RTT 样本（滚动窗口 20 个）"""
    with _rtt_lock:
        _rtt_samples.append(rtt_ms)
        if len(_rtt_samples) > 20:
            _rtt_samples.pop(0)


def get_rtt_ms():
    """当前 RTT（最近样本平均，无样本返回 None）"""
    with _rtt_lock:
        if not _rtt_samples:
            return None
        return sum(_rtt_samples) / len(_rtt_samples)


def _send_ping():
    """主动发 ping（带时间戳，对端回 pong 测 RTT）"""
    global _last_ping_ts
    now = time.time()
    if now - _last_ping_ts < PING_INTERVAL:
        return
    _last_ping_ts = now
    try:
        if _is_host:
            _broadcast({"type": "ping", "ts": now})
        elif _client_socket is not None:
            _send_json(_client_socket, {"type": "ping", "ts": now})
    except Exception:
        pass


def get_health_score():
    """连接健康评分 0-100（研究: Cloudflare/PingPlotter 质量模型）

    评分 = 100 - RTT 扣分 - 丢失扣分
    - RTT < 50ms: 优秀；50-150: 良好；>300: 差
    """
    rtt = get_rtt_ms()
    if rtt is None:
        return None
    # RTT 扣分（0-60 分）：50ms 内不扣，每超 5ms 扣 1
    rtt_penalty = max(0, int((rtt - 50) / 5)) if rtt > 50 else 0
    rtt_penalty = min(rtt_penalty, 60)
    # 样本太少视为不稳定（小扣分）
    with _rtt_lock:
        samples = len(_rtt_samples)
    if samples < 3:
        rtt_penalty = min(rtt_penalty + 10, 70)
    score = max(0, 100 - rtt_penalty)
    return score


def get_health_label():
    """健康等级（启动器/诊断显示）"""
    score = get_health_score()
    if score is None:
        return 'not measured'
    if score >= 85:
        return '🟢 Excellent'
    if score >= 70:
        return '🟡 Good'
    if score >= 50:
        return '🟠 Fair'
    return '🔴 Poor'


# ============ 自动消息处理 (alarm 循环, 游戏主线程) ============
_ALARM_INTERVAL_MS = 100   # fork: was 500 - fallback alarm path (before the tick hook) drains messages faster
_process_alarm_handle = None
_host_port = DEFAULT_PORT       # v9.23: 看门狗重启 server 线程用
# fork 2026-10-26: True while this player is joined to a game (mp_join / auto join) and hasn't
# left. The watchdog used to reconnect ANY joiner that wasn't connected - a player who had left,
# or never joined this run, kept redialing an old host (from a stale migration claim) and new
# joins were refused as "already connecting".
_want_session = False
_last_watchdog_check = 0.0      # v9.23: 看门狗节流（10s 一次）


def _periodic_state_refresh():
    """v9.23: 周期性权威状态刷新（主机）。

    研究: authoritative periodic snapshot → eventual consistency——
    丢失/乱序的 clock 更新由下一周期重播自愈；客机 apply 幂等
    （速度一致时 no-op），刷新对稳态零副作用。
    """
    global _last_state_refresh
    if not _is_host:
        return
    now = time.time()
    if now - _last_state_refresh < STATE_REFRESH_INTERVAL:
        return
    _last_state_refresh = now
    try:
        from multimod import clock_sync, menus
        if menus.in_build_mode():
            return      # the host's build-mode pause is theirs alone - don't pause everyone
        speed = clock_sync.get_current_speed()
        if speed is not None:
            _send_clock_broadcast(speed)
            _log("state refresh: clock speed={}".format(int(speed)))
    except Exception as e:
        _log("state refresh error: {}".format(e))


def _network_watchdog():
    """v9.23: 网络线程看门狗——server/client 线程意外死亡（异常逃出外层
    except）时自动重启，避免"房主还在游戏里但没人能连"的僵死状态。
    每 10s 检查一次（在主线程 alarm 里调用，无额外线程）。
    """
    global _last_watchdog_check, _network_thread
    now = time.time()
    if now - _last_watchdog_check < 10.0:
        return
    _last_watchdog_check = now
    try:
        if _is_host:
            # 主机：server socket 还开着但线程死了 → 重启监听
            if _server_socket is not None and (_network_thread is None or not _network_thread.is_alive()):
                _log("watchdog: host network thread dead, restarting server :{}".format(_host_port))
                _network_thread = threading.Thread(
                    target=_server_thread, args=(_host_port,), daemon=True)
                _network_thread.start()
        else:
            # 客机：无连接、无连接进行中、线程死 → 调度重连
            if (_want_session and _client_socket is None and not _client_connecting
                    and (_network_thread is None or not _network_thread.is_alive())):
                from multimod import lobby
                lobby.schedule_reconnect_with_backoff()
                _log("watchdog: client dead, reconnect scheduled")
    except Exception as e:
        _log("watchdog error: {}".format(e))


# ============ v9.24: 主机游戏内旅行检测（zone 变化 → 全员自动跟随） ============
_last_zone_id = None


def _check_zone_change():
    """v9.24: 主机每 tick 检查当前 zone——玩家在游戏里发起旅行(手机/地图/点地块)
    时 zone_id 变化 → 通知 lobby 广播 travel_follow，成员自动跟随到同一地点。
    首次读数只做基线（游戏启动后的首次进图不算旅行）。"""
    global _last_zone_id
    if not _is_host:
        return
    try:
        import services
        zid = services.current_zone_id()
        if zid is None:
            return
        if _last_zone_id is None:
            _last_zone_id = zid
            return
        if zid != _last_zone_id:
            old = _last_zone_id
            _last_zone_id = zid
            _log("zone changed: {} -> {} (host in-game travel)".format(old, zid))
            from multimod import lobby
            lobby.on_host_zone_changed(zid)
    except Exception as e:
        _log("zone check error: {}".format(e))


_last_alarm_housekeeping = 0


def _process_alarm_callback(_alarm_handle):
    """周期检查消息队列 + 进图状态上报 + 启动器命令桥 + 心跳检查（必须主线程）"""
    global _last_alarm_housekeeping
    _process_incoming()
    # fork: the alarm now fires every 100ms for snappier messages; housekeeping
    # (including a file read for launcher commands) stays at the old 500ms pace.
    now = time.time()
    if now - _last_alarm_housekeeping < 0.5:
        return True
    _last_alarm_housekeeping = now
    _check_outboxes()  # fork 2026-11-15: cut off a peer that stopped receiving (no game freeze)
    _send_ping()  # v9.14: 主动 ping 测 RTT（连接健康监控）
    _check_lot_status()  # M3d: 进图门槛检测
    _check_launcher_cmd()  # M3d: 启动器按钮 → 游戏内命令桥
    _check_heartbeats()  # M3d 增强: 主机心跳超时检测
    _periodic_state_refresh()  # v9.23: 周期状态自愈
    _network_watchdog()  # v9.23: 网络线程看门狗
    _check_zone_change()  # v9.24: 主机游戏内旅行检测
    _desync_tick()
    try:
        from multimod import api as _api
        _api.tick()                     # 12-16: plugin API events (join/leave/session) on the main thread
    except Exception as e:
        _log("api tick error: {}".format(e))
    return True  # 持续循环


def _ensure_sync():
    """Position / money / mood sync run whenever a session is live (see sync.should_run)."""
    try:
        from multimod import sync
        if sync.should_run(_is_host, len(_clients), _client_socket is not None, sync._sync_running):
            if sync.ensure_running():
                _log("sync loops started (session live)")
    except Exception as e:
        _log("sync start error: {}".format(e))


def _on_tick_callback():
    """v9.19: core_services.on_tick 回调（替代 alarm——S4MP CoreServicesHooks 风格）

    由 core_hooks._on_game_tick() 每 500ms 调用一次。
    与 _process_alarm_callback 等效，但不依赖 TimeService。
    """
    _process_incoming()
    _ensure_sync()
    _check_outboxes()   # fork 2026-11-15: cut off a peer that stopped receiving (no game freeze)
    _send_ping()
    _check_lot_status()
    _check_launcher_cmd()
    _check_heartbeats()
    _periodic_state_refresh()  # v9.23
    _network_watchdog()  # v9.23
    _check_zone_change()  # v9.24
    _desync_tick()
    try:
        from multimod import api as _api
        _api.tick()                     # 12-16: plugin API events on the main thread
    except Exception as e:
        _log("api tick error: {}".format(e))


def _desync_tick():
    try:
        from multimod import sync as _sync
        _sync.autonomy_tick()
    except Exception as e:
        _log("autonomy tick error: {}".format(e))
    try:
        from multimod import desync_repair
        desync_repair.host_tick()
    except Exception as e:
        _log("desync tick error: {}".format(e))
    try:
        from multimod import party_games
        party_games.tick()
    except Exception as e:
        _log("party game tick error: {}".format(e))
    try:
        from multimod import resync
        resync.tick()
    except Exception as e:
        _log("resync tick error: {}".format(e))
    try:
        from multimod import lot_share
        lot_share.tick()
    except Exception as e:
        _log("lot_share tick error: {}".format(e))
    try:
        from multimod import save_index
        save_index.tick()
    except Exception as e:
        _log("save_index tick error: {}".format(e))
    try:
        from multimod import sim_state_sync
        sim_state_sync.tick()
    except Exception as e:
        _log("sim_state tick error: {}".format(e))
    try:
        from multimod import dialog_router
        dialog_router.tick()
    except Exception as e:
        _log("popup tick error: {}".format(e))
    try:
        from multimod import control
        control.tick()
    except Exception as e:
        _log("control tick error: {}".format(e))
    try:
        from multimod import build_ops
        build_ops.tick()
    except Exception as e:
        _log("build_ops tick error: {}".format(e))
    try:
        from multimod import club_sync
        club_sync.tick()
    except Exception as e:
        _log("club_sync tick error: {}".format(e))
    try:
        from multimod import cmd_mirror
        cmd_mirror.tick()
    except Exception as e:
        _log("cmd_mirror tick error: {}".format(e))
    try:
        from multimod import birth_sync
        birth_sync.tick()
    except Exception as e:
        _log("birth_sync tick error: {}".format(e))
    try:
        from multimod import family_inv
        family_inv.tick()
    except Exception as e:
        _log("family_inv tick error: {}".format(e))
    try:
        from multimod import lot_deco_sync
        lot_deco_sync.tick()
    except Exception as e:
        _log("lot_deco tick error: {}".format(e))
    try:
        from multimod import fire_sync
        fire_sync.tick()
    except Exception as e:
        _log("fire_sync tick error: {}".format(e))
    try:
        from multimod import obj_inv_sync
        obj_inv_sync.tick()
    except Exception as e:
        _log("obj_inv tick error: {}".format(e))
    try:
        from multimod import buy_sync
        buy_sync.data_tick()
        buy_sync.scrub_dry_pools()      # 12-15: every 10 s, a pool without its water surface
    except Exception as e:
        _log("buy_sync data tick error: {}".format(e))
    try:
        _cap.tick()                     # 12-15: lot object list every 10 min while a capture records
    except Exception as e:
        _log("capture tick error: {}".format(e))
    try:
        from multimod import inventory_sync
        inventory_sync.main_tick()
    except Exception as e:
        _log("inventory_sync main tick error: {}".format(e))
    try:
        from multimod import cheat_guard
        cheat_guard.tick()
    except Exception as e:
        _log("cheat_guard tick error: {}".format(e))
    try:
        from multimod import activity_sync
        activity_sync.tick()
    except Exception as e:
        _log("activity tick error: {}".format(e))
    try:
        from multimod import object_state_sync
        object_state_sync.tick()
    except Exception as e:
        _log("object state tick error: {}".format(e))
    try:
        from multimod import look_sync
        look_sync.tick()
    except Exception as e:
        _log("look tick error: {}".format(e))
    try:
        from multimod import interaction_sync
        interaction_sync.tick()
    except Exception as e:
        _log("action retry tick error: {}".format(e))
    try:
        from multimod import npc_sync
        npc_sync.tick()
    except Exception as e:
        _log("npc tick error: {}".format(e))
    try:
        from multimod import living_world
        living_world.tick()
    except Exception as e:
        _log("living world tick error: {}".format(e))
    try:
        from multimod import world_sync
        world_sync.tick()
    except Exception as e:
        _log("world_sync tick error: {}".format(e))
    try:
        from multimod import session_tweaks
        session_tweaks.tick()
    except Exception as e:
        _log("session tweaks tick error: {}".format(e))


# ============ M3d 增强: 心跳检查（主机侧，每 500ms 由 alarm 调用） ============
_last_heartbeat_check = 0


def _check_heartbeats():
    """每 5s 调用一次 lobby.check_heartbeats（避免每 500ms 全扫）"""
    global _last_heartbeat_check
    now = time.time()
    if now - _last_heartbeat_check < 5.0:
        return
    _last_heartbeat_check = now
    try:
        if _is_host:
            from multimod import lobby
            lobby.check_heartbeats()
    except Exception as e:
        _log("heartbeat check error: {}".format(e))


# ============ M3d: 启动器命令桥（mp_cmd.json 轮询） ============
# 启动器 GUI 按钮（准备/同步存档/开始）写入 mp_cmd.json，mod 轮询执行
CMD_PATH = _userdir.sims_path("Mods", "mp_cmd.json")
_last_cmd_ts = 0


def _check_launcher_cmd():
    """每 500ms 检查启动器命令文件（防重复执行：记录 ts）"""
    global _last_cmd_ts
    try:
        if not os.path.exists(CMD_PATH):
            return
        with open(CMD_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        ts = data.get("ts", 0)
        cmd = data.get("cmd", "")
        if not cmd or ts == _last_cmd_ts:
            return
        _last_cmd_ts = ts
        _log("launcher cmd: {}".format(cmd))
        if cmd == "mp_ready":
            from multimod import lobby
            lobby.report_my_ready(True)
            _notify('Ready!')
        elif cmd == "mp_unready":
            from multimod import lobby
            lobby.report_my_ready(False)
            _notify('No longer ready')
        elif cmd == "mp_syncsave":
            from multimod import lobby
            lobby.host_start_save_sync()
        elif cmd == "mp_start":
            from multimod import lobby
            lobby.host_start_game()
        elif cmd == "mp_leave":
            from multimod import lobby
            lobby.leave_room()
            _notify('Left the room')
        elif cmd == "mp_travel":
            # v9.22: 启动器"共同旅行"按钮 → 房主发起旅行同步
            from multimod import lobby
            lobby.host_start_travel()
        elif cmd == "mp_resync":
            from multimod import resync
            ok, msg = resync.request()
            if not ok:
                _notify("S4OM: " + msg)
        elif cmd == "console" and (_load_launcher_config() or {}).get("dev_console") is True:
            # fork 2026-10-26: test rig - run a console command without faking keypresses (typed
            # keys went into the game as hotkeys and closed it). Off unless the config says so.
            import services
            import sims4.commands
            client = services.client_manager().get_first_client()
            line = str(data.get("line") or "")
            sims4.commands.execute(line, client.id if client is not None else None)
            _log("console via file: {}".format(line))
        elif cmd == "mp_join_request":
            # fork: drop-in - someone asks to join the running game (join_request.py)
            from multimod import join_request
            join_request.on_request(data)
        elif cmd == "mp_world_join":
            # fork: host let a player in as one of the world's Sims (living_world.py)
            from multimod import living_world
            living_world.move_in(data.get("sim"), data.get("name", ""), data.get("key", ""))
        elif cmd == "mp_control":
            # fork: host set who controls which Sim in the lobby (control.py)
            from multimod import control
            control.set_rules(data.get("rules") or {})
        elif cmd == "mp_lot_ready":
            # fork: launcher put another player's Library lot in our Tray (lot_share.py)
            from multimod import lot_share
            lot_share.on_lot_ready(data)
        elif cmd in ("mp_challenge", "mp_challenge_stop"):
            # fork: launcher "Party games" panel
            from multimod import party_games
            party_games.run_launcher_cmd(data)
        elif cmd == "mp_travel_auto":
            # v9.22: 启动器切换"客机自动确认旅行"
            from multimod import lobby
            lobby.toggle_travel_auto_ack()
        # 执行后删除，避免残留
        try:
            os.remove(CMD_PATH)
        except Exception:
            pass
    except Exception as e:
        _log("launcher cmd error: {}".format(e))


# ============ M3d: 进图状态检测（alarm 轮询，不用 zone callback——全局单例坑） ============
_last_lot_status = None


def _check_lot_status():
    """每 500ms 检查本机是否在家庭地段（有 active sim = 已进图）"""
    global _last_lot_status
    try:
        _drain_notifs()
    except Exception as e:
        _log("notify drain failed: {}".format(e))
    try:
        in_lot = _has_active_sim()
        if in_lot != _last_lot_status:
            _last_lot_status = in_lot
            _log("lot status changed: in_lot={}".format(in_lot))
            # v9.22: 旅行进行中自动上报抵达（原实现只能手动 mp_travel_arrived，
            # 没人记得输 → 到达确认流程形同虚设）。非旅行时的进图仍走原逻辑。
            if in_lot:
                _flush_pending_notifs()
                try:
                    from multimod import mod_conflicts
                    mod_conflicts.on_lot()
                except Exception as e:
                    _log("mod check notify error: {}".format(e))
                try:
                    from multimod import mod_health
                    mod_health.on_lot()
                except Exception as e:
                    _log("mod health error: {}".format(e))
                try:
                    from multimod import howto_tip
                    howto_tip.on_lot()
                except Exception as e:
                    _log("howto tip error: {}".format(e))
                try:
                    from multimod import update_check
                    update_check.on_lot(_notify)
                except Exception as e:
                    _log("update check notify error: {}".format(e))
                try:
                    from multimod import lobby
                    lobby.auto_report_arrival()
                except Exception as e:
                    _log("auto arrival report error: {}".format(e))
            try:
                from multimod import lobby
                lobby.report_my_in_lot(in_lot)
            except Exception as e:
                _log("lobby in_lot error: {}".format(e))
    except Exception as e:
        _log("check lot error: {}".format(e))


def _game_services_up():
    """False at the main menu / while a save loads: services.client_manager() and friends are
    None then, and per-tick code that calls them only fills mp_debug.log with the same error
    (report #5 11-29: 127 of 203 lines were 'NoneType' ... 'client_manager')."""
    try:
        import services
        cm = getattr(services, "client_manager", None)
    except Exception:
        return True
    if cm is None:
        return True                 # no such API (other build / test fake): don't hold anything back
    try:
        return cm() is not None     # the game's own call raises AttributeError at the main menu
    except Exception:
        return False


def _has_active_sim():
    """是否有 active sim（= 进入家庭地段）"""
    try:
        import services
        cm = services.client_manager()
        if cm is None:
            return False
        client = cm.get_first_client()
        if client is None:
            return False
        return client.active_sim is not None
    except Exception:
        return False


_alarm_error_logged = False  # v9.22: alarm 注册失败只记一次日志（主菜单阶段
                             # 每 5s 重试会刷屏，掩盖真正的连接日志）


def _ensure_alarm():
    """确保处理 alarm 已启动"""
    global _process_alarm_handle, _alarm_error_logged
    try:
        if _process_alarm_handle is not None:
            return
        import alarms
        from date_and_time import TimeSpan
        # owner 不能是 str（AlarmHandle 内部 weakref.ref(owner)，str 不可弱引用）
        # 必须 repeating=True！默认一次性 alarm 触发一次就注销，消息队列没人处理
        # 必须 add_alarm_REAL_TIME！sim_timeline 在游戏暂停时不走，wall_clock 才不受暂停影响
        _process_alarm_handle = alarms.add_alarm_real_time(
            _ALARM_OWNER,
            TimeSpan(_ALARM_INTERVAL_MS),
            _process_alarm_callback,
            repeating=True,
            cross_zone=True,
        )
        _alarm_error_logged = False
        _log("alarm started")
    except Exception as e:
        if not _alarm_error_logged:
            _alarm_error_logged = True
            # 12-13: every host start at the main menu logged "alarm error" - normal there (no game clock yet).
            if "time_service" in str(e):
                _log("alarm: the game clock isn't running yet (main menu); it starts when a lot loads")
            else:
                _log("alarm error (will retry until in-lot): {}".format(e))


# alarm 延迟到命令执行时注册（游戏加载早期 TimeService 未初始化，会报 NoneType 错误）
# 由 _ensure_alarm() 在 mp_host / mp_join 中调用
# _ensure_alarm()  # ← 移除启动时注册


def _get_send_lock(sock):
    """v9.21 P0-1: 取（或创建）某 socket 的发送锁。

    按 id(sock) 索引；连接断开时由 _drop_send_lock 清理，防止字典无界增长。
    """
    key = id(sock)
    lock = _send_locks.get(key)
    if lock is None:
        with _send_locks_guard:
            lock = _send_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                _send_locks[key] = lock
    return lock


def _drop_send_lock(sock):
    """v9.21 P0-1: 连接结束时清理该 socket 的发送锁（防泄漏）。"""
    try:
        with _send_locks_guard:
            _send_locks.pop(id(sock), None)
    except Exception:
        pass
    _drop_outbox(sock)


# ---------- fork 2026-11-15 (ticket #4 freeze): sends never block the game ----------
# _send_json used to sendall() on whatever thread called it - usually the game's main thread
# (message handlers, clock hook, desync checks). When the other PC stopped reading (its game
# hitched, a slow link, the relay backing up), the TCP buffer filled, sendall blocked, and the
# whole game froze: camera moving, Sims and menus dead. Now each socket has an outbox drained
# by its own thread. A peer that takes more than OUTBOX_STALL seconds to accept a frame, or
# lets OUTBOX_MAX_BYTES pile up, is cut off - the normal reconnect + re-sync takes over.
# 12-11 live logs: 8 MB was hit by every save bigger than ~6 MB (base64 = 8 MB): the host queued the whole
# save at once and cut the joiner off within a second - 56 save syncs / re-syncs of real saves (10-40 MB),
# none ever arrived. Save sending is now paced (wait_send_room); this cap stays as a backstop for memory.
OUTBOX_MAX_BYTES = 96 * 1024 * 1024
OUTBOX_STALL = 30.0
SEND_ROOM_BYTES = 1024 * 1024     # bulk senders (save chunks) wait while a peer has more than this queued


def send_room_ok(queued, limit=SEND_ROOM_BYTES):
    """Pure (tested): may a bulk sender queue its next piece? (all live peers under the limit)"""
    return all(int(q) <= limit for q in queued)


def wait_send_room(limit=SEND_ROOM_BYTES, timeout=120.0):
    """Bulk senders on a worker thread: wait until every live peer's queue is under `limit`.
    False if a peer took longer than `timeout` (it is stuck - the stall check cuts it off).
    On the game's main thread it never waits (a wait there freezes the game)."""
    if threading.current_thread() is threading.main_thread():
        return True
    end = time.time() + timeout
    while True:
        boxes = [b for b in list(_outboxes.values()) if not b.dead]
        if send_room_ok([b.queued for b in boxes], limit):
            return True
        if time.time() > end:
            return False
        time.sleep(0.05)
_outboxes = {}                 # id(sock) -> _Outbox
_outboxes_guard = threading.Lock()


class _Outbox(object):
    def __init__(self, sock, stall=None, max_bytes=None):
        self.sock = sock
        self.stall = OUTBOX_STALL if stall is None else stall
        self.max_bytes = OUTBOX_MAX_BYTES if max_bytes is None else max_bytes
        self.frames = collections.deque()
        self.queued = 0
        self.sending_since = 0.0       # when the frame being written started (0 = idle)
        self.dead = False
        self.cv = threading.Condition()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def put(self, frame):
        """Queue one whole frame. False if this connection is gone or was just cut off."""
        with self.cv:
            if self.dead:
                return False
            if self.queued + len(frame) > self.max_bytes:
                waiting = self.queued
            else:
                self.frames.append(frame)
                self.queued += len(frame)
                self.cv.notify()
                return True
        self.kill("the other player isn't keeping up ({} KB waiting to send)".format(waiting // 1024))
        return False

    def stalled(self, now=None):
        s = self.sending_since
        return bool(s) and ((now or time.time()) - s) > self.stall

    def kill(self, why):
        with self.cv:
            if self.dead:
                return
            self.dead = True
            self.frames.clear()
            self.queued = 0
            self.cv.notify_all()
        _log("send: dropping connection - {}".format(why))
        try:
            self.sock.shutdown(socket.SHUT_RDWR)   # unblocks this thread's sendall and the recv loop
        except Exception:
            pass
        # 12-15: on Windows shutdown() wakes neither a blocked sendall nor the recv loop of the same socket, so a
        # peer "cut off" here stayed connected until TCP gave up (send_queue_test failed every run on the box).
        # close() aborts both: sendall and recv raise OSError, and the recv loop's error path cleans up.
        try:
            self.sock.close()
        except Exception:
            pass

    def _run(self):
        while True:
            with self.cv:
                while not self.frames and not self.dead:
                    self.cv.wait(5.0)
                if self.dead:
                    return
                frame = self.frames.popleft()
                self.queued -= len(frame)
                self.sending_since = time.time()
            try:
                self.sock.sendall(frame)
            except Exception as e:
                if not self.dead:
                    _log("send error: {}".format(e))
                self.kill("send failed")
                return
            finally:
                self.sending_since = 0.0


def _outbox(sock):
    key = id(sock)
    box = _outboxes.get(key)
    if box is None or box.sock is not sock:
        with _outboxes_guard:
            box = _outboxes.get(key)
            if box is None or box.sock is not sock or box.dead:
                box = _outboxes[key] = _Outbox(sock)
    return box


def _drop_outbox(sock):
    with _outboxes_guard:
        box = _outboxes.pop(id(sock), None)
    if box is not None and box.sock is sock:
        with box.cv:
            box.dead = True
            box.frames.clear()
            box.cv.notify_all()


def _check_outboxes():
    """Every tick (main thread): cut off any peer whose send has been stuck too long."""
    now = time.time()
    for box in list(_outboxes.values()):
        if not box.dead and box.stalled(now):
            box.kill("the other player stopped receiving for {:.0f}s".format(now - box.sending_since))


def _release_pid(player_id):
    """v9.21 P1: 释放 player_id 回复用池（去重 + 上限保护）。

    原实现直接 append 且无上限；异常场景（大量短连接反复接入）下
    列表会无界增长。超上限时丢弃最旧的（pid 会由 _next_player_id 递增兜底）。
    """
    if player_id is None:
        return
    if player_id in _released_pids:
        return
    _released_pids.append(player_id)
    while len(_released_pids) > MAX_RELEASED_PIDS:
        _released_pids.pop(0)


# fork 2026-11-27: frames sent to a peer before the session key exists went out unsigned; the
# other side already had its key (the joiner derives it from the welcome, the host from the
# hello) and dropped them as "HMAC mismatch". Players' logs showed the lobby state, the first
# positions and a 23 KB object list lost on every (re)connect. Hold them and send them signed
# as soon as the key is there.
HANDSHAKE_TYPES = frozenset(["hello", "welcome", "join_rejected", "version_mismatch", "kicked"])
MAX_HELD = 512
_held = {}                 # id(sock) -> [(payload, prio)]
_held_lock = threading.Lock()
_handshake_done = set()    # id(sock) whose hello/welcome went through


def _hold_until_keyed(sock, payload, prio):
    """True if the frame was held because this connection has no session key yet."""
    if not isinstance(payload, dict) or payload.get("type") in HANDSHAKE_TYPES:
        return False
    if _is_host:
        if _sock_to_pid(sock) is None:
            return False    # not a joiner connection we know - send as is
    elif sock is not _client_socket:
        return False        # only the connection to the host has a handshake to wait for
    with _held_lock:
        if id(sock) in _handshake_done:
            return False    # handshake finished without a key (old peer) - nothing to wait for
        q = _held.setdefault(id(sock), [])
        if len(q) >= MAX_HELD:
            q.pop(0)
        q.append((payload, prio))
    return True


def _flush_held(sock):
    """The session key for this connection now exists (or never will): send what was held."""
    with _held_lock:
        q = _held.pop(id(sock), [])
        _handshake_done.add(id(sock))
    if not q:
        return 0
    for payload, prio in q:
        try:
            # key now set -> signed; if it's still missing this must not re-hold forever
            _send_json_now(sock, payload, prio)
        except Exception as e:
            _log("held frame send error: {}".format(e))
    _log("sent {} frame{} held until the session key was ready".format(len(q), "" if len(q) == 1 else "s"))
    return len(q)


def _drop_held(sock):
    with _held_lock:
        _held.pop(id(sock), None)
        _handshake_done.discard(id(sock))


def _send_json_now(sock, payload, prio=1):
    """_send_json without holding (used to flush held frames)."""
    import pickle
    from struct import pack
    data = pickle.dumps(payload)
    crc = binascii.crc32(data) & 0xffffffff
    if _is_host:
        _tgt_pid = _sock_to_pid(sock)
        key = _hmac_keys.get(_tgt_pid) if _tgt_pid is not None else None
    else:
        key = _hmac_keys.get(_my_player_id)
    sig = _sign_frame(data, key)
    with _get_send_lock(sock):
        return _outbox(sock).put(pack('>QI', len(data), crc) + sig + data)


def _send_json(sock, payload, prio=1):
    """发送消息（v7.2: pickle 二进制 + 8 字节长度前缀，ts4mp 同款）

    协议: struct.pack('>Q', len(data)) + pickle.dumps(dict)
    相比 JSON 行协议: ~3-5× 快，体积更小，自动处理 Python 类型
    风险: pickle 不可信数据有反序列化风险——本 mod 仅局域网信任对端（同 ts4mp）
    v9.15: 帧加 CRC32 校验（研究: Ethernet FCS——CRC-32 0x04C11DB7 标准）
    v9.16: 帧加 HMAC-SHA256 签名（研究: RFC 2104——跨网防伪造/篡改）
    帧格式: [8长度][4CRC32][32 HMAC][pickle]（44 字节头）
    v9.15: prio 消息优先级（研究: pvigier 多流分离——QoS 分级）
    0=紧急(状态关键,直发) 1=普通(默认) 2=低优(位置等,可批处理)
    """
    try:
        import pickle
        from struct import pack
        data = pickle.dumps(payload)
        crc = binascii.crc32(data) & 0xffffffff
        # v9.16: 按目标选会话密钥签名（多客户端各自独立）
        # host 端: 按目标 pid 反查；client 端: 用自己的 key（socket 不在 host _clients）
        if _is_host:
            _tgt_pid = _sock_to_pid(sock)
            key = _hmac_keys.get(_tgt_pid) if _tgt_pid is not None else None
        else:
            key = _hmac_keys.get(_my_player_id)
        if _cap.active:
            _cap.on_msg("out", payload, len(data), _tgt_pid if _is_host else 0)
        if key is None and _hold_until_keyed(sock, payload, prio):
            return True
        sig = _sign_frame(data, key)
        # v9.21 P0-1: frames must never interleave. fork 2026-11-15: one whole frame goes into the
        # socket's outbox (one writer thread per socket keeps the order) - the caller, often the
        # game's main thread, never waits on the network.
        with _get_send_lock(sock):
            return _outbox(sock).put(pack('>QI', len(data), crc) + sig + data)
    except Exception as e:
        _log("send error: {}".format(e))
        return False


def _send_batch(sock, payloads):
    """v9.13: 批量发送多条消息（研究: Vanilla Java batching——TCP 小消息合并）

    把多条消息合并成一个 {"type": "batch", "msgs": [...]} 帧发送，
    减少帧头开销和 TCP 包数量（同 tick 多条小消息时吞吐更高）。
    接收端 _process_incoming 拆开逐个处理。
    """
    if not payloads:
        return True
    if len(payloads) == 1:
        return _send_json(sock, payloads[0])
    return _send_json(sock, {"type": "batch", "msgs": payloads})


def _broadcast(payload, exclude=None, tags=None):
    """广播消息给所有客户端（主机模式）或对端（客户端模式）
    
    v9.19: 支持 tags 过滤——配合 local_ops_filter 跳过纯本地事件
    """
    try:
        # v9.19: LOCAL_ONLY_OPS 过滤（参考 S4MP client_config.py）
        if tags:
            module = tags.get("module", "")
            event_type = tags.get("event", "")
            try:
                from multimod import local_ops_filter
                if local_ops_filter.is_local_only(module, event_type):
                    return  # 跳过纯本地事件，不广播
            except Exception:
                pass
        if _is_host:
            # v9.23: 加锁获取客户端快照（防并发断连/接入时字典变更异常）
            with _clients_lock:
                target_clients = list(_clients.items())
            for pid, (sock, _addr) in target_clients:
                if pid == exclude:
                    continue
                try:
                    _send_json(sock, payload)
                except Exception:
                    pass
        else:
            if _client_socket is not None:
                _send_json(_client_socket, payload)
    except Exception as e:
        _log("broadcast error: {}".format(e))


def _send_clock_broadcast(speed):
    """主机广播速度变化给客机（由 clock_sync hook 调用）"""
    try:
        try:
            from multimod import clock_sync
            speed = clock_sync.shareable_speed(speed)
        except Exception:
            pass
        if _is_host:
            _broadcast({"type": "clock", "speed": int(speed)})
        else:
            if _client_socket is not None:
                _send_json(_client_socket, {"type": "clock", "speed": int(speed)})
    except Exception as e:
        _log("clock broadcast error: {}".format(e))


# ============ v7.0: 局域网 UDP 广播发现（研究: UDP broadcast NAT） ============
# 房主每 5s 广播房间存在（含房间码/人数）；加入者监听 → 自动发现房间并填充 IP
DISCOVERY_PORT = 7656           # UDP 发现端口（独立于 TCP 7655）
DISCOVERY_MAGIC = "S4S_DISC"    # 消息魔数防串扰
_discovery_socket = None
_discovery_running = False
_discovered_rooms = {}          # host_ip -> {room_code, players, ts}


def _start_host_discovery():
    """房主开始广播房间存在（每 5s 一次）"""
    global _discovery_socket, _discovery_running
    if _discovery_running:
        return
    _discovery_running = True
    import threading

    def _loop():
        global _discovery_socket
        try:
            _discovery_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            _discovery_socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            while _discovery_running:
                try:
                    from multimod import lobby
                    payload = json.dumps({
                        "magic": DISCOVERY_MAGIC,
                        "room_code": lobby.ROOM_CODE,
                        "players": len(lobby._members),
                        "name": lobby._get_player_name(),
                        "ts": time.time(),
                    }).encode("utf-8")
                    _discovery_socket.sendto(payload, ("255.255.255.255", DISCOVERY_PORT))
                except Exception as e:
                    _log("discovery broadcast error: {}".format(e))
                time.sleep(5)
        except Exception as e:
            _log("discovery loop error: {}".format(e))

    threading.Thread(target=_loop, daemon=True).start()
    _log("host discovery started on UDP :{}".format(DISCOVERY_PORT))


def start_client_discovery():
    """加入者开始监听局域网房间广播"""
    global _discovery_socket, _discovery_running
    if _discovery_running:
        return
    _discovery_running = True
    import threading

    def _listen():
        global _discovery_socket
        try:
            _discovery_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            _discovery_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            _discovery_socket.bind(("", DISCOVERY_PORT))
            _discovery_socket.settimeout(1.0)
            while _discovery_running:
                try:
                    data, addr = _discovery_socket.recvfrom(1024)
                    try:
                        msg = json.loads(data.decode("utf-8"))
                        if msg.get("magic") == DISCOVERY_MAGIC:
                            host_ip = addr[0]
                            # v9.23: UDP 字段长度截断（防超长 name/room_code 撑爆显示/日志）
                            raw_name = str(msg.get("name", "?"))[:16]
                            raw_code = str(msg.get("room_code", ""))[:8].upper()
                            prev = _discovered_rooms.get(host_ip)
                            _discovered_rooms[host_ip] = {
                                "room_code": raw_code,
                                "players": int(msg.get("players", 0) or 0),
                                "name": raw_name,
                                "ts": time.time(),
                            }
                            # 12-06: no room code in the log (it went to the live log), and only when the
                            # room is new or changed - it was logged twice every 5 s (158 lines a session)
                            if (prev is None or prev.get("players") != _discovered_rooms[host_ip]["players"]
                                    or prev.get("room_code") != raw_code):
                                _log('discovered room at {}: {} ({} players)'.format(
                                    host_ip, raw_name, _discovered_rooms[host_ip]["players"]))
                    except Exception:
                        pass
                except socket.timeout:
                    pass
                except Exception as e:
                    _log("discovery listen error: {}".format(e))
        except Exception as e:
            _log("discovery listen fatal: {}".format(e))

    threading.Thread(target=_listen, daemon=True).start()
    _log("client discovery listening on UDP :{}".format(DISCOVERY_PORT))


def get_discovered_rooms():
    """返回发现的房间列表（供启动器显示）"""
    return {ip: v for ip, v in _discovered_rooms.items() if time.time() - v.get("ts", 0) < 20}


def _recv_loop(sock, is_client=False, player_id=None):
    """接收循环（v7.2: 长度前缀帧协议，pickle 反序列化）

    帧格式: 8字节大端长度 + pickle 数据
    """
    global _client_socket, _my_player_id  # v9.19.1: 函数内赋值 _client_socket=None 使其成为局部变量，需显式 global
    import pickle
    from struct import unpack
    buf = b""
    while True:
        try:
            chunk = sock.recv(BUF_SIZE)
            if not chunk:
                _log("connection closed{}".format("" if player_id is None else " pid={}".format(player_id)))
                break
            buf += chunk
            # 处理完整帧（可能一包多帧 / 一帧多包）
            while len(buf) >= 44:
                (frame_len, frame_crc) = unpack('>QI', buf[:12])
                frame_sig = buf[12:44]
                # v9.3: 帧大小上限（研究: 防恶意超大帧 DoS——websockets max_payload 模式）
                if frame_len > MAX_FRAME_SIZE:
                    _log("frame too large ({}B), rejecting connection".format(frame_len))
                    try:
                        sock.close()
                    except Exception:
                        pass
                    return
                if len(buf) < 44 + frame_len:
                    break  # 帧未收完
                frame_data = buf[44:44 + frame_len]
                buf = buf[44 + frame_len:]
                # v9.16: HMAC 验签（研究: RFC 2104）——先验签再反序列化（防伪造/篡改）
                # v9.22 修复: 客机端原来恒用 _hmac_keys.get(None)=None 查 key——
                # 客机对主机帧的验签从未真正生效。改按本机 pid 查（welcome 后即有 key）。
                if is_client:
                    _key = _hmac_keys.get(_my_player_id)
                else:
                    _key = _hmac_keys.get(player_id)
                if not _verify_frame(frame_data, frame_sig, _key):
                    _log("frame HMAC mismatch ({}B), dropped".format(frame_len))
                    continue
                # v9.15: CRC32 校验（研究: Ethernet FCS）——坏帧丢弃不崩
                if frame_crc != (binascii.crc32(frame_data) & 0xffffffff):
                    _log("frame CRC mismatch ({}B), dropped".format(frame_len))
                    continue
                try:
                    # v9.23: 安全反序列化（限制类加载白名单——防 pickle RCE）。
                    # 未认证连接（_key is None）也能安全反序列化基础类型，
                    # 但业务消息白名单在下方拦截（只允许 hello/welcome）。
                    msg = _safe_loads(frame_data)
                    # v9.22 P1: 未认证连接（会话密钥未派生）帧上限——握手前只接受
                    # ≤4KB 的帧，超大帧直接丢弃。
                    # v9.23: 未认证连接只允许 hello/welcome——其余业务消息
                    # （money_sync/sim_pos 等）直接丢弃，防未认证注入游戏状态。
                    if _key is None:
                        if frame_len > _PRE_AUTH_MAX_FRAME:
                            _log("pre-auth oversized frame dropped ({}B)".format(frame_len))
                            continue
                        if not isinstance(msg, dict):
                            _log("pre-auth non-dict frame dropped")
                            continue
                        if msg.get("type") not in ("hello", "welcome"):
                            _log("pre-auth non-handshake msg dropped: {}".format(msg.get("type")))
                            continue
                        # fork: derive the client session key here on the recv thread.
                        # Waiting for the main-thread welcome handler let the host's
                        # signed lobby/world_snapshot frames arrive first and get
                        # dropped as pre-auth. lobby's welcome handler re-derives the
                        # same key, so this is idempotent.
                        # Same race on the host side: a joiner's first signed frames
                        # (heartbeat etc.) can beat the main-thread hello handler.
                        # Safe to derive early: the key mixes in the room password,
                        # so a wrong-password client still can't produce valid frames.
                        if (not is_client and player_id is not None and msg.get("type") == "hello"
                                and msg.get("proto_version") == PROTO_VERSION):
                            try:
                                from multimod import lobby as _lobby
                                _c_nonce = str(msg.get("client_nonce", "")).encode()
                                _h_nonce = _conn_nonces.get(player_id)
                                if _c_nonce and _h_nonce:
                                    _hmac_keys[player_id] = _derive_hmac_key(_lobby.ROOM_PASSWORD, _c_nonce, _h_nonce)
                            except Exception as e:
                                _log("early hello key derive error: {}".format(e))
                            _flush_held(sock)
                        if is_client and msg.get("type") == "welcome":
                            try:
                                from multimod import lobby as _lobby
                                _pid = int(msg.get("player_id", 0))
                                _h_nonce = str(msg.get("host_nonce", "")).encode()
                                if _h_nonce and _my_nonce:
                                    _hmac_keys[_pid] = _derive_hmac_key(client_key_password(msg), _my_nonce, _h_nonce)
                                    _my_player_id = _pid
                                if _dial_host:
                                    _reached_hosts.add(_dial_host)
                                    _unreached_fails.pop(_dial_host, None)
                            except Exception as e:
                                _log("early welcome key derive error: {}".format(e))
                            _flush_held(sock)
                    # v9.21 P0-4: 入站队列上限——对端异常高频发送/洪泛时，
                    # 无界队列会吃满内存（主线程 alarm 每 500ms 才消费一次）。
                    # 超限丢弃最新消息并记日志（保留已排队的旧消息，避免状态断裂）。
                    if _incoming_queue.qsize() >= MAX_INCOMING_QUEUE:
                        _log("incoming queue full ({}), dropping {}".format(
                            MAX_INCOMING_QUEUE, msg.get("type") if isinstance(msg, dict) else "?"))
                        continue
                    _incoming_queue.put((msg, player_id))
                except Exception as e:
                    _log("unpickle error: {}".format(e))
        except Exception as e:
            _log("recv error: {}".format(e))
            break
    # v9.21 P0-1/P0-2: 连接收尾统一清理 per-socket 发送锁（防字典泄漏）
    _drop_send_lock(sock)
    _drop_held(sock)
    if is_client:
        # v9.19.1: 仅当断开的就是当前连接才清空/调度重连。
        # 旧 _recv_loop 线程收尾时若已有新连接（手动重连/外部替换），
        # 不能把新 _client_socket 误清，否则新连接会被旧线程"杀死"。
        if _client_socket is sock:
            _client_socket = None
            # v7.0: 断线自动重连（指数退避 1.5s→60s，研究: WebSocket reconnect pattern）
            _log("client disconnected, scheduling reconnect")
            try:
                from multimod import lobby
                lobby.schedule_reconnect_with_backoff(broken_sock=sock)
            except Exception as e:
                _log("reconnect schedule error: {}".format(e))
    elif player_id is not None:
        # 客户端断开 → 从成员列表移除 + 广播房间状态
        # v9.20.4: 必须验证 _clients[player_id] 的 socket 就是当前 sock——
        # 踢旧接新后旧连接线程醒来时 pid 已被新连接复用, 若只按 pid 清理
        # 会把新连接误删 → 客机重连风暴(连接建立后即被旧线程杀死)。
        _log("client disconnected: pid={}".format(player_id))
        disconnected = False
        with _clients_lock:  # v9.3: 并发安全（研究: 多客户端共享状态需 Lock）
            cur = _clients.get(player_id)
            if cur is not None and cur[0] is sock:
                _clients.pop(player_id, None)
                # v9.12: player_id 复用池（重连复用原 ID，防递增→KeyError）
                # v9.21 P1: 走 _release_pid（去重 + 上限保护）
                _release_pid(player_id)
                # v9.21 P0-2: 清理该 pid 的会话密钥——原实现只在握手时写入、
                # 永不清理：① 字典随连接数无界增长（泄漏）；② pid 被新连接复用后，
                # 新客机在完成握手派生新 key 之前，收端会用【旧 key】验签它的帧 →
                # HMAC mismatch 静默丢帧（重连后消息神秘消失）。
                _hmac_keys.pop(player_id, None)
                # v9.22: 连接级 nonce + 反向索引同步清理（防泄漏/错查）
                _conn_nonces.pop(player_id, None)
                _sock_pid_index.pop(id(sock), None)
                disconnected = True
        if disconnected:
            try:
                from multimod import lobby
                lobby.on_client_disconnect(player_id)
            except Exception as e:
                _log("lobby disconnect error: {}".format(e))


def _handle_client(conn, addr):
    """处理单个客户端连接：握手分配 player_id + 接收消息"""
    global _next_player_id
    try:
        if not _is_host:        # 12-24: the room was closed while this player was still connecting
            _close_socket(conn)
            return
        with _clients_lock:  # v9.3: 并发安全（研究: 多客户端共享状态需 Lock）
            # v9.12: player_id 复用（研究: 知识库 S4MP KeyError 教训——重连 ID 递增会崩）
            if _released_pids:
                player_id = _released_pids.pop(0)
            else:
                player_id = _next_player_id
                _next_player_id += 1
            _clients[player_id] = (conn, addr)
            _sock_pid_index[id(conn)] = player_id  # v9.22: 反向索引
        _log("client connected: {} pid={}".format(addr, player_id))
        # 欢迎消息（含 player_id + 协议版本）
        # v9.22: host_nonce 按连接独立生成（原全局 _my_nonce 并发覆盖 bug）
        host_nonce = _gen_nonce()
        with _clients_lock:
            _conn_nonces[player_id] = host_nonce
        try:
            from multimod import lobby as _lb
            _pw = bool(_lb.ROOM_PASSWORD)
        except Exception:
            _pw = False
        _send_json(conn, {"type": "welcome", "player_id": player_id,
                          "proto_version": PROTO_VERSION,
                          "host_nonce": host_nonce.decode("utf-8"), "pw": _pw}, prio=0)
        # 通知 lobby 有新成员
        try:
            from multimod import lobby
            lobby.on_client_connected(player_id, addr)
        except Exception as e:
            _log("lobby connect error: {}".format(e))
        # v9.19: world_snapshot 推迟到 HMAC key 派生后发送（on_hello 中）
        # 提前发送会导致 key 不一致 → HMAC mismatch → 客机收不到初始状态
        _ensure_alarm()
        _recv_loop(conn, is_client=False, player_id=player_id)
    except Exception as e:
        _log("handle client error: {}".format(e))


def _send_world_snapshot(sock):
    """v9.17: 登录全量快照——新客户端加入时立即对齐当前世界状态

    研究（2026-08-05）: Minecraft 登录发 chunk / Unreal late joiner replication /
    Rune stateSync——late join 需要初始全量状态，否则新成员要等各同步模块
    逐个广播（10-30s）才能看到完整世界。
    """
    try:
        snap = {"type": "world_snapshot", "ts": time.time()}
        # 时间速度
        try:
            from multimod import clock_sync
            speed = clock_sync.get_current_speed()
            if speed is not None:
                snap["clock_speed"] = int(speed)
        except Exception:
            pass
        # 各 sim 位置
        try:
            from multimod import sync
            pos = sync.collect_snapshot()
            if pos:
                snap["positions"] = pos
        except Exception:
            pass
        # 家庭资金
        try:
            from multimod import money_sync
            funds = money_sync.collect_snapshot()
            if funds is not None:
                snap["funds"] = int(funds)
        except Exception:
            pass
        # fork: someone joining mid-game gets the running party game too
        try:
            from multimod import party_games
            if party_games._active is not None:
                snap["challenge"] = party_games._active
        except Exception:
            pass
        _send_json(sock, snap, prio=0)
        _log("world snapshot sent ({}B, {} positions)".format(
            len(snap), len(snap.get("positions", {}))))
    except Exception as e:
        _log("world snapshot error: {}".format(e))


def _server_thread(port=DEFAULT_PORT):
    global _server_socket
    try:
        srv = _server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _server_socket.bind(("0.0.0.0", port))
        _server_socket.listen(5)  # 支持多客户端
        _log("server listening on :{}".format(port))
        _notify('S4OM: hosting on port {} - waiting for players...'.format(port))
        try:
            from multimod import upnp          # 12-12: ask the home router to open the port
            upnp.start(port)
        except Exception as e:
            _log("upnp start error: {}".format(e))
        while True:
            try:
                conn, addr = srv.accept()
                # v9.20.4: 同 IP 去重——客机重连时旧连接可能已死(半开)却占用 _clients,
                # 若拒绝新连接 → 客机永远连不上(重连风暴全部被拒)。
                # 策略: 踢旧接新——关闭旧连接, 释放旧 pid, 接受新连接。
                try:
                    # v9.20.5: ALLOW_SELF 调试模式下同一 127.0.0.1 会有多个合法客机
                    # （单机多客户端虚拟测试），此时不能按 IP 去重，否则新客机互相踢掉。
                    if ALLOW_SELF and addr[0] == "127.0.0.1":
                        dup = []
                    else:
                        with _clients_lock:
                            dup = [pid for pid, (s, a) in _clients.items() if a[0] == addr[0]]
                    if dup:
                        old_pid = dup[0]
                        _log("duplicate connection from {} (existing pid={}), replacing old".format(addr[0], old_pid))
                        try:
                            old_sock = _clients.get(old_pid, (None,))[0]
                            if old_sock is not None:
                                old_sock.close()
                        except Exception:
                            pass
                        with _clients_lock:
                            _clients.pop(old_pid, None)
                            # v9.21 P1/P0-2: 上限保护的 pid 释放 + 清理旧会话密钥
                            # （不清理会让复用该 pid 的新客机被旧 key 验签 → 静默丢帧）
                            _release_pid(old_pid)
                            _hmac_keys.pop(old_pid, None)
                            # v9.22: 旧连接的 nonce 与反向索引一并清理
                            _conn_nonces.pop(old_pid, None)
                            if old_sock is not None:
                                _sock_pid_index.pop(id(old_sock), None)
                        # 继续接受新连接（不 continue）
                except Exception as e:
                    _log("dup check error: {}".format(e))
                # v9.19: 禁止本机自连接（防 auto-apply 连接风暴掩盖真实客机）
                # 仅允许 --allow-self 调试模式时通过
                if addr[0] == "127.0.0.1" and not ALLOW_SELF:
                    if len(_clients) > 0:
                        # 已有客机在连 → 拒绝自连接，避免状态混淆
                        try:
                            conn.close()
                        except Exception:
                            pass
                        continue
                # v8.0: TCP_NODELAY 禁用 Nagle（研究: 低延迟优先于带宽）
                try:
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except Exception:
                    pass
                # v8.9: TCP keepalive（研究: 死连接检测——缩短半开连接回收）
                try:
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                    # Windows: SIO_KEEPALIVE_VALS (on, keepalive_time_ms, keepalive_interval_ms)
                    conn.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 10000, 3000))
                except Exception:
                    pass
                threading.Thread(target=_handle_client, args=(conn, addr), daemon=True).start()
            except Exception as e:
                # v9.21 P1: accept 失败不再无条件退出监听循环——
                # 原实现任何异常都 break，一次瞬时错误（EMFILE/ECONNABORTED、
                # 客机在握手前立刻断开）就会让房主永久停止接受新连接，
                # 表现为"房主还在但没人能进来"，只能重启游戏。
                # 仅在 socket 已关闭（房主主动停止）时退出。
                if _server_socket is not srv:
                    _log("accept loop stopped (server socket closed)")
                    break
                _log("accept error (continuing): {}".format(e))
                time.sleep(0.2)   # 防紧密错误循环刷屏
                continue
    except Exception as e:
        _log("server error: {}".format(e))


def connect_hint(err, host):
    """Pure (tested): what a failed direct join tells the player. 12-11 (fedupwizard + brother: "were we doing
    something wrong during setup?") - five tries each showed only WinError 10060 in the game's language."""
    s = str(err)
    code = getattr(err, "winerror", None) or getattr(err, "errno", None)
    if code == 10060 or isinstance(err, socket.timeout) or "timed out" in s.lower():
        if ip_typo_fix(host):
            return ("Couldn't reach {}: did you mean {}? Home-network addresses start with 192.168 - type "
                    "mp_join {} (or fix it in the S4OM app).".format(host, ip_typo_fix(host), ip_typo_fix(host)))
        if lan_connect_timeout(host) and not str(host).startswith("127."):
            # 12-12: FedUpWizardPC dialled 192.168.1.158 from another country 20 times
            return ("Couldn't reach {}: that is a home-network address - it only works on the same router or "
                    "VPN as the host. Over the internet, join with the host's room code instead.".format(host))
        vpn = vpn_kind(host)
        if vpn:
            return ("Couldn't reach {}: that is a {} address. Both PCs must be online in the same {} network, the "
                    "host must be hosting, and the host's Windows Firewall must allow The Sims 4 - {} networks are "
                    "often set to Public, which blocks it (set it to Private).".format(host, vpn, vpn, vpn))
        return ("Couldn't reach {}: that PC didn't answer. Over the internet an IP only works when the host's "
                "game said their router opened the port (UPnP) - otherwise join with the room code. On the same "
                "network or a VPN: is the host hosting, and does Windows Firewall allow The Sims 4 on their "
                "PC?".format(host))
    if code == 10061:
        return "{} answered, but nothing is hosting there yet - start hosting first, then join.".format(host)
    if code in (11001, 11004) or "getaddrinfo" in s:
        return "Couldn't find {} - check the address.".format(host)
    return "Connection failed: {}".format(err)


def should_stop_dialling(err, ever_reached, fails):
    """Pure (tested): give up on a direct host that has never answered. 12-10 FedUpWizardPC joined
    192.168.1.158 (the host's home-network address) from another country: 20 retries over ~15 min,
    each one timing out. A host we were in a game with keeps the full retry loop (a dropped line
    comes back); one that never answered is a wrong address or a firewall, and retrying won't fix it.
    Refused (10061) is not counted: that PC answered, the host just hasn't started hosting yet."""
    if ever_reached:
        return False
    s = str(err)
    code = getattr(err, "winerror", None) or getattr(err, "errno", None)
    unreachable = (code in (10060, 10065, 10051, 11001, 11004) or isinstance(err, socket.timeout)
                   or "timed out" in s.lower() or "getaddrinfo" in s)
    return bool(unreachable) and fails >= UNREACHED_MAX_TRIES


def _client_thread(host, port=DEFAULT_PORT):
    global _client_socket, _my_player_id, _client_connecting, _dial_host, _want_session
    # v9.20.4: 防双连接——mp_join 与 auto-apply 可能同时触发两个连接线程,
    # 后启动的覆盖 _client_socket → 主机端同 IP 双连接 → 旧连接 10053 断开
    # → 客机指向已断连接 → 误判断线。已有连接线程在跑则跳过。
    # fork 2026-11-27: check-and-set under a lock. The watchdog (main thread) and the reconnect
    # loop could both see False and both connect: two sockets, the second one replaced the nonce
    # and cleared the key the first was using, and the host kicked one as a duplicate.
    with _client_connect_lock:
        if _client_connecting:
            _log("client thread: already connecting, skip duplicate")
            return
        _client_connecting = True
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # v8.0: TCP_NODELAY 禁用 Nagle（研究: 低延迟优先于带宽）
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
        # v8.9: TCP keepalive（研究: 死连接检测——缩短半开连接回收）
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 10000, 3000))
        except Exception:
            pass
        _dial_host = None if (_relay_join is not None and host == _relay_join[3]) else host
        if _relay_join is not None and host == _relay_join[3]:
            # fork: joining by room code through the S4OM relay
            sock.close()
            rh, rp, rtoken, rcode = _relay_join
            sock = _relay_connect(rh, rp, "S4OM JOIN {} {}".format(rcode, rtoken))
            try:
                sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 10000, 3000))
            except Exception:
                pass
        else:
            # 12-09 (Ptitlu): a LAN host answers at once; the wrong port (7654 while the host is on 7655)
            # waited the OS's 21 s before the next port was tried, on every join.
            t = lan_connect_timeout(host)
            if t:
                sock.settimeout(t)
            sock.connect((host, port))
            sock.settimeout(None)
        if _is_host:            # 12-24: started hosting while this dial was still under way
            _close_socket(sock)
            _log("connected to {}:{}, but this PC hosts now - link closed".format(host, port))
            return
        _log("connected to {}:{}".format(host, port))
        drop_failed_notices()
        # 记录主机 IP（主机迁移重连用）——connect 成功后记录
        try:
            from multimod import lobby
            lobby.set_host_ip(host)
        except Exception:
            pass
        _notify('Connected to host {}:{}'.format(host, port))
        _client_socket = sock
        # hello 消息（带玩家名 + 房间密码，主机验证后加入）
        try:
            import socket as _s
            player_name = _s.gethostname()
        except Exception:
            player_name = 'Player'
        # 从启动器配置读密码 + 玩家名（v9.16: 昵称优先）
        room_password = ""
        try:
            cfg = _load_launcher_config()
            if cfg:
                room_password = cfg.get("password", "")
                if cfg.get("name"):
                    player_name = str(cfg["name"])[:16]
        except Exception:
            pass
        # v9.16: 生成 client nonce（握手密钥交换——研究: HKDF RFC 5869）
        global _my_nonce, _peer_nonce
        _my_nonce = _gen_nonce()
        _peer_nonce = b""
        # fork: a reconnect is a brand-new handshake. Keeping the previous session's key meant the
        # hello went out signed with it and the host's new welcome was checked against it and
        # dropped, so after any relay hiccup both sides held different keys and every frame failed
        # HMAC forever (found by the 12-player chaos test: relay killed + restarted mid-session).
        _hmac_keys.clear()
        # fork 2026-11-27: the joiner's session key must mix in the password it just sent. Both
        # key derivations on this side used lobby.ROOM_PASSWORD, which is only ever set on the
        # host - so in a PRIVATE room the joiner's key never matched and every frame after the
        # handshake was dropped as "HMAC mismatch" (looks like a dead connection / no sync).
        global _session_password
        _session_password = str(room_password or "")
        try:
            from multimod import engine as _engine
            _game = _engine.game_version()
        except Exception:
            _game = ""
        try:
            from multimod import lobby as _lobby_b
            _build = _lobby_b._my_build()
        except Exception:
            _build = ""
        _send_json(sock, {"type": "hello", "name": player_name, "password": room_password,
                          "proto_version": PROTO_VERSION, "game": _game, "build": _build,
                          "client_nonce": _my_nonce.decode("utf-8")}, prio=0)
        # 同主机侧：连接后确保 alarm（防止 auto-apply 主菜单注册失败后没人处理消息）
        _ensure_alarm()
        _recv_loop(sock, is_client=True)
    except Exception as e:
        _log("connect error: {}".format(e))
        # 12-14: "vta5zu" typed into mp_join - no PC by that name, but it is a room code: join that room instead.
        rc_code = room_code_after_lookup_miss(e, host, host in _reached_hosts) if _dial_host == host else ""
        if rc_code:
            _log("connect: no PC called {} - it looks like a room code; joining that room through the relay".format(host))
            _notify("S4OM: no PC called {} was found - it looks like a room code, so S4OM joins room {}.".format(
                host, rc_code))
            try:
                from multimod import lobby
                lobby.cancel_reconnect()
            except Exception as ce:
                _log("cancel reconnect failed: {}".format(ce))
            threading.Thread(target=_join_code_when_free, args=(rc_code,), daemon=True).start()
            return
        # 12-10: a relay refusal (ERR AUTH, ...) already got its friendly message from _relay_error_notice;
        # the raw "Connection failed: ERR AUTH" next to it told the player nothing.
        if not any(str(e).startswith(k) for k in RELAY_ERRORS):
            _notify(connect_hint(e, host))
        if _dial_host == host:
            _unreached_fails[host] = _unreached_fails.get(host, 0) + 1
            if should_stop_dialling(e, host in _reached_hosts, _unreached_fails[host]):
                _want_session = False
                _log("connect: {} never answered ({} tries) - stopped retrying".format(
                    host, _unreached_fails[host]))
                _notify("S4OM stopped trying {} - it never answered. Check the address with the host, "
                        "or join with their room code, then join again from the S4OM launcher.".format(host))
                return
        # 记录已知主机 IP（重连调度需要）
        try:
            from multimod import lobby
            lobby.set_host_ip(host)
        except Exception:
            pass
        # v9.11: connect 失败也会调度重连（之前线程直接死亡——
        # 偶发 ECONNREFUSED 会让 client 永久离线，直到手动重连）
        try:
            from multimod import lobby
            lobby.schedule_reconnect_with_backoff()
        except Exception as re_err:
            _log("connect reconnect schedule error: {}".format(re_err))
    finally:
        # v9.20.4: 无论连接成功/失败/断线, 重置防双连接标志 (允许后续重连)
        _client_connecting = False


@sims4.commands.Command('mp_host', command_type=sims4.commands.CommandType.Live)
def mp_host(port=None, visibility="public", _connection=None):
    global _network_thread, _is_host, _host_port, _my_player_id
    _log("mp_host called: port={} visibility={}".format(port, visibility))
    output = sims4.commands.CheatOutput(_connection)
    try:
        port = int(port) if port else DEFAULT_PORT
    except Exception:
        port = DEFAULT_PORT
    _host_port = port  # v9.23: 看门狗重启监听用
    # ⚠️ alarm 必须在检查"已在运行"之前注册——auto-apply 可能已启动 host 但
    # 主菜单阶段 alarm 失败；此时游戏已进地段，重试必然成功
    _ensure_alarm()
    if not _is_host and _stop_joining("mp_host"):
        output('Left the game you had joined - hosting your own now')
    elif _is_host and _network_thread and _network_thread.is_alive():
        output('S4OM is already running')
        return
    _is_host = True
    # 房主把自己加入房间列表（M3d）——从启动器配置读可见性/密码
    try:
        from multimod import lobby
        _my_player_id = 0
        vis = "public"
        pwd = ""
        try:
            cfg = _load_launcher_config()
            if cfg:
                vis = cfg.get("visibility", "public")
                pwd = cfg.get("password", "")
        except Exception:
            pass
        lobby.reset_room_state()  # v9.19: 清理上次残留状态
        lobby.add_host_self(visibility=vis, password=pwd)
    except Exception as e:
        _log("lobby setup error: {}".format(e))
    # M3c: 设置时间同步角色 + 安装 GameClock hook（主机掌控时间）
    try:
        from multimod import clock_sync
        clock_sync.set_host_flag(True)
        clock_sync._install_clock_hook()
    except Exception as e:
        _log("clock_sync setup error: {}".format(e))
    _network_thread = threading.Thread(target=_server_thread, args=(port,), daemon=True)
    _network_thread.start()
    # fork: also open the room on the S4OM relay when configured (LAN keeps working)
    if _start_relay_host():
        from multimod import lobby as _lobby
        output("S4OM online room code: {}".format(_lobby.ROOM_CODE))
    # v9.19: 安装 core_services.on_tick hook（替代 alarm，S4MP 风格）

    try:
        from multimod import core_hooks; core_hooks.install_on_tick_hook()
    except Exception as e:
        _log("on_tick hook install error: {}".format(e))
    output('S4OM: host mode started (port {})'.format(port))
    # v7.0: 房主广播房间（局域网自动发现）
    try:
        _start_host_discovery()
    except Exception as e:
        _log("discovery start error: {}".format(e))


def already_joined(host, port, sock=None, is_host=None):
    """True if this game is a joiner whose connection to host:port is up. `sock`/`is_host` are for
    tests (default: the live connection)."""
    is_host = _is_host if is_host is None else is_host
    sock = _client_socket if sock is None else sock
    if is_host or sock is None or _relay_join is not None:
        return False
    try:
        peer = sock.getpeername()
    except Exception:
        return False
    try:
        want = socket.gethostbyname(str(host))
    except Exception:
        want = str(host)
    return peer[0] == want and int(peer[1]) == int(port)


def looks_like_room_code(host, alphabet="ABCDEFGHJKLMNPQRSTUVWXYZ23456789"):
    """Pure (tested). 12-14: a joiner typed the room code "vta5zu" into mp_join: getaddrinfo failed 5 times, then
    "S4OM stopped trying vta5zu". A room code (lobby._gen_room_code: 6 of these characters, no I/O/0/1) with a
    letter and a digit and no dot. Only used after the address lookup failed (room_code_after_lookup_miss)."""
    h = str(host or "").strip().upper()
    return (len(h) == 6 and all(c in alphabet for c in h) and any(c.isdigit() for c in h)
            and any(c.isalpha() for c in h))


def room_code_after_lookup_miss(err, host, reached):
    """Pure (tested). The room code to join through the relay when a direct join's name lookup failed and what was
    typed looks like a room code, else "". The address is always tried first, so a PC with a code-like name
    ("desk42") is joined directly whenever Windows can find it."""
    s = str(err)
    code = getattr(err, "winerror", None) or getattr(err, "errno", None)
    if reached or not (code in (11001, 11004) or "getaddrinfo" in s):
        return ""
    return str(host).strip().upper() if looks_like_room_code(host) else ""


def split_host_port(host, port=None, default=None):
    """Pure (tested): "192.168.1.158:7655" -> ("192.168.1.158", 7655). 12-08 FedUpWizardPC typed the host's
    IP with the port in the launcher's LAN box, the mod added its own and tried "192.168.1.158:7655:7655"
    (getaddrinfo failed, 20 reconnects). Also strips spaces, a scheme and a trailing slash; [IPv6]:port works."""
    # 12-14: a joiner typed "<25.15.3.230>" (the help text's mp_join <ip>, brackets and all): getaddrinfo failed,
    # 20 reconnects. Wrapping quotes / brackets and a trailing full stop or comma come off.
    h = str(host or "").strip().strip("<>\"'`()").strip().rstrip(".,;")
    for scheme in ("tcp://", "http://", "https://"):
        if h.lower().startswith(scheme):
            h = h[len(scheme):]
    h = h.strip().rstrip("/")
    typed = None
    if h.startswith("["):                       # [v6]:port
        end = h.find("]")
        if end > 0:
            rest = h[end + 1:]
            h = h[1:end]
            if rest.startswith(":") and rest[1:].isdigit():
                typed = int(rest[1:])
    elif h.count(":") == 1:                     # v4 or name with :port (a bare v6 has more colons)
        name, _, p = h.partition(":")
        if p.isdigit():
            h, typed = name, int(p)
    try:
        port = int(port) if port not in (None, "") else None
    except Exception:
        port = None
    use = port or typed or default
    return h, use


@sims4.commands.Command('mp_join', command_type=sims4.commands.CommandType.Live)
def mp_join(host=None, port=None, _connection=None):
    global _network_thread, _is_host
    _log("mp_join called: {}:{}".format(host, port))
    output = sims4.commands.CheatOutput(_connection)
    if not host:
        output('Usage: mp_join 192.168.1.20  (the host PC\'s address, no brackets; a port after it is optional)')
        return
    host, port = split_host_port(host, port, DEFAULT_PORT)
    lan = port_typed_as_host(host, get_discovered_rooms())
    if lan is not None:
        if lan:
            msg = ("S4OM: {} is the port, not the host's address - joining the game found on your home "
                   "network at {}.".format(host, lan))
            _log(msg)
            output(msg)
            _notify(msg)
            host = lan
        else:
            msg = ("S4OM: {} is the port number, not the host's address. Type the host's address instead "
                   "(at home it starts with 192.168 - the host's S4OM shows it). Looking for games on your "
                   "network now.".format(host))
            _log("mp_join: {} is a port number, not an address; not connecting".format(host))
            output(msg)
            _notify(msg)
            try:
                start_client_discovery()
                _tell_lan_rooms_later(host)
            except Exception as e:
                _log("discovery start error: {}".format(e))
            return
    _unreached_fails.pop(host, None)
    fix = ip_typo_fix(host)
    if fix:
        msg = ("S4OM: {} is not a home-network address - did you mean {}? (home addresses start with 192.168) "
               "Trying {} anyway.".format(host, fix, host))
        _log("mp_join: {} looks like a typo of {}".format(host, fix))
        output(msg)
        _notify(msg)
    # fork 2026-11-27: typed again while already in that game (a player's log: 19 times in one
    # evening) it opened a second connection - new key, the host dropped the old one as a
    # duplicate and the joiner went through a full reconnect each time. Stay connected instead.
    if already_joined(host, port):
        _log("mp_join: already connected to {}:{} - nothing to do".format(host, port))
        output("Already connected to {}. If things look out of sync type mp_repair, "
               "or ask the host to press Re-sync in the launcher.".format(host))
        return
    _ensure_alarm()  # 提前注册（理由同上）
    if _stop_hosting("mp_join"):
        output('Your own room is closed - joining {} now'.format(host))
    _is_host = False
    # M3c: 设置时间同步角色 + 安装 GameClock hook（客机不能自己改时间）
    try:
        from multimod import clock_sync
        clock_sync.set_host_flag(False)
        clock_sync._install_clock_hook()
    except Exception as e:
        _log("clock_sync setup error: {}".format(e))
    global _want_session
    _want_session = True
    try:
        from multimod import lobby
        lobby.cancel_reconnect()
    except Exception as e:
        _log("cancel reconnect failed: {}".format(e))

    def _connect_when_free():
        # a reconnect attempt may still be dialling (up to ~20 s) - wait for it, then join
        end = time.time() + 30
        while _client_connecting and time.time() < end:
            time.sleep(0.5)
        _client_thread(host, port)
    _network_thread = threading.Thread(target=_connect_when_free, daemon=True)
    _network_thread.start()
    # v9.19: 安装 core_services.on_tick hook

    try:
        from multimod import core_hooks; core_hooks.install_on_tick_hook()
    except Exception as e:
        _log("on_tick hook install error: {}".format(e))
    output('Connecting to {}:{}'.format(host, port))
    # v7.0: 加入者监听局域网房间（自动发现）
    try:
        start_client_discovery()
    except Exception as e:
        _log("discovery start error: {}".format(e))


def _join_code_when_free(code):
    """12-14: after a failed direct dial: wait for that dial to let go (_client_connecting), then join the room."""
    end = time.time() + 10
    while _client_connecting and time.time() < end:
        time.sleep(0.2)
    ok, desc = _join_via_relay(code)
    _log("room code {}: {}".format(code, desc))
    if not ok:
        _notify("S4OM: couldn't join room {} ({}). Type the host's address instead.".format(code, desc))


def _join_via_relay(code):
    """Point the client at the relay for this room code and start connecting."""
    global _network_thread, _is_host, _relay_join, _want_session
    rc = _relay_cfg()
    if rc is None:
        return False, "no relay configured"
    code = str(code).strip().upper()
    _relay_join = (rc[0], rc[1], rc[2], code)
    _stop_hosting("joining a room")
    _is_host = False
    _want_session = True    # 12-06: mp_join_code never set it -> the watchdog never reconnected after a drop
    try:
        from multimod import clock_sync
        clock_sync.set_host_flag(False)
        clock_sync._install_clock_hook()
    except Exception as e:
        _log("clock_sync setup error: {}".format(e))
    _ensure_alarm()
    _network_thread = threading.Thread(target=_client_thread, args=(code, 0), daemon=True)
    _network_thread.start()
    try:
        from multimod import core_hooks; core_hooks.install_on_tick_hook()
    except Exception as e:
        _log("on_tick hook install error: {}".format(e))
    return True, "joining room {} via relay".format(code)


@sims4.commands.Command('mp_join_code', command_type=sims4.commands.CommandType.Live)
def mp_join_code(code=None, _connection=None):
    """fork: join an online S4OM room by its code (no IP, no port forwarding)."""
    output = sims4.commands.CheatOutput(_connection)
    if not code:
        output("Usage: mp_join_code <ROOM CODE>")
        return
    if _network_thread and _network_thread.is_alive():
        output("MP is already running")
        return
    ok, desc = _join_via_relay(code)
    output(desc if ok else "S4OM: " + desc)


@sims4.commands.Command('mp_say', command_type=sims4.commands.CommandType.Live)
def mp_say(text=None, _connection=None):
    _log("mp_say called: {}".format(text))
    output = sims4.commands.CheatOutput(_connection)
    if not text:
        output('Usage: mp_say <message>')
        return
    # v9.1: 修复房主发不了消息的 bug——host 用 _broadcast，client 用 _send_json
    if _is_host:
        _broadcast({"type": "chat", "from": _member_name(0), "text": text})
    elif _client_socket is None:
        output('Not connected! Host or join first (mp_host / mp_join)')
        return
    else:
        _send_json(_client_socket, {"type": "chat", "from": "me", "text": text})
    # v9.0: 本机消息也写入 lobby state（启动器聊天页显示）
    try:
        from multimod import lobby
        lobby.add_chat('Me', text)
    except Exception:
        pass
    output('Sent: {}'.format(text))


@sims4.commands.Command('mp_emoji', command_type=sims4.commands.CommandType.Live)
def mp_emoji(emoji=None, _connection=None):
    """快捷表情（v8.4，研究: Signal 常用 emoji 固定条）
    用法: mp_emoji 1~8 或 mp_emoji 😊
    1=😊 2=😂 3=❤️ 4=👍 5=🎉 6=😭 7=🤔 8=👏
    """
    output = sims4.commands.CheatOutput(_connection)
    EMOJIS = {"1": "😊", "2": "😂", "3": "❤️", "4": "👍",
              "5": "🎉", "6": "😭", "7": "🤔", "8": "👏"}
    if not emoji:
        output('Quick emotes: ' + " ".join("{}={}".format(k, v) for k, v in EMOJIS.items()))
        return
    text = EMOJIS.get(str(emoji).strip(), str(emoji).strip())
    # v9.1: 修复房主发不了表情的 bug（同 mp_say）
    if _is_host:
        _broadcast({"type": "chat", "from": "me", "text": text})
    elif _client_socket is None:
        output('Not connected! Host or join first (mp_host / mp_join)')
        return
    else:
        _send_json(_client_socket, {"type": "chat", "from": "me", "text": text})
    output('Sent: {}'.format(text))


@sims4.commands.Command('mp_poll', command_type=sims4.commands.CommandType.Live)
def mp_poll(_connection=None):
    _log("mp_poll called")
    _process_incoming()
    # v9.0: 读取启动器指令文件（聊天发送）——双向通信（研究: 状态文件模式）
    try:
        import os as _os
        cmd_path = _userdir.sims_path("Mods", "Sims4Multiplayer", "chat_cmd.txt")
        if _os.path.exists(cmd_path):
            with open(cmd_path, "r", encoding="utf-8") as _f:
                lines = [_l.strip() for _l in _f.readlines() if _l.strip()]
            if lines:
                for _line in lines[-5:]:  # 最多发 5 条
                    if _client_socket is not None:
                        _send_json(_client_socket, {"type": "chat", "from": "me", "text": _line})
                        _log("launcher chat: {}".format(_line))
                # 清空（已消费）
                open(cmd_path, "w", encoding="utf-8").close()
    except Exception as e:
        _log("chat cmd error: {}".format(e))
    output = sims4.commands.CheatOutput(_connection)
    output("poll done")


@sims4.commands.Command('mp_status', command_type=sims4.commands.CommandType.Live)
def mp_status(_connection=None):
    _log("mp_status called")
    output = sims4.commands.CheatOutput(_connection)
    output("is_host={} connected={}".format(_is_host, _client_socket is not None))
    output("peer={} thread_alive={}".format(_peer_address,
                                            _network_thread.is_alive() if _network_thread else False))


# ============ 启动器配置自动连接 (M3a, 2026-08-04) ============
LAUNCHER_CONFIG_PATH = _userdir.sims_path("Mods", "mp_launcher_config.json")


def _load_launcher_config():
    """读取启动器写入的连接配置（无则返回 None）"""
    try:
        if not os.path.exists(LAUNCHER_CONFIG_PATH):
            return None
        with open(LAUNCHER_CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg
    except Exception as e:
        _log("load launcher config error: {}".format(e))
        return None


def _ensure_alarm_retry():
    """后台线程：持续重试注册 alarm，直到成功（解决主菜单 auto-apply 失败）

    用户进地段后 TimeService 就绪 → 重试成功 → 消息处理循环自动启动
    """
    import threading

    def _retry():
        for _ in range(120):  # 最多 10 分钟
            try:
                _ensure_alarm()
                if _process_alarm_handle is not None:
                    _log("alarm retry: registered successfully")
                    return
            except Exception as e:
                _log("alarm retry error: {}".format(e))
            time.sleep(5)

    threading.Thread(target=_retry, daemon=True).start()


def _apply_launcher_config():
    """执行启动器配置：自动连接 + 自动位置同步

    返回: (bool ok, str desc)
    """
    # fork: _is_host/_my_player_id were missing here, so launcher-started hosts never
    # actually became host (assignments below only set locals).
    global _network_thread, _host_port, _is_host, _my_player_id, _want_session  # ⚠️ 必须声明！否则赋值被当局部变量 → referenced before assignment
    cfg = _load_launcher_config()
    if not cfg:
        return False, 'No launcher settings found (mp_launcher_config.json)'
    mode = cfg.get("mode")
    port = int(cfg.get("port", DEFAULT_PORT))
    if mode == "host":
        _host_port = port  # v9.23: 看门狗重启监听用
    if mode == "host":
        if _network_thread and _network_thread.is_alive():
            return False, 'S4OM is already running'
        _stop_joining("auto host")
        _is_host = True
        _my_player_id = 0
        # 房主建房间（v6.1 修复: auto-apply 也要建房间，否则房间列表为空）
        try:
            from multimod import lobby
            lobby.reset_room_state()
            lobby.add_host_self(visibility=cfg.get("visibility", "public"),
                                password=cfg.get("password", ""))
        except Exception as e:
            _log("lobby setup error: {}".format(e))
        # M3c: 时间同步角色 + hook（host 掌控时间）
        try:
            from multimod import clock_sync
            clock_sync.set_host_flag(True)
            clock_sync._install_clock_hook()
        except Exception as e:
            _log("clock_sync setup error: {}".format(e))
        _ensure_alarm()
        _network_thread = threading.Thread(target=_server_thread, args=(port,), daemon=True)
        _network_thread.start()
        # v9.19: 安装 core_services.on_tick hook（替代 alarm，S4MP 风格）

        try:
            from multimod import core_hooks; core_hooks.install_on_tick_hook()
        except Exception as e:
            _log("on_tick hook install error: {}".format(e))
        _log("auto host started on :{}".format(port))
        if _start_relay_host():
            _log("auto host: relay room opened")
        # ⚠️ v5.5 修复：主菜单阶段 alarm 可能注册失败 → 后台重试，
        # 用户进地段后自动补注册（无需手动 mp_host）
        _ensure_alarm_retry()
    elif mode == "join" and cfg.get("room_code") and _relay_cfg() is not None:
        # fork: online join by room code through the relay
        if _network_thread and _network_thread.is_alive():
            return False, 'S4OM is already running'
        ok, desc = _join_via_relay(cfg["room_code"])
        if not ok:
            return False, desc
        _want_session = True
        _log("auto join " + desc)
        _ensure_alarm_retry()
    elif mode == "join":
        host = cfg.get("host", "")
        if not host:
            return False, "Join mode needs the host's IP"
        host, port = split_host_port(host, None, port)
        if _network_thread and _network_thread.is_alive():
            return False, 'S4OM is already running'
        _is_host = False
        # M3c: 时间同步角色 + hook（client 不能改时间）
        try:
            from multimod import clock_sync
            clock_sync.set_host_flag(False)
            clock_sync._install_clock_hook()
        except Exception as e:
            _log("clock_sync setup error: {}".format(e))
        _ensure_alarm()
        _network_thread = threading.Thread(target=_client_thread, args=(host, port), daemon=True)
        _network_thread.start()
        # v9.19: 安装 core_services.on_tick hook

        try:
            from multimod import core_hooks; core_hooks.install_on_tick_hook()
        except Exception as e:
            _log("on_tick hook install error: {}".format(e))
        _want_session = True
        _log("auto join {}:{}".format(host, port))
        _ensure_alarm_retry()
    else:
        return False, 'Unknown mode: {}'.format(mode)

    # 自动开始位置同步（连接建立后再触发，最多等 150s）
    # ⚠️ v5.4.3 修复：不能固定 sleep(3) —— 主菜单 auto-apply 时连接未建立，
    # mp_sync 提前调用会失败（"未连接"），之后连接成功但广播永不启动。
    # 正确做法：循环等 _client_socket 非空 + _network_thread 存活，再调 mp_sync
    # v9.22: 60s→150s——重连退避最长可达 60s，60s 等待会在深度退避时
    # 提前放弃（日志 "auto sync skipped: 60s 内未建立连接" 即此情况）
    if cfg.get("auto_sync", True):
        def _delayed_sync():
            # fork: the host never has a _client_socket, so this used to always time out for
            # hosts and their positions were never broadcast. Hosts wait until they're in a lot
            # (loading a save can take minutes); joiners still wait for their connection.
            for _ in range(1800):
                if _is_host:
                    if _last_lot_status:
                        break
                elif _client_socket is not None and _network_thread is not None and _network_thread.is_alive():
                    break
                time.sleep(1.0)
            else:
                _log("auto sync skipped: not connected / not in a lot after 30 min")
                return
            try:
                from multimod import sync
                sync.ensure_running()       # never the mp_sync toggle: _ensure_sync may have started it
                _log("auto sync started")
            except Exception as e:
                _log("auto sync error: {}".format(e))
        threading.Thread(target=_delayed_sync, daemon=True).start()

    return True, 'Connected automatically from launcher settings ({})'.format(mode)


@sims4.commands.Command('mp_apply', command_type=sims4.commands.CommandType.Live)
def mp_apply(_connection=None):
    """读取启动器配置并连接（启动器一键启动时自动调用；游戏已开时手动输入）"""
    _log("mp_apply called")
    output = sims4.commands.CheatOutput(_connection)
    ok, desc = _apply_launcher_config()
    output(desc)
    _log("mp_apply: {}".format(desc))


try:
    @sims4.commands.Command('mp_notify_test', command_type=sims4.commands.CommandType.Live)
    def mp_notify_test(_connection=None):
        """Testing: five pop-ups at once - they should come one at a time, repeats dropped."""
        for i in range(5):
            _notify("S4OM test pop-up {}".format(i + 1))
        _notify("S4OM test pop-up 5")
except Exception:
    pass
