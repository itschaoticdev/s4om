# -*- coding: utf-8 -*-
"""Find game APIs the mod uses that don't exist in the game (decompiled scripts in gamefiles/src).

Bugs found this way's cousins on 2026-10-26: InteractionContext.PRIORITY_MEDIUM, zone.object_manager
.get_objects(), FamilyFunds.set(), int(FamilyFunds) - each silently broke a whole feature.

Checks every `x.name` attribute the mod uses and every `from game.module import name`, against
names defined anywhere in the game scripts (def / class / assignment / enum member / property).
Prints the names the game never defines - each is a suspect to read by hand.
python tools/api_audit.py
"""
import ast
import builtins
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "src", "multimod")
GAME = r"C:\simlink\gamefiles\src"

# names that come from Python itself, our own modules, or the native layer (not in .py)
PY_NAMES = set(dir(builtins)) | set(dir(str)) | set(dir(dict)) | set(dir(list)) | set(dir(set)) | \
    set(dir(int)) | set(dir(float)) | set(dir(bytes)) | set(dir(tuple)) | set(dir(object))
STDLIB = ("os", "sys", "json", "time", "threading", "socket", "struct", "hashlib", "hmac", "zlib",
          "random", "re", "queue", "glob", "base64", "collections", "itertools", "functools", "math",
          "ctypes", "traceback", "uuid", "select", "ssl", "pickle", "gzip", "shutil", "tempfile",
          "datetime", "io", "urllib", "secrets", "binascii", "errno", "platform", "inspect", "types",
          "importlib", "string", "copy", "weakref", "enum", "contextlib", "subprocess", "zipfile", "csv")


def game_names():
    names = set()
    pat = re.compile(r"^\s*(?:def|class)\s+(\w+)|^\s*(\w+)\s*[:=]|self\.(\w+)\s*=|\b(\w+)\s*=\s*\w*Tunable",
                     re.M)
    for root, _d, files in os.walk(GAME):
        for fn in files:
            if fn.endswith(".py"):
                try:
                    s = open(os.path.join(root, fn), encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                for m in pat.finditer(s):
                    names.update(x for x in m.groups() if x)
                names.update(re.findall(r'"(\w+)"', s))          # tuned / enum names in strings
                names.add(fn[:-3])
            names.add(os.path.basename(root))
    return names


def mod_names():
    own, uses = set(), {}
    for fn in sorted(os.listdir(SRC)):
        if not fn.endswith(".py"):
            continue
        path = os.path.join(SRC, fn)
        tree = ast.parse(open(path, encoding="utf-8").read())
        own.add(fn[:-3])
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                own.add(node.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                own.add(node.id)
            elif isinstance(node, ast.arg):
                own.add(node.arg)
            elif isinstance(node, ast.Attribute):
                if isinstance(node.ctx, ast.Store):
                    own.add(node.attr)
                base = node.value
                root = base.id if isinstance(base, ast.Name) else None
                if root in STDLIB or root in ("network", "lobby", "self"):
                    continue
                uses.setdefault(node.attr, set()).add("{}:{}".format(fn, node.lineno))
            elif isinstance(node, ast.ImportFrom) and node.module and not node.module.startswith("multimod"):
                if node.module.split(".")[0] in STDLIB:
                    continue
                for a in node.names:
                    uses.setdefault(a.name, set()).add("{}:{} (import from {})".format(fn, node.lineno, node.module))
    return own, uses


def main():
    g = game_names()
    own, uses = mod_names()
    bad = {n: w for n, w in uses.items() if n not in g and n not in own and n not in PY_NAMES
           and not n.startswith("__")}
    for n in sorted(bad):
        print("{:40} {}".format(n, ", ".join(sorted(bad[n])[:4])))
    print("\n{} names the game never defines (of {} used)".format(len(bad), len(uses)))


if __name__ == "__main__":
    sys.exit(main())
