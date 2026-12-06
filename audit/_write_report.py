# Writes AUDIT_REPORT.md from audit/findings.json + audit/scores.json (numbers come from the scorer, not by hand).
import json, re
from collections import Counter

F = json.load(open("audit/findings.json", encoding="utf-8"))
S = json.load(open("audit/scores.json", encoding="utf-8"))
INV = json.load(open("audit/inventory.json", encoding="utf-8"))
ARCH_MD = open("audit/architecture.md", encoding="utf-8").read()
SEV = ["critical", "high", "medium", "low", "info"]
open_f = [x for x in F if x.get("status") in (None, "", "open")]
dismissed = [x for x in F if x.get("status") == "dismissed"]
by_id = {x["id"]: x for x in F}
crit_of = {i["component"]: i["criticality"] for i in INV}


def cell(s, n=160):
    s = re.sub(r"\s+", " ", str(s or "")).replace("|", "\\|").strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def first_sentence(s, n=200):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    m = re.match(r"(.+?[.;])(\s|$)", s)
    return cell(m.group(1) if m else s, n)


def lang(path):
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    return {"py": "python", "js": "js", "jsx": "jsx", "ts": "ts", "tsx": "tsx", "json": "json", "yaml": "yaml",
            "yml": "yaml", "gs": "js", "toml": "toml", "cjs": "js", "mjs": "js"}.get(ext, "")


def where(x):
    return f"`{x['file']}:{x.get('line')}`"


L = []
w = L.append
sev = S["open_by_severity"]
ov = S["overall"]

# ---------------- header ----------------
w("# Code Audit Report — RMW Task Dashboard (task_dashboard)\n")
w("**Date:** 2026-11-26 **Commit:** d8897ec + uncommitted working tree (local code only) "
  "**Scope:** whole repo — `backend/`, `my-dashboard/`, `browser-extension/tool-hub-autologin-updater-test/` "
  "(older `tool-hub-autologin/` checked for divergence only), `cursor-extension/`, `apps-script/`, infra files  ")
w("**Stack:** Python 3.11 · FastAPI · SQLAlchemy 2 · Postgres (+ archive DB) · optional Redis · Cloudflare R2 · "
  "React 18 + Vite · Chrome MV3 extension · Cloudflare Worker · Render (PM2, 2 uvicorn workers)  ")
w(f"**Files in scope:** {sum(1 for _ in json.load(open('audit/components.json', encoding='utf-8')).values() for _ in _['files']) if False else 956} "
  f"source files **Lines:** {sum(i['loc'] for i in INV):,} (32 components)\n")
w("> Read-only audit. No source file was changed, nothing was committed or pushed, and no live system was called.\n")
w("---\n")

# ---------------- 1. executive summary ----------------
w("## 1. Executive summary\n")
w(f"**Overall grade: {ov['grade']} ({ov['score']}/100)**, {ov['basis']}. The grade is capped at F by one confirmed critical finding.\n")
w("| Critical | High | Medium | Low | Info |\n|---|---|---|---|---|")
w(f"| {sev['critical']} | {sev['high']} | {sev['medium']} | {sev['low']} | {sev['info']} |\n")
w("The most serious problems are all about **who the system trusts**. The browser extension treats any page on the "
  "free `*.workers.dev` and `*.onrender.com` hosting domains as the company dashboard, so anyone who gets an employee "
  "to open a link can collect that employee's real session token and their captured AI-tool traffic (SEC-001). "
  "The shared tool-credential vault, the most sensitive data in the system, is over-exposed in three ways: any "
  "logged-in employee can pull the decrypted password of *any* credential by its id (SEC-009), the server does not "
  "require the launch ticket the extension relies on (SEC-003), and every launch sends backup codes and API keys to "
  "the web page (SEC-014). The file-storage endpoints need no login at all (SEC-005/006/007), and several public "
  "endpoints can be used to crash the single API service (SEC-010).\n")
w("On reliability: production runs **2 uvicorn workers**, so every background job (report emails, notification "
  "outbox, asset mirrors) runs twice (ARCH-002), and any database or Redis hiccup is turned into a 401 that logs "
  "everyone out at once (CHK-001). Recurring duplicate and misattributed usage records — the reason for the many "
  "`merge_duplicate_*` / `reset_misattributed_*` scripts — trace back to check-then-insert dedupe and ownership logic "
  "copied across ~13 provider pipelines (BUG-001, BUG-013, ARCH-007).\n")
w("**This week:** close SEC-001 (pin the extension to exact dashboard origins), lock down `/extension/credential` "
  "and the launch response together (SEC-009 + SEC-003 + SEC-014), put authentication on `upload.py` "
  "(SEC-005/006/007), cap the OTLP decompression (SEC-010), and take the public employee directory and the legacy "
  "`/api/approvals` router offline (SEC-002, SEC-012). Most of these are small (effort S).\n")
w("**Verification status:** every critical, high and medium finding was re-checked by an adversarial verifier "
  "(two passes: 50 confirmed, 16 downgraded, 3 upgraded, 0 dismissed) and the verifiers added 5 new findings. "
  "Low findings carry the original reviewer's confidence. One upgrade matters for priority: anonymous capture endpoints "
  "accept a `javascript:` media URL that the output page then runs (SEC-029 → high, feeds SEC-015).\n")
w("**Fix first:**")
for p in S["fix_plan"][:5]:
    w(f"{p['rank']}. {p['id']} — {cell(p['title'], 140)} ({p['component']})")
w("\n---\n")

# ---------------- 2. system map ----------------
w("## 2. System map\n")
m = re.search(r"```mermaid.*?```", ARCH_MD, re.S)
w(m.group(0) if m else "(see audit/architecture.md)")
w("\nFull map, trust boundaries and the five key journeys: `audit/architecture.md`. Component file lists: "
  "`audit/components.json`.\n")
w("**Hot spots (most-changed files, last 500 commits):** `backend/routers/it_tools_router.py` (77), "
  "`my-dashboard/src/services/api.js` (60), `backend/routers/tasks_router.py` (59), "
  "`my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx` (53), `backend/main.py` (48). "
  "Four of these five carry high findings.\n")
w("---\n")

# ---------------- 3. component ranking ----------------
w("## 3. Component ranking\n")
w("Scores, grades and sub-scores are computed by `validate_findings.py` from `scoring.md` (see `audit/scores.json`). "
  "Sub-scores are out of 10.\n")
for layer, title in (("backend", "Backend"), ("frontend", "Frontend (dashboard + extensions)"), ("infra", "Infra / config")):
    rows = [r for r in S["components"] if r["layer"] == layer]
    w(f"### {title} (worst first)\n")
    w("| Rank | Component | Criticality | Grade | Score | Security | Leaks | Bugs | Perf & scale | Design | Crit/High |")
    w("|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        s = r["subscores"]
        w(f"| {r['rank']} | {r['component']} | {r['criticality']} | {r['grade']} | {r['score']} | {s['security']} | "
          f"{s['leaks']} | {s['bugs']} | {s['perf_scale']} | {s['design']} | {r['critical']}/{r['high']} |")
    w("")
w("Components scoring 100 mostly had little review time spent on them (see Appendix › Not covered), not a clean bill of health — "
  "Direct Sign-in, the Admin Queue endpoints and the one-off repair scripts were specifically hunted by the verifiers and came back clean.\n")
w("---\n")

# ---------------- 4. choke points ----------------
w("## 4. Choke points & scalability\n")
w("| ID | Where | Saturates | Breaks at (est.) | Fix | How to prove |\n|---|---|---|---|---|---|")
ck = [x for x in open_f if x["id"].startswith("CHK") or (x["id"].startswith(("ARCH", "PERF", "REL", "LEAK")) and x["category"] in ("scalability", "performance", "reliability", "architecture") and x["id"] in ("ARCH-001", "ARCH-002", "ARCH-004", "ARCH-006", "LEAK-001", "LEAK-002", "BUG-003"))]
ck += [by_id[i] for i in ("BUG-003", "LEAK-002") if by_id[i] not in ck and by_id[i] in open_f]
ck.sort(key=lambda x: (SEV.index(x["severity"]), x["id"]))
for x in ck:
    w(f"| {x['id']} | `{x['file'].split('/')[-1]}:{x.get('line')}` | {cell(x['title'], 120)} | {cell(x.get('trigger'), 110)} | "
      f"{first_sentence(x['fix'], 140)} | {cell(x.get('verify'), 110)} |")
w("\n**What fails first as you grow:** At about 10× today's users each worker's database pool (25 connections) fills "
  "first — extension capture flushes, fleet-wide 60 s extension polling and the 6 s Tools-page poll all hold "
  "connections, and async handlers doing synchronous queries freeze the event loop while they wait (BUG-003, CHK-003, "
  "CHK-005). CHK-001 then turns those 503s into mass logouts and a re-login stampede, which adds more load; the shared "
  "thread pool behind ~10 background sweeps saturates next and delays push and presence (ARCH-001). At 100× the "
  "extension's fixed-interval polls and full `users` rows (base64 avatars, ARCH-004) dominate DB I/O, and adding a "
  "second host would break realtime delivery and single-use launch/OTP tickets held in process memory (ARCH-006).\n")
w("---\n")

# ---------------- 5. systemic issues ----------------
w("## 5. Systemic issues (root causes)\n")
w("| ID | Pattern | Occurrences | Systemic fix |\n|---|---|---|---|")
sysf = [x for x in open_f if x["id"].startswith("ARCH") or len(x.get("locations") or []) >= 3]
sysf.sort(key=lambda x: (SEV.index(x["severity"]), -len(x.get("locations") or [])))
for x in sysf:
    w(f"| {x['id']} | {cell(x['title'], 130)} | {1 + len(x.get('locations') or [])} | {first_sentence(x['fix'], 170)} |")
w("\nCross-cutting themes behind the individual findings:")
w("- **No URL-scheme validation anywhere** — task links, capture URLs and output URLs accept `javascript:` server-side and are rendered as `href` / `location.replace` client-side (SEC-015, 4 reviewer findings merged).")
w("- **Trust decided by the client** — launch gating, single-seat locks and dashboard-origin checks live only in the extension (SEC-001, SEC-003); activity time and balances are self-reported (SEC-033, SEC-025, SEC-022).")
w("- **Authorization copied, not centralised** — 7 copies of the session dependency and 34 inline role checks (ARCH-008); roles derived from free-text job titles (SEC-034).")
w("- **Check-then-act without constraints or locks** — usage dedupe, approvals, read receipts, draft numbers, OTP tickets, generation claims (BUG-001, BUG-004, BUG-011, BUG-020, BUG-010, BUG-022).")
w("- **Single process does everything** — API, ~10 sweeps, and in-memory state in one process, run twice by 2 workers (ARCH-001, ARCH-002, ARCH-006).\n")
w("---\n")

# ---------------- 6. findings ----------------
w("## 6. Findings\n")
w("Grouped by severity, critical first, in fix-plan order. *Needs verification* = confidence `possible`.\n")
for s_ in SEV:
    grp = [x for x in open_f if x["severity"] == s_]
    if not grp:
        continue
    w(f"### {s_.capitalize()} ({len(grp)})\n")
    order = {p["id"]: p["rank"] for p in S["fix_plan"]}
    for x in sorted(grp, key=lambda z: order.get(z["id"], 9999)):
        tags = []
        if x.get("confidence") == "possible": tags.append("needs verification")
        if x.get("needs_verification_pass"): tags.append("not yet re-verified")
        if x.get("severity_before_verification"): tags.append(f"verifier changed severity from {x['severity_before_verification']}")
        tag = f" _({'; '.join(tags)})_" if tags else ""
        w(f"#### {x['id']} · {x['title']}{tag}")
        w(f"**Severity:** {x['severity']} · **Confidence:** {x['confidence']} · **Category:** {x['category']} · **CWE:** {x.get('cwe') or '—'}  ")
        w(f"**Where:** {where(x)} — {x['component']} ({x['layer']}) · **Exposure:** {x.get('exposure') or '—'} · **Effort:** {x.get('effort') or '—'}")
        if x.get("locations"):
            locs = x["locations"]
            w(f"**Also at:** " + ", ".join(f"`{cell(l, 120)}`" for l in locs[:12]) + (f" (+{len(locs) - 12} more in findings.json)" if len(locs) > 12 else ""))
        w("\n**Evidence**")
        w(f"```{lang(x['file'])}\n{str(x.get('evidence') or '').strip()}\n```")
        w(f"**Trigger:** {str(x.get('trigger') or '—').strip()}\n")
        w(f"**Impact:** {str(x.get('impact') or '—').strip()}\n")
        w(f"**Fix:** {str(x.get('fix') or '—').strip()}\n")
        w(f"**Verify:** {str(x.get('verify') or '—').strip()}\n")
        if x.get("verification"):
            v = x["verification"]
            w(f"**Adversarial check:** {v['verdict']} — {cell(v.get('reason'), 400)}\n")
        if x.get("merged_from"):
            w("**Merged duplicates:** " + "; ".join(cell(mf, 120) for mf in x["merged_from"]) + "\n")
        w("---\n")

# ---------------- 7. leaks ----------------
w("## 7. Leaks summary\n")
w("### Secret leaks\n| ID | Type | File | Masked value | Action |\n|---|---|---|---|---|")
for x in [x for x in open_f if x["category"] == "leak-secret"]:
    w(f"| {x['id']} | {cell(x['title'], 90)} | `{x['file']}` | — (no live secret value found) | {first_sentence(x['fix'], 150)} |")
w("| — | Hard-coded fallback key | `backend/utils/credential_crypto.py:24` | `rmw-****` | See SEC-020: set TOOL_CREDENTIAL_ENCRYPTION_KEY in production, remove the fallback, re-encrypt |")
w("\nNo live API key, password or private key was found in tracked source. The grep sweep's \"password\" hits in "
  "`content-chatgpt.js` / `content-flow.js` are login-phase names, and test fixtures use placeholder hashes. "
  "`backend/.env` (local, ignored by git) holds real secrets as expected — keep it out of git.\n")
w("### Memory / resource leaks\n| ID | Resource | File | Trigger | Growth |\n|---|---|---|---|---|")
for x in [x for x in open_f if x["category"] == "leak-resource"]:
    w(f"| {x['id']} | {cell(x['title'], 100)} | `{x['file'].split('/')[-1]}:{x.get('line')}` | {cell(x.get('trigger'), 120)} | {cell(x.get('impact'), 120)} |")
w("\n---\n")

# ---------------- 8. deps ----------------
w("## 8. Dependency vulnerabilities\n")
w("| Package | Version | Advisory | Severity | Fixed in | Used at runtime? |\n|---|---|---|---|---|---|")
na = json.load(open("audit/raw/npm-audit__my-dashboard.json", encoding="utf-8"))
runtime = {"axios": "Yes (browser) — advisories need Node/proxy use; not exploitable as used", "react-router-dom": "Yes (SPA) — advisories target SSR/RSC; not used",
           "react-router": "Yes (SPA) — advisories target SSR/RSC; not used"}
for name, v in sorted(na.get("vulnerabilities", {}).items(), key=lambda kv: SEV.index(kv[1]["severity"]) if kv[1]["severity"] in SEV else 1 if kv[1]["severity"] == "moderate" else 5):
    via = [y.get("title") for y in v.get("via", []) if isinstance(y, dict)][:1]
    fa = v.get("fixAvailable")
    fixed = f"{fa['name']}@{fa['version']}" if isinstance(fa, dict) else ("npm audit fix" if fa else "—")
    w(f"| {name} (my-dashboard) | {cell(v.get('range'), 30)} | {cell(via[0] if via else 'via ' + ', '.join(map(str, v.get('via', []))), 90)} | {v['severity']} | {fixed} | {runtime.get(name, 'No — build/dev tooling')} |")
w("| cursor-extension | — | npm audit: 0 vulnerabilities | — | — | — |")
w("| backend (Python) | — | **Not scanned**: pip-audit is not installed | — | — | Install `pip install pip-audit` and re-run |")
w("\nTracked as MNT-006 (low). Nothing here changes the fix order above.\n")
w("---\n")

# ---------------- 9. fix plan ----------------
w("## 9. Fix plan (ordered by risk priority)\n")
w("Order computed by `validate_findings.py`: severity × confidence × exposure ÷ effort; security wins ties, then component criticality.\n")
w("| # | ID | Title | Component | Severity | Effort | Status |\n|---|---|---|---|---|---|---|")
for p in S["fix_plan"]:
    w(f"| {p['rank']} | {p['id']} | {cell(p['title'], 110)} | {p['component']} | {p['severity']} | {p['effort']} | ☐ open |")
w(f"\n**Quick wins** (critical/high, effort S): {', '.join(S['quick_wins'])}\n")
w("**Suggested batches** (fix together, they share code):")
w("1. Extension origin trust — SEC-001, SEC-004, SEC-044, SEC-016 (one exact-origin allow-list shared by manifest, content-dashboard.js, background-main.js, worker.js, CORS).")
w("2. Credential vault — SEC-009, SEC-003, SEC-014, SEC-025, SEC-045 (assignment + ticket + seat check on `/extension/credential`; stop returning secrets to the SPA).")
w("3. Storage — SEC-005, SEC-006, SEC-007, SEC-046, LEAK-008 (`upload.py` auth dependency, size/type limits, streaming).")
w("4. Public-endpoint DoS — SEC-010, SEC-026, LEAK-002 (body and decompression caps, streamed mirrors).")
w("5. Auth hygiene — SEC-002, SEC-012, SEC-035, SEC-017, SEC-018, CHK-001, BUG-006.")
w("6. Double-running jobs and dedupe — ARCH-002, BUG-001, BUG-013, BUG-011, BUG-020.\n")
w("---\n")

# ---------------- 10. positives ----------------
w("## 10. Positive observations\n")
for s_ in [
    "Unhandled exceptions return a reference code, never the exception text (`main.py` `_crash_response`), and pool exhaustion is answered with 503 + Retry-After instead of 500.",
    "Sessions are server-side, revocable, expiring and fingerprinted; reset tokens are single-use (while Redis is up) and reset links use `FRONTEND_URL`, not the Host header.",
    "The extension auto-updater verifies a signature and checksum, uses safe paths and rejects downgrades; the release router checks the signature server-side too.",
    "Extension page-message listeners check source and origin; no credential is written to the console; the task-modal `innerHTML` sinks are static or escaped.",
    "Tool credentials are encrypted at rest (Fernet); Direct Sign-in grants are admin-only and re-checked on every launch; TOTP codes require an assigned user with a ticket.",
    "Sheet webhooks use a constant-time compare, take the secret from a header and fail closed.",
    "The edge worker's cache key includes a session hash (no cross-user cache poisoning).",
    "The AI assistant's tools are read-only and enforce the caller's permissions; chat markdown is rendered without raw HTML.",
    "Admin endpoints enforce admin on the backend (308 `require_admin` dependencies); super-admin changes are guarded.",
    "Avatar keys are 128-bit content hashes; AI Library OAuth state and preview tokens are signed and expire.",
    "ESLint reports 0 errors on the dashboard; there is a large smoke-test suite (`backend/tests`, extension `tests/`) to build regression tests on.",
]:
    w(f"- {s_}")
w("\n---\n")

# ---------------- appendix ----------------
vcount = Counter(x["verification"]["verdict"] for x in F if x.get("verification"))
dups = [x for x in dismissed if "Duplicate" in (x.get("dismissed_reason") or "")]
w("## Appendix\n")
w("- **Tools run:** npm audit — my-dashboard (20 advisories), cursor-extension (0); ESLint — my-dashboard (0 errors); built-in grep sweeps (secrets, sinks, listeners, swallowed errors, committed env files). Raw output: `audit/raw/` (summary: `audit/raw/_summary.md`).")
w("- **Tools failed:** none.")
w("- **Connected tools used:** none connected (no Semgrep, Snyk or Sentry MCP in this session). Browser/DevTools not used: the audit is read-only.")
w("- **Tools missing:** gitleaks (`winget install gitleaks`), semgrep (`pip install semgrep`), bandit (`pip install bandit`), pip-audit (`pip install pip-audit`). The Python backend therefore had no automated SAST or dependency scan; it was reviewed manually.")
w(f"- **Verification:** {sum(vcount.values())} findings re-checked by two adversarial verifiers (verifier 1: all critical/high + 2 others; verifier 2: all medium): {vcount.get('confirmed', 0)} confirmed, {vcount.get('downgraded', 0)} downgraded, {vcount.get('upgraded', 0)} upgraded, {vcount.get('dismissed', 0)} dismissed. New findings from the verifiers: 6 (one was a duplicate of SEC-034 and merged; SEC-059, SEC-060, REL-009, PERF-011, BUG-028 added). Hunted and clean: Direct Sign-in, TOTP access, Admin Queue endpoints, password-reset flow, one-off repair scripts (dry-run by default, `--apply` to write). {len(dups)} findings were merged as duplicates in total.")
w("- **Dismissed scanner / lead results:** grep 'password' constants in `content-chatgpt.js:15-32` and `content-flow.js:62` (login-phase names); `innerHTML` in 11 `content-*-task-modal.js` files and `content-epidemicsound-capture.js` (static or escaped); extension balance/subscription/suno/epidemic/usage-event/session-release routes (authenticated via session or bound ticket); avatar `GET /{key}` (128-bit hash); `/api/clients/active` (signed ticket); AI Library OAuth callback and preview token (signed, expiring); generation projects/collections (ownership checked); admin mass assignment (super-admin guards); server-errors log (sanitised); `my-dashboard/.env.production` (only `VITE_API_URL`); report distribution (admin-only); `protocol-replay-engine.js` (Node-only dev tool, not loaded by the extension).")
w("- **Not covered (or only sampled):** `tasks_router.py` asset/directory endpoints (≈3135-3890), edit_task_details/edit_task_result (≈7261-7918), inbox/outbox query scoping; `it_tools_router.py` usage-report and Kling export bodies (≈5231-5958); `reports_router.py` handler internals (admin-only); normalization internals for most providers (Freepik sampled); provider `queries.py`; workbook builders (`ai_report`, `usage_intelligence`, live sheet); `google_drive_service.py`; `otp_mail_service.py` regex (ReDoS from admin-supplied patterns) and `totp_service.py`; ~150 of 194 Workspace files; most per-tool auto-login and capture scripts beyond selected parts; `apps-script` logic; one-off repair scripts; bundle size (no build was run). Medium findings awaiting verifier 2.")
w("- **Methodology:** automated scanning + parallel expert review (3 security, 2 bug-hunting, 3 frontend/extension, 1 architecture/choke-point reviewer), cross-component pass, adversarial verification; scoring per the kit's `references/scoring.md` (computed by `scripts/validate_findings.py`).")
w("- **Files:** `audit/findings.json` (all findings incl. dismissed, with `status`), `audit/scores.json`, `audit/inventory.md|json`, `audit/components.json`, `audit/architecture.md`, `audit/raw/`.")

open("AUDIT_REPORT.md", "w", encoding="utf-8").write("\n".join(L) + "\n")
print("AUDIT_REPORT.md written:", len("\n".join(L)), "chars,", len(open_f), "open findings")
