"""Static tripwire for the real-time input path.

Run it directly:

    python tools/perf/guard.py            # human output, exit 1 on violation
    python tools/perf/guard.py --json     # machine output for the harness
    python tools/perf/guard.py --discover # print every call it can see

Scope and limits are documented in protected_symbols.py. In short: this
catches an accidental new call in `ws_handler` - bare, dotted or chained -
an accidental new attribute read, and an accidental change to a frozen
helper's signature. It does not prove the path is non-blocking, and it must
never be described as if it did.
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


def target_repr(node):
    """Describe a call target or an attribute expression.

    Returns (kind, text):

      ("bare",    "press_key")
      ("dotted",  "ws.send_str")
      ("chained", "asyncio.get_running_loop().run_in_executor")
      ("dynamic", None)   - the target is computed at runtime

    "()" marks the call inside a chain, so `a().b` and `a.b` never collide.
    """
    if isinstance(node, ast.Name):
        return "bare", node.id
    if isinstance(node, ast.Attribute):
        value = node.value
        if isinstance(value, ast.Name):
            return "dotted", value.id + "." + node.attr
        if isinstance(value, ast.Attribute):
            kind, text = target_repr(value)
            if kind in ("dotted", "chained"):
                return kind, text + "." + node.attr
            return "dynamic", None
        if isinstance(value, ast.Call):
            kind, text = target_repr(value.func)
            if kind in ("bare", "dotted", "chained"):
                return "chained", text + "()." + node.attr
            return "dynamic", None
    return "dynamic", None


def _target_hint(node):
    """A human-readable description of a call the guard cannot resolve."""
    if isinstance(node, ast.Subscript):
        return "subscript call (a callable looked up at runtime)"
    if isinstance(node, ast.Lambda):
        return "lambda call"
    if isinstance(node, ast.IfExp):
        return "conditional call"
    if isinstance(node, ast.Call):
        return "call of a call result"
    return "dynamic call"


def _record(store, name, lineno):
    """Remember the first line a name was seen on."""
    if name not in store:
        store[name] = lineno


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


def _call_targets(call):
    """The expression(s) a call actually invokes.

    A conditional callee such as `(held_mouse.add if down else
    held_mouse.discard)(b)` invokes one of two expressions, so both are
    returned and both are policed.
    """
    target = call.func
    if isinstance(target, ast.IfExp):
        return (target.body, target.orelse)
    return (target,)


def classify_calls(func):
    """Split every call inside func into the four shapes the guard polices.

    Returns (bare, dotted, chained, dynamic). The first three map a name to
    the first line it was seen on; dynamic is a list of (lineno, hint) for
    calls whose target is computed at runtime.
    """
    bare, dotted, chained = {}, {}, {}
    dynamic = []
    for call in collect_calls(func):
        for target in _call_targets(call):
            kind, name = target_repr(target)
            if kind == "bare":
                _record(bare, name, call.lineno)
            elif kind == "dotted":
                _record(dotted, name, call.lineno)
            elif kind == "chained":
                _record(chained, name, call.lineno)
            else:
                dynamic.append((call.lineno, _target_hint(target)))
    return bare, dotted, chained, dynamic


def classify_attribute_reads(func):
    """Attribute expressions that are read rather than called.

    An Attribute that is the callee of a Call is a call target, not a read.
    Everything else is a read: `msg.data`, `request.rel_url`, `slot.pad` and
    the method objects selected by a conditional expression.

    Returns (reads, dynamic). `reads` maps the dotted path to its first line;
    `dynamic` is a list of (lineno, hint) for reads with no static path.
    """
    call_targets = set()
    for call in collect_calls(func):
        if isinstance(call.func, ast.Attribute):
            call_targets.add(id(call.func))
    reads = {}
    dynamic = []
    for node in ast.walk(func):
        if not isinstance(node, ast.Attribute) or id(node) in call_targets:
            continue
        kind, name = target_repr(node)
        if kind == "dotted":
            _record(reads, name, node.lineno)
        else:
            dynamic.append((node.lineno, _target_hint(node.value)))
    return reads, dynamic


def find_dunder_attributes(func):
    """Every dunder attribute expression inside func, as (lineno, attr)."""
    out = []
    for node in ast.walk(func):
        if isinstance(node, ast.Attribute):
            attr = node.attr
            if attr.startswith("__") and attr.endswith("__"):
                out.append((node.lineno, attr))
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


def check_protected_function(func, rules, violations, notes, label=None):
    """Check one protected function against its registered allowlists.

    Every call and every attribute read inside `func` must be registered.
    Anything else is a violation - including a dotted call such as
    `FEATURES.dispatch(data)`, which the bare-name allowlist never saw.

    `rules` is one entry of ps.PROTECTED_FUNCTIONS.
    """
    label = label or func.name
    allowed_bare = rules["bare"]
    allowed_dotted = rules["dotted"]
    allowed_chained = rules["chained"]
    allowed_attributes = rules["attributes"]

    bare, dotted, chained, dynamic_calls = classify_calls(func)
    reads, dynamic_reads = classify_attribute_reads(func)

    # -- dunder attributes: never allowed, anywhere --------------------------
    for lineno, attr in find_dunder_attributes(func):
        violations.append(
            f"{label}: dunder attribute .{attr} at line {lineno}"
            " - the guard cannot see what it reaches"
        )

    # -- the calls themselves must all be registered --------------------------
    for kind, names, allowed in (
        ("bare-name", bare, allowed_bare),
        ("dotted", dotted, allowed_dotted),
        ("chained", chained, allowed_chained),
    ):
        for name, lineno in sorted(names.items(), key=lambda kv: (kv[1], kv[0])):
            if name in allowed:
                continue
            violations.append(
                f"{label}: unregistered {kind} call {name}() at line {lineno}"
                " - add it to tools/perf/protected_symbols.py with a reason"
            )

    for lineno, hint in dynamic_calls:
        violations.append(
            f"{label}: {hint} at line {lineno}"
            " - the guard cannot see what it calls"
        )

    # -- attribute reads must be registered too -------------------------------
    for name, lineno in sorted(reads.items(), key=lambda kv: (kv[1], kv[0])):
        if name in allowed_attributes:
            continue
        violations.append(
            f"{label}: unregistered attribute read {name} at line {lineno}"
            " - add it to tools/perf/protected_symbols.py with a reason"
        )

    for lineno, hint in dynamic_reads:
        violations.append(
            f"{label}: {hint} at line {lineno}"
            " - the guard cannot see what attribute it reads"
        )

    # -- forbidden callees: rejected outright, bare or dotted ---------------
    for call in collect_calls(func):
        for target in _call_targets(call):
            kind, name = target_repr(target)
            if name is None:
                continue
            if _forbidden(name):
                violations.append(
                    f"{label}: forbidden call {name}() at line {call.lineno}"
                )
            attr = name.rsplit(".", 1)[-1]
            if kind == "dotted":
                if attr in ps.FORBIDDEN_ATTRS and name not in ("asyncio.sleep",):
                    violations.append(
                        f"{label}: forbidden attribute call {name}() at line {call.lineno}"
                    )
            elif kind == "chained":
                if attr in ps.FORBIDDEN_ATTRS:
                    violations.append(
                        f"{label}: forbidden chained call .{attr}(...) at line {call.lineno}"
                    )

    # Every executor offload must target the default pool (None) or a named
    # executor, never a bare blocking call.
    for node in ast.walk(func):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "run_in_executor":
                if not node.args:
                    violations.append(
                        f"{label}: run_in_executor without an executor at line {node.lineno}"
                    )
                elif isinstance(node.args[0], ast.Constant) and node.args[0].value is None:
                    notes.append("run_in_executor uses the default pool (None)")
                elif isinstance(node.args[0], ast.Name):
                    notes.append(f"run_in_executor uses executor {node.args[0].id}")
                else:
                    violations.append(
                        f"{label}: run_in_executor with an unresolvable executor at line {node.lineno}"
                    )

    for required in rules.get("required", ()):
        if required not in bare:
            violations.append(
                f"{label}: required cleanup call {required}() is gone"
            )

    if rules.get("requires_receive_loop"):
        if not any(isinstance(n, ast.AsyncFor) for n in ast.walk(func)):
            violations.append(f"{label}: the 'async for msg in ws' receive loop is gone")

    notes.append(
        f"{label}: {len(bare)} bare, {len(dotted)} dotted and {len(chained)} chained calls"
        f" plus {len(reads)} attribute reads are registered"
    )

    return {
        "bare": sorted(bare),
        "dotted": sorted(dotted),
        "chained": sorted(chained),
        "attributes": sorted(reads),
    }


def check_hot_path(func, violations, notes):
    """Check the primary hot path. Kept as the named entry point."""
    return check_protected_function(
        func, ps.PROTECTED_FUNCTIONS[ps.HOT_PATH], violations, notes
    )


def run(server_path=SERVER_PATH):
    with open(server_path, "r", encoding="utf-8") as fh:
        source = fh.read()
    tree = ast.parse(source, filename=server_path)

    violations, notes = [], []
    seen = {
        "bare": [],
        "dotted": [],
        "chained": [],
        "attributes": [],
        "functions": {},
    }

    for name, rules in ps.PROTECTED_FUNCTIONS.items():
        func = find_function(tree, name)
        if func is None:
            violations.append(f"{name}() not found in {server_path}")
            seen["functions"][name] = {
                "bare": [], "dotted": [], "chained": [], "attributes": [],
            }
            continue
        detail = check_protected_function(func, rules, violations, notes, label=name)
        seen["functions"][name] = detail
        if name == ps.HOT_PATH:
            # The top-level keys keep their original meaning: the hot path.
            seen["bare"] = detail["bare"]
            seen["dotted"] = detail["dotted"]
            seen["chained"] = detail["chained"]
            seen["attributes"] = detail["attributes"]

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


def _discover(result):
    """Print every call and attribute read the guard can see."""
    rules = ps.PROTECTED_FUNCTIONS[ps.HOT_PATH]
    sections = (
        ("bare-name calls", "bare"),
        ("dotted calls", "dotted"),
        ("chained calls", "chained"),
        ("attribute reads", "attributes"),
    )
    for title, key in sections:
        print(f"{title}:")
        for name in result["seen"][key]:
            mark = "" if name in rules[key] else "   <-- UNREGISTERED"
            print(f"  {name}{mark}")
    for fname, detail in result["seen"]["functions"].items():
        if fname == ps.HOT_PATH:
            continue
        f_rules = ps.PROTECTED_FUNCTIONS[fname]
        print(f"{fname}:")
        for title, key in sections:
            print(f"  {title}:")
            for name in detail[key]:
                mark = "" if name in f_rules[key] else "   <-- UNREGISTERED"
                print(f"    {name}{mark}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Static tripwire for server.py's input path")
    ap.add_argument("--server", default=SERVER_PATH)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--discover", action="store_true", help="print every call seen")
    args = ap.parse_args(argv)

    result = run(args.server)

    if args.discover:
        _discover(result)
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
