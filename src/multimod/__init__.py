# -*- coding: utf-8 -*-
"""Sims4Multiplayer M1 - 入口模块 (v4.3)

v4.3: 通知用 S4MP 同款 (sim_info + distributor 直发) + 自动消息处理 alarm
v4.2 实验: 验证多模块 + Live 类型命令是否都正常
- __init__.py 保留 mp_hello (已验证能触发)
- 引入 network.py (多模块, 所有命令 Live 类型)
- 如果 mp_hello 仍能触发 → 多模块没问题, 之前是 Cheat 类型的问题
"""

import sims4.commands
from multimod import userdir as _userdir   # real Sims 4 folder (ticket #4)
import os
import time

LOG_PATH = _userdir.sims_path("Mods", "mp_debug.log")


def _log(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[{}] {}\n".format(time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


def _archive_id(path=None):
    """Which build is running: name + short sha256 of the .ts4script this module was loaded from
    (publish.py numbers versions after the build, so the file hash is what maps a player's log
    to a release - compare with s4om.gg/download/SHA256SUMS.txt). Ticket #5 log had no version."""
    try:
        import hashlib
        p = path or __file__
        while p and not os.path.isfile(p):
            parent = os.path.dirname(p)
            if parent == p:
                return "source tree"
            p = parent
        if not p.lower().endswith(".ts4script"):
            return "source tree"
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return "{} sha256 {}".format(os.path.basename(p), h.hexdigest()[:12])
    except Exception as e:
        return "unknown ({})".format(e)


_BUILD = _archive_id()
try:
    # Before the first line of this session, so support sees all of it (live_log.py).
    from multimod import live_log as _live_log
    _live_log.start(_BUILD)
except Exception as _e:
    _log("live log not started: {}".format(_e))
try:
    from multimod import capture as _capture   # 12-15: records a session only when S4OM support asked
    _capture.start(_BUILD)
except Exception as _e:
    _log("capture not started: {}".format(_e))

_log("=== S4OM mod loaded (SimSync v9.21 base) ===")
_log("S4OM build: {}".format(_BUILD))
_log("S4OM folder: {}".format(_userdir.SIMS_DIR))
try:
    from multimod import update_check as _update_check   # no-launcher players: warn when out of date
    _update_check.start(_BUILD, _log)
except Exception as _e:
    _log("update check not started: {}".format(_e))

# 引入多模块
from multimod import network  # noqa: F401
try:
    from multimod import modlist as _modlist   # 12-16: mod lists compared between players (plugin API)
    _modlist.install()
except Exception as _e:
    _log("modlist not started: {}".format(_e))
from multimod import reload_service  # noqa: F401  # v9.19: 热重载 (S4MP 借鉴)
from multimod import event_system  # noqa: F401  # v9.19: EventHook + tick (S4MP 借鉴)
from multimod import core_hooks  # noqa: F401  # v9.19: on_tick hook (S4MP 借鉴)
from multimod import desync_repair  # noqa: F401  # fork: registers mp_repair
from multimod import party_games  # noqa: F401  # fork: registers mp_challenge
from multimod import resync  # noqa: F401  # fork: registers mp_resync
from multimod import lot_share  # noqa: F401  # fork: Library lot sharing, mp_lot_status
from multimod import menus  # noqa: F401  # fork: unpaused menus
from multimod import dialog_router  # noqa: F401  # fork: pop-ups go to the Sim's player
from multimod import online_setup  # noqa: F401  # fork: mp_online / mp_host_online / mp_join_online
from multimod import world_sync  # noqa: F401  # fork: calendar, holidays, action plans, businesses, events
from multimod import session_tweaks  # noqa: F401  # fork: no joiner autosave, keep own Sim after travel
from multimod import selfcheck  # noqa: F401  # fork: game API self-check + mp_diag
from multimod import mod_conflicts  # noqa: F401  # warn when another multiplayer mod is installed
from multimod import save_index  # noqa: F401  # fork: save names for the launcher picker
from multimod import native  # noqa: F401  # fork: native bridge probe (live build / auto-load prep), mp_native
from multimod import autoload  # noqa: F401  # fork: open the session save automatically at the main menu
from multimod import engine  # noqa: F401  # fork: native game calls (Place Lot from Library), mp_lot_apply
from multimod import world_flow  # noqa: F401  # fork: Manage Worlds / leaving the lot - pause + follow the host
from multimod import start_hold  # noqa: F401  # fork: stay paused until everyone from the lobby has loaded in, mp_start
from multimod import living_world  # noqa: F401  # fork: players' Sims move in on join, out on leave (kept in the world), mp_world_*
from multimod import activity_sync  # noqa: F401  # what each Sim is doing now - self-healing
from multimod import object_state_sync  # noqa: F401  # broken / dirty / repaired objects
from multimod import look_sync  # noqa: F401  # outfits / CAS edits mid-game
from multimod import npc_sync  # noqa: F401  # joiners show the host's visitors/walk-bys
from multimod import lot_live  # noqa: F401  # the host's builds placed live on everyone's lot, no reload
from multimod import build_ops  # noqa: F401  # 12-11: wall-by-wall building, each build op live (mp_ops)
from multimod import club_sync  # noqa: F401  # 12-11: clubs + gatherings (Get Together)
from multimod import cmd_mirror  # noqa: F401  # 12-11: dynasty / kingdom / small business panels run on every PC
from multimod import birth_sync  # noqa: F401  # 12-11: live births (no full re-sync)
from multimod import fire_sync  # noqa: F401  # 12-11: the same fire on every PC (host decides)
from multimod import obj_inv_sync  # noqa: F401  # 12-11: fridge / bookcase / toy box contents
from multimod import family_inv  # noqa: F401  # 12-11: family (household) inventory the same on every PC
from multimod import lot_deco_sync  # noqa: F401  # 12-22: holiday / everyday lot decorations on every PC
from multimod import cheat_guard  # noqa: F401  # 12-11: host setting for joiners' cheats (allow / ask / off)
from multimod import byos  # noqa: F401  # players bring a Sim from their Library into the host world, mp_byos_*


def _auto_apply_config():
    """游戏加载完成后自动读取启动器配置并连接（延迟等待游戏就绪）"""
    try:
        import threading

        def _do():
            time.sleep(30)  # 等游戏主菜单/家庭加载完成
            try:
                # 仅在配置存在且用户尚未手动连接时执行
                from multimod import network as net
                if net._network_thread and net._network_thread.is_alive():
                    _log("auto-apply skipped: already connected")
                    return
                cfg = net._load_launcher_config()
                if cfg is None:
                    _log("auto-apply skipped: no launcher config")
                    return
                _log("auto-apply: found config, connecting...")
                net._apply_launcher_config()
            except Exception as e:
                _log("auto-apply error: {}".format(e))

        threading.Thread(target=_do, daemon=True).start()
    except Exception as e:
        _log("auto-apply setup error: {}".format(e))


_auto_apply_config()  # 启动器一键启动时自动连接


@sims4.commands.Command("mp_hello", command_type=sims4.commands.CommandType.Live)
def mp_hello(*args, _connection=None):
    _log("mp_hello EXECUTED! args={} conn={}".format(args, _connection))
    output = sims4.commands.CheatOutput(_connection)
    output("Sims4Multiplayer v4.2: OK!")
    _notify('mp_hello v4.2 works!')


def _notify(text):
    try:
        import services
        client = services.client_manager().get_first_client()
        if client is None:
            _log("no client")
            return
        sim_info = client.active_sim_info
        if sim_info is None:
            _log("no active sim_info")
            return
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
        _log("notify sent")
    except Exception as e:
        _log("notify failed: {}".format(e))


_log("=== S4OM init complete ===")
