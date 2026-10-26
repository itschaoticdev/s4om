# -*- coding: utf-8 -*-
"""Sims4Multiplayer v8.2 - 金钱同步（家庭资金）

研究: sims.modify_funds cheat + household.funds API
功能: 房主家庭资金变化 → 广播 → 客机应用（同一存档同家庭，资金应一致）
命令:
  mp_moneysync      开始/停止金钱同步
  mp_money <金额>   广播资金变更（房主用）
"""
import time

import sims4.commands

try:
    from multimod import network
except Exception:
    network = None

SYNC_INTERVAL = 5.0  # 资金检查间隔（秒）
_last_funds = None
_running = False
_err = None


def _get_funds():
    """获取当前家庭资金（sim_info.household.funds 或 house_hold 资金）"""
    try:
        import services  # v9.21.1: 真实游戏无 sims4.services，顶层 services 才是游戏模块
        # fork 2026-10-26: was the funds of whichever household came first (often a neighbour's)
        # and int(FamilyFunds) - nothing was ever sent. The played household's money:
        hh = services.active_household()
        return int(hh.funds.money) if hh is not None else None
    except Exception:
        return None


def _broadcast_funds():
    """广播当前资金（变化时）"""
    global _last_funds
    try:
        funds = _get_funds()
        if funds is None:
            return
        if _last_funds is not None and abs(funds - _last_funds) < 1:
            return  # 无变化不广播
        _last_funds = funds
        payload = {"type": "money_sync", "funds": funds, "ts": time.time()}
        if network is None:
            return
        if network._is_host:
            network._broadcast(payload)
        else:
            network._send_json(network._client_socket, payload)
        network._log("money sync: sent {}".format(funds))
    except Exception as e:
        global _err
        if network is not None and str(e) != _err:
            _err = str(e)
            network._log("money sync send error: {!r}".format(e))


_REASON = 0          # telemetry reason code - any int; the game only reports it


def money_delta(have, want, tol=1):
    """Pure (tested): how much to add (+) or take (-) so we show the same funds."""
    d = int(want) - int(have)
    return d if abs(d) >= tol else 0


def process_message(data):
    """处理金钱同步消息（客机应用资金）"""
    try:
        if data.get("type") != "money_sync":
            return
        funds = data.get("funds")
        if funds is None:
            return
        import services  # v9.21.1: 真实游戏无 sims4.services，顶层 services 才是游戏模块
        # fork: was the household of whichever sim_info came first (often an NPC family)
        household = services.active_household()
        if household is None:
            return
        funds_obj = getattr(household, "funds", None)
        if funds_obj is not None:
            delta = money_delta(int(funds_obj.money), int(funds))
            if delta:
                global _last_funds
                _last_funds = int(funds)        # don't send the same change back
                if delta > 0:
                    funds_obj.add(delta, _REASON)
                else:
                    funds_obj.try_remove(-delta, _REASON, require_full_amount=False)
                network._log("money sync: {:+d} -> {}".format(delta, funds))
    except Exception as e:
        if network:
            network._log("money sync error: {}".format(e))


def _money_loop():
    """资金检查循环"""
    global _running
    while _running:
        try:
            _broadcast_funds()
        except Exception:
            pass
        time.sleep(SYNC_INTERVAL)


@sims4.commands.Command('mp_moneysync', command_type=sims4.commands.CommandType.Live)
def mp_moneysync(_connection=None):
    """开始/停止金钱同步"""
    global _running, _last_funds
    if _running:
        _running = False
        if network:
            network._notify('Money sync stopped')
        return
    _running = True
    _last_funds = None
    import threading
    threading.Thread(target=_money_loop, daemon=True).start()
    if network:
        network._notify('Money sync started (checks every {}s)'.format(SYNC_INTERVAL))
        network._log("money sync started")


@sims4.commands.Command('mp_money', command_type=sims4.commands.CommandType.Live)
def mp_money(funds=None, _connection=None):
    """手动广播资金变更（房主用）"""
    global _last_funds
    try:
        _last_funds = None  # 强制广播
        _broadcast_funds()
        if network:
            network._notify('Sent current household funds')
    except Exception as e:
        if network:
            network._log("mp_money error: {}".format(e))


def start():
    """fork: started with position sync - money cheats/purchases on a joiner's PC used to
    never reach the host, and desync repair then put the old amount back."""
    global _running, _last_funds
    if _running:
        return
    _running = True
    _last_funds = None
    import threading
    threading.Thread(target=_money_loop, daemon=True).start()


# ============ v9.17: 登录快照支持 ============
def collect_snapshot():
    """返回当前家庭资金（快照用，None=获取失败）"""
    try:
        import services  # v9.21.1: 真实游戏无 sims4.services，顶层 services 才是游戏模块
        hh = services.active_household()
        if hh is None:
            return None
        return int(hh.funds.money)
    except Exception:
        return None
