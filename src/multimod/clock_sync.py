# -*- coding: utf-8 -*-
"""Sims4Multiplayer M3c - 时间同步（主机掌控，对齐 S4MP clock_manager）

功能目标（对齐 S4MP clock 逻辑）:
- 主机掌控时间：客机不能自己暂停/开始（对齐 "You must wait for the other players before starting time!"）
- 主机的速度变化 → 广播给客机 → 客机应用相同速度
- 效果：两端游戏时间永远一致，只有主机能控制开始/暂停/倍速

S4MP 反编译确认（2026-08-04）:
- ClockSpeedMode: PAUSED=0, NORMAL=1, SPEED2=2, SPEED3=3
- GameClock.set_clock_speed 被 Override：未 ready 时拦截 + 弹通知
- clock.request_pause/unrequest_pause 命令客机端被吞
- 主机 TravelFinished 后 set_clock_speed(NORMAL) 恢复

我们的简化实现（无旅行）:
- 双端 hook GameClock.set_clock_speed
- 主机：调用原函数 + 广播 {type: "clock", speed: N}
- 客机：非来自主机的速度修改 → 拦截 + 通知；来自主机的 → 应用
- 命令 mp_clock: 查看/开关时间同步
"""

import time

import sims4.commands

from multimod import network

# ============ 全局状态 ============
_clock_sync_enabled = True   # mp_clock 开关
_is_host = False             # 当前角色（由 mp_host/mp_join 设置）
_applying_remote = False     # 正在应用主机广播的速度（避免拦截自己）

# ============ GameClock.set_clock_speed Hook ============
_orig_set_clock_speed = None


def _install_clock_hook():
    """替换 GameClock.set_clock_speed（双端安装）"""
    global _orig_set_clock_speed
    if _orig_set_clock_speed is not None:
        return  # 已安装
    try:
        from clock import GameClock, ClockSpeedMode  # noqa: F401
        _orig_set_clock_speed = GameClock.set_clock_speed

        # fork: pass the game's own arguments straight through. The old fixed signature
        # (speed, source, reason, immediate) didn't match the real GameClock.set_clock_speed,
        # so the game's own calls (e.g. pressing play) raised before reaching this body and the
        # game stayed paused - Sims wouldn't walk even for a host alone in the room.
        def _patched_set_clock_speed(self, speed, *args, **kwargs):
            try:
                if _clock_sync_enabled:
                    if _is_host:
                        # fork: keep the game paused while waiting for everyone to load in
                        try:
                            from multimod import start_hold
                            if start_hold.block_unpause(speed):
                                return False
                        except Exception as e:
                            network._log("start hold clock error: {}".format(e))
                        # 主机：正常执行 + 广播给客机
                        result = _orig_set_clock_speed(self, speed, *args, **kwargs)
                        if is_ui_modal(args, kwargs):
                            return result      # the host's own screen paused - not everyone's
                        try:
                            network._log("clock: host speed -> {} (result {})".format(int(speed), result))
                        except Exception:
                            pass
                        try:
                            network._send_clock_broadcast(speed)
                        except Exception as e:
                            network._log("clock broadcast error: {}".format(e))
                        return result
                    if is_ui_modal(args, kwargs):
                        return _orig_set_clock_speed(self, speed, *args, **kwargs)    # our own pop-up pause
                    if _applying_remote:
                        # 来自主机的广播 → 放行
                        return _orig_set_clock_speed(self, speed, *args, **kwargs)
                    # 客机自己点暂停/播放 → 拦截 + 通知
                    pressed = player_pressed(args, kwargs)
                    network._log("clock intercept: {} tried to change speed={}".format(
                        "player" if pressed else "the game", speed))
                    if tell_now(pressed, time.time()):
                        network._notify("Time is controlled by the host")
                    return False
                # 未启用同步 → 原逻辑
                return _orig_set_clock_speed(self, speed, *args, **kwargs)
            except Exception as e:
                network._log("clock hook error: {}".format(e))
                return _orig_set_clock_speed(self, speed, *args, **kwargs)

        GameClock.set_clock_speed = _patched_set_clock_speed
        network._log("clock hook installed")
    except Exception as e:
        network._log("clock hook install failed: {}".format(e))


def set_host_flag(is_host):
    """由 network.mp_host/mp_join 调用，设置当前角色"""
    global _is_host
    _is_host = is_host
    network._log("clock role: {}".format("host" if is_host else "client"))


def _get_game_clock():
    """v9.21.1: 取 GameClock 服务。真实游戏 API 是 services.game_clock_service()
    （反编译 ui_dialog_service.pyc 同款调用；services/__init__.pyc 中只有此名）。
    get_game_clock_service 是虚拟测试 stub 的旧名，保留 fallback 兼容既有测试。
    """
    try:
        import services
        fn = getattr(services, "game_clock_service", None)
        if fn is None:
            fn = getattr(services, "get_game_clock_service", None)
        if fn is None:
            return None
        return fn()
    except Exception:
        return None


def apply_remote_clock(speed):
    """客机应用主机广播的速度（在 alarm 主线程调用）"""
    global _applying_remote
    try:
        from clock import ClockSpeedMode
        gcs = _get_game_clock()
        if gcs is None:
            network._log("clock apply FAIL: game_clock_service is None")
            return
        current = int(gcs.clock_speed)
        target = int(speed)
        if current == target:
            return  # 已一致
        network._log("clock apply: speed {} -> {}".format(current, target))
        _applying_remote = True
        try:
            mode = ClockSpeedMode(target)
            gcs.set_clock_speed(mode)
            network._log("clock applied OK: speed={}".format(target))
        except Exception as e:
            network._log("clock apply set_clock_speed FAIL: {}".format(e))
        finally:
            _applying_remote = False
    except Exception as e:
        network._log("apply remote clock error: {}".format(e))


def process_message(data):
    """处理 clock 类型消息（由 network._process_incoming 分发）"""
    if data.get("type") == "clock":
        speed = data.get("speed")
        if speed is not None:
            apply_remote_clock(speed)


@sims4.commands.Command('mp_clock', command_type=sims4.commands.CommandType.Live)
def mp_clock(action="status", _connection=None):
    """时间同步控制（M3c，主机掌控时间）

    mp_clock on     开启时间同步（默认开）
    mp_clock off    关闭时间同步
    mp_clock status 查看状态
    """
    global _clock_sync_enabled
    output = sims4.commands.CheatOutput(_connection)
    action = str(action).lower().strip()

    if action == "on":
        _clock_sync_enabled = True
        output('Time sync on (the host controls game speed)')
        network._log("mp_clock on")
        return
    if action == "off":
        _clock_sync_enabled = False
        output('Time sync off')
        network._log("mp_clock off")
        return

    # status
    gcs = _get_game_clock()
    speed = int(gcs.clock_speed) if gcs else -1
    output('Time sync: {} | role: {} | current speed: {}'.format(
        'on' if _clock_sync_enabled else 'off',
        'host' if _is_host else 'guest',
        speed))
    network._log("mp_clock status: enabled={} is_host={} speed={}".format(
        _clock_sync_enabled, _is_host, speed))


# ============ v9.17: 登录快照支持 ============
def get_current_speed():
    """返回当前游戏速度（快照用）。v9.21.1: 原实现 from sims4 import services
    ——真实游戏无 sims4.services 模块（python/core/sims4/ 下不存在 services），
    恒走 except 返回 None，导致 world_snapshot 从不带 clock_speed。改走 _get_game_clock()。
    """
    try:
        gcs = _get_game_clock()
        if gcs is None:
            return None
        return shareable_speed(gameplay_speed(gcs))
    except Exception:
        return None


UI_MODAL_SOURCE = 1     # clock.GameSpeedChangeSource.UI_MODAL


def gameplay_speed(gcs):
    """The speed without the pauses a player's own screen adds: a pop-up, the map, the ESC menu,
    the Steam/EA overlay and build mode push a UI_MODAL pause (clock.GameClockService.push_speed).
    clock_speed includes them, so a host reading a pop-up paused every joiner at the next state
    refresh. persistable_clock_speed is the game's own "speed without UI pauses" (what it saves).
    2026-12-11: S4MP 0.45/0.48 stopped these pauses reaching other players; same here."""
    try:
        sp = gcs.persistable_clock_speed
        if sp is not None:
            return sp
    except Exception:
        pass
    return gcs.clock_speed


TELL_EVERY = 30.0
_told_at = [0.0]


def player_pressed(args, kwargs):
    """Pure (tested). 12-12: a joiner got "Time is controlled by the host" 37 times in one session, most
    when they touched nothing - the game sets speeds itself (super speed ending, a pop-up closing, a lot
    loading). Speed buttons/keys come through clock.setspeed(_internal) with immediate=True."""
    imm = kwargs.get("immediate", args[2] if len(args) > 2 else False)
    return bool(imm)


def tell_now(pressed, now, told=None, every=TELL_EVERY):
    """Pure (tested): the notice for a player's own press, at most once every `every` seconds."""
    told = _told_at if told is None else told
    if not pressed or now - told[0] < every:
        return False
    told[0] = now
    return True


def is_ui_modal(args, kwargs):
    """set_clock_speed(speed, source, ...) called for a UI pause (not a player's play/pause)."""
    src = kwargs.get("source", args[0] if args else None)
    try:
        return src is not None and int(src) == UI_MODAL_SOURCE
    except (TypeError, ValueError):
        return False


def shareable_speed(speed):
    """fork: speeds 4 (interaction startup) and 5 (ultra speed while every Sim sleeps) are
    the game's own fast-forwards - each PC enters them by itself. Sending them made joiners
    with awake Sims try to run at ultra speed, and desync repair fought over it. Share 3."""
    try:
        return 3 if int(speed) > 3 else int(speed)
    except (TypeError, ValueError):
        return speed
