# -*- coding: utf-8 -*-
"""S4OM unpaused menus.

Opening a menu or dialog (Sim info, map, phone, options, pop-up questions...) pauses
The Sims 4 - fine alone, but in multiplayer that froze one player's game while everyone
else kept going, so their game fell behind. During an S4OM session those pause requests
are ignored. Build/Buy mode still pauses for the person building (the game needs it).

Source: clock.GameClock.push_speed - menus push ClockSpeedMode.PAUSED with source
GameSpeedChangeSource.UI_MODAL and reason 'Layout Manager Set Modal Visible' or
'Dialog Manager Set Dialog Visible' (server_commands/clock_commands.py); build mode uses
reason 'Build Buy'. Turn off with launcher config "unpaused_menus": false.
"""
from multimod import network

MENU_PAUSE_REASONS = ("Layout Manager Set Modal Visible", "Dialog Manager Set Dialog Visible")
BUILD_BUY_REASON = "Build Buy"

_installed = False
_orig_push_speed = None


def in_session():
    if network._is_host:
        return bool(network._clients)
    return network._client_socket is not None


def enabled():
    try:
        return (network._load_launcher_config() or {}).get("unpaused_menus", True) is not False
    except Exception:
        return True


def should_skip(speed, source, reason):
    """True when this pause request comes from a menu and we're playing together."""
    try:
        from clock import ClockSpeedMode, GameSpeedChangeSource
        paused, ui_modal = ClockSpeedMode.PAUSED, GameSpeedChangeSource.UI_MODAL
    except Exception:
        paused, ui_modal = 0, 1
    return (speed == paused and source == ui_modal and str(reason) in MENU_PAUSE_REASONS
            and in_session() and enabled())


def in_build_mode():
    """Is this player in Build/Buy mode right now (the game paused them for it)?"""
    try:
        import services
        from clock import GameSpeedChangeSource
        ctl = services.game_clock_service().speed_controllers[GameSpeedChangeSource.UI_MODAL]
        return any(getattr(r, "reason", "") == BUILD_BUY_REASON for r in ctl)
    except Exception:
        return False


def install():
    global _installed, _orig_push_speed
    if _installed:
        return True
    try:
        from clock import GameClock, SpeedRequest
    except Exception:
        return False
    if getattr(GameClock, "_s4om_menus_patched", False):        # module reloaded: already hooked
        _installed = True
        return True
    GameClock._s4om_menus_patched = True
    _orig_push_speed = GameClock.push_speed

    def _patched_push_speed(self, speed, *args, **kwargs):
        try:
            source = kwargs.get("source", args[0] if args else None)
            reason = kwargs.get("reason", args[2] if len(args) > 2 else "")
            if should_skip(speed, source, reason):
                # hand back a request that isn't queued: the caller can still pop/remove it
                return SpeedRequest(speed, reason=str(reason))
        except Exception as e:
            network._log("menus hook error (game pauses normally): {}".format(e))
        return _orig_push_speed(self, speed, *args, **kwargs)

    GameClock.push_speed = _patched_push_speed
    _installed = True
    network._log("menus: unpaused menus hook installed")
    return True


install()
