"""Withdrawing a "Need Improvement" / "Request Revision" request.

Run from backend/:  python tests/withdraw_improvement_smoke.py

Plain task
 1. submit -> need improvement -> withdraw puts the task back EXACTLY as it
    was: status, workflow stage, locks, per-worker submissions, progress,
    approval votes. The submitted result (text/links/files/version,
    submitted_at/by) is never touched. Then it can be approved.
 2. Only the reviewer who asked can withdraw (403 for anyone else, and the
    button is offered to nobody else).
 3. It can't be withdrawn once the employee acted on it: started the
    rework, or edited the result. Or when assignees changed, or on hold.
 4. "Require every approver": an approval vote given before the request is
    restored, so the remaining approver can finish the approval.
Workflow task
 5. stage submitted -> request revision -> withdraw: stage back to submitted,
    approver sign-off and final-approval flag restored, submission untouched.
 6. Once the stage assignee starts the rework, it can't be withdrawn.
In-memory SQLite; nothing real is touched.
"""

import asyncio
import copy
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
os.environ.pop("STATE_MACHINE_ENFORCE", None)
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import routers.tasks_router as T  # noqa: E402
from models_new import (  # noqa: E402
    Base, ParticipantRole, Task, TaskParticipant, TaskStage, TaskStageAssignee, TaskStageStatus,
    TaskStageSubmission, TaskStatus, TaskStatusHistory, User,
)


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
db = sessionmaker(bind=engine)()

sent = []


async def _no_cache(*_args, **_kwargs):
    return None


T.invalidate_task_lane_b_cache = _no_cache
T.notification_dispatcher.enqueue = lambda user_id, payload: sent.append((user_id, payload)) or True
T.notification_dispatcher.enqueue_many = lambda items: sent.extend((u, p) for u, p in items)  # round 9 (PERF-B2-03)


def user(name, position="Employee", department="Content"):
    u = User(email=f"{name.lower()}@example.test", name=name, hashed_password="x", is_active=True,
             is_deleted=False, is_admin=False, position=position, department=department)
    db.add(u)
    db.commit()
    return u


creator = user("Creator")
worker = user("Worker")
other_reviewer = user("Hod", position="HOD")
approver = user("Approver")


def run(coro):
    # The task handlers are plain functions since BUG-003 (they run in FastAPI's
    # threadpool); still accept a coroutine for any that stay async.
    return asyncio.run(coro) if asyncio.iscoroutine(coro) else coro


def call(handler, task_id, who, *extra, **fields):
    payload_cls = T.ResultEditPayload if handler is T.edit_task_result else T.TaskActionPayload
    return run(handler(task_id, *extra, payload_cls(**fields), db=db, current_user=who))


def refused(handler, task_id, who, *extra, **fields):
    try:
        call(handler, task_id, who, *extra, **fields)
    except HTTPException as exc:
        db.rollback()
        return exc
    raise AssertionError(f"{handler.__name__} was expected to be refused")


def fresh(task):
    db.expire_all()
    return db.get(Task, task.id)


def actions(task, who):
    return T.compute_available_actions(fresh(task), who, db)


def plain_task(title, **extra):
    task = Task(title=title, creator_id=creator.id, status=TaskStatus.ASSIGNED, to_department="Content",
                task_number=f"T-{title}", metadata_json={}, **extra)
    db.add(task)
    db.flush()
    db.add(TaskParticipant(task_id=task.id, user_id=worker.id, role=ParticipantRole.ASSIGNEE, is_active=True))
    db.commit()
    return task


def submitted_plain_task(title, **extra):
    task = plain_task(title, **extra)
    call(T.start_task_work, task.id, worker)
    call(T.submit_task, task.id, worker, result_text="Final copy v1", result_links=["https://example.test/doc"],
         result_attachments=[{"filename": "a.png", "originalName": "a.png", "url": "/u/a.png"}])
    task = fresh(task)
    check(task.status == TaskStatus.SUBMITTED, f"[{title}] worker submitted the task")
    return task


def snapshot_of(task):
    task = fresh(task)
    meta = copy.deepcopy(task.metadata_json or {})
    meta.pop(T.TASK_IMPROVEMENT_REQUEST_META_KEY, None)
    return {
        "status": task.status, "workflow_stage": task.workflow_stage, "task_edit_locked": task.task_edit_locked,
        "result_edit_locked": task.result_edit_locked, "result_text": task.result_text,
        "result_version": task.result_version, "submitted_at": task.submitted_at,
        "submitted_by": task.submitted_by, "metadata": meta,
    }


# ── 1. plain task: request, then withdraw, restores everything ──
task = submitted_plain_task("plain")
before = snapshot_of(task)
check(before["metadata"].get("workerSubmissions"), "the worker's submission is recorded before the request")

call(T.request_improvement, task.id, creator, comments="Change the headline")
task = fresh(task)
check(task.status == TaskStatus.NEED_IMPROVEMENT, "creator asked for improvement")
check(task.metadata_json.get("workerSubmissions") == {}, "the request cleared the worker submissions (as before)")
check(T.TASK_IMPROVEMENT_REQUEST_META_KEY in task.metadata_json, "the request saved what it cleared")
check(task.result_text == before["result_text"] and task.submitted_by == before["submitted_by"],
      "the submitted result itself is untouched by the request")
check("approve" not in actions(task, creator), "while waiting for improvement nobody can approve (the reported problem)")

# ── 2. only the requester ──
check("withdraw_improvement" in actions(task, creator), "the requester is offered Withdraw")
check("withdraw_improvement" not in actions(task, worker), "the worker is not offered Withdraw")
check("withdraw_improvement" not in actions(task, other_reviewer), "another reviewer is not offered Withdraw")
exc = refused(T.withdraw_improvement_request, task.id, other_reviewer)
check(exc.status_code == 403 and "Creator" in exc.detail, "another reviewer gets 403 naming who can withdraw")
check(fresh(task).status == TaskStatus.NEED_IMPROVEMENT, "a refused withdraw changes nothing")

sent.clear()
result = call(T.withdraw_improvement_request, task.id, creator, comments="All good after all")
after = snapshot_of(task)
check(result["status"] == "submitted", "withdraw returns the restored status")
for field in before:
    check(after[field] == before[field], f"withdraw restored {field} exactly")
check(T.TASK_IMPROVEMENT_REQUEST_META_KEY not in fresh(task).metadata_json, "the saved request is removed after use")
history = (db.query(TaskStatusHistory).filter_by(task_id=task.id, action="need_improvement_withdrawn").one())
check(history.status_from == "need_improvement" and history.status_to == "submitted"
      and history.metadata_json["requestComments"] == "Change the headline",
      "history records the withdrawal (need_improvement -> submitted) and the original request")
check({uid for uid, _ in sent} == {worker.id}
      and all(p["eventType"] == "need_improvement_withdrawn" for _, p in sent),
      "the worker is notified; the reviewer who withdrew is not")
check("withdraw_improvement" not in actions(task, creator), "Withdraw is gone once used")
check("approve" in actions(task, creator), "the task can be approved again")
exc = refused(T.withdraw_improvement_request, task.id, creator)
check(exc.status_code == 409, "a second withdraw is refused (nothing left to withdraw)")
call(T.approve_task, task.id, creator)
check(fresh(task).status == TaskStatus.COMPLETED, "the creator approves without the worker resubmitting")

# ── 3. can't withdraw once the employee acted ──
task = submitted_plain_task("started")
call(T.request_improvement, task.id, creator, comments="Redo")
call(T.start_task_work, task.id, worker)
check(T.TASK_IMPROVEMENT_REQUEST_META_KEY not in fresh(task).metadata_json, "starting the rework drops the saved request")
exc = refused(T.withdraw_improvement_request, task.id, creator)
check(exc.status_code == 409, "after the worker started the rework: refused")

task = submitted_plain_task("edited")
call(T.request_improvement, task.id, creator, comments="Redo")
call(T.edit_task_result, task.id, worker, result_text="Final copy v2")
check("withdraw_improvement" not in actions(task, creator), "after the worker edited the result: no Withdraw offered")
exc = refused(T.withdraw_improvement_request, task.id, creator)
check(exc.status_code == 409 and "result was changed" in exc.detail, "after the worker edited the result: refused")
check(fresh(task).result_text == "Final copy v2", "and the worker's new result is kept")

task = submitted_plain_task("reassigned")
call(T.request_improvement, task.id, creator, comments="Redo")
db.add(TaskParticipant(task_id=task.id, user_id=approver.id, role=ParticipantRole.ASSIGNEE, is_active=True))
db.commit()
exc = refused(T.withdraw_improvement_request, task.id, creator)
check(exc.status_code == 409 and "assigned employees changed" in exc.detail, "after assignees changed: refused")

task = submitted_plain_task("held")
call(T.request_improvement, task.id, creator, comments="Redo")
task = fresh(task)
task.metadata_json = {**task.metadata_json, T.TASK_HOLD_META_KEY: {"active": True}}
db.commit()
if T.is_task_hold_active(fresh(task)):
    exc = refused(T.withdraw_improvement_request, task.id, creator)
    check(exc.status_code == 409 and "hold" in exc.detail, "while the task is on hold: refused")

# ── 4. "require every approver": earlier votes come back ──
task = submitted_plain_task("votes", approver_ids_json=[approver.id])
task.metadata_json = {**task.metadata_json, T.TASK_APPROVAL_MODE_META_KEY: "all"}
db.commit()
call(T.approve_task, task.id, approver)
check(T._task_approval_votes(fresh(task)) == {approver.id}, "the approver voted first")
call(T.request_improvement, task.id, creator, comments="Small fix")
check(T._task_approval_votes(fresh(task)) == set(), "the request cleared the vote (as before)")
call(T.withdraw_improvement_request, task.id, creator)
check(T._task_approval_votes(fresh(task)) == {approver.id}, "withdraw restored the approver's vote")
call(T.approve_task, task.id, creator)
check(fresh(task).status == TaskStatus.COMPLETED, "the creator's vote now completes the approval")

# ── 5. workflow stage ──
def workflow_task(title):
    task = Task(title=title, creator_id=creator.id, status=TaskStatus.SUBMITTED, to_department="Content",
                task_number=f"W-{title}", workflow_enabled=True, metadata_json={})
    db.add(task)
    db.flush()
    stage = TaskStage(task_id=task.id, stage_order=1, title="Draft", status=TaskStageStatus.SUBMITTED.value,
                      approval_required=True, approval_mode="all", is_final_stage=True,
                      started_at=datetime.utcnow() - timedelta(hours=1), submitted_at=datetime.utcnow())
    db.add(stage)
    db.flush()
    db.add(TaskStageAssignee(stage_id=stage.id, user_id=worker.id, role="assignee", is_active=True))
    db.add(TaskStageAssignee(stage_id=stage.id, user_id=approver.id, role="approver", is_active=True,
                             approved_at=datetime(2026, 11, 20, 10, 0, 0)))
    db.add(TaskStageSubmission(stage_id=stage.id, version=1, output_text="Stage output", submitted_by_user_id=worker.id,
                               submitted_at=datetime.utcnow(), is_current=True))
    db.flush()
    T._sync_task_workflow_summary(task, db)
    db.commit()
    return fresh(task), stage


task, stage = workflow_task("flow")
check(task.status == TaskStatus.SUBMITTED and task.workflow_status == "waiting_approval", "workflow stage awaits approval")
submission_id = db.query(TaskStageSubmission).filter_by(stage_id=stage.id, is_current=True).one().id
run(T.request_stage_improvement(task.id, stage.id, T.TaskActionPayload(comments="Tighten intro"), db=db,
                                current_user=creator))
db.expire_all()
stage = db.get(TaskStage, stage.id)
check(stage.status == "revision_requested" and fresh(task).status == TaskStatus.NEED_IMPROVEMENT, "revision requested")
approver_row = db.query(TaskStageAssignee).filter_by(stage_id=stage.id, role="approver").one()
check(approver_row.approved_at is None, "the request cleared the approver's sign-off (as before)")
check("withdraw_improvement" in actions(task, creator) and "withdraw_improvement" not in actions(task, worker),
      "workflow: only the requester is offered Withdraw")

call(T.withdraw_improvement_request, task.id, creator)
db.expire_all()
stage, task = db.get(TaskStage, stage.id), fresh(task)
approver_row = db.query(TaskStageAssignee).filter_by(stage_id=stage.id, role="approver").one()
current = db.query(TaskStageSubmission).filter_by(stage_id=stage.id, is_current=True).one()
check(stage.status == "submitted" and stage.revision_notes is None, "workflow: stage back to submitted, note cleared")
check(task.status == TaskStatus.SUBMITTED and task.workflow_status == "waiting_approval",
      "workflow: task back to waiting for approval")
check(approver_row.approved_at == datetime(2026, 11, 20, 10, 0, 0), "workflow: approver's sign-off restored")
check(current.id == submission_id and current.output_text == "Stage output", "workflow: submission untouched")
check(db.query(TaskStatusHistory).filter_by(task_id=task.id, action="workflow_stage_revision_withdrawn").count() == 1,
      "workflow: withdrawal recorded in history")

# ── 6. workflow: not after the rework started ──
task, stage = workflow_task("flow-started")
run(T.request_stage_improvement(task.id, stage.id, T.TaskActionPayload(comments="Redo"), db=db, current_user=creator))
call(T.start_task_work, task.id, worker)
exc = refused(T.withdraw_improvement_request, task.id, creator)
check(exc.status_code == 409, "workflow: after the assignee started the rework: refused")

db.close()
print("\nall withdraw-improvement checks passed")
