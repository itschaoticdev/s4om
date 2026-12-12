# -*- coding: utf-8 -*-
"""S4OM session tweaks - small game behaviours that break multiplayer.

  - Joiners don't autosave during a session. Their game saving in the middle of a host's
    travel used to drop them (services/autosave_service.AutosaveService._request_autosave,
    gameplay_options/misc_options_service.MiscOptionsService.autosave_on_travel).
  - 12-11: joiners don't run neighbourhood story progression (townies moving, marrying, culled,
    new households) or finish NPC pregnancies. Each PC rolled its own dice, so townies drifted
    apart and NPC babies got ids the host never had. The host's game is the world; npc_sync
    brings any Sim the host makes. (S4MP joiners don't simulate the world at all.)
    Spawners (garden fruit, tree drops, crystals in rocks) don't spawn on joiners either: the host's
    spawns arrive through buy_sync into the same slot.
  - After travel, each player gets their own Sim selected again (the game picks the
    household's first Sim on arrival). server/client.Client.set_active_sim_by_id.
"""
import time

from multimod import network

_installed = False
_my_sim_id = None
_last_zone = None
_restore_until = 0.0


def joiner_in_session():
    return not network._is_host and network._client_socket is not None


_life_ok = [False]
_life_blocked = [0, 0, 0]      # story progression passes / NPC births skipped here


def _install_spawner_guard():
    """12-11: plants' fruit, trees' drops, rocks' crystals... rolled per PC = doubles. Joiners in a
    room don't spawn; the host's spawns arrive through buy_sync, in the same slot."""
    try:
        from objects.components.spawner_component import SpawnerComponent
        if getattr(SpawnerComponent, "_s4om_spawn", False):
            return True
        for name in ("_create_object_on_slot", "_create_object_on_ground"):
            real = getattr(SpawnerComponent, name)

            def guarded(self, *a, _real=real, **kw):
                if joiner_in_session():
                    _life_blocked[2] += 1
                    return None
                return _real(self, *a, **kw)
            setattr(SpawnerComponent, name, guarded)
        SpawnerComponent._s4om_spawn = True
        return True
    except Exception as e:
        network._log("session tweaks: spawner guard failed: {}".format(e))
        return False


def install_world_life():
    """Joiner in a session: no story progression, no NPC births (see the module notes)."""
    try:
        from story_progression.story_progression_service import StoryProgressionService
        from sims.pregnancy.pregnancy_tracker import PregnancyTracker
    except Exception:
        return False
    _install_spawner_guard()
    if getattr(StoryProgressionService, "_s4om_life", False):
        _life_ok[0] = True
        return True
    StoryProgressionService._s4om_life = True
    orig_action = StoryProgressionService.process_action_index

    def process_action_index(self, index):
        if joiner_in_session():
            _life_blocked[0] += 1
            return None
        return orig_action(self, index)
    StoryProgressionService.process_action_index = process_action_index

    orig_enabled = StoryProgressionService.story_progression_enabled

    def _enabled(self):
        if joiner_in_session():
            return False
        return orig_enabled.fget(self)
    StoryProgressionService.story_progression_enabled = property(_enabled)

    orig_done = PregnancyTracker._on_pregnancy_complete

    def _on_pregnancy_complete(self, *args, **kwargs):
        try:
            if joiner_in_session() and self._sim_info.is_npc:
                _life_blocked[1] += 1
                return None
        except Exception:
            pass
        return orig_done(self, *args, **kwargs)
    PregnancyTracker._on_pregnancy_complete = _on_pregnancy_complete
    _install_spawner_guard()
    network._log("session tweaks: joiner world life guard installed")
    _life_ok[0] = True
    return True


def install():
    global _installed
    try:
        install_world_life()
    except Exception as e:
        network._log("session tweaks: world life guard failed: {}".format(e))
    if _installed:
        return True
    try:
        from services.autosave_service import AutosaveService
        from gameplay_options.misc_options_service import MiscOptionsService
    except Exception:
        return False
    if getattr(AutosaveService, "_s4om_patched", False):
        _installed = True
        return True
    AutosaveService._s4om_patched = True
    orig_request = AutosaveService._request_autosave

    def _request_autosave(self, *args, **kwargs):
        try:
            if joiner_in_session():
                network._log("autosave skipped (joiner in a session)")
                return None
        except Exception:
            pass
        return orig_request(self, *args, **kwargs)
    AutosaveService._request_autosave = _request_autosave

    orig_prop = MiscOptionsService.autosave_on_travel

    def _autosave_on_travel(self):
        try:
            if joiner_in_session():
                return False
        except Exception:
            pass
        return orig_prop.fget(self)
    MiscOptionsService.autosave_on_travel = property(_autosave_on_travel)
    _installed = True
    network._log("session tweaks installed (no joiner autosave)")
    return True


def tick(now=None):
    """Remember our Sim; after a zone change, select it again."""
    global _my_sim_id, _last_zone, _restore_until
    now = now or time.time()
    if not _life_ok[0]:
        try:
            _life_ok[0] = bool(install_world_life())
        except Exception:
            _life_ok[0] = True          # don't retry a broken patch every tick
    try:
        import services
        zone = services.current_zone_id()
        client = services.client_manager().get_first_client()
    except Exception:
        return
    if client is None or zone is None:
        return
    if zone != _last_zone:
        if _last_zone is not None and _my_sim_id:
            _restore_until = now + 30          # keep trying while the new lot finishes loading
        _last_zone = zone
    active = getattr(client, "active_sim_info", None)
    if now < _restore_until and _my_sim_id:
        if active is not None and int(active.id) == int(_my_sim_id):
            _restore_until = 0.0
        else:
            try:
                if client.set_active_sim_by_id(int(_my_sim_id)):
                    network._log("travel: selected our own Sim again ({})".format(_my_sim_id))
                    _restore_until = 0.0
            except Exception:
                pass
        return
    if active is not None:
        _my_sim_id = int(active.id)


install()
