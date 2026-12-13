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
# 12-13 (Ruslan/Inna): a joiner coming from the main menu got the host's funds before its game could apply
# them (no client yet) - dropped. Once its lot loaded it sent ITS OWN funds, still the save file's, and the
# host took them: +3838 out of nothing. Now the host's funds wait here until they can be applied, and a
# joiner sends nothing until it has the host's funds.
_pending = None
_await_host = False
_pending_logged = None


def reset(is_host):
    """A session (re)started: send the next change again; a joiner waits for the host's funds first."""
    global _last_funds, _pending, _await_host, _pending_logged
    _last_funds = None
    _pending = None
    _pending_logged = None
    _await_host = not is_host


def may_send(is_host, pending, await_host):
    """Pure (tested): may this PC send its funds now? The host always; a joiner only after the host's
    funds reached it (nothing held back, no wait)."""
    return bool(is_host) or (pending is None and not await_host)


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
    global _last_funds, _pending, _await_host
    try:
        if network is not None and not network._is_host and _pending is not None:
            if not _apply(_pending):
                return
            network._log("money sync: applied the host's funds {} now that the household is loaded".format(_pending))
            _pending = None
            _await_host = False
        if network is not None and not may_send(network._is_host, _pending, _await_host):
            return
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


def _household_funds():
    """The played household's funds object, or None while the game has no household (main menu, loading)."""
    try:
        import services  # v9.21.1: 真实游戏无 sims4.services，顶层 services 才是游戏模块
        # fork: was the household of whichever sim_info came first (often an NPC family)
        household = services.active_household()
    except AttributeError:
        return None                             # no client yet (main menu): services.client_manager() is None
    if household is None:
        return None
    return getattr(household, "funds", None)


def _apply(funds):
    """Show these funds here. False = the game can't take them yet (kept for later by the caller)."""
    global _last_funds
    funds_obj = _household_funds()
    if funds_obj is None:
        return False
    delta = money_delta(int(funds_obj.money), int(funds))
    _last_funds = int(funds)                    # don't send the same value back
    if delta:
        if delta > 0:
            funds_obj.add(delta, _REASON)
        else:
            funds_obj.try_remove(-delta, _REASON, require_full_amount=False)
        network._log("money sync: {:+d} -> {}".format(delta, funds))
    return True


def process_message(data):
    """处理金钱同步消息（客机应用资金）"""
    global _pending, _await_host, _pending_logged
    try:
        if data.get("type") != "money_sync":
            return
        funds = data.get("funds")
        if funds is None:
            return
        if _apply(funds):
            _pending = None
            _await_host = False
        else:
            _pending = int(funds)
            if _pending_logged is None and network:
                _pending_logged = _pending
                network._log("money sync: funds {} kept until this game's household is loaded".format(_pending))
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
