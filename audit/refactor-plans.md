# Refactor plans (planned, not started)

These three medium findings are redesigns, not bug fixes. Each plan is ordered so
every step is independently shippable and reversible. Nothing here has been changed
in the code yet.

---

## ARCH-003 — One versioned migration system

**Today:** the schema is changed by four overlapping mechanisms —
`Base.metadata.create_all` at startup (main.py lifespan), the 2.5k-line
`db_migrations.py` run at startup in one long transaction (202 `CREATE INDEX`
statements, no `lock_timeout`, no version table), `run_db_migrations.py`, and
one-off scripts (`create_fresh_db.py`, `recreate_db.py`). Nothing records which
change already ran, every boot re-checks everything, and two workers can run it
at the same time.

**Target:** Alembic with a `alembic_version` table; migrations run once, from the
deploy step, never from app startup.

1. **Freeze a baseline.** Add Alembic (`backend/alembic/`), generate revision
   `0001_baseline` from the current production schema (`alembic revision --autogenerate`
   against a restored copy), and `alembic stamp 0001_baseline` on production. No
   schema change yet.
2. **Move new changes to Alembic only.** From now on every schema change is a new
   Alembic revision; `db_migrations.py` is frozen (no new edits).
3. **Run migrations from the deploy, not the app.** Add `alembic upgrade head` to
   the Render build/pre-deploy command (and the PM2 deploy script); set
   `lock_timeout` / `statement_timeout` in `env.py`; use
   `CREATE INDEX CONCURRENTLY` (in `autocommit_block`) for big tables.
4. **Turn off startup schema work.** Gate `create_all` + `db_migrations` behind
   `_startup_schema_sync_enabled()` = false in production (already exists as a
   switch); keep it for local SQLite dev.
5. **Retire the old scripts** once two releases have run cleanly on Alembic:
   delete `run_db_migrations.py`, `create_fresh_db.py`, `recreate_db.py`; keep
   `db_migrations.py` only as history or remove it.

Risk: low per step; step 1 must be checked against a production schema dump.
Effort: ~2–3 days. Prerequisite for the optional BUG-001 unique index
(`UNIQUE (tool_id, credential_id, generation_id) WHERE generation_id IS NOT NULL`,
after `merge_duplicate_kling_usage_events.py`).

---

## ARCH-005 — One extension tree, generated task modals

**Today:** `browser-extension/tool-hub-autologin/` (v0.1.91) and
`tool-hub-autologin-updater-test/` (v0.1.103) are ~87k-line near-copies (every
security fix in this audit had to be made twice), and 11
`content-*-task-modal.js` files are near-identical.

1. **Pick the live tree.** `tool-hub-autologin-updater-test/` is the one
   `release_extension.py` builds and the auto-updater serves. Confirm no one still
   loads the old folder unpacked (SETUP.md still points to it — update SETUP.md).
2. **Rename and archive.** Rename the live tree to `browser-extension/tool-hub/`
   (update `release_extension.py --ext`, SETUP.md, tests paths); move the old tree
   to `browser-extension/_archive/` for one release, then delete it.
3. **One task-modal module.** Extract the shared logic of the 11
   `content-*-task-modal.js` files into `content-task-modal-core.js`
   (`createTaskModal({ toolSlug, selectors, extractors })`); each tool file shrinks
   to its config + extractors. Load the core first in each manifest
   `content_scripts` entry. Add one smoke test that loads every tool config.
4. **Shared constants.** Move `DASHBOARD_HOSTS` / allow-list helpers into one
   `shared-origins.js` loaded by both the service worker (`importScripts`) and
   `content-dashboard.js`, so the allow-list can't drift (SEC-001 had to be edited
   in four files).

Risk: medium (content-script load order); do step 3 one tool at a time with the
existing smoke tests. Effort: ~3–4 days.

---

## ARCH-007 — One ownership / identity resolver for captures

**Today:** "whose generation is this?" (owner user, credential, client) is
re-implemented in ~13 provider `normalization.py` pipelines with small
differences. That drift is the root cause behind the repair scripts
(`merge_duplicate_*`, `reset_misattributed_*`, `backfill_*`).

1. **Write the rules down once.** Document the precedence already used by the best
   pipelines: explicit extension ticket user → usage-ticket user → launch audit
   (24 h) → credential's assigned user → none; plus the shared-account rule.
2. **Create `providers/ownership.py`** with
   `resolve_capture_owner(db, *, tool, event, payload) -> OwnerResult(user_id, credential_id, source)`
   implementing that precedence, with unit tests for every rule.
3. **Migrate providers one by one** (Freepik first — the cleanest — then HeyGen,
   Higgsfield, Flow, Kling, …): replace the local resolver with the shared one,
   run that provider's smoke tests and its normalization backfill in dry-run mode
   to compare old vs new owner for recent rows before switching.
4. **Record `owner_source`** on generation rows (new nullable column via Alembic,
   see ARCH-003), so future misattribution is visible instead of needing a repair
   script.
5. **Retire repair scripts** once a provider has run on the shared resolver for a
   few weeks with no new misattributions.

Note: this touches tool / capture code, which you asked to leave unchanged for
now — schedule it as its own task. Risk: medium (attribution changes affect
reports); the dry-run comparison in step 3 is the safety net. Effort: ~1 week.
