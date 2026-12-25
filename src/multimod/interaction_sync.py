# -*- coding: utf-8 -*-
"""Sims4Multiplayer v9.17 - 交互队列事件同步（🥇 一起生活的核心体验）

研究（2026-08-05）:
- interactions/si_state.pyc 反编译确认: sim.si_state + sim.queue 读交互,
  sim.push_super_affordance(super_affordance, target, context) 执行交互
  （支持传字符串交互名或 tuning 实例，内部构造 AOP + test_and_execute）
- 竞品 SimSync/S4MP 都是"同步操作"模型: 检测交互启动 → 广播 → 对端执行同款交互

功能:
  检测本机 sim 的交互启动（做饭/聊天/打扫/阅读...）
  → 广播 {type:"interaction", sim_id, affordance_guid, target_id}
  → 对端 push_super_affordance 执行同款交互
  → 双方屏幕上看到同一个交互动作（对方小人在做饭/聊天）

回环抑制（关键）:
  对端 push 的交互会在本端触发同样的检测 → 又广播回去
  → _applied_ts 记录本端 push 的交互（抑制窗口 3s），轮询时跳过

命令:
  mp_intsync  开始/停止交互同步（默认随 mp_sync 自动带起）
"""
import threading
import time

import sims4.commands

try:
    from multimod import network
except Exception:
    network = None

SYNC_INTERVAL = 0.5       # 交互变化快，0.5s 轮询
SUPPRESS_SEC = 3.0        # 回环抑制窗口（本端 push 的交互 3s 内不广播）

_running = False
_thread = None
# sim_id -> set((guid64, target_id))  已广播的交互（去重）
_seen_interactions = {}
# sim_id -> ts  本端 push 的交互时间戳（回环抑制）
_applied_ts = {}


def _out(msg, _connection=None):
    try:
        if _connection is not None:
            sims4.commands.CheatOutput(_connection)(msg)
    except Exception:
        pass
    if network is not None:
        try:
            network._log(msg)
        except Exception:
            pass


# ---------------- 收集本机交互 ----------------
def _get_my_sim():
    """获取本机控制的 active sim 实例（无则 None）"""
    try:
        import services  # v9.21.1: 真实游戏无 sims4.services，顶层 services 才是游戏模块
        client = services.client_manager().get_first_client()
        if client is None:
            return None
        return client.active_sim
    except Exception:
        return None


def _iter_sims():
    """遍历家庭内所有有 si_state 的 sim 实例"""
    try:
        import services  # v9.21.1: 真实游戏无 sims4.services，顶层 services 才是游戏模块
        hh = services.active_household()
        if hh is None:
            return []
        sims = []
        for sim_info in hh.sim_info_gen():
            if sim_info is None:
                continue
            sim = sim_info.get_sim_instance()
            if sim is not None and getattr(sim, "si_state", None) is not None:
                sims.append(sim)
        return sims
    except Exception:
        return []


def _interaction_key(si):
    """提取交互的 (affordance_guid, target_id) —— guid 唯一标识交互类型"""
    try:
        aff = getattr(si, "affordance", None)
        if aff is None:
            return None
        guid = getattr(aff, "guid64", None)
        if guid is None:
            # 兜底: tuning 实例字符串名（push_super_affordance 也接受字符串）
            guid = str(aff)
        target = getattr(si, "target", None)
        target_id = getattr(target, "id", 0)
        try:
            _target_defs[target_id] = int(target.definition.id)
        except Exception:
            pass
        return (guid, target_id)
    except Exception:
        return None


_crafts_sent = set()       # crafting processes already announced (id)
_auto_of = {}              # interaction key -> chosen by autonomy (True/False/None), sent along
_carry_of = {}             # interaction key -> (object id, definition id) of what the Sim has in its hands for it
_cont_of = {}              # interaction key -> the game's own next step of another action (sent along)
_dup_logged = [0]
_dbg_seen = set()


def _kind(si):
    """'craft_step' for steps of a recipe (fridge->counter->stove...), 'craft_start' for the
    'Cook...' picker, else None. Classes from crafting/crafting_interactions.py."""
    try:
        from crafting.crafting_interactions import StartCraftingMixin, CraftingInteractionMixin
        aff = getattr(si, "affordance", None) or type(si)
        if isinstance(aff, type) and issubclass(aff, StartCraftingMixin):
            return "craft_start"
        if isinstance(si, CraftingInteractionMixin) or getattr(si, "process", None) is not None:
            return "craft_step"
    except Exception:
        pass
    return None


def craft_announcements(sim):
    """New crafting processes this Sim is running -> [(process id, recipe guid)]."""
    out = []
    try:
        sis = list(sim.si_state.sis_actor_gen()) + list(getattr(sim, "queue", None) or [])
        for si in sis:
            proc = getattr(si, "process", None)
            if proc is None:
                proc = (getattr(si, "interaction_parameters", None) or {}).get("crafting_process")
            rec = getattr(proc, "recipe", None) if proc is not None else None
            if rec is not None and id(proc) not in _crafts_sent:
                _crafts_sent.add(id(proc))
                out.append((id(proc), int(rec.guid64)))
    except Exception as e:
        network._log("interaction_sync: craft scan error: {!r}".format(e))
    return out


def collect_running_interactions(sim):
    """收集 sim 当前运行中的交互 → [(key, sim_id)]"""
    result = []
    try:
        si_state = getattr(sim, "si_state", None)
        if si_state is None:
            return result
        sim_id = getattr(getattr(sim, "sim_info", None), "id", 0)
        for si in si_state.sis_actor_gen():
            try:
                if _kind(si) == "craft_step":
                    continue        # fork 2026-10-26: the receiver's own recipe runs these steps
                if is_local_only(getattr(si, "affordance", None)):
                    continue        # 12-07: the game runs these itself (fairy wing proxy)
                key = _interaction_key(si)
                if key is None:
                    continue
                if len(_auto_of) > 2000:
                    _auto_of.clear()
                _auto_of[key] = is_autonomous(si)
                if len(_cont_of) > 2000:
                    _cont_of.clear()
                _cont_of[key] = is_continuation(si)
                if len(_carry_of) > 2000:
                    _carry_of.clear()
                _carry_of[key] = carried_object(si)
                # 只同步非临时/非打断类交互（防止把"被推"的交互回环）
                result.append((key, sim_id))
            except Exception:
                continue
    except Exception:
        pass
    return result


def owns(sim_id, is_host, owners, my_sim_id):
    """Only the player controlling a Sim reports what it does (pure, tested). The host owns every
    Sim no joiner is playing; a joiner owns only the Sim they have selected. Before this both
    games reported every household Sim, so each echoed the other player's actions back."""
    if is_host:
        # fork 2026-11-27: the Sim the host has selected is always the host's, even if a joiner
        # landed on it too (they get moved off it) - else the host's actions never went out.
        if my_sim_id is not None and sim_id == my_sim_id:
            return True
        return owners.get(sim_id) in (None, 0)
    return my_sim_id is not None and sim_id == my_sim_id


_sent_count = 0
_retry = []                # (when, message) - actions the game refused a moment ago
RETRIES, RETRY_AFTER = 3, 3.0
_target_defs = {}          # target object id -> definition id (sent so others can find their copy)
_recv_count = 0


def recently_applied(sim_id, within=15.0):
    """walk.py: a Sim we just told to do something (sit, cook...) - don't route it elsewhere."""
    t = _applied_ts.get(sim_id)
    return t is not None and time.time() - t < within


# ---------------- 广播 ----------------
def _broadcast_loop():
    global _running
    while _running:
        try:
            sims = _iter_sims()
            try:
                from multimod import dialog_router
                owners = dict(dialog_router._owners)
            except Exception:
                owners = {}
            me = _get_my_sim()
            my_id = getattr(getattr(me, "sim_info", None), "id", None)
            for sim in sims:
                sim_id = getattr(getattr(sim, "sim_info", None), "id", 0)
                if not owns(sim_id, network._is_host, owners, my_id):
                    continue
                if sim_id in _applied_ts and time.time() - _applied_ts[sim_id] < SUPPRESS_SEC:
                    continue  # 回环抑制：本端刚 push 的交互不广播
                seen = _seen_interactions.setdefault(sim_id, set())
                for si_ in list(sim.si_state.sis_actor_gen()):
                    nm = getattr(getattr(si_, "affordance", None), "__name__", "")
                    if ("create" in nm.lower() or "craft" in nm.lower() or "cook" in nm.lower()) and nm not in _dbg_seen:
                        _dbg_seen.add(nm)
                        network._log("interaction_sync: craft-ish SI {} class {} process={}".format(
                            nm, type(si_).__mro__[1].__name__, getattr(si_, "process", "n/a")))
                for _pid, recipe in craft_announcements(sim):
                    _send_craft(sim_id, recipe)
                for key, sid in collect_running_interactions(sim):
                    if key not in seen:
                        seen.add(key)
                        # 清理：seen 集超 100 个时清空（防无限增长）
                        if len(seen) > 100:
                            seen.clear()
                        _broadcast_interaction(sid, key)
        except Exception as e:
            # fork 2026-10-26: was a bare pass - this loop failing silently is how several sync
            # features stayed broken unnoticed. Log each new error once.
            if network is not None and str(e) != getattr(_broadcast_loop, "_err", None):
                _broadcast_loop._err = str(e)
                network._log("{} loop error: {!r}".format(__name__.split(".")[-1], e))
        # 等一个短周期（线程可中断）
        for _ in range(int(SYNC_INTERVAL / 0.05)):
            if not _running:
                return
            time.sleep(0.05)


def _send_craft(sim_id, recipe):
    msg = {"type": "interaction", "sim_id": sim_id, "craft_recipe": recipe, "affordance": 0,
           "target_id": 0, "ts": time.time()}
    if network._is_host:
        network._broadcast(msg)
    elif network._client_socket is not None:
        network._send_json(network._client_socket, msg)
    network._log("interaction_sync: sim {} started recipe {}".format(sim_id, recipe))


def _broadcast_interaction(sim_id, key):
    global _sent_count
    if network is None:
        return
    guid, target_id = key
    _sent_count += 1
    if _sent_count <= 30 or _sent_count % 25 == 0:
        network._log("interaction_sync: sent {} on sim {} (target {}) #{}".format(guid, sim_id, target_id, _sent_count))
    try:
        msg = {"type": "interaction", "sim_id": sim_id, "affordance": guid, "target_id": target_id,
               "target_def": _target_defs.get(target_id, 0), "ts": time.time(), "auto": _auto_of.get(key)}
        if _cont_of.get(key):
            msg["cont"] = True
        carry = _carry_of.get(key)
        if carry:
            msg["carry"], msg["carry_def"] = carry
        ts = _target_states(target_id)
        if ts:
            msg["tstates"] = ts
        if network._is_host:
            network._broadcast(msg)
        elif network._client_socket is not None:
            network._send_json(network._client_socket, msg)
    except Exception:
        pass


def _target_states(target_id):
    """The target object's states as the action starts here (sims have none)."""
    if not target_id:
        return None
    try:
        import services
        from multimod import object_state_sync
        obj = services.object_manager().get(int(target_id))
        if obj is None or getattr(obj, "is_sim", False):
            return None
        return object_state_sync.all_states(obj) or None
    except Exception:
        return None


def state_refusal(res):
    """Pure (tested): the game refused because of an object state ("Object failed state check: ...")."""
    if res is None or bool(res):
        return False
    tr = getattr(res, "test_result", None)
    return "state check" in str(tr if tr is not None else res).lower()


def nothing_to_serve(aff, target):
    """Taking a serving (pizza oven, coffee pot...) from something that holds no food on this PC. The game then
    creates "None" and raises, and with the sender's states copied on ("finished") every Sim here kept trying it
    (derek 12-24: 20 errors in 45 s from one pizza oven)."""
    try:
        from crafting.crafting_interactions import GrabServingSuperInteraction
        if target is None or not (isinstance(aff, type) and issubclass(aff, GrabServingSuperInteraction)):
            return False
        if getattr(target, "crafting_component", None) is None:
            return False
        process = target.get_crafting_process()     # not get_recipe(): that one raises without a process
        return process is None or process.recipe is None
    except Exception:
        return False


_craft_start = {}           # sim id -> (start affordance, target, when) waiting for its recipe


def _find_start(recipe):
    """(start affordance, object, now) on this lot that offers `recipe` - a fridge for food,
    a bar for drinks... Used when the owner's 'Cook...' step was too quick to be sent."""
    try:
        import services
        from crafting.crafting_interactions import StartCraftingMixin
        for obj in services.object_manager().get_valid_objects_gen():
            if getattr(obj, "is_sim", False):
                continue
            try:
                affs = obj.super_affordances()
            except Exception:
                continue
            for aff in affs:
                if isinstance(aff, type) and issubclass(aff, StartCraftingMixin) and recipe in (getattr(aff, "recipes", ()) or ()):
                    return aff, obj, time.time()
    except Exception as e:
        network._log("interaction_sync: no place found for recipe: {}".format(e))
    return None


def _begin_craft(sim_id, recipe_guid):
    """Start the owner's recipe on this Sim the way the game does when the player picks it in the
    'Cook...' menu (StartCraftingSuperInteraction.on_choice_selected) - then the whole chain
    (fridge, counter, stove, serve) plays here too. Live test 2026-10-26: cooking didn't show."""
    try:
        import services
        from interactions.aop import AffordanceObjectPair
        from interactions.context import InteractionContext, QueueInsertStrategy
        from interactions.priority import Priority
        si_ = services.sim_info_manager().get(sim_id)
        sim = si_.get_sim_instance() if si_ is not None else None
        recipe = services.get_instance_manager(sims4.resources.Types.RECIPE).get(recipe_guid)
        start = _craft_start.pop(sim_id, None) or _find_start(recipe)
        if sim is None or recipe is None or start is None:
            network._log("interaction_sync: can't start recipe {} on {} (sim/recipe/start missing)".format(recipe_guid, sim_id))
            return
        aff, target, _when = start
        ctx = InteractionContext(sim, InteractionContext.SOURCE_SCRIPT, Priority.High,
                                 insert_strategy=QueueInsertStrategy.NEXT)
        res = AffordanceObjectPair(aff, target, aff, None).interaction_factory(ctx)
        inter = getattr(res, "interaction", None)
        if inter is None:
            network._log("interaction_sync: recipe start failed: {}".format(res))
            return
        if hasattr(inter, "on_choice_selected"):            # 'Cook...' picked by a player
            # 12-10 (player 5490fd80): a recipe that needs ingredients read ingredient_data[recipe] = None
            # and the game's get_ingredient_requirements_only_fresh(None) raised "'NoneType' object is not
            # iterable". This is the other player's cook: the owner's game uses up the ingredients (the
            # fridge itself syncs through obj_inv), so the copy asks for none - also no "All ingredients
            # required but not satisfied" when this copy's fridge is short (box 12-11).
            out = inter.on_choice_selected(recipe, ingredient_data={recipe: []}, defined_ingredients=[])
        else:                                               # a Sim cooking on its own
            out = inter._handle_begin_crafting(recipe, sim, orderer_ids=[sim.id])
        network._log("interaction_sync: {} cooks {} -> {}".format(sim_id, recipe.__name__, out))
    except Exception as e:
        network._log("interaction_sync: recipe start error: {!r}".format(e))


def _find_copy(sim, remote_id, def_id):
    """The object an action targets was made during play (the plate of food, a book from the bag)
    and has a different id on every PC. Find ours: the copy buy-mode sync made of it, else the
    same kind of object in this Sim's inventory, else the nearest one on the lot."""
    try:
        from multimod import buy_sync
        obj = buy_sync._local_obj(remote_id)
        if obj is not None:
            return obj
    except Exception:
        pass
    if not def_id:
        return None
    try:
        for obj in sim.inventory_component:
            if int(obj.definition.id) == def_id:
                return obj
    except Exception:
        pass
    try:
        import services
        best, best_d = None, None
        p = sim.position
        for obj in services.object_manager().get_valid_objects_gen():
            try:
                if int(obj.definition.id) != def_id:
                    continue
                q = obj.position
                d = (q.x - p.x) ** 2 + (q.z - p.z) ** 2
                if best_d is None or d < best_d:
                    best, best_d = obj, d
            except Exception:
                continue
        return best
    except Exception:
        return None


def is_autonomous(si):
    """True when the Sim chose this by itself (autonomy), False when the player ordered it, None unknown."""
    try:
        v = getattr(si, "is_autonomous", None)
        if isinstance(v, bool):
            return v
        from interactions.context import InteractionContext
        src = getattr(getattr(si, "context", None), "source", None)
        if src is None:
            return None
        return src == InteractionContext.SOURCE_AUTONOMY
    except Exception:
        return None


def is_young(target):
    """A baby, infant or toddler (a Sim someone looks after - one carer at a time)."""
    try:
        info = getattr(target, "sim_info", None)
        age = getattr(info, "age", None)
        if age is None:
            return False
        from sims.sim_info_types import Age
        young = [Age.BABY, Age.TODDLER] + ([Age.INFANT] if hasattr(Age, "INFANT") else [])
        return age in young
    except Exception:
        return False


def should_yield(my_id, their_id, mine_auto, theirs_auto):
    """Pure (tested). Both players' Sims started looking after the same baby/toddler (12-07 ruzyqwerty:
    "when child is crying my main sim tries to calm him down, but mother is my gf's sim, so we have 2
    actions with baby"). Keep exactly one, decided the same way on both machines: an order the player
    gave beats autonomy; between two autonomous (or unknown) ones the lower Sim id keeps it.
    True = cancel ours (and let theirs play here)."""
    if mine_auto is False:
        return False
    if theirs_auto is False:
        return True
    return int(my_id) > int(their_id)


def _same_target(si, target):
    t = getattr(si, "target", None)
    if t is None:
        return False
    return t is target or (getattr(t, "id", None) is not None and getattr(t, "id", None) == getattr(target, "id", -1))


def resolve_carer_conflict(sim, target, theirs_auto, me=None):
    """Our active Sim is already looking after `target` (young) while the other player's Sim `sim` starts
    to. Returns "push" (theirs plays here; ours cancelled if we yield) or "skip" (ours keeps it; their
    machine cancels theirs)."""
    me = me if me is not None else _get_my_sim()
    if me is None or me is sim or target is None or not is_young(target):
        return "push"
    mine = [si for si in list(me.si_state.sis_actor_gen()) + list(getattr(me, "queue", None) or [])
            if _same_target(si, target)]
    if not mine:
        return "push"
    my_id = getattr(getattr(me, "sim_info", None), "id", 0)
    their_id = getattr(getattr(sim, "sim_info", None), "id", 0)
    mine_auto = None if any(is_autonomous(si) is None for si in mine) else all(is_autonomous(si) for si in mine)
    if not should_yield(my_id, their_id, mine_auto, theirs_auto):
        network._log("interaction_sync: {} and sim {} both went to {} - ours keeps it (theirs is cancelled there)".format(
            my_id, their_id, getattr(target, "id", "?")))
        return "skip"
    try:
        from interactions.interaction_finisher import FinishingType
        for si in mine:
            si.cancel(FinishingType.USER_CANCEL, cancel_reason_msg="S4OM: the other player's Sim is looking after them")
    except Exception as e:
        network._log("interaction_sync: carer cancel error: {!r}".format(e))
    network._log("interaction_sync: {} and sim {} both went to {} - ours stepped back".format(
        my_id, their_id, getattr(target, "id", "?")))
    return "push"


def is_local_only(aff):
    """Pure (tested): interactions the game runs by itself on every machine, never synced. 12-07 (dora,
    Inna, Ruslan): a fairy's wing proxy (superInteraction_FairyOccult_Wings_HoldWingProxyObject_Back,
    terrain_putdown_wings) pushed onto the copy again gave "Attempting to get an element from next_stage
    on 'PosturePrimitive(posture_CarryWingProxyObject_Back)'" timeline errors."""
    name = str(getattr(aff, "__name__", "") or "").lower()
    if "wingproxy" in name:
        return True
    # 12-12 (Judith + macho 12-10: "applied route-fail on sim ... -> True" 5x): the game's own "can't get there"
    # reaction runs where the route failed; the copy on the other PC didn't fail, so it acted out a wrong fail.
    if name.replace("_", "-").startswith("route-fail"):
        return True
    # 12-07 (167.249.188.124 + GRISBook): carry put-downs ("put_down_anywhere" on a pet toy, "putDown_CarriedSim")
    # only work when the carry system starts them - pushed by us: "__init__() missing 7 required keyword-only
    # arguments: 'slot_types_and_costs', ..." every time. Pick-ups still sync.
    if "putdown" in name or "put_down" in name:
        return True
    try:
        for k in getattr(aff, "__mro__", ()) or ():
            if str(getattr(k, "__module__", "") or "").startswith("carry.put_down"):
                return True
    except Exception:
        pass
    return False


_refusals = {}


def refusal_reason(res):
    """Pure (tested): the game's own words for a refused push, on one line ("" = it wasn't refused)."""
    if res is None or bool(res):
        return ""
    tr = getattr(res, "test_result", None)
    ex = getattr(res, "execute_result", None)
    why = str(tr) if tr is not None and not tr else str(ex if ex is not None else res)
    return " ".join(why.split())


def refusal_note(aff, res, seen=None, limit=3):
    """Pure-ish (tested). The reason of every refusal goes in the log: in full the first few times per interaction,
    then short. Until 12-24 only the first 3 had one, and 7 in 10 refusals in the live logs said just False."""
    why = refusal_reason(res)
    if not why:
        return ""
    seen = _refusals if seen is None else seen
    name = str(getattr(aff, "__name__", aff))
    n = seen.get(name, 0) + 1
    seen[name] = n
    return " ({})".format(why[:160 if n <= limit else 60])


# The Sim itself is different on this PC (its buffs, mood and traits are only partly synced). The owner's game
# already ran these tests on the real Sim and let it happen, so the copy may do it too.
_SIM_DIFFERS = ("any buff in whitelist", "has buff in blacklist", "failed mood check", "in black list")
# Nothing that changes in the next seconds: asking again never helped (live logs 12-17..12-24: retries worked 7 % of
# the time, and never for these).
_HOPELESS = _SIM_DIFFERS + ("no valid choices", "target_sims list is empty", "does not have gig", "no situation",
                            "utility that is shut off", "failed to meet whitelist")


def sim_differs(res):
    """Pure (tested): refused only for what the Sim is like on this PC."""
    why = refusal_reason(res).lower()
    return any(k in why for k in _SIM_DIFFERS)


def out_already(res):
    """Pure (tested): 'read' and the like start from the bag; the book is already out here, as it now is there."""
    return "not valid from the world" in refusal_reason(res).lower()


def worth_retry(res):
    """Pure (tested): the refusal can be gone in a few seconds (a plate not in hand yet, someone else holds it)."""
    why = refusal_reason(res).lower()
    return not any(k in why for k in _HOPELESS)


def carried_object(si):
    """Pure (tested): (id, definition id) of the object an action is about but isn't aimed at - the plate on its way
    to the sink or the bin. None when there is none, or it is the target or a Sim."""
    try:
        obj = getattr(si, "carry_target", None)
        if obj is None or getattr(obj, "is_sim", False) or obj is getattr(si, "target", None):
            return None
        return int(obj.id), int(obj.definition.id)
    except Exception:
        return None


def _held_by_other(obj, sim):
    parent = getattr(obj, "parent", None)
    return parent is not None and bool(getattr(parent, "is_sim", False)) and parent is not sim


def _new_context(sim, carry=None):
    from interactions.context import InteractionContext, QueueInsertStrategy
    from interactions.priority import Priority
    # fork 2026-10-26: used a PRIORITY_MEDIUM constant on InteractionContext, which doesn't exist in this
    # game - every received action raised, so no synced action (sit, cook, chat...) EVER
    # played on another player's screen. Priority lives in interactions.priority.
    kw = {"carry_target": carry} if carry is not None else {}
    return InteractionContext(sim, InteractionContext.SOURCE_SCRIPT, Priority.High,
                              insert_strategy=QueueInsertStrategy.NEXT, **kw)


def push(sim, aff, target, carry=None, mode=None):
    """Queue the action on this Sim. carry: what it has in its hands for it - in the context only: the game's own
    lookup (event_testing/resolver.py) hands the context's carry_target on next to the test's parameters, so having
    it there too raised "got multiple values for keyword argument 'carry_target'" (0.7.8.10, washing up / the bin).
    mode "starting": tested the way the game tests an action that has begun. mode "owner_ok": not tested - the
    owner's game did. The game tests again when the action's turn comes, so both answers stay with the action."""
    ctx = _new_context(sim, carry)
    if carry is None and mode is None:
        return sim.push_super_affordance(aff, target, ctx)
    from interactions.aop import AffordanceObjectPair
    aop = AffordanceObjectPair(aff, target, aff, None)
    params = {}
    if mode is None:
        return aop.test_and_execute(ctx, **params)
    from event_testing.results import EnqueueResult, TestResult
    if mode == "starting":
        params["interaction_starting"] = True
        tested = aop.test(ctx, **params)
        if not tested:
            return EnqueueResult(tested, None)
    made = aop.interaction_factory(ctx)
    inter = getattr(made, "interaction", None)
    if not made or inter is None:
        return EnqueueResult(TestResult.TRUE, made)
    if mode == "starting":
        real = inter.test

        def test_started(*a, **k):
            k["interaction_starting"] = True
            return real(*a, **k)
        inter.test = test_started
    else:
        inter.test = lambda *a, **k: TestResult.TRUE
    return EnqueueResult(TestResult.TRUE, AffordanceObjectPair.execute_interaction(inter))


def unflush(aff, target):
    """The flush itself arrives with the toilet already flushing here (its state came first), and then the Sim never
    walks up to it. Put it back to 'not flushed' for the Sim to flush. -> True if it changed."""
    if str(getattr(aff, "__name__", "") or "").lower() != "toilet-flush" or target is None:
        return False
    try:
        for state in list(target.state_component.keys()):
            if str(getattr(state, "__name__", "")).lower() != "flushed":
                continue
            for value in state.values:
                if str(getattr(value, "__name__", "")).lower() == "flushed_unflushed":
                    if target.get_state(state) is value:
                        return False
                    target.set_state(state, value, from_sync=True)
                    return True
    except Exception as e:
        network._log("interaction_sync: toilet {} not reset: {!r}".format(getattr(target, "id", target), e))
    return False


def is_continuation(si):
    """Pure (tested): the game's own next step of another action (pick up the plate -> eat, carry -> throw away):
    its group is another interaction's id. 12-12 live logs: these failed on the other PC (throw away 204/204,
    put down 88/88, collect dish 183/185) - that PC's game makes the step itself after the first one."""
    try:
        gid, iid = getattr(si, "group_id", None), getattr(si, "id", None)
        return gid is not None and iid is not None and int(gid) != int(iid)
    except Exception:
        return False


def same_action(si_aff, si_target, finishing, aff, target):
    """Pure (tested): an interaction running/queued here is the one we were asked to push."""
    if finishing or si_aff is None or aff is None:
        return False
    if si_aff is not aff and getattr(si_aff, "guid64", 0) != getattr(aff, "guid64", -1):
        return False
    return target is None or si_target is target or getattr(si_target, "id", -1) == getattr(target, "id", -2)


def already_doing(sim, aff, target):
    """The Sim already runs or queued this action on this target here (its game made the next step itself,
    or the same message came twice) -> pushing it again only stacks a copy or gets refused."""
    try:
        sis = list(sim.si_state) + list(sim.queue)
    except Exception:
        return False
    for si in sis:
        try:
            if same_action(getattr(si, "affordance", None), getattr(si, "target", None),
                           bool(getattr(si, "is_finishing", False)), aff, target):
                return True
        except Exception:
            continue
    return False


def needs_object_target(aff):
    """Pure (tested). An interaction that can only run on its object (a puddle to mop): skipped when that object
    isn't on this PC. 12-14 Damian: Puddle_Mop_Small pushed with no target (puddles aren't synced) -> the game
    threw privacy.py build_privacy 'NoneType' object has no attribute 'is_sim'."""
    name = str(getattr(aff, "__name__", "") or "").lower()
    return any(k in name for k in ("puddle", "mop_"))


def posture_not_ready(sim, aff):
    """Pure (tested). 12-17 (guest 936c61b3, GTX 1050): a synced seating_Sit was pushed while the Sim had no posture
    (sim.posture None: just spawned, or mid-reset) and the game threw super_interaction.py
    should_replace_posture_source_interaction "'NoneType' object has no attribute 'posture_type'". An action that
    gives the Sim a posture (sit, lie down, sleep...) waits for one; anything else goes as before."""
    try:
        if getattr(aff, "provided_posture_type", None) is None:
            return False
        return getattr(sim, "posture", None) is None
    except Exception:
        return False


_no_target_told = {}   # affordance name -> last time "target not found here" was logged


def is_terrain_interaction(aff):
    """Pure-ish (tested): an interaction aimed at a spot on the ground (terrain_* tuning, or the game's
    terrain interaction classes) - it can't run without that spot."""
    name = str(getattr(aff, "__name__", "") or "").lower()
    if name.startswith("terrain_") or name.startswith("terrain-"):
        return True
    try:
        from objects.terrain import TerrainInteractionMixin
        return isinstance(aff, type) and issubclass(aff, TerrainInteractionMixin)
    except Exception:
        return False


def listen_without_station(aff, target, listen_cls=None, stereo_key=None):
    """Pure-ish (tested): a stereo 'Listen' (ListenSuperInteraction) with no station tuned takes the stereo's
    current channel - with the stereo OFF on this PC it has none and the game raises "'NoneType' object has no
    attribute 'state'" into lastException as it runs (12-13: the host turned the radio on + listened, the
    joiner's copy of the stereo was still off). True = it would run without a station here."""
    try:
        if listen_cls is None:
            from objects.electronics.stereo import ListenSuperInteraction as listen_cls
        if not (isinstance(aff, type) and issubclass(aff, listen_cls)):
            return False
        if getattr(aff, "required_station", None) is not None:
            return False
        if target is None:
            return True
        if stereo_key is None:
            from objects.components.types import STEREO_COMPONENT as stereo_key
        comp = target.get_component(stereo_key)
        if comp is None:
            return True
        return target.get_state(comp.channel_state) == comp.off_state
    except Exception:
        return False


# ---------------- 接收应用 ----------------
def process_message(data):
    """收到对端交互 → 在本地执行同款交互"""
    try:
        sim_id = int(data.get("sim_id", 0))
        guid = data.get("affordance")
        target_id = int(data.get("target_id", 0))
        global _recv_count
        _recv_count += 1
        if data.get("craft_recipe"):
            _applied_ts[sim_id] = time.time()       # don't echo it back
            _begin_craft(sim_id, int(data["craft_recipe"]))
            return
        if _recv_count <= 30 or _recv_count % 25 == 0:
            network._log("interaction_sync: got {} for sim {} (target {}) #{}".format(guid, sim_id, target_id, _recv_count))
        if not guid:
            return
        me = _get_my_sim()
        if me is not None and getattr(getattr(me, "sim_info", None), "id", None) == sim_id:
            return              # never push actions on the Sim I'm playing
        # 找到目标 sim
        import services  # v9.21.1: 真实游戏无 sims4.services，顶层 services 才是游戏模块
        sim_info = services.sim_info_manager().get(sim_id)
        if sim_info is None:
            network._log("interaction_sync: sim {} not in this world".format(sim_id))
            return
        sim = sim_info.get_sim_instance()
        if sim is None or getattr(sim, "si_state", None) is None:
            network._log("interaction_sync: sim {} not on this lot".format(sim_id))
            return
        # 目标对象（可能是对象/Sim）
        target = None
        if target_id:
            target = services.object_manager().get(target_id)
            if target is None:
                target = services.sim_info_manager().get(target_id)
                if target is not None:
                    target = target.get_sim_instance()
                    if target is None:
                        # 2026-11-28 (ticket #6): chat/affection at a Sim who isn't on this lot was
                        # pushed with no target, refused, and retried 3x every time it came in.
                        network._log("interaction_sync: {} on sim {} skipped - target Sim {} not on this lot".format(
                            guid, sim_id, target_id))
                        return
            if target is None:
                target = _find_copy(sim, target_id, int(data.get("target_def") or 0))
        # 执行交互
        if isinstance(guid, int):
            aff = services.get_instance_manager(sims4.resources.Types.INTERACTION).get(guid)
        else:
            aff = guid
        if aff is None:
            network._log("interaction_sync: unknown interaction {}".format(guid))
            return
        if is_local_only(aff):
            network._log("interaction_sync: {} on sim {} skipped - the game runs it itself".format(
                getattr(aff, "__name__", aff), sim_id))
            return
        if target is None and target_id and not is_terrain_interaction(aff):
            aname = getattr(aff, "__name__", str(aff))
            if needs_object_target(aff):
                network._log("interaction_sync: {} on sim {} skipped - its target {} isn't on this PC".format(
                    aname, sim_id, target_id))
                return
            if time.time() - _no_target_told.get(aname, 0) > 300:
                _no_target_told[aname] = time.time()
                network._log("interaction_sync: target {} not found here - {} pushed without one".format(
                    target_id, aname))
        if target is None and is_terrain_interaction(aff):
            # 12-07 (Ruslan + dora): a fairy's "terrain_putdown_wings" (the game's own step when the wings
            # are put away) came with no target - a spot on the ground isn't sent - so the game raised
            # "'NoneType' object has no attribute 'transform'" into lastException, 3 retries each time.
            network._log("interaction_sync: {} on sim {} skipped - a spot on the ground isn't synced".format(
                getattr(aff, "__name__", aff), sim_id))
            return
        try:
            from crafting.crafting_interactions import StartCraftingMixin
            if isinstance(aff, type) and issubclass(aff, StartCraftingMixin):
                # the 'Cook...' picker: don't open a picker here - wait for the recipe (craft_recipe)
                _craft_start[sim_id] = (aff, target, time.time())
                return
        except Exception:
            pass
        if already_doing(sim, aff, target):
            _applied_ts[sim_id] = time.time()
            _dup_logged[0] += 1
            if _dup_logged[0] <= 20 or _dup_logged[0] % 50 == 0:
                network._log("interaction_sync: {} on sim {} skipped - already doing it here{} #{}".format(
                    getattr(aff, "__name__", aff), sim_id, " (the game's own next step)" if data.get("cont") else "",
                    _dup_logged[0]))
            return
        if target is not None and resolve_carer_conflict(sim, target, data.get("auto")) == "skip":
            _applied_ts[sim_id] = time.time()
            return
        if listen_without_station(aff, target):
            # 12-13: stereo off here - put it on the sender's station first (its states came with the action)
            changed = 0
            if data.get("tstates") and target is not None:
                try:
                    from multimod import object_state_sync
                    changed = object_state_sync.set_states(target, data["tstates"])
                except Exception as e:
                    network._log("interaction_sync: matching {}'s states failed: {}".format(target, e))
            if listen_without_station(aff, target):
                _applied_ts[sim_id] = time.time()
                network._log("interaction_sync: {} on sim {} skipped - the stereo is off here ({} state(s) matched)".format(
                    getattr(aff, "__name__", aff), sim_id, changed))
                return
            network._log("interaction_sync: stereo {} put on the sender's station ({} state(s)) before {}".format(
                getattr(target, "id", target), changed, getattr(aff, "__name__", aff)))
        if posture_not_ready(sim, aff):
            tries = int(data.get("_tries", 0)) + 1
            if tries <= RETRIES:
                _retry.append((time.time() + RETRY_AFTER, dict(data, _tries=tries)))
            network._log("interaction_sync: {} on sim {} waits - the Sim has no posture yet ({})".format(
                getattr(aff, "__name__", aff), sim_id, "try again in {:.0f} s".format(RETRY_AFTER)
                if tries <= RETRIES else "dropped after {} tries".format(RETRIES)))
            return
        if nothing_to_serve(aff, target):       # before the push: its states stay as they are here
            _applied_ts[sim_id] = time.time()
            network._log("interaction_sync: {} on sim {} skipped - no food in {} on this PC".format(
                getattr(aff, "__name__", aff), sim_id, getattr(target, "id", target)))
            return
        carry = None
        if data.get("carry"):
            carry = services.object_manager().get(int(data["carry"])) or _find_copy(
                sim, int(data["carry"]), int(data.get("carry_def") or 0))
            if carry is not None and (carry is target or getattr(carry, "is_sim", False) or _held_by_other(carry, sim)):
                carry = None
        how = ""
        res = push(sim, aff, target, carry)
        if state_refusal(res) and data.get("tstates") and target is not None and not getattr(target, "is_sim", False):
            # 12-12: the other PC's plate / toilet / book was in another state than the sender's (eat refused
            # 421 of 430 times: "Consumable != Consumable_Empty"). Their states as the action began, then again.
            try:
                from multimod import object_state_sync
                changed = object_state_sync.set_states(target, data["tstates"])
            except Exception as e:
                changed = 0
                network._log("interaction_sync: matching {}'s states failed: {}".format(target, e))
            if changed:
                res = push(sim, aff, target, carry)
                network._log("interaction_sync: {} state(s) of {} set like the sender's, {} again -> {}".format(
                    changed, getattr(target, "id", target), getattr(aff, "__name__", aff), bool(res)))
        if state_refusal(res) and unflush(aff, target):
            res, how = push(sim, aff, target, carry), " [toilet reset first]"
        elif out_already(res):
            res, how = push(sim, aff, target, carry, "starting"), " [already out here]"
        elif sim_differs(res):
            why = refusal_reason(res)[:60]
            res, how = push(sim, aff, target, carry, "owner_ok"), " [their game allowed it; here: {}]".format(why)
        _applied_ts[sim_id] = time.time()  # 回环抑制
        if res is None or bool(res) or not worth_retry(res):
            pass
        else:
            # fork 2026-10-26: refused right now (still picking the plate up, still walking...)
            # -> try again in a few seconds, up to 3 times (eat after the plate is in hand)
            tries = int(data.get("_tries", 0)) + 1
            if tries <= RETRIES:
                _retry.append((time.time() + RETRY_AFTER, dict(data, _tries=tries)))
        network._log("interaction_sync: applied {} on sim {} -> {}{}{}{}".format(
            aff, sim_id, bool(res) if res is not None else res, refusal_note(aff, res), how,
            " [carrying]" if carry is not None else ""))
    except Exception as e:
        if network is not None:
            try:
                # 12-13: say which action (after 30 received, "got" lines are sampled, so the name was lost)
                network._log("interaction_sync apply error: {} ({} on sim {}, target {})".format(
                    e, data.get("affordance"), data.get("sim_id"), data.get("target_id")))
            except Exception:
                pass


def tick(now=None):
    """Main thread: re-try actions the game refused a moment ago."""
    now = now or time.time()
    due = [m for t, m in _retry if t <= now]
    if not due:
        return
    _retry[:] = [(t, m) for t, m in _retry if t > now]
    for m in due:
        process_message(m)


@sims4.commands.Command('mp_cook_test', command_type=sims4.commands.CommandType.Live)
def mp_cook_test(sim_id=None, _connection=None):
    """Testing: start the first recipe a fridge offers on a Sim, like picking it in 'Cook...'."""
    import services
    sim = services.client_manager().get_first_client().active_sim
    sid = int(sim_id) if sim_id else int(sim.sim_info.id)
    from crafting.crafting_interactions import StartCraftingMixin
    found = []
    for obj in services.object_manager().get_valid_objects_gen():
        try:
            for aff in obj.super_affordances():
                if isinstance(aff, type) and issubclass(aff, StartCraftingMixin) and getattr(aff, "recipes", None):
                    found.append((aff, obj))
        except Exception:
            continue
    found.sort(key=lambda f: ("food" not in f[1].__class__.__name__.lower() and "fridge" not in str(f[0].__name__).lower()))
    if not found:
        network._log("cook test: nothing to cook with")
        return
    aff, obj = found[0]
    _craft_start[sid] = (aff, obj, time.time())
    network._log("cook test: {} at {} recipe {}".format(aff.__name__, obj.id, aff.recipes[0].__name__))
    _begin_craft(sid, int(aff.recipes[0].guid64))


# ---------------- 命令 ----------------
@sims4.commands.Command('mp_intsync', command_type=sims4.commands.CommandType.Live)
def mp_intsync(*args, _connection=None):
    global _running, _thread
    _out('S4OM interaction sync: {}'.format('on' if not _running else 'off'))
    if _running:
        _running = False
        if _thread is not None:
            _thread.join(timeout=2)
            _thread = None
    else:
        _running = True
        _thread = threading.Thread(target=_broadcast_loop, daemon=True)
        _thread.start()
    _out('mp_intsync: interaction sync {}'.format('on' if _running else 'off'), _connection)


def start():
    """随 mp_sync 自动带起（幂等）"""
    global _running, _thread
    if _running:
        return
    _running = True
    _thread = threading.Thread(target=_broadcast_loop, daemon=True)
    _thread.start()


def stop():
    global _running
    _running = False
