"""Explicit state machines for RMW Eye. Start with catalog.py (the
declarations) and core.py (what a declaration means).

    from state_machines import machines
    machines.get("task").next_states("in_progress")   # where it may go
    machines.get("asset_mirror").can("failed", "pending")
"""

from . import catalog  # noqa: F401 - registers every machine
from . import core as machines
from .core import Machine, all_machines, for_column, get
from .observe import IllegalTransition, install, violations

__all__ = ["Machine", "IllegalTransition", "all_machines", "for_column", "get", "install", "machines", "violations"]
