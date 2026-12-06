# ROUND 9 (no git; backend + dashboard + infra only). Builds audit/round9/inventory.json + audit/components.json (component -> files) from path rules. Read-only on source.
import json, re, subprocess, collections
import os
files = []
SKIPD = {"node_modules","venv","venv_old_office_pc",".venv","__pycache__","dist","build",".git","coverage","audit",".claude","docs","browser-extension","cursor-extension","release-output"}
for top in ("backend","my-dashboard","apps-script"):
    for d, ds, fs in os.walk(top):
        ds[:] = [x for x in ds if x not in SKIPD]
        files += [os.path.join(d, f).replace("\\", "/") for f in fs]
files += [f for f in ("render.yaml","runtime.txt","recreate_db.py") if os.path.exists(f)]
files = [f for f in files if re.search(r"\.(py|js|jsx|ts|tsx|mjs|cjs|gs|toml|yaml|yml|json)$", f)
         and not re.search(r"node_modules|\.min\.|release-output|\.tmp-playwright|test-results|package-lock|/tests?/|_smoke\.|^audit/|^\.claude/|^docs/|__pycache__|/public/|eslint\.config|vite\.config|tool-hub-autologin/", f)]
X = "browser-extension/tool-hub-autologin-updater-test/"
B = "backend/"
FE = "my-dashboard/src/"
LS = FE + "components/leftsidebar/compofleftsidebar/"
RULES = [  # (component, layer, criticality, regex) first match wins
 ("Auth & Sessions","backend","high", r"^backend/(auth\.py|routers/auth_router\.py|services/(totp_service|otp_mail_service|role_service)\.py|utils/(credential_crypto|session\w*|auth\w*)\.py)"),
 ("Direct Sign-in","backend","high", r"^backend/routers/direct_signin_router\.py"),
 ("IT Tools Vault & Extension Sessions","backend","high", r"^backend/(routers/(it_tools_router|tool_subscription_router|suno_balance_router|epidemicsound_balance_router)\.py|services/(tool_access_cleanup|workplace_access_service)\.py|utils/tool_subscription\.py)"),
 ("Extension Release","backend","high", r"^(backend/routers/extension_release_router\.py|browser-extension/release_extension\.py)"),
 ("File Upload & Storage","backend","high", r"^backend/(routers/(upload|avatar_router)\.py|services/google_drive_service\.py|utils/(avatar_urls|storage\w*|r2\w*|file\w*)\.py)"),
 ("Admin & Roles","backend","high", r"^backend/(routers/(admin_router|mailbox_admin_router|provider_card_admin_router|server_errors_router|state_machines_router)\.py|services/(admin_workflow_service|feature_access_service)\.py|utils/server_errors\.py)"),
 ("Provider Capture APIs","backend","high", r"^backend/providers/"),
 ("Generation Records, AI Library & Data Export","backend","high", r"^backend/(routers/(generation_\w+|ai_library_router|rmw_data_export_router|clients_router)\.py|utils/generation_\w+\.py)"),
 ("Tasks API","backend","high", r"^backend/(routers/(tasks_router|tasks/.*|drafts_router|approvals|archive_router|activity_router)\.py|task_helpers\.py|journey_helper\.py|archive_service\.py)"),
 ("Messaging & Notifications","backend","medium", r"^backend/(routers/(groups_router|direct_messages_router|notification_sounds_router|telegram_alerts_router|buffer_router)\.py|services/(telegram_alerts|notification\w*)\.py|utils/(notification\w*|push\w*|web_push\w*|realtime\w*)\.py)"),
 ("Reports & Credit Reports","backend","medium", r"^backend/(routers/(reports_router|task_report_router|credit_report_router|credit_rates_router|report_distribution_router|usage_intelligence_router)\.py|utils/(credit_report|ai_report|usage_intelligence)/|utils/report\w*\.py|services/generation_pricing\.py)"),
 ("Sheets & Sheet Activity","backend","medium", r"^(backend/(routers/(sheets_router|sheet_activity_router)\.py|services/(sheets/|sheet_activity_service))|apps-script/)"),
 ("AI Assistant","backend","medium", r"^backend/(routers/assistant_router\.py|services/assistant_\w+\.py)"),
 ("Data Layer & Migrations","backend","medium", r"^backend/(models\w*\.py|database_config\.py|db_migrations\.py|run_db_migrations\.py|schemas\.py|state_machines/|create_fresh_db\.py)|^recreate_db\.py"),
 ("One-off Repair Scripts","backend","low", r"^backend/(merge_|backfill_|repair_|reset_|check_)\w*\.py|^backend/scripts/"),
 ("App Core & Background Jobs","backend","medium", r"^backend/(main\.py|config/|utils/|services/)"),
 ("Frontend Auth & API Client","frontend","high", r"^my-dashboard/src/(context/AuthContext|services/api|components/auth/|components/ProtectedRoute|hooks/usePermissions|App\.jsx|main\.jsx)"),
 ("Workspace Tools Launcher","frontend","high", r"^my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/|^my-dashboard/src/(services/extensionReleaseAPI|utils/extensionFolderInstaller)"),
 ("Admin Queue UI","frontend","high", r"^my-dashboard/src/components/leftsidebar/compofleftsidebar/adminqueue/"),
 ("Messaging UI","frontend","medium", r"^my-dashboard/src/components/leftsidebar/compofleftsidebar/(messagesystem|inbox|outbox)/|^my-dashboard/src/hooks/(useMessages|useInbox|useOutbox)"),
 ("Tasks UI","frontend","medium", r"^my-dashboard/src/components/(leftsidebar/compofleftsidebar/(asigntask|tracking|trending|buffer)/|taskWorkflow/|home/)|^my-dashboard/src/(hooks/useTaskActions|utils/task\w*)"),
 ("Reports UI","frontend","medium", r"^my-dashboard/src/(components/reports/|services/reports)"),
 ("AI Library, Sheets & Settings UI","frontend","medium", r"^my-dashboard/src/(components/(aiLibrary|sheets|settingss|aiAssistant|profile)/|services/(aiLibrary|sheets))"),
 ("Realtime, Push & Activity Hooks","frontend","medium", r"^my-dashboard/src/(hooks/|utils/(webPush|activityClock|notificationSoundPlayer))"),
 ("Frontend Shell & Shared UI","frontend","low", r"^my-dashboard/(src/|index\.html|scripts/)"),
 ("Extension Background & Credentials","frontend","high", r"^" + re.escape(X) + r"(background[\w-]*|updater-core|protocol-replay-engine|popup[\w-]*|options[\w-]*|offscreen[\w-]*|manifest)\.(js|json)$"),
 ("Extension Capture Scripts","frontend","medium", r"^" + re.escape(X) + r"content-[\w-]*(capture|network|task-modal)[\w-]*\.js$"),
 ("Extension Auto-login Scripts","frontend","high", r"^" + re.escape(X) + r"content-[\w-]+\.js$"),
 ("Extension Other","frontend","low", r"^" + re.escape(X)),
 ("Cursor Extension","frontend","low", r"^cursor-extension/"),
 ("Edge Worker","infra","medium", r"^my-dashboard/(cloudflare/|wrangler\.toml)"),
 ("Deploy & Config","infra","medium", r"^(render\.yaml|\.github/|backend/(ecosystem\.config\.cjs|requirements\.txt)|my-dashboard/package\.json|backend/runtime\.txt|runtime\.txt)"),
]
comp = collections.OrderedDict((r[0], {"layer": r[1], "criticality": r[2], "files": [], "loc": 0}) for r in RULES)
unmatched = []
for f in files:
    for name, layer, crit, rx in RULES:
        if re.search(rx, f):
            try: n = sum(1 for _ in open(f, encoding="utf-8", errors="ignore"))
            except OSError: n = 0
            comp[name]["files"].append(f); comp[name]["loc"] += n; break
    else: unmatched.append(f)
json.dump({k: v for k, v in comp.items()}, open("audit/round9/components.json","w",encoding="utf-8"), indent=1)
json.dump([{"component":k,"layer":v["layer"],"criticality":v["criticality"],"loc":v["loc"]} for k,v in comp.items() if v["files"]],
          open("audit/round9/inventory.json","w",encoding="utf-8"), indent=1)
for k,v in comp.items(): print(f"{v['loc']:7d} {len(v['files']):4d}  {v['layer']:8} {v['criticality']:6} {k}")
print("unmatched:", len(unmatched)); print("\n".join(unmatched[:30]))
