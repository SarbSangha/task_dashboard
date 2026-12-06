"""Round 9 SEC-B1-04 - /api/files/* only serves a stored file to people who can see its record.
Run from backend/:  python tests/round9_file_access_smoke.py
"""

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
os.environ["AUTH_REQUIRE_REDIS"] = "0"
os.environ["R2_PUBLIC_BASE_URL"] = "https://pub.example"  # our bucket's public host: url= items map to keys
os.environ.pop("REDIS_URL", None)
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import database_config  # noqa: E402
from models_new import (  # noqa: E402
    Base, BufferSelfUpload, DirectMessage, GenerationClient, GroupChat, GroupChatMember, GroupChatMessage, Task,
    TaskComment, TaskParticipant, TaskStage, TaskStageAssignee, TaskStageSubmission, TaskStatus, User, UserFeatureAccess,
    ParticipantRole,
)
from providers.chatgpt.models import ConversationCaptureAttachment  # noqa: E402
from providers.freepik.models import FreepikGeneration  # noqa: E402
from routers import upload as U  # noqa: E402
from utils import file_access as FA  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
S = sessionmaker(bind=engine, expire_on_commit=False)


def mk_user(name, features=(), **kw):
    with S() as s:
        u = User(email=f"{name.lower()}@ritzmediaworld.com", name=name, hashed_password="x", is_active=True, is_deleted=False, **kw)
        s.add(u)
        s.flush()
        for f in features:
            s.add(UserFeatureAccess(user_id=u.id, feature=f))
        s.commit()
        return u.id


admin_id = mk_user("Admin", is_admin=True)
alice_id = mk_user("Alice")      # task creator
bob_id = mk_user("Bob")          # task participant
carol_id = mk_user("Carol")      # outsider
dave_id = mk_user("Dave", features=("rmw_data",))
erin_id = mk_user("Erin", features=("buffer",))
hod_id = mk_user("Hedda", position="HOD Creative")
stage_id_user = mk_user("Stan")  # stage assignee only

TASK_KEY = "task-attachments/1700000000000/a1b2c3d4_brief.pdf"
TASK_KEY2 = "task-attachments/1700000000000/e5f6a7b8_moodboard.png"
UNICODE_KEY = "task-attachments/1700000000001/0a0b0c0d_résumé_final.pdf"
DRAFT_KEY = "task-attachments/1700000000002/11112222_draft.pdf"
COMMENT_KEY = "task-attachments/1700000000003/33334444_note.pdf"
STAGE_KEY = "task-attachments/1700000000004/55556666_cut.mp4"
DM_KEY = "task-attachments/1700000000005/77778888_dm.png"
GROUP_KEY = "task-attachments/1700000000006/9999aaaa_group.png"
BUFFER_SELF_KEY = "task-attachments/1700000000007/bbbbcccc_self.png"
ORPHAN_KEY = "task-attachments/1700000000008/ddddeeee_orphan.png"
CAPTURE_KEY = "chatgpt-capture/1700000000009/ffff0000_shot.png"
MIRROR_BUFFER = "freepik-mirror/1/abcd1234-asset.png"
MIRROR_OTHER = "freepik-mirror/2/abcd5678-asset.png"
TOOL_CAPTURE = "task-attachments/1700000000010/tool-captures/kling/x.mp4"


def att(key):
    return {"path": key, "url": f"https://pub.example/{key}", "originalName": key.rsplit("_", 1)[-1]}


with S() as s:
    task = Task(title="Campaign", creator_id=alice_id, status=TaskStatus.IN_PROGRESS,
                metadata_json={"attachments": [att(TASK_KEY), att(TASK_KEY2), att(UNICODE_KEY)]})
    draft = Task(title="Draft", creator_id=alice_id, status=TaskStatus.DRAFT, metadata_json={"attachments": [att(DRAFT_KEY)]})
    s.add_all([task, draft])
    s.flush()
    s.add(TaskParticipant(task_id=task.id, user_id=bob_id, role=ParticipantRole.ASSIGNEE, is_active=True))
    s.add(TaskComment(task_id=task.id, user_id=bob_id, comment="see file", attachments_json=[att(COMMENT_KEY)]))
    stage = TaskStage(task_id=task.id, stage_order=1, title="Edit")
    s.add(stage)
    s.flush()
    s.add(TaskStageAssignee(stage_id=stage.id, user_id=stage_id_user, role="assignee", is_active=True))
    s.add(TaskStageSubmission(stage_id=stage.id, submitted_by_user_id=stage_id_user, attachments_json=[att(STAGE_KEY)]))
    s.add(DirectMessage(sender_id=bob_id, recipient_id=carol_id, message="hi", attachments_json=[att(DM_KEY)]))
    group = GroupChat(name="Team", created_by=alice_id)
    s.add(group)
    s.flush()
    s.add_all([GroupChatMember(group_id=group.id, user_id=alice_id, is_active=True),
               GroupChatMember(group_id=group.id, user_id=dave_id, is_active=False)])  # Dave left the group
    s.add(GroupChatMessage(group_id=group.id, sender_id=alice_id, message="pic", attachments_json=[att(GROUP_KEY)]))
    s.add(BufferSelfUpload(owner_user_id=alice_id, title="self", media_type="image", asset_url="x", file_path=BUFFER_SELF_KEY))
    s.add(ConversationCaptureAttachment(provider="chatgpt", user_id=bob_id, kind="image", file_name="shot.png",
                                        storage_path=CAPTURE_KEY, file_url=f"https://pub.example/{CAPTURE_KEY}"))
    buffer_client = GenerationClient(name="Buffer")
    other_client = GenerationClient(name="Acme")
    s.add_all([buffer_client, other_client])
    s.flush()
    s.add_all([
        FreepikGeneration(creation_id="fp-1", mirrored_asset_key=MIRROR_BUFFER, linked_client_id=buffer_client.id),
        FreepikGeneration(creation_id="fp-2", mirrored_asset_key=MIRROR_OTHER, linked_client_id=other_client.id),
    ])
    s.commit()


def may(user_id, key, sig=None):
    FA.clear_cache()
    with S() as s:
        return FA.can_open(s, s.get(User, user_id), key, sig)


# --- admins, uploaders --------------------------------------------------------------------------
check(may(admin_id, ORPHAN_KEY) and may(admin_id, "anything/else.bin"), "admins can open every stored file")
sig = FA.upload_signature(carol_id, ORPHAN_KEY)
check(may(carol_id, ORPHAN_KEY, sig), "the uploader opens a just-uploaded file (not attached anywhere yet) with its signature")
check(not may(bob_id, ORPHAN_KEY, sig) and not may(carol_id, ORPHAN_KEY), "... the signature is useless to anyone else, and needed")
check(not may(carol_id, ORPHAN_KEY, "ééé"), "a non-ASCII ?sig= is just refused (no 500)")

# --- tasks ------------------------------------------------------------------------------------------
check(may(alice_id, TASK_KEY) and may(bob_id, TASK_KEY), "task files: the creator and an active participant can open them")
check(not may(carol_id, TASK_KEY), "task files: an outsider who knows the path gets nothing (the SEC-B1-04 hole)")
check(may(hod_id, TASK_KEY), "task files: hod / faculty / super_admin can, as on the workflow screen")
check(may(dave_id, TASK_KEY), "task files: an RMW Data user can (that screen lists every task's files)")
check(not may(dave_id, DRAFT_KEY) and may(alice_id, DRAFT_KEY), "a draft's files: only its creator (RMW Data hides drafts)")
check(may(alice_id, UNICODE_KEY) and not may(carol_id, UNICODE_KEY), "non-ASCII file names are matched too")
check(may(bob_id, f"thumbnails/w360/{TASK_KEY}.webp") and not may(carol_id, f"thumbnails/w360/{TASK_KEY}.webp"),
      "a thumbnail follows its source file")
check(may(bob_id, COMMENT_KEY) and not may(carol_id, COMMENT_KEY) and not may(dave_id, COMMENT_KEY),
      "comment files: people on the task only (not RMW Data - that screen doesn't show comments)")
check(may(stage_id_user, STAGE_KEY) and not may(carol_id, STAGE_KEY), "stage submission files: an active stage assignee can")

# --- chat, buffer -----------------------------------------------------------------------------------
check(may(bob_id, DM_KEY) and may(carol_id, DM_KEY) and not may(alice_id, DM_KEY), "DM files: sender and recipient only")
check(may(alice_id, GROUP_KEY) and not may(dave_id, GROUP_KEY) and not may(carol_id, GROUP_KEY),
      "group files: active members only (someone who left loses access)")
check(may(erin_id, BUFFER_SELF_KEY) and not may(carol_id, BUFFER_SELF_KEY), "Buffer self-uploads: Buffer users")

# --- captures, mirrors, others ----------------------------------------------------------------------
check(may(carol_id, TOOL_CAPTURE) and may(carol_id, "kling-admin-uploads/5/v.mp4"),
      "Kling capture / admin videos: any signed-in user (generation screens show them to everyone)")
check(may(bob_id, CAPTURE_KEY) and not may(carol_id, CAPTURE_KEY), "ChatGPT / Claude captures: the person who captured it (and admins)")
check(not may(bob_id, "chatgpt-media/1/x.png"), "ChatGPT media: admins only")
check(may(erin_id, MIRROR_BUFFER) and not may(erin_id, MIRROR_OTHER) and not may(carol_id, MIRROR_BUFFER),
      "provider mirrors: Buffer users for Buffer-client rows only")
check(not may(bob_id, "secrets/backup.zip"), "an unknown folder: admins only")

# --- a record grants all its files (one lookup for a folder) ----------------------------------------
FA.clear_cache()
with S() as s:
    FA.can_open(s, s.get(User, bob_id), TASK_KEY)
check(FA._cached(bob_id, TASK_KEY2), "opening one file of a task caches access to the task's other files")

# --- fix-check batch 5: the verifier's attacks ---------------------------------------------------
PLANT_TASK = "task-attachments/1700000000011/12121212_harmless.png"
with S() as s:  # a legacy DM (written before the write-time check) mixing a harmless file with Bob's capture
    s.add(DirectMessage(sender_id=carol_id, recipient_id=alice_id, message="x",
                        attachments_json=[att(PLANT_TASK), {"path": CAPTURE_KEY}, {"path": MIRROR_OTHER}]))
    s.commit()
FA.clear_cache()
with S() as s:
    first = FA.can_open(s, s.get(User, carol_id), PLANT_TASK)
    then_capture = FA.can_open(s, s.get(User, carol_id), CAPTURE_KEY)
    then_mirror = FA.can_open(s, s.get(User, carol_id), MIRROR_OTHER)
check(first and not then_capture and not then_mirror,
      "a record grants only task files: opening one file never unlocks a capture / mirror listed beside it")
for bad in ("kling-admin-uploads/../chatgpt-capture/1700000000009/ffff0000_shot.png",
            "task-attachments/1/tool-captures/../../../chatgpt-capture/x.png", "task-attachments//x.png", "task-attachments/./x.png"):
    check(not may(carol_id, bad), f"dot / empty path segments are refused ({bad[:45]})")


def write_check(user_id, items):
    with S() as s:
        try:
            FA.verify_attachments(s, s.get(User, user_id), items)
            return True
        except HTTPException as exc:
            return exc.status_code


check(write_check(carol_id, [{"path": TASK_KEY, "originalName": "brief.pdf"}]) == 403,
      "planting someone else's task file in your own DM / draft / task is refused at save time (403)")
check(write_check(carol_id, [{"path": CAPTURE_KEY}]) == 403, "... same for someone else's capture")
fresh = "task-attachments/1700000000012/34343434_new.png"
check(write_check(carol_id, [{"path": fresh, "uploaderSig": FA.upload_signature(carol_id, fresh)}]) is True,
      "a file you just uploaded (with its signature) can be attached")
check(write_check(bob_id, [{"path": TASK_KEY}]) is True, "forwarding / re-attaching a file you can already open is fine")
check(write_check(carol_id, [{"url": "https://cdn.provider.example/a.png"}, "notes.txt"]) is True,
      "external links and plain names are not treated as stored files")

FA.clear_cache()
with S() as s:
    carol = s.get(User, carol_id)
    FA.can_open(s, carol, ORPHAN_KEY)
check(FA._denied_recently(carol_id, ORPHAN_KEY), "a refusal is cached briefly, so retries don't re-run the lookups")

LEGACY = "task-attachments/1700000000013/56565656_legacy.png"
with S() as s:
    s.add(Task(title="Legacy", creator_id=alice_id, status=TaskStatus.COMPLETED,
               metadata_json={"attachments": [{"url": f"https://pub.example/{LEGACY}"}]}))
    s.commit()
check(may(dave_id, LEGACY), "RMW Data: an old url-only attachment still opens")

src_all = "".join((BACKEND_DIR / "routers" / f).read_text(encoding="utf-8") for f in
                  ("tasks_router.py", "direct_messages_router.py", "groups_router.py", "drafts_router.py", "buffer_router.py"))
check(src_all.count("verify_attachments(db, current_user,") == 11,
      "every save point checks its attachments: task create/edit/submit/result/stage/comment, DM, group, 2 drafts, Buffer")

# --- fix-check batch 5 recheck: the key must be a REAL attachment of the record -------------------
VICTIM = "task-attachments/1700000000014/78787878_alice_private.png"
with S() as s:
    s.add(Task(title="Alice private", creator_id=alice_id, status=TaskStatus.IN_PROGRESS,
               metadata_json={"attachments": [att(VICTIM)]}))
    own = "task-attachments/1700000000015/90909090_carol.png"
    # legacy-style rows (written before the save check) carrying the key only as TEXT
    s.add(DirectMessage(sender_id=carol_id, recipient_id=bob_id, message="x", attachments_json=[{"filename": VICTIM}]))
    s.add(DirectMessage(sender_id=carol_id, recipient_id=bob_id, message="y",
                        attachments_json=[{"path": own, "originalName": VICTIM}]))
    s.add(Task(title="Carol draft", creator_id=carol_id, status=TaskStatus.DRAFT,
               metadata_json={"reference": VICTIM, "links": [{"url": f"https://pub.example/{VICTIM}"}]}))
    s.add(BufferSelfUpload(owner_user_id=carol_id, title="b", media_type="image", file_path=own,
                           asset_url=f"https://pub.example/{VICTIM}"))
    s.commit()
check(not may(carol_id, VICTIM), "a key written only as text (file name, original name, links, other metadata) grants nothing")
check(not may(erin_id, VICTIM), "... and a Buffer row grants only its own file_path, not a key in its url")
check(write_check(carol_id, [{"path": own, "uploaderSig": FA.upload_signature(carol_id, own),
                              "url": f"https://pub.example/{VICTIM}"}]) == 403,
      "the save check reads every path-like field: a signed path can't carry someone else's key in url")
fresh2 = "task-attachments/1700000000016/abababab_new.png"
check(write_check(carol_id, [{"path": fresh2, "url": f"https://pub.example/{fresh2}",
                              "uploaderSig": FA.upload_signature(carol_id, fresh2)}]) is True,
      "a normal fresh upload (path + its own url + signature) is accepted - task creation works")
api_js = (BACKEND_DIR.parent / "my-dashboard/src/services/api.js").read_text(encoding="utf-8")
create_block = api_js.split("createTask: async (taskData) => {", 1)[1].split("const normalizedWorkflow", 1)[0]
check("uploaderSig: item.uploaderSig" in create_block, "taskAPI.createTask keeps the signature (was dropped -> 403 on new tasks)")

# --- the routes -------------------------------------------------------------------------------------
class FakeR2:
    def generate_presigned_url(self, op, Params, ExpiresIn):
        return f"https://r2.example/{Params['Key']}?sig=x"


from types import SimpleNamespace as _SNS  # round 10 (SEC-046): the endpoints take the request
_SAME_ORIGIN = _SNS(headers={"sec-fetch-site": "same-origin"}, url=_SNS(hostname="dash.example"))
saved = (database_config.OperationalSessionLocal, U._build_r2_client, U._is_r2_configured, U._env)
database_config.OperationalSessionLocal = S
U._build_r2_client, U._is_r2_configured, U._env = (lambda: FakeR2()), (lambda: True), (lambda n, *a: "bucket")
try:
    with S() as s:
        bob, carol = s.get(User, bob_id), s.get(User, carol_id)
    FA.clear_cache()
    ok = U.open_file(request=_SAME_ORIGIN, url=None, path=TASK_KEY, sig=None, _current_user=bob)
    try:
        U.open_file(request=_SAME_ORIGIN, url=None, path=TASK_KEY, sig=None, _current_user=carol)
        refused = None
    except HTTPException as exc:
        refused = exc.status_code
    try:
        U.download_folder(name="x", path=[TASK_KEY, TASK_KEY2], relative_paths=[], sigs=[], _current_user=carol)
        folder_refused = None
    except HTTPException as exc:
        folder_refused = exc.status_code
    external = U.open_file(request=_SAME_ORIGIN, url="https://cdn.provider.example/a.png", path=None, sig=None, _current_user=carol)
finally:
    database_config.OperationalSessionLocal, U._build_r2_client, U._is_r2_configured, U._env = saved
check(ok.status_code == 307 and refused == 404, f"/api/files/open: 307 for the participant, 404 for an outsider ({refused})")
check(folder_refused == 404, "a folder ZIP with a file you may not see is refused")
check(external.status_code == 307, "a plain external (provider CDN) link still just redirects")

src = (BACKEND_DIR / "routers" / "upload.py").read_text(encoding="utf-8")
check(src.count("_require_file_access(r2_key, _current_user") == 4, "open, thumbnail, download and folder download all check")
check('attachment["uploaderSig"] = upload_signature(_current_user.id, key)' in src and 'uploaded_file["uploaderSig"]' in src,
      "presigned and server uploads hand the uploader their signature")
links = (BACKEND_DIR.parent / "my-dashboard/src/utils/fileLinks.js").read_text(encoding="utf-8")
check("params.set('sig', file.uploaderSig)" in links, "dashboard file links send the signature back")
print("\nall round 9 file access checks passed")
