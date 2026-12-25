# 12-24: actions the other PC's game refused - the carried object goes along, the reason is always logged, and the
# common refusals get their own answer (toilet, book already out, the Sim's buffs/mood differ).
import collections, importlib.util, os, sys, types
for m in ("sims4", "sims4.commands", "sims4.resources", "multimod", "multimod.network", "multimod.object_state_sync", "services",
          "interactions", "interactions.context", "interactions.priority", "interactions.aop",
          "event_testing", "event_testing.results"):
    sys.modules.setdefault(m, types.ModuleType(m))
M = sys.modules
M["sims4.commands"].Command = lambda *a, **k: (lambda f: f)
M["sims4.commands"].CommandType = types.SimpleNamespace(Live=0, Cheat=1, Automation=2, DebugOnly=3)
M["sims4"].commands, M["sims4"].resources = M["sims4.commands"], M["sims4.resources"]
M["sims4.resources"].Types = types.SimpleNamespace(INTERACTION=1)
M["multimod"].network, M["multimod"].object_state_sync = M["multimod.network"], M["multimod.object_state_sync"]
logs = []
M["multimod.network"]._log = logs.append
M["multimod.network"]._is_host = False
M["multimod.object_state_sync"].set_states = lambda obj, st: 0


class R:
    def __init__(self, ok, why=""):
        self.ok, self.why = ok, why

    def __bool__(self):
        return self.ok

    def __str__(self):
        return self.why


R.TRUE = R(True)


class ER(collections.namedtuple("E", "test_result execute_result")):
    def __bool__(self):
        return bool(self.test_result) and bool(self.execute_result)


M["event_testing.results"].TestResult, M["event_testing.results"].EnqueueResult = R, ER


class Ctx:
    SOURCE_SCRIPT = 1

    def __init__(self, sim, source, priority, insert_strategy=None, carry_target=None):
        self.sim, self.carry_target = sim, carry_target


M["interactions.context"].InteractionContext = Ctx
M["interactions.context"].QueueInsertStrategy = types.SimpleNamespace(NEXT=1)
M["interactions.priority"].Priority = types.SimpleNamespace(High=1)
queued = []


class AOP:                      # tests like the game: once now, once more when its turn comes (on the instance)
    def __init__(self, aff, target, sa, si):
        self.aff, self.target = aff, target

    def test(self, ctx, **p):
        def get_participants(carry_target=None, **k):       # like event_testing/resolver.py get_participants
            return carry_target
        try:
            get_participants(carry_target=ctx.carry_target, **p)
        except TypeError as e:
            return R(False, "Exception: {}".format(e))
        return self.aff.check(self.target, ctx, p)

    def interaction_factory(self, ctx):
        aop = self

        class Inst:
            def test(self, **p):
                p.setdefault("carry_target", ctx.carry_target)
                return aop.aff.check(aop.target, ctx, p)
        r = R(True)
        r.interaction = Inst()
        return r

    @staticmethod
    def execute_interaction(inter):
        queued.append(inter)
        return R(True)

    def test_and_execute(self, ctx, **p):
        t_ = self.test(ctx, **p)
        return ER(t_, self.execute_interaction(self.interaction_factory(ctx).interaction) if t_ else None)


M["interactions.aop"].AffordanceObjectPair = AOP
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("multimod.interaction_sync", os.path.join(here, "..", "src", "multimod", "interaction_sync.py"))
isy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(isy)
isy.network = M["multimod.network"]
ok = 0


def t(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        print("\n".join(logs[-4:]))
        sys.exit(1)
    ok += 1


class Obj:
    def __init__(self, oid, d=5, parent=None):
        self.id, self.definition, self.parent, self.is_sim = oid, types.SimpleNamespace(id=d), parent, False


class Sim:
    is_sim, id, posture = True, 7, object()
    sim_info = types.SimpleNamespace(id=7)

    def __init__(self):
        self.si_state, self.queue, self.inventory_component = [], [], []

    def push_super_affordance(self, aff, target, ctx):
        return AOP(aff, target, aff, None).test_and_execute(ctx)


sim = Sim()
objs, affs = {}, {}
S = M["services"]
S.sim_info_manager = lambda: types.SimpleNamespace(get=lambda i: types.SimpleNamespace(get_sim_instance=lambda: sim) if i == 7 else None)
S.object_manager = lambda: types.SimpleNamespace(get=objs.get, get_valid_objects_gen=lambda: iter(objs.values()))
S.get_instance_manager = lambda k: types.SimpleNamespace(get=affs.get)
isy._get_my_sim = lambda: None


def aff(name, guid, check):
    affs[guid] = type(name, (), {"guid64": guid, "check": staticmethod(check)})


def run(guid, **data):
    queued[:], logs[:], isy._retry[:] = [], [], []
    isy.process_message(dict({"sim_id": 7, "affordance": guid, "target_id": 50}, **data))
    return logs[-1]


objs[50], objs[60] = Obj(50), Obj(60)
NOT = "Object failed state check: no target object found!"
aff("sink_washDish_After_Eat_Counter", 1, lambda tg, c, p: R(True) if c.carry_target is objs[60] else R(False, NOT))
line = run(1)
t("dish without what is carried: refused with the game's reason", "-> False" in line and NOT in line)
line = run(1, carry=60, carry_def=5)
t("dish with it: queued, and still passes when its turn comes", "-> True" in line and "[carrying]" in line and queued[0].test())
t("nothing left to retry", not isy._retry)
objs[60].parent = types.SimpleNamespace(is_sim=True)
t("a plate in someone else's hands is left alone", "-> False" in run(1, carry=60, carry_def=5) and not queued)
objs[60].parent = None
aff("bed_sleep", 2, lambda tg, c, p: R(False, "Bob doesn't have any buff in whitelist"))
line = run(2)
t("buffs differ: the owner's game allowed it -> plays, now and when its turn comes", "-> True" in line and "their game allowed it" in line and queued[0].test())
aff("book_read_browse", 3, lambda tg, c, p: R(True) if p.get("interaction_starting") else R(False, "Interaction is not valid from the world."))
line = run(3)
t("book already out: read", "-> True" in line and queued[0].test())
aff("cook_picker", 4, lambda tg, c, p: R(False, "This picker SI has no valid choices nor fallback."))
t("hopeless: no retries", "-> False" in run(4) and not isy._retry)
aff("chat", 5, lambda tg, c, p: R(False, "Target is being held by another Sim."))
t("can pass in a moment: retried", "-> False" in run(5) and len(isy._retry) == 1)

# toilet: flushing already here
V = lambda n: type(n, (), {})
un, fl = V("Flushed_Unflushed"), V("Flushed_Flushing")
st = V("Flushed")
st.values = (fl, un)


class Toilet(Obj):
    def __init__(self, oid):
        Obj.__init__(self, oid)
        self.cur, self.state_component = fl, {st: fl}

    def get_state(self, s):
        return self.cur

    def set_state(self, s, v, from_sync=False):
        assert from_sync
        self.cur = v


objs[50] = Toilet(50)
aff("toilet-flush", 6, lambda tg, c, p: R(True) if tg.cur is un else R(False, "Object failed state check: toilet.Flushed == Flushed_Unflushed (current value: Flushed_Flushing)"))
line = run(6, tstates={"1": 2})
t("toilet already flushing here: reset, then the Sim flushes it", "-> True" in line and "toilet reset" in line)
aff("toilet-sit", 7, lambda tg, c, p: R(False, "Object failed state check: toilet.Dirty == Clean"))
objs[50].cur = fl
t("only the flush does that", "-> False" in run(7) and objs[50].cur is fl)

# 12-24 derek: a serving from a pizza oven that is empty on this PC
class Grab:
    pass


M["crafting"] = types.ModuleType("crafting")
M["crafting.crafting_interactions"] = types.SimpleNamespace(GrabServingSuperInteraction=Grab, StartCraftingMixin=type("SCM", (), {}))
set_calls = []
M["multimod.object_state_sync"].set_states = lambda obj, st: set_calls.append(st) or 5


class Oven(Obj):
    def __init__(self, oid, recipe):
        Obj.__init__(self, oid)
        self.crafting_component, self.process = object(), recipe and types.SimpleNamespace(recipe=recipe)

    def get_crafting_process(self):
        return self.process


affs[8] = type("pizzaOven_Grab", (Grab,), {"guid64": 8, "check": staticmethod(
    lambda tg, c, p: R(True) if set_calls else R(False, "Object failed state check: oven.Progress == Finished"))})
objs[50] = Oven(50, None)
line = run(8, tstates={"1": 2})
t("empty oven here: no serving, its states untouched, no retry", "no food in 50" in line and not queued and not set_calls and not isy._retry)
objs[50].process = types.SimpleNamespace(recipe=None)
t("a cooking process without a recipe: the same", "no food in 50" in run(8, tstates={"1": 2}) and not queued and not set_calls)
objs[50] = Oven(50, "pizza")
line = run(8, tstates={"1": 2})
t("oven with a pizza here: states matched, serving taken", "-> True" in line and set_calls and len(queued) == 1)
aff("oven_Clean", 9, lambda tg, c, p: R(True))
objs[50] = Oven(50, None)
t("empty oven: other actions still go through", "-> True" in run(9) and len(queued) == 1)
objs[50] = Obj(50)

# sender side
SI = lambda **k: types.SimpleNamespace(**k)
t("carried: sent when it isn't the target", isy.carried_object(SI(carry_target=objs[60], target=objs[50])) == (60, 5))
t("carried: not when it is the target, a Sim, or nothing", isy.carried_object(SI(carry_target=objs[60], target=objs[60])) is None
  and isy.carried_object(SI(carry_target=sim, target=None)) is None and isy.carried_object(SI(carry_target=None)) is None and isy.carried_object(SI()) is None)
sent = []
N = M["multimod.network"]
N._is_host, N._broadcast, N._client_socket = True, sent.append, None
isy._carry_of[(1, 50)] = (60, 5)
isy._broadcast_interaction(7, (1, 50))
isy._broadcast_interaction(7, (2, 50))
t("the message says what is carried", sent[0]["carry"] == 60 and sent[0]["carry_def"] == 5 and "carry" not in sent[1])
print("%d/%d passed" % (ok, ok))
