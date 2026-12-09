"""S4OM: tell a joiner at the main menu what to do next.

12-09 (Ptitlu): connected to the host from the main menu, saw nothing (game pop-ups need a lot, so
"Connected to host" was held until later), sat there 1-3 minutes and quit - three times. When a
joiner is connected and still at the main menu a few seconds later (and no auto-load is opening a
save), a small Windows message box says: load the host's save. Once per game start.
"""
import threading
import time

from multimod import network

DELAY = 8                 # s after the host's welcome: auto-load and a quick player have had their go
AUTOLOAD_RECENT = 180     # s: an auto-load started this recently is opening the save - no message
_state = {"shown": False}

TITLE = "S4OM - connected"
TEXT = ("You're connected to the host's room.\n\n"
        "Now load the host's save: click Load Game and pick the save the host is playing "
        "(same household).\n\n"
        "If their house or Sims are missing once you're in, your copy of the save is older: ask the "
        "host to press Re-sync save in the S4OM app, then load it again.\n\n"
        "Everything syncs once you're in.")


def should_show(is_host, in_lot, shown, autoload_last, now):
    """Pure (tested). A joiner, still not in a lot, not told yet, and no auto-load opening a save."""
    if is_host or in_lot or shown:
        return False
    last = autoload_last or {}
    if last.get("ok") and now - float(last.get("at") or 0) < AUTOLOAD_RECENT:
        return False
    return True


def at_main_menu():
    """No zone at all = the main menu (a save that is loading already has one)."""
    try:
        import services
        return services.current_zone() is None
    except Exception:
        return False


def _message_box(text, title):
    from multimod import native
    ctypes, _how = native.load_ctypes()
    MB_ICONINFORMATION, MB_SETFOREGROUND, MB_TOPMOST = 0x40, 0x10000, 0x40000
    ctypes.windll.user32.MessageBoxW(None, text, title, MB_ICONINFORMATION | MB_SETFOREGROUND | MB_TOPMOST)


def on_joined(delay=DELAY):
    """Called when the host's welcome arrives (joiner). Waits, then shows the message if still needed."""
    if _state["shown"]:
        return

    def go():
        time.sleep(delay)
        try:
            from multimod import autoload
            last = getattr(autoload, "last", None)
        except Exception:
            last = None
        if not should_show(network._is_host, not at_main_menu(), _state["shown"], last, time.time()):
            return
        _state["shown"] = True
        network._log("menu notice: joiner still at the main menu - showed 'load the host's save'")
        try:
            _message_box(TEXT, TITLE)      # blocks this thread only, until OK
        except Exception as e:
            network._log("menu notice: message box failed: {}".format(e))

    threading.Thread(target=go, name="s4om-menu-notice", daemon=True).start()
