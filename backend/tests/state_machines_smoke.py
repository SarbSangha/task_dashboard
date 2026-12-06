"""State machines: every binding is a real model column, and the observer
records what a declaration does not allow without blocking the write.

Run from backend/:
    python tests/state_machines_smoke.py
No database writes: the listener is exercised on objects that are never
added to a session, and issue saving is off for test scripts (state_machines/
persist.py enabled()) - before that, its deliberate bad transitions were saved
to the Lifecycle Issues list of whatever database .env points at."""
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.stdout.reconfigure(encoding="utf-8")
logging.getLogger("state_machines").setLevel(logging.ERROR)
import main  # noqa: F401,E402

import state_machines as SM  # noqa: E402
from state_machines import observe  # noqa: E402
from models_new import Task, TaskStage, TaskStatus, UserApprovalRequest  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("ok   " if cond else "FAIL ") + msg)
    fails += not cond


res = SM.install()
check(not res["unbound"], f"every binding is a real model column ({len(res['bound'])} columns bound){' MISSING ' + str(res['unbound']) if res['unbound'] else ''}")
check(SM.install()["bound"] == res["bound"], "install() twice binds nothing twice")

from state_machines import persist  # noqa: E402
check(not persist.enabled(), "issue saving is off for test scripts (nothing lands in the real Lifecycle Issues list)")
from models_new import UserActivity  # noqa: E402
before_activity = len(SM.violations())
for first in ("AWAY", "IDLE", "OFFLINE", "ACTIVE"):
    UserActivity().status = first
check(len(SM.violations()) == before_activity, "a day's presence row may start in any state (AWAY after midnight, OFFLINE on sign-out)")

# the listener: records, never blocks
before = len(SM.violations())
stage = TaskStage()
stage.status = "not_started"
stage.status = "active"
stage.status = "submitted"
stage.status = "completed"
check(len(SM.violations()) == before, "a legal stage path (not_started > active > submitted > completed) reports nothing")
stage.status = "not_started"                     # completed -> not_started: not declared
stage.status = "banana"                          # not a state
got = {(v["machine"], v["problem"], v["from"], v["to"]) for v in SM.violations()}
check(("task_stage", "illegal_transition", "completed", "not_started") in got and
      ("task_stage", "unknown_state", "not_started", "banana") in got and stage.status == "banana",
      "an undeclared transition and an unknown state are recorded, and the write still happens")

task = Task()
task.status = TaskStatus.PENDING
task.status = TaskStatus.IN_PROGRESS
task.status = TaskStatus.SUBMITTED
task.status = TaskStatus.COMPLETED
check(not [v for v in SM.violations() if v["machine"] == "task"], "enum values work: a normal task path reports nothing")
task2 = Task()
task2.status = TaskStatus.CANCELLED
task2.status = TaskStatus.IN_PROGRESS
check(any(v["machine"] == "task" and v["problem"] == "leaves_terminal" for v in SM.violations()),
      "leaving a terminal state (cancelled > in_progress) is reported")

# enforcement is opt-in per machine
req = UserApprovalRequest()
req.status = "pending"
req.status = "approved"
req.status = "pending"                           # observe mode: allowed through
check(req.status == "pending", "not enforced by default")
os.environ["STATE_MACHINE_ENFORCE"] = "user_approval_request"
req2 = UserApprovalRequest()
req2.status = "pending"
req2.status = "rejected"
try:
    req2.status = "approved"
    raised = False
except SM.IllegalTransition:
    raised = True
stage2 = TaskStage(); stage2.status = "completed"; stage2.status = "not_started"
check(raised and stage2.status == "not_started", "STATE_MACHINE_ENFORCE=<name> blocks that machine only")
del os.environ["STATE_MACHINE_ENFORCE"]

# the API helpers
m = SM.get("asset_mirror")
check(m.next_states("failed") == ("pending", "mirrored") and m.can("pending", "skipped") and not m.can("mirrored", "failed"),
      "next_states / can answer from the declaration")
check(SM.get("task").next_states("cancelled") == (), "terminal states have no next state")
d = SM.get("ownership").to_dict()
check(len(d["bindings"]) == 16 and d["states"][0]["label"] == "Unattributed", "to_dict carries labels and bindings (ownership: 16 columns, one machine)")
print("machines:", len(SM.all_machines()), "| FAILURES:", fails)
sys.exit(1 if fails else 0)
