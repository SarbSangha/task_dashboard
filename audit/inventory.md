# Component inventory

Scope: whole repo, local working tree (uncommitted changes included). Primary extension = `browser-extension/tool-hub-autologin-updater-test/` (v0.1.103); `tool-hub-autologin/` (v0.1.91) is an older near-copy, reviewed only for divergence.

File lists: `audit/components.json`. Hot-spot rank = commits touching the component in the last 500 commits (1 = most churn).

| Component | Layer | Criticality | Files | LOC | Hot-spot rank | Purpose |
|---|---|---|---|---|---|---|
| Auth & Sessions | backend | high | 6 | 3137 | 16 (56) | Login/register/reset, server-side sessions (Redis or memory), TOTP, OTP mail, roles, credential encryption |
| Direct Sign-in | backend | high | 1 | 379 | 31 (2) | One-click sign-in of users into shared tools via the extension |
| IT Tools Vault & Extension Sessions | backend | high | 7 | 7308 | 12 (82) | Shared tool credentials vault, launch tickets, extension tool sessions, balances & subscriptions reported by the extension |
| Extension Release | backend | high | 2 | 864 | 30 (3) | Serves extension version.json + zip for the auto-updater; release script |
| File Upload & Storage | backend | high | 5 | 1595 | 26 (17) | Uploads to disk/R2/Drive, file open/download/thumbnail, avatars |
| Admin & Roles | backend | high | 8 | 3099 | 19 (34) | Admin user management, mailbox admin, provider cards, server-error log, feature access |
| Provider Capture APIs | backend | high | 146 | 39064 | 2 (293) | Ingest endpoints the extension posts captured AI-tool usage to (ChatGPT, Claude, Freepik, HeyGen, Kling…), normalization, asset mirrors |
| Generation Records, AI Library & Data Export | backend | high | 12 | 8361 | 15 (61) | Generation records/projects/collections/recovery, AI library (Google OAuth), RMW data export, clients |
| Tasks API | backend | high | 15 | 10610 | 10 (120) | Task CRUD, workflow, approvals, drafts, archive, activity tracking |
| Messaging & Notifications | backend | medium | 8 | 5635 | 20 (34) | Group chats, DMs, notification sounds, Telegram alerts, Buffer sheet |
| Reports & Credit Reports | backend | medium | 54 | 30015 | 4 (210) | Report builder, task reports, credit/usage reports, credit rates, report distribution, usage intelligence |
| Sheets & Sheet Activity | backend | medium | 13 | 4079 | 25 (18) | Google Sheets sync/ranking, Apps Script sheet-activity webhook |
| AI Assistant | backend | medium | 4 | 1332 | 28 (6) | RMW chat bot (Gemini) + tools it can call |
| Data Layer & Migrations | backend | medium | 13 | 6427 | 8 (124) | SQLAlchemy models, engines/pools, hand-written migrations, state machines |
| One-off Repair Scripts | backend | low | 22 | 2789 | 21 (33) | Manual data repair/backfill scripts |
| App Core & Background Jobs | backend | medium | 25 | 4333 | 11 (87) | FastAPI app, CORS, error handling, lifespan background sweeps, shared utils |
| Frontend Auth & API Client | frontend | high | 11 | 4922 | 9 (123) | AuthContext, axios API client, login screens, route guards, permissions |
| Workspace Tools Launcher | frontend | high | 194 | 32521 | 1 (437) | Workspace panel: tool cards, launching tools through the extension, IT tools admin UI |
| Admin Queue UI | frontend | high | 27 | 7713 | 14 (62) | Admin approval queues, server errors, user admin screens |
| Messaging UI | frontend | medium | 20 | 11481 | 6 (153) | Chat, inbox, outbox |
| Tasks UI | frontend | medium | 42 | 12595 | 5 (164) | Assign task, tracking, trending, task workflow, home |
| Reports UI | frontend | medium | 78 | 18312 | 3 (216) | Report builder & sections, usage spend, task/sheet reports |
| AI Library, Sheets & Settings UI | frontend | medium | 35 | 6563 | 13 (76) | AI library, sheets, settings, assistant chat, profile |
| Realtime, Push & Activity Hooks | frontend | medium | 11 | 1752 | 23 (26) | Polling/realtime alerts, web push, activity tracker, notification sounds |
| Frontend Shell & Shared UI | frontend | low | 64 | 4980 | 7 (132) | Layout, navbar, shared components, utils |
| Extension Background & Credentials | frontend | high | 30 | 13505 | 24 (25) | MV3 service worker: session token, credential fetch, tickets, updater, protocol replay |
| Extension Capture Scripts | frontend | medium | 41 | 23357 | 18 (38) | Content scripts that capture usage/network/media on AI tools and post it to the backend |
| Extension Auto-login Scripts | frontend | high | 49 | 49073 | 17 (44) | Content scripts that fill shared credentials into tool login pages |
| Extension Other | frontend | low | 3 | 644 | 32 (2) | Misc extension files |
| Cursor Extension | frontend | low | 4 | 1032 | 29 (4) | VS Code/Cursor extension that reports prompts |
| Edge Worker | infra | medium | 2 | 372 | 27 (7) | Cloudflare worker (edge cache / purge / Hyperdrive) |
| Deploy & Config | infra | medium | 4 | 285 | 22 (31) | Render blueprint, CI, dependency manifests |
