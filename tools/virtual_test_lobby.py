# -*- coding: utf-8 -*-
"""M3d 虚拟测试：房间系统（lobby）协议验证

验证点:
1. 房主创建房间 → 成员列表含自己
2. 客户端 hello → 加入成员列表
3. 客户端 ready → 状态更新 + all_clients_ready
4. 房主 syncsave 需全部已准备
5. ack 收集 → save_sync_done → start_granted
6. 进图门槛：未全进图 → start 被拒
"""
import sys
import os
import json

# ---- Mock 游戏环境 ----
class _Commands:
    CommandType = type("CT", (), {"Live": 1, "Cheat": 2})
    def Command(self, name, command_type=None):
        def deco(fn):
            return fn
        return deco
    def CheatOutput(self, conn):
        return lambda msg: print("  [cheat] " + str(msg))

class _Sims4:
    commands = _Commands()

sys.modules["sims4"] = _Sims4()
sys.modules["sims4.commands"] = _Sims4.commands
sys.modules["services"] = type("services", (), {})
sys.modules["autonomy"] = type("autonomy", (), {})
sys.modules["autonomy.settings"] = type("settings", (), {})

# ---- 导入被测模块 ----
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from multimod import network

# network 打桩
network._log = lambda msg: print("  [log] " + str(msg))
network._notify = lambda msg: print("  [notify] " + str(msg))
network._is_host = True
network._my_player_id = 0
network._client_socket = object()  # 非 None（模拟已连接）
network._clients = {}
network._broadcast = lambda payload, exclude=None: print("  [broadcast] " + json.dumps(payload, ensure_ascii=False)[:120])
network._send_json = lambda sock, payload: print("  [send] " + json.dumps(payload, ensure_ascii=False)[:120])
network._network_thread = None

from multimod import lobby
lobby._pick_latest_save = lambda: None   # this test covers the ack path; the box has a real Saves folder

pass_count = 0
fail_count = 0

def check(name, cond):
    global pass_count, fail_count
    if cond:
        pass_count += 1
        print("  ✅ " + name)
    else:
        fail_count += 1
        print("  ❌ " + name)

# ---- 测试 1: 房主创建房间 ----
print("\n[测试1] 房主创建房间")
lobby.add_host_self()
check("成员列表含房主", 0 in lobby._members)
check("房主 is_host=True", lobby._members[0]["is_host"])

# ---- 测试 2: 客户端 hello 加入 ----
print("\n[测试2] 客户端加入")
network._clients[1] = (object(), ("192.168.0.162", 12345))
lobby.process_message({"type": "hello", "name": "测试机", "proto_version": network.PROTO_VERSION}, sender_pid=1)
check("成员列表含客户端", 1 in lobby._members)
check("客户端名正确", lobby._members[1]["name"] == "测试机")
check("客户端 is_host=False", lobby._members[1]["is_host"] == False)

# ---- 测试 3: 准备状态 ----
print("\n[测试3] 准备状态")
check("未准备时 all_clients_ready=False", lobby.all_clients_ready() == False)
lobby.on_ready(1, True)
check("准备后 all_clients_ready=True", lobby.all_clients_ready() == True)
lobby.on_ready(1, False)
check("取消后 all_clients_ready=False", lobby.all_clients_ready() == False)

# ---- 测试 4: 同步存档需全部准备 ----
print("\n[测试4] 同步存档门槛")
ok = lobby.host_start_save_sync()
check("未准备时 syncsave 被拒", ok == False)
lobby.on_ready(1, True)
ok = lobby.host_start_save_sync()
check("全准备后 syncsave 成功", ok == True)
check("phase=waiting_ack", lobby._save_sync_phase == "waiting_ack")

# ---- 测试 5: ack 收集 → done ----
print("\n[测试5] 存档同步完成")
check("未确认前 start_granted=False", lobby._start_granted == False)
lobby.on_save_sync_ack(1)
check("全部确认后 phase=done", lobby._save_sync_phase == "done")
check("全部确认后 start_granted=True", lobby._start_granted == True)

# ---- 测试 6: 进图门槛 ----
print("\n[测试6] 开始游戏门槛")
ok = lobby.host_start_game()
check("成员未进图 → start 被拒", ok == False)
lobby.on_in_lot(1, True)
ok = lobby.host_start_game()
check("成员已进图 → start 成功", ok == True)

# ---- 测试 7: 房主进图检查（门槛通知）----
print("\n[测试7] 房主进图门槛")
lobby.on_in_lot(1, False)  # 成员退出
# 模拟房主进图 → 应通知等待
print("  (房主进图，成员未进 → 应输出等待通知)")
lobby.report_my_in_lot(True)
check("成员未进图 → all_clients_in_lot=False", lobby.all_clients_in_lot() == False)

# ---- 12-12: kick hygiene ----
print("\n[test 8] kick closes the connection, blocks the name 60 s, kicked client stops reconnecting")
class FakeSock:
    def __init__(self):
        self.closed = False
    def shutdown(self, how):
        pass
    def close(self):
        self.closed = True
sent = []
network._send_json = lambda sock, payload: sent.append((sock, payload))
lobby.KICK_CLOSE_DELAY = 0
s2 = FakeSock()
network._clients[2] = (s2, ("10.0.0.9", 5555))
lobby.process_message({"type": "hello", "name": " Bob ", "proto_version": network.PROTO_VERSION}, sender_pid=2)
check("Bob joined", 2 in lobby._members)
ok = lobby.kick_member(2)
check("kick ok", ok is True and 2 not in lobby._members)
check("kicked frame sent to Bob", any(p.get("type") == "kicked" and so is s2 for so, p in sent))
check("Bob's connection closed", s2.closed)
del network._clients[2]
s3 = FakeSock()
network._clients[3] = (s3, ("10.0.0.9", 5556))
sent[:] = []
lobby.process_message({"type": "hello", "name": "bob", "proto_version": network.PROTO_VERSION}, sender_pid=3)
check("Bob back within 60 s -> not in room", 3 not in lobby._members)
check("Bob told when he can retry", any(p.get("type") == "join_rejected" and "try again in" in p.get("reason", "") for _s, p in sent))
check("that connection closed too", s3.closed)
import time as _t
check("block runs out after 60 s", lobby.kick_block_left(lobby._kick_blocks, "BOB", _t.time() + 61) == 0)
check("name key matches on_hello cleaning", lobby.name_key("  Bob\x07 ") == "bob")
check("someone else can still join", lobby.kick_block_left({"bob": _t.time() + 60}, "Ann", _t.time()) == 0)
check("block left counts up to the whole second", lobby.kick_block_left({"bob": 100.2}, "Bob", 40.0) == 61)
# room full: the rejection goes to the joiner (was network._client_socket = None on a real host)
old_max = lobby.MAX_PLAYERS
lobby.MAX_PLAYERS = len(lobby._members)
s4 = FakeSock()
network._clients[4] = (s4, ("10.0.0.10", 1))
sent[:] = []
lobby.process_message({"type": "hello", "name": "Cat", "proto_version": network.PROTO_VERSION}, sender_pid=4)
check("room full -> Cat not added", 4 not in lobby._members)
check("room full told to Cat's own connection", any(so is s4 and p.get("type") == "join_rejected" for so, p in sent))
check("room full connection closed", s4.closed)
lobby.MAX_PLAYERS = old_max
# the kicked client's side
network._is_host = False
network._want_session = True
lobby.process_message({"type": "kicked", "reason": "x"}, sender_pid=0)
check("kicked client stops reconnecting", network._want_session is False)
network._want_session = True
lobby.process_message({"type": "join_rejected", "reason": "x"}, sender_pid=0)
check("refused client stops reconnecting", network._want_session is False)
network._is_host = True

print("\n" + "=" * 40)
print("结果: {} 通过, {} 失败".format(pass_count, fail_count))
sys.exit(1 if fail_count else 0)
