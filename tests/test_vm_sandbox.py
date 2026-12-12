"""Unit tests for the Space Race Python-subset VM AST linter and sandbox executor."""
from pathlib import Path
import pytest

from sim_twin.vm_sandbox import SpaceRaceVM, VmCompileError, VmRuntimeError, lint_vm_source

FLIGHT_SW = Path(__file__).resolve().parent.parent / "flight_sw"


def test_all_flight_sw_scripts_pass_strict_lint() -> None:
    expected = {
        "ascent_universal.py": "step",
        "booster_asds.py": "step",
        "reentry_lifting.py": "step",
        "powered_descent_univ.py": "step",
        "docking_cw.py": "step",
        "site_fdir_universal.py": "step_site",
    }
    for fname, entry in expected.items():
        src = (FLIGHT_SW / fname).read_text(encoding="utf-8")
        issues = lint_vm_source(src, expected_entry=entry)
        assert issues == [], f"{fname} failed VM lint: {issues}"


def test_forbidden_vm_syntax_rejected() -> None:
    bad_samples = [
        "def step(telem, mem):\n    if mem.get('x') is None:\n        return {}\n",
        "def step(telem, mem):\n    try:\n        return {}\n    except Exception:\n        return {}\n",
        "from math import sin\ndef step(telem, mem):\n    return {'v': sin(1.0)}\n",
        "def step(telem, mem):\n    f = lambda x: x + 1\n    return {}\n",
        "def step(telem, mem):\n    return {'a': telem['apoapsis_m']}\n",
        "def step(telem, mem):\n    x = 2\n    x **= 3\n    return {}\n",
        "def step(telem, mem):\n    try:\n        return {}\n    except* Exception:\n        return {}\n",
    ]
    for src in bad_samples:
        issues = lint_vm_source(src, expected_entry="step")
        assert len(issues) > 0, f"Expected lint failure for:\n{src}"


def test_vm_enforces_op_and_memory_budgets() -> None:
    infinite_loop = "def step(telem, mem):\n    x = 0\n    while x < 100000:\n        x += 1\n    return {}\n"
    vm = SpaceRaceVM(infinite_loop, entry="step", track_ops=True)
    with pytest.raises(VmRuntimeError, match="op budget"):
        vm.call({}, {})

    huge_mem = "def step_site(telem, mem):\n    mem['blob'] = 'A' * 20000\n    return {}\n"
    vm_site = SpaceRaceVM(huge_mem, entry="step_site", track_ops=True)
    with pytest.raises(VmRuntimeError, match="mem size"):
        vm_site.call({}, {})
