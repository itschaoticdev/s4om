# -*- coding: utf-8 -*-
"""Money sync: a joiner coming from the main menu keeps the host's funds until its household loads and
never sends its save file's funds over them (12-13 Ruslan/Inna: host +3838 out of nothing).
Run:  python tools/money_hold_test.py   (Python 3.7)"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


t._install_game_stubs()
sys.path.insert(0, t.SRC)
import services  # noqa: E402  (stub)
from multimod import network, money_sync as m  # noqa: E402

logs, sent = [], []
network._log = logs.append
network._broadcast = sent.append
network._send_json = lambda sock, p: sent.append(p)
network._client_socket = object()


class Funds(object):
    def __init__(self, money):
        self.money = money

    def add(self, n, reason):
        self.money += n

    def try_remove(self, n, reason, require_full_amount=True):
        self.money -= n


class HH(object):
    def __init__(self, money):
        self.funds = Funds(money)


state = {"hh": None, "menu": True}


def active_household():
    if state["menu"]:
        raise AttributeError("'NoneType' object has no attribute 'client_manager'")
    return state["hh"]


services.active_household = active_household

print("-- pure")
check("host may always send", m.may_send(True, 5, True))
check("joiner waiting for the host: no", not m.may_send(False, None, True))
check("joiner holding host funds: no", not m.may_send(False, 100, False))
check("joiner synced: yes", m.may_send(False, None, False))

print("-- joiner at the main menu")
network._is_host = False
m.reset(False)
m.process_message({"type": "money_sync", "funds": 267397})
check("host funds kept, not dropped", m._pending == 267397)
check("no 'money sync error' logged", not any("error" in str(x) for x in logs))
m._broadcast_funds()
check("nothing sent while at the menu", sent == [])

print("-- the household loads with the save's funds")
state["menu"] = False
state["hh"] = HH(271235)
m._broadcast_funds()
check("host funds applied: 271235 -> 267397", state["hh"].funds.money == 267397)
check("pending cleared", m._pending is None and not m._await_host)
check("the stale 271235 was NOT sent", not any(p.get("funds") == 271235 for p in sent))
check("nothing sent at all (same as host)", sent == [])

print("-- a real change on the joiner still goes out")
state["hh"].funds.money += 62
m._broadcast_funds()
check("sent 267459", sent and sent[-1].get("funds") == 267459)

print("-- joiner already in a lot: waits for the host's first funds")
del sent[:]
m.reset(False)
m._broadcast_funds()
check("nothing sent before the host's funds", sent == [])
m.process_message({"type": "money_sync", "funds": 300000})
check("applied right away", state["hh"].funds.money == 300000 and m._pending is None)
m._broadcast_funds()
check("no echo of the host's value", sent == [])

print("-- host sends as before")
network._is_host = True
m.reset(True)
state["hh"].funds.money = 5000
m._broadcast_funds()
check("host sends after a reset", sent and sent[-1].get("funds") == 5000)

ok = all(res)
print("\n{}/{} passed".format(sum(res), len(res)))
sys.exit(0 if ok else 1)
