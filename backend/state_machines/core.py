"""Explicit state machines: one declaration per lifecycle in the app.

Before this package every lifecycle (a task, a workflow stage, an asset
being mirrored, an approval request, ...) lived only in the code that
happened to assign its status column: ~140 assignment sites, no transition
table anywhere, the same two-state "ownership" machine re-declared in 13
provider packages. A `Machine` writes one lifecycle down once:

    states       every value the column may hold
    initial      the value(s) a new row starts in
    terminal     states nothing leaves
    transitions  {from: {to, ...}} as the code behaves today, or None when
                 any declared state may follow any other (derived/recomputed
                 columns, or lifecycles whose sources are not guarded yet)
    open         True when the values come from outside (a vendor's own
                 status, a Google Sheet): unknown values are expected
    bindings     the (model class name, column) pairs that carry it

Declarations live in catalog.py. observe.py watches the bound columns and
reports anything a declaration does not allow; it never blocks a write
unless a machine is explicitly opted into enforcement.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Optional

ANY = None   # transitions=ANY: every declared state may follow every other


def value_of(state) -> Optional[str]:
    """A column value as the plain string a Machine declares ('in_progress'
    for TaskStatus.IN_PROGRESS); None stays None."""
    if state is None:
        return None
    if isinstance(state, enum.Enum):
        state = state.value
    return str(state)


@dataclass(frozen=True)
class Verdict:
    ok: bool
    problem: Optional[str] = None      # "unknown_state" | "illegal_transition" | "leaves_terminal"
    detail: str = ""


OK = Verdict(True)


@dataclass(frozen=True)
class Machine:
    name: str
    description: str
    states: tuple
    initial: tuple = ()
    terminal: tuple = ()
    transitions: Optional[dict] = ANY
    open: bool = False
    nullable: bool = False
    bindings: tuple = ()
    notes: str = ""
    labels: dict = field(default_factory=dict)     # state -> label for people

    def __post_init__(self):
        known = set(self.states)
        for group, name in ((self.initial, "initial"), (self.terminal, "terminal")):
            unknown = set(group) - known
            if unknown:
                raise ValueError(f"{self.name}: {name} states not declared: {sorted(unknown)}")
        for src, targets in (self.transitions or {}).items():
            unknown = ({src} | set(targets)) - known
            if unknown:
                raise ValueError(f"{self.name}: transition uses undeclared states: {sorted(unknown)}")
            if src in self.terminal and set(targets) - {src}:
                raise ValueError(f"{self.name}: terminal state {src!r} has outgoing transitions")

    # ------------------------------------------------------------------ #
    def knows(self, state) -> bool:
        state = value_of(state)
        if state is None:
            return self.nullable
        return self.open or state in self.states

    def next_states(self, state) -> tuple:
        """Where `state` may go (itself excluded), in declaration order."""
        state = value_of(state)
        if state in self.terminal:
            return ()
        if self.transitions is ANY:
            return tuple(s for s in self.states if s != state)
        return tuple(s for s in self.states if s in self.transitions.get(state, ()) and s != state)

    def can(self, old, new) -> bool:
        return self.check(old, new).ok

    def check(self, old, new, *, old_known: bool = True) -> Verdict:
        """Is writing `new` over `old` allowed? `old_known=False`: the previous
        value was not loaded, so only `new` itself is checked. Writing the
        value a row already has is always fine."""
        old, new = value_of(old), value_of(new)
        if not self.knows(new):
            return Verdict(False, "unknown_state", f"{new!r} is not a state of {self.name}")
        if not old_known or old == new or new is None:
            return OK
        if old is None:
            if self.initial and new not in self.initial and not self.open:
                return Verdict(False, "illegal_transition", f"{self.name} starts in {new!r}, expected {list(self.initial)}")
            return OK
        if old in self.terminal:
            return Verdict(False, "leaves_terminal", f"{self.name}: {old!r} is terminal, got -> {new!r}")
        if self.transitions is ANY or old not in self.states or new not in self.states:
            return OK       # unspecified transitions, or an open machine's foreign value
        if new not in self.transitions.get(old, ()):
            return Verdict(False, "illegal_transition", f"{self.name}: {old!r} -> {new!r} is not declared")
        return OK

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "states": [{"value": s, "label": self.labels.get(s) or s.replace("_", " ").capitalize(),
                        "initial": s in self.initial, "terminal": s in self.terminal,
                        "next": list(self.next_states(s))} for s in self.states],
            "transitionsSpecified": self.transitions is not ANY,
            "open": self.open,
            "nullable": self.nullable,
            "bindings": [f"{model}.{column}" for model, column in self.bindings],
            "notes": self.notes,
        }


_REGISTRY: dict = {}


def register(machine: Machine) -> Machine:
    if machine.name in _REGISTRY:
        raise ValueError(f"state machine {machine.name!r} declared twice")
    _REGISTRY[machine.name] = machine
    return machine


def get(name: str) -> Machine:
    return _REGISTRY[name]


def all_machines() -> list:
    return list(_REGISTRY.values())


def for_column(model_name: str, column: str) -> Optional[Machine]:
    for machine in _REGISTRY.values():
        if (model_name, column) in machine.bindings:
            return machine
    return None
