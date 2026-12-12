"""CLI Space Race Python-subset VM static linter."""
from __future__ import annotations

import sys
from pathlib import Path

from sim_twin.vm_sandbox import lint_vm_source


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: uv run python tools/lint_vm.py <script_path> [step|step_site]")
        return 2
    path = Path(sys.argv[1])
    entry = sys.argv[2] if len(sys.argv) > 2 else ("step_site" if "site" in path.name else "step")
    issues = lint_vm_source(path.read_text(encoding="utf-8"), expected_entry=entry)
    if issues:
        for msg in issues:
            print(f"VM LINT ERROR ({path}): {msg}")
        return 1
    size_b = len(path.read_bytes())
    print(f"OK: {path} ({size_b} B / 24,576 B) passes Space Race Python-subset VM checks [{entry}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
