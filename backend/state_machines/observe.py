"""Watch every bound status column and report what the declarations do not allow.

install() puts a SQLAlchemy "set" listener on each (model, column) a Machine
binds, so all ~140 places that assign a status are covered without editing
any of them. A write that breaks its machine is:

  * counted and logged once per distinct (machine, old, new) per process,
    as a WARNING on the "state_machines" logger, and shown by
    GET /api/state-machines;
  * never blocked ... unless the machine's name is in STATE_MACHINE_ENFORCE
    (comma-separated; empty by default), in which case the assignment raises
    IllegalTransition before anything is written.

STATE_MACHINE_MODE=off disables the listeners entirely.

Limits, by design (no behaviour or query change): the previous value is
used only when the row already has it loaded (an expired attribute is not
re-read just to check it), and bulk UPDATE statements do not pass through
attribute events.
"""

from __future__ import annotations

import logging
import os
import threading
from collections import Counter

from sqlalchemy import event, inspect as sa_inspect
from sqlalchemy.orm.attributes import NO_VALUE

from .core import Machine, all_machines, value_of

logger = logging.getLogger("state_machines")

_lock = threading.Lock()
_violations: Counter = Counter()        # (machine, problem, old, new, "Model.column") -> times seen
_installed: list = []                   # "Model.column" bound so far
_unbound: list = []                     # bindings whose model/column was not found


class IllegalTransition(ValueError):
    """Raised only for machines opted into STATE_MACHINE_ENFORCE."""


def _enforced() -> set:
    return {name.strip() for name in (os.getenv("STATE_MACHINE_ENFORCE") or "").split(",") if name.strip()}


def _listener(machine: Machine, where: str):
    def on_set(target, value, oldvalue, initiator):
        try:
            old_known = True
            old = oldvalue
            if oldvalue is NO_VALUE or getattr(oldvalue, "name", "") in ("NO_VALUE", "NEVER_SET"):
                state = sa_inspect(target)
                # A new object has no previous value; a loaded row whose
                # attribute is expired has one we must not go and fetch.
                old, old_known = None, bool(state.transient or state.pending)
            verdict = machine.check(old, value, old_known=old_known)
        except Exception:  # noqa: BLE001 - observing must never break a write
            return
        if verdict.ok:
            return
        key = (machine.name, verdict.problem, value_of(old) if old_known else "?", value_of(value), where)
        with _lock:
            first = key not in _violations
            _violations[key] += 1
        if first:
            logger.warning("state machine %s on %s: %s", machine.name, where, verdict.detail)
        try:
            # Durable log (persist.py): memory-only here, saved in the background.
            from . import persist
            saved_key = (key[0], key[1], "(new)" if key[2] is None else key[2],
                         "(null)" if key[3] is None else key[3], key[4])
            persist.record(saved_key, verdict.detail, target)
        except Exception:  # noqa: BLE001 - logging must never break a write
            pass
        if machine.name in _enforced():
            raise IllegalTransition(verdict.detail)
    return on_set


def install(base=None) -> dict:
    """Attach the listeners (once). Returns {"bound": [...], "unbound": [...]}."""
    if (os.getenv("STATE_MACHINE_MODE") or "observe").strip().lower() == "off":
        return {"bound": [], "unbound": [], "mode": "off"}
    from . import catalog  # noqa: F401 - declares the machines

    if base is None:
        from models_new import Base as base
    classes = {mapper.class_.__name__: mapper.class_ for mapper in base.registry.mappers}
    with _lock:
        for machine in all_machines():
            for model_name, column in machine.bindings:
                where = f"{model_name}.{column}"
                if where in _installed:
                    continue
                attribute = getattr(classes.get(model_name), column, None)
                if attribute is None:
                    if where not in _unbound:
                        _unbound.append(where)
                    continue
                event.listen(attribute, "set", _listener(machine, where), propagate=True)
                _installed.append(where)
    if _unbound:
        logger.warning("state machines: no such model/column for %s", ", ".join(_unbound))
    return {"bound": list(_installed), "unbound": list(_unbound), "mode": "observe"}


def violations() -> list:
    with _lock:
        items = list(_violations.items())
    return [{"machine": m, "problem": problem, "from": old, "to": new, "column": where, "count": count}
            for (m, problem, old, new, where), count in sorted(items, key=lambda kv: -kv[1])]


def status() -> dict:
    return {"mode": (os.getenv("STATE_MACHINE_MODE") or "observe").strip().lower(),
            "enforced": sorted(_enforced()), "bound": list(_installed), "unbound": list(_unbound)}
