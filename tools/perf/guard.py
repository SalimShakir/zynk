"""Static tripwire for the real-time input path.

Run it directly:

    python tools/perf/guard.py            # human output, exit 1 on violation
    python tools/perf/guard.py --json     # machine output for the harness
    python tools/perf/guard.py --discover # print every call it can see

Scope and limits are documented in protected_symbols.py. In short: this
catches an accidental new call in `ws_handler` and an accidental change to a
frozen helper's signature. It does not prove the path is non-blocking, and it
must never be described as if it did.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tools.perf import protected_symbols as ps  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SERVER_PATH = os.path.join(ROOT, "server.py")


def dotted_name(node):
    """Resolve Name / Attribute chains to 'a.b.c', or None when not static."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _forbidden(name):
    if name in ps.FORBIDDEN_EXACT:
        return True
    for prefix in ps.FORBIDDEN_PREFIXES:
        if name == prefix.rstrip(".") or name.startswith(prefix):
            return True
    return False


def find_function(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def collect_calls(func):
    """Every Call inside func, including nested defs and lambdas."""
    out = []
    for node in ast.walk(func):
        if isinstance(node, ast.Call):
            out.append(node)
    return out


def check_signature(func, expected, violations, notes):
    args = [a.arg for a in func.args.posonlyargs + func.args.args]
    # Drop `self` / `cls` style first parameters only when they are not named
    # in the expectation, so a plain function is compared as written.
    if expected and args and args[0] not in expected and len(args) - 1 == len(expected):
        args = args[1:]
    if args != expected:
        violations.append(
            f"signature of {func.name}() changed: expected {expected}, found {args}"
        )
    else:
        notes.append(f"signature {func.name}{tuple(expected)} unchanged")


def check_constants(tree, violations, notes):
    found = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    try:
                        found[target.id] = ast.literal_eval(node.value)
                    except Exception:
                        pass
    for name, expected in ps.CHECKED_CONSTANTS.items():
        if name not in found:
            violations.append(f"constant {name} is missing")
        elif found[name] != expected:
            violations.append(
                f"constant {name} changed: expected {expected!r}, found {found[name]!r}"
            )
        else:
            notes.append(f"constant {name} == {expected!r} unchanged")
    return found


def check_hot_path(func, violations, notes):
    calls = collect_calls(func)
    bare, dotted = set(), set()
    for call in calls:
        name = dotted_name(call.func)
        if name is None:
            # Chained call such as a().b(...); the only form we rely on is
            # run_in_executor, checked separately below.
            if isinstance(call.func, ast.Attribute) and call.func.attr in ps.FORBIDDEN_ATTRS:
                violations.append(
                    f"{ps.HOT_PATH}: forbidden chained call .{call.func.attr}(...) at line {call.lineno}"
                )
            continue
        if "." in name:
            dotted.add(name)
        else:
            bare.add(name)

        if _forbidden(name):
            violations.append(f"{ps.HOT_PATH}: forbidden call {name}() at line {call.lineno}")
        attr = name.rsplit(".", 1)[-1]
        if attr in ps.FORBIDDEN_ATTRS and name not in ("asyncio.sleep",):
            violations.append(f"{ps.HOT_PATH}: forbidden attribute call {name}() at line {call.lineno}")

        if "." not in name and name not in ps.ALLOWED_BARE_CALLS:
            violations.append(
                f"{ps.HOT_PATH}: unregistered bare-name call {name}() at line {call.lineno}"
                " - add it to tools/perf/protected_symbols.py with a reason"
            )

    # Every executor offload must target the default pool (None) or a named
    # executor, never a bare blocking call.
    for node in ast.walk(func):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "run_in_executor":
                if not node.args:
                    violations.append(
                        f"{ps.HOT_PATH}: run_in_executor without an executor at line {node.lineno}"
                    )
                elif isinstance(node.args[0], ast.Constant) and node.args[0].value is None:
                    notes.append("run_in_executor uses the default pool (None)")
                elif isinstance(node.args[0], ast.Name):
                    notes.append(f"run_in_executor uses executor {node.args[0].id}")
                else:
                    violations.append(
                        f"{ps.HOT_PATH}: run_in_executor with an unresolvable executor at line {node.lineno}"
                    )

    for required in ps.REQUIRED_HOT_PATH_CALLS:
        if required not in bare:
            violations.append(
                f"{ps.HOT_PATH}: required cleanup call {required}() is gone"
            )

    if not any(isinstance(n, ast.AsyncFor) for n in ast.walk(func)):
        violations.append(f"{ps.HOT_PATH}: the 'async for msg in ws' receive loop is gone")

    return {"bare": sorted(bare), "dotted": sorted(dotted)}


def run(server_path=SERVER_PATH):
    with open(server_path, "r", encoding="utf-8") as fh:
        source = fh.read()
    tree = ast.parse(source, filename=server_path)

    violations, notes = [], []
    hot = find_function(tree, ps.HOT_PATH)
    if hot is None:
        violations.append(f"{ps.HOT_PATH}() not found in {server_path}")
        seen = {"bare": [], "dotted": []}
    else:
        seen = check_hot_path(hot, violations, notes)

    for name, expected in ps.CHECKED_SIGNATURES.items():
        func = find_function(tree, name)
        if func is None:
            violations.append(f"frozen helper {name}() is missing")
        else:
            check_signature(func, expected, violations, notes)

    check_constants(tree, violations, notes)

    return {
        "ok": not violations,
        "server": os.path.relpath(server_path, ROOT),
        "violations": violations,
        "notes": notes,
        "seen": seen,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Static tripwire for server.py's input path")
    ap.add_argument("--server", default=SERVER_PATH)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--discover", action="store_true", help="print every call seen")
    args = ap.parse_args(argv)

    result = run(args.server)

    if args.discover:
        print("bare-name calls:")
        for name in result["seen"]["bare"]:
            mark = "" if name in ps.ALLOWED_BARE_CALLS else "   <-- UNREGISTERED"
            print(f"  {name}{mark}")
        print("dotted calls:")
        for name in result["seen"]["dotted"]:
            print(f"  {name}")
        return 0

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"guard: {result['server']}")
        print(f"  {len(result['notes'])} checks passed")
        for note in result["notes"]:
            print(f"    ok  {note}")
        if result["ok"]:
            print("  RESULT: hot path unchanged")
        else:
            for v in result["violations"]:
                print(f"    FAIL {v}")
            print(f"  RESULT: {len(result['violations'])} violation(s)")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
