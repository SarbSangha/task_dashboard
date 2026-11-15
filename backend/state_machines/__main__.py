"""python -m state_machines [docs dir]
Writes state-machines.md (with a diagram per machine) and state-machines.json
from catalog.py. Needs no database. Default docs dir: ../docs."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from . import all_machines
from .core import ANY

HEADER = """# State machines

Generated from `backend/state_machines/catalog.py` by `python -m state_machines`. Do not edit by hand:
change the catalog and regenerate.

Every lifecycle in RMW Eye is declared there once. The server watches the bound columns
(`backend/state_machines/observe.py`) and logs any write a declaration does not allow; it blocks nothing
unless a machine is named in `STATE_MACHINE_ENFORCE`. Live view: `GET /api/state-machines`.

| Machine | States | Transitions | Columns |
|---|---|---|---|
"""


def _mermaid(machine) -> str:
    def node(state: str) -> str:
        return "s_" + "".join(ch if ch.isalnum() else "_" for ch in state)

    lines = ["```mermaid", "stateDiagram-v2"]
    for state in machine.states:
        lines.append(f'    state "{machine.labels.get(state) or state}" as {node(state)}')
    for state in machine.initial:
        lines.append(f"    [*] --> {node(state)}")
    for state in machine.states:
        for target in machine.next_states(state):
            lines.append(f"    {node(state)} --> {node(target)}")
    for state in machine.terminal:
        lines.append(f"    {node(state)} --> [*]")
    lines.append("```")
    return "\n".join(lines)


def render_markdown() -> str:
    machines = all_machines()
    out = [HEADER]
    for m in machines:
        kind = "open (vendor values)" if m.open else ("any to any (not specified)" if m.transitions is ANY else "specified")
        out.append(f"| [{m.name}](#{m.name}) | {len(m.states)} | {kind} | {len(m.bindings)} |\n")
    for m in machines:
        out.append(f"\n## {m.name}\n\n{m.description}\n\n")
        out.append("- **Columns:** " + ", ".join(f"`{model}.{column}`" for model, column in m.bindings) + "\n")
        out.append("- **States:** " + ", ".join(
            f"`{s}`" + (" (initial)" if s in m.initial else "") + (" (terminal)" if s in m.terminal else "")
            for s in m.states) + ("; null allowed" if m.nullable else "") + "\n")
        if m.notes:
            out.append(f"- **Notes:** {m.notes}\n")
        if m.transitions is ANY:
            out.append("\nTransitions are not specified: any declared state may follow any other"
                       + (", and values outside the list are expected.\n" if m.open else ".\n"))
        else:
            out.append("\n" + _mermaid(m) + "\n")
    return "".join(out)


def main(argv: list) -> int:
    target = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[2] / "docs"
    target.mkdir(parents=True, exist_ok=True)
    (target / "state-machines.md").write_text(render_markdown(), encoding="utf-8")
    (target / "state-machines.json").write_text(
        json.dumps({"machines": [m.to_dict() for m in all_machines()]}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8")
    print(f"wrote {target / 'state-machines.md'} and state-machines.json ({len(all_machines())} machines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
