"""Strict Space Race Python-Subset VM AST Linter & Instrumented Sandbox Executor.

Enforces every grammar, builtin, memory, recursion, collection, and op-budget rule from
/docs/flight-vm so scripts verified locally compile cleanly on the match server with $0 waste.
"""
from __future__ import annotations

import ast
import json
import math
import sys
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from .constants import (
    FLIGHT_VM_MAX_MEM_BYTES,
    FLIGHT_VM_MAX_OPS_FLIGHT,
    FLIGHT_VM_MAX_OPS_STEP,
    SITE_VM_MAX_MEM_BYTES,
    SITE_VM_MAX_OPS_TICK,
    VM_MAX_COLLECTION_LEN,
    VM_MAX_RECURSION,
    VM_MAX_SOURCE_BYTES,
)

FORBIDDEN_NODES = (
    ast.Lambda,
    ast.ClassDef,
    ast.Try,
    ast.TryStar,
    ast.With,
    ast.AsyncWith,
    ast.AsyncFor,
    ast.AsyncFunctionDef,
    ast.Await,
    ast.Global,
    ast.Nonlocal,
    ast.Delete,
    ast.Assert,
    ast.Yield,
    ast.YieldFrom,
    ast.Tuple,
)
FORBIDDEN_CMP_OPS = (ast.Is, ast.IsNot)
FORBIDDEN_AUG_OPS = (ast.FloorDiv, ast.Mod, ast.Pow, ast.BitAnd, ast.BitOr, ast.BitXor, ast.LShift, ast.RShift)

# Pre-solved helper keys intentionally OMITTED from flight telem (/docs/flight-vm Section 2.1)
FORBIDDEN_PRECOMPUTED_FLIGHT_KEYS = frozenset({
    "apoapsis_m",
    "periapsis_m",
    "target_orb_vel_ms",
    "max_accel_ms2",
    "twr_local",
    "stopping_dist_m",
    "mars_retro_required",
})


class VmCompileError(Exception):
    def __init__(self, issues: List[str]):
        self.issues = issues
        super().__init__("; ".join(issues))


class VmRuntimeError(Exception):
    pass


def _clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else (hi if x > hi else x)


class _SafeMath:
    pi = math.pi
    e = math.e
    tau = math.tau
    fabs = staticmethod(math.fabs)
    sqrt = staticmethod(math.sqrt)
    sin = staticmethod(math.sin)
    cos = staticmethod(math.cos)
    tan = staticmethod(math.tan)
    asin = staticmethod(math.asin)
    acos = staticmethod(math.acos)
    atan = staticmethod(math.atan)
    atan2 = staticmethod(math.atan2)
    hypot = staticmethod(math.hypot)
    exp = staticmethod(math.exp)
    log = staticmethod(math.log)
    log10 = staticmethod(math.log10)
    pow = staticmethod(math.pow)
    floor = staticmethod(math.floor)
    ceil = staticmethod(math.ceil)
    radians = staticmethod(math.radians)
    degrees = staticmethod(math.degrees)
    isnan = staticmethod(math.isnan)
    isinf = staticmethod(math.isinf)


def _safe_import(name: str, globals_: Any = None, locals_: Any = None, fromlist: Any = (), level: int = 0) -> Any:
    if name != "math" or fromlist or level != 0:
        raise VmRuntimeError(f"Forbidden import: {name}")
    return _SafeMath


VM_BUILTINS: Dict[str, Any] = {
    "__import__": _safe_import,
    "abs": abs,
    "fabs": math.fabs,
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "atan2": math.atan2,
    "hypot": math.hypot,
    "exp": math.exp,
    "log": math.log,
    "log10": math.log10,
    "pow": pow,
    "floor": math.floor,
    "ceil": math.ceil,
    "round": round,
    "radians": math.radians,
    "degrees": math.degrees,
    "clamp": _clamp,
    "min": min,
    "max": max,
    "sum": sum,
    "len": len,
    "int": int,
    "float": float,
    "bool": bool,
    "isnan": math.isnan,
    "isinf": math.isinf,
    "range": range,
    "True": True,
    "False": False,
    "None": None,
}


def lint_vm_source(source: str, expected_entry: str = "step") -> List[str]:
    """Static AST linter matching Space Race Python-subset VM rules."""
    errs: List[str] = []
    raw_bytes = len(source.encode("utf-8"))
    if raw_bytes > VM_MAX_SOURCE_BYTES:
        errs.append(f"Source exceeds {VM_MAX_SOURCE_BYTES} bytes ({raw_bytes} B)")

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"SyntaxError at line {exc.lineno}: {exc.msg}"]

    has_entry = False
    for top in tree.body:
        if isinstance(top, ast.FunctionDef) and top.name == expected_entry:
            has_entry = True
            if len(top.args.args) != 2:
                errs.append(f"Line {top.lineno}: def {expected_entry}(telem, mem) must take exactly 2 arguments")

    if not has_entry:
        errs.append(f"Missing top-level entry point: def {expected_entry}(telem, mem):")

    for node in ast.walk(tree):
        if isinstance(node, FORBIDDEN_NODES):
            errs.append(f"Line {getattr(node, 'lineno', '?')}: unsupported VM syntax {type(node).__name__}")
        elif isinstance(node, ast.Compare) and any(isinstance(op, FORBIDDEN_CMP_OPS) for op in node.ops):
            errs.append(f"Line {node.lineno}: use == None / != None instead of is / is not")
        elif isinstance(node, ast.AugAssign) and isinstance(node.op, FORBIDDEN_AUG_OPS):
            errs.append(f"Line {node.lineno}: augmented {type(node.op).__name__} is not supported")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name != "math":
                    errs.append(f"Line {node.lineno}: only 'import math' is permitted (got '{alias.name}')")
        elif isinstance(node, ast.ImportFrom):
            errs.append(f"Line {node.lineno}: 'from ... import' not permitted; use 'import math'")
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            if expected_entry == "step" and node.slice.value in FORBIDDEN_PRECOMPUTED_FLIGHT_KEYS:
                errs.append(
                    f"Line {node.lineno}: key '{node.slice.value}' is intentionally omitted from raw flight telem"
                )
    return errs


def _check_collection_sizes(obj: Any, depth: int = 0) -> None:
    if depth > VM_MAX_RECURSION:
        raise VmRuntimeError("Collection nesting exceeds max recursion depth")
    if isinstance(obj, (list, tuple)):
        if len(obj) > VM_MAX_COLLECTION_LEN:
            raise VmRuntimeError(f"List length {len(obj)} exceeds VM limit {VM_MAX_COLLECTION_LEN}")
        for item in obj:
            _check_collection_sizes(item, depth + 1)
    elif isinstance(obj, dict):
        if len(obj) > VM_MAX_COLLECTION_LEN:
            raise VmRuntimeError(f"Dict length {len(obj)} exceeds VM limit {VM_MAX_COLLECTION_LEN}")
        for k, v in obj.items():
            _check_collection_sizes(k, depth + 1)
            _check_collection_sizes(v, depth + 1)


@dataclass
class VmExecutionStats:
    total_calls: int = 0
    total_ops: int = 0
    max_ops_single_call: int = 0
    max_mem_bytes: int = 0


class SpaceRaceVM:
    """Deterministic Python-subset sandbox enforcing ops, mem, recursion, and raw-telem rules."""

    def __init__(self, source: str, entry: str = "step", track_ops: bool = True) -> None:
        issues = lint_vm_source(source, expected_entry=entry)
        if issues:
            raise VmCompileError(issues)

        self.source = source
        self.entry = entry
        self.track_ops = track_ops
        self.max_ops_call = FLIGHT_VM_MAX_OPS_STEP if entry == "step" else SITE_VM_MAX_OPS_TICK
        self.max_ops_total = FLIGHT_VM_MAX_OPS_FLIGHT if entry == "step" else 10**9
        self.max_mem_bytes = FLIGHT_VM_MAX_MEM_BYTES if entry == "step" else SITE_VM_MAX_MEM_BYTES
        self.stats = VmExecutionStats()

        self._namespace: Dict[str, Any] = {"__builtins__": dict(VM_BUILTINS)}
        try:
            code = compile(source, f"<vm:{entry}>", "exec")
            exec(code, self._namespace)
        except Exception as exc:
            raise VmCompileError([f"Compile/init error: {exc}"]) from exc

        fn = self._namespace.get(entry)
        if not callable(fn):
            raise VmCompileError([f"Entry point '{entry}' is not callable"])
        self._fn: Callable[[Dict[str, Any], Dict[str, Any]], Any] = fn

    def call(self, telem: Dict[str, Any], mem: Dict[str, Any]) -> Dict[str, Any]:
        call_ops = 0
        max_depth = 0
        base_depth = 0

        def _tracer(frame: Any, event: str, arg: Any) -> Any:
            nonlocal call_ops, max_depth, base_depth
            if frame.f_code.co_filename != f"<vm:{self.entry}>":
                return None
            if event == "call":
                depth = 0
                f = frame
                while f is not None and f.f_code.co_filename == f"<vm:{self.entry}>":
                    depth += 1
                    f = f.f_back
                if depth > VM_MAX_RECURSION:
                    raise VmRuntimeError(f"Recursion depth {depth} exceeds limit {VM_MAX_RECURSION}")
                if depth > max_depth:
                    max_depth = depth
                call_ops += 2
            elif event == "line":
                # Conservative approximation: ~4 VM bytecode ops per source line executed
                call_ops += 4
                if call_ops > self.max_ops_call:
                    raise VmRuntimeError(
                        f"Step op budget exceeded ({call_ops} > {self.max_ops_call})"
                    )
            return _tracer

        old_trace = sys.gettrace()
        try:
            if self.track_ops:
                sys.settrace(_tracer)
            result = self._fn(telem, mem)
        except VmRuntimeError:
            raise
        except Exception as exc:
            raise VmRuntimeError(f"{type(exc).__name__}: {exc}") from exc
        finally:
            if self.track_ops:
                sys.settrace(old_trace)

        if not isinstance(result, dict):
            raise VmRuntimeError(f"{self.entry}() must return dict, got {type(result).__name__}")

        _check_collection_sizes(result)
        _check_collection_sizes(mem)
        try:
            mem_bytes = len(json.dumps(mem).encode("utf-8"))
        except Exception as exc:
            raise VmRuntimeError(f"mem is not JSON-serializable: {exc}") from exc

        if mem_bytes > self.max_mem_bytes:
            raise VmRuntimeError(f"mem size {mem_bytes} B exceeds limit {self.max_mem_bytes} B")

        self.stats.total_calls += 1
        self.stats.total_ops += call_ops
        self.stats.max_ops_single_call = max(self.stats.max_ops_single_call, call_ops)
        self.stats.max_mem_bytes = max(self.stats.max_mem_bytes, mem_bytes)
        if self.stats.total_ops > self.max_ops_total:
            raise VmRuntimeError(f"Total flight op budget exceeded ({self.stats.total_ops} > {self.max_ops_total})")

        return result
