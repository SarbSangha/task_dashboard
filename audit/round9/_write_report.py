"""Writes audit/round9/AUDIT_REPORT_ROUND9.md from round9 findings.json + scores.json (numbers come from scores.json)."""
import collections
import glob
import json

R = "audit/round9/"
F = json.load(open(R + "findings.json", encoding="utf-8"))
S = json.load(open(R + "scores.json", encoding="utf-8"))
OLD = {f["id"]: f for f in json.load(open("audit/findings.json", encoding="utf-8"))}
by = {f["id"]: f for f in F}
live = [f for f in F if f.get("status") != "dismissed"]
dis = [f for f in F if f.get("status") == "dismissed"]
SEV = ["critical", "high", "medium", "low", "info"]
V = collections.Counter()
for p in glob.glob(R + "verify/V*_verdicts.jsonl"):
    for line in open(p, encoding="utf-8"):
        if line.strip():
            V[json.loads(line)["verdict"]] += 1
newv = sum(1 for f in F if f.get("source") == "verifier")
inv = json.load(open(R + "inventory.json", encoding="utf-8"))
loc = sum(c["loc"] for c in inv)
nfiles = sum(len(c["files"]) for c in json.load(open(R + "components.json", encoding="utf-8")).values())
o = []
w = o.append


def cell(s, n=150):
    s = " ".join(str(s or "").split()).replace("|", "\\|")
    return s if len(s) <= n else s[: n - 1] + "…"


def ref(i):
    f = by.get(i)
    return f"{i} — {cell(f['title'], 110)} ({f['component']})" if f else i


def priors(f):
    return [x.strip() for x in str(f.get("prior_id") or "").replace("/", ",").split(",") if x.strip()]


ob = S["open_by_severity"]
crash = [f for f in live if f.get("crash_risk")]
ext = [f for f in live if f.get("prior_id")]

w("# Code Audit Report — RMW EYE (task_dashboard) · Round 9 re-audit")
w("")
w("**Date:** 2026-11-29 **Commit:** uncommitted (no git repo in this copy) **Scope:** `backend/`, `my-dashboard/`, "
  "`apps-script/`, deploy config (browser extensions and Cursor extension out of scope this round)")
w(f"**Stack:** Python 3.12 · FastAPI 0.165 · SQLAlchemy 2 · Postgres · Redis (optional) · React 18 + Vite · "
  f"Cloudflare edge worker **Files reviewed:** {nfiles} **Lines:** {loc:,}")
w("")
w("This is a **re-audit after 8 fix rounds**. The earlier audit (`AUDIT_REPORT.md`, `audit/findings.json`, 148 findings) "
  "is untouched; this report and its data live in `audit/round9/`.")
w("")
w("---\n\n## 1. Executive summary\n")
w(f"**Overall grade: {S['overall']['grade']} ({S['overall']['score']}/100)** — {S['overall']['basis']}.\n")
w("| Critical | High | Medium | Low | Info |\n|---|---|---|---|---|")
w(f"| {ob['critical']} | {ob['high']} | {ob['medium']} | {ob['low']} | {ob['info']} |\n")
w(f"After the adversarial pass **{len(live)} findings are open** ({len(dis)} duplicates were folded into other findings). "
  f"**{len(crash)} can crash or freeze something** (a backend worker out of memory or stalled, or the dashboard white-screened). "
  f"No critical issues were found. **{len(ext)} findings extend an earlier finding** — in most cases an earlier fix was "
  "applied in one place but not in its siblings.")
w("")
w("In plain words: the biggest risks are (1) a few **anonymous requests that can exhaust a worker's memory** (logout spam, "
  "parallel large media uploads), (2) **network clients without timeouts** (Redis, Gmail IMAP) that can stall login or "
  "background jobs, (3) **unbounded reports and exports** that load huge result sets into memory, and (4) on the dashboard "
  "**no error boundary** — any render error blanks the whole app — plus a family of **stale-response races** and a "
  "**Cancel button that still runs the action** on approve/admin prompts. The weakest areas are Reports & Credit Reports, "
  "Tasks API, Provider Capture APIs and Auth & Sessions (backend), and Reports UI, Messaging UI and Tasks UI (frontend).")
w("")
w("**Fix first (this week):**")
for i in ["SEC-B1-11", "CHK-ALL-01", "SEC-B1-01", "REL-B6-02", "BUG-F1-01"]:
    w(f"1. {ref(i)}")

w("\n---\n\n## 2. System map\n")
w("Unchanged since the first audit — see `audit/architecture.md` (Mermaid diagram and main user journeys). Production: "
  "2 uvicorn workers behind nginx, Postgres (direct, pool 15+10 per worker per `ecosystem.config.cjs`), optional Redis, "
  "Cloudflare R2, Cloudflare edge worker in front of the dashboard API.\n")
w("**Hot spots:** not computed (no git history in this copy). The largest files — `backend/routers/reports_router.py`, "
  "`backend/routers/tasks_router.py`, `backend/routers/it_tools_router.py`, `Tools.jsx` — again hold the most findings.\n")

w("---\n\n## 3. Component ranking\n")
for layer, title in (("backend", "Backend"), ("frontend", "Frontend"), ("infra", "Infra / config")):
    w(f"### {title} (worst first)\n")
    w("| Rank | Component | Criticality | Grade | Score | Security | Leaks | Bugs | Perf & scale | Design | Crit/High |")
    w("|---|---|---|---|---|---|---|---|---|---|---|")
    for c in [c for c in S["components"] if c["layer"] == layer]:
        s = c["subscores"]
        w(f"| {c['rank']} | {c['component']} | {c['criticality']} | {c['grade']} | {c['score']} | {s['security']}/10 | "
          f"{s['leaks']}/10 | {s['bugs']}/10 | {s['perf_scale']}/10 | {s['design']}/10 | {c['critical']}/{c['high']} |")
    w("")

w("---\n\n## 4. Choke points & scalability\n")
w("| ID | Where | Saturates | Breaks at (est.) | Fix | How to prove |\n|---|---|---|---|---|---|")
CHK = [
    ("CHK-ALL-01", "capture media routes (`utils/capture_guard.py`)", "worker memory", "~6-10 parallel anonymous 140 MB uploads per worker",
     "concurrency semaphore for media routes like /capture/events; auth before body parse", "parallel 100 MB POSTs, watch RSS"),
    ("SEC-B1-11", "`POST /api/auth/logout`", "memory / revoked-session store", "a loop of anonymous logouts without Redis",
     "verify the token signature before storing; rate-limit", "loop 10k logouts, watch RSS and table size"),
    ("REL-B6-02", "`utils/cache.py` async Redis client", "login, cached GETs, health", "one hung Redis connection",
     "socket_timeout / socket_connect_timeout like auth.py", "drop Redis traffic with a firewall rule, time /api/auth/login"),
    ("CHK-ALL-02", "`services/otp_mail_service.py` IMAP", "32-thread asyncio default executor", "~32 stalled Gmail fetches per worker",
     "imaplib timeout=; dedicated small executor", "delay IMAP traffic, watch background jobs"),
    ("PERF-B1-06 / PERF-B1-09", "login and register", "DB pool (connection held across bcrypt)", "a burst of wrong-password logins / register spam",
     "release the session before bcrypt; rate-limit register", "k6 50 VUs wrong password, watch pool status"),
    ("PERF-B5-01/05/11, PERF-B3-01/04/06", "reports and exports", "worker memory", "wide date ranges / large tables",
     "max date span, row caps, streaming (write_only) workbooks", "export 1 year on a prod-size copy, measure RSS"),
    ("SEC-B2-08", "notification WebSocket", "file descriptors / memory", "one user opening thousands of sockets",
     "per-user and global socket caps", "open 5k sockets from one session"),
    ("PERF-B2-07", "web push fan-out", "shared default executor", "users with thousands of push subscriptions",
     "cap subscriptions per user; bounded push pool", "seed 2k subscriptions, trigger a push"),
    ("PERF-ALL-01", "group/DM unread counts", "DB CPU", "grows with total messages ever sent",
     "last-read marker or bounded window", "EXPLAIN ANALYZE for a heavy user"),
]
for r in CHK:
    w("| " + " | ".join(r) + " |")

w("\n---\n\n## 5. Systemic issues (root causes)\n")
w("| ID | Pattern | Occurrences | Systemic fix |\n|---|---|---|---|")
SYS = [
    ("ROOT-1", "**Fix applied to one place, not its siblings**",
     f"{len(ext)} findings extend an earlier one (e.g. SEC-026 → CHK-ALL-01/SEC-B6-24, SEC-025 → SEC-B3-02, SEC-055 → SEC-B2-06, "
     "MNT-004 → LEAK-B2-01, BUG-011 → BUG-B2-02, poison-event isolation → REL-B4-02)",
     "when fixing, grep every sibling route/provider and add a guard test that scans all of them (like route_auth_guard_smoke.py)"),
    ("ROOT-2", "**Network clients without timeouts / deadlines**", "REL-B6-02, CHK-ALL-02, REL-B6-03, SEC-B5-07 (SMTP)",
     "one shared factory per client type with connect/read timeouts and a total deadline"),
    ("ROOT-3", "**Unbounded date ranges, row counts and in-memory exports**",
     "PERF-B5-01/03/05/11, PERF-B3-01/04/06, BUG-B5-02, BUG-B3-09, PERF-F5-06/08",
     "one shared date-range validator (min/max year, max span) + row caps + openpyxl write_only streaming"),
    ("ROOT-4", "**Check-then-insert races** (500 on unique clash or duplicate rows)",
     "BUG-B1-10, BUG-B2-02, BUG-B2-06, BUG-B2-10, BUG-B3-10, BUG-B4-04, BUG-B3-02",
     "unique constraints + INSERT … ON CONFLICT (the utils/receipts.py pattern)"),
    ("ROOT-5", "**Stale-response races on the dashboard** (old response overwrites the new view)",
     "BUG-F2-02/05/07/09/10, BUG-F4-01/04/07/09, BUG-F5-04/09, BUG-F3-02/03",
     "one shared hook (request id / AbortController) or React Query keyed by the filters"),
    ("ROOT-6", "**Cancel on a prompt still runs the action** (`showPrompt(...) ?? ''`)",
     "BUG-F4-02 (+ BUG-F3-05 call sites: TrackingPanel, InboxPanel, AdminRequestPanel, AdminPasswordTab, AdminLoginTab)",
     "treat null as cancel at every call site; grep/lint rule for `showPrompt(` + `?? ''`"),
    ("ROOT-7", "**UTC vs India time in date handling**", "BUG-F5-02/03/05, BUG-B5-04, BUG-B5-10",
     "one local-date formatter on the dashboard (dateRanges.js already has it); IST helper on the backend"),
    ("ROOT-8", "**Request body limits only on /api/providers**", "CHK-ALL-01, SEC-B6-24",
     "global body-size middleware with per-route overrides"),
]
for r in SYS:
    w("| " + " | ".join(r) + " |")

w("\n---\n\n## 6. Comparison with the earlier audit (148 findings)\n")
pri = collections.defaultdict(list)
for f in live:
    for p in priors(f):
        pri[p].append(f["id"])
w("Earlier findings that round 9 shows are **not fully closed** (earlier status from `audit/findings.json`):\n")
w("| Earlier ID | Earlier status | Earlier title | Round 9 finding(s) |\n|---|---|---|---|")
for p in sorted(pri):
    of = OLD.get(p)
    if of:
        w(f"| {p} | {of.get('status', 'open')} | {cell(of['title'], 90)} | {', '.join(pri[p])} |")
w(f"\n**{len(live) - len(ext)} findings are new** (not related to any earlier finding).\n")

w("---\n\n## 7. Findings\n")
w("Grouped by severity. **crash risk** = can crash or freeze a backend worker or white-screen the dashboard. "
  "Duplicates folded into other findings are listed at the end.\n")
for sev in SEV:
    rows = [f for f in live if f["severity"] == sev]
    if not rows:
        continue
    w(f"### {sev.capitalize()} ({len(rows)})\n")
    for f in rows:
        tag = " · **crash risk**" if f.get("crash_risk") else ""
        pr = f" · **Extends:** {f['prior_id']}" if f.get("prior_id") else ""
        w(f"#### {f['id']} · {f['title']}")
        w(f"**Severity:** {f['severity']} · **Confidence:** {f.get('confidence')} · **Category:** {f.get('category')} · "
          f"**CWE:** {f.get('cwe', '-')}{tag}{pr}")
        w(f"**Where:** `{f['file']}:{f.get('line')}` — {f['component']} ({f['layer']}) · **Exposure:** {f.get('exposure')} · "
          f"**Effort:** {f.get('effort')}")
        if f.get("locations"):
            w(f"**Also at:** {cell(', '.join(map(str, f['locations'])), 400)}")
        w("\n**Evidence**\n```\n" + str(f.get("evidence", "")).strip()[:900] + "\n```")
        w(f"**Trigger:** {cell(f.get('trigger'), 700)}\n")
        w(f"**Impact:** {cell(f.get('impact'), 700)}\n")
        w(f"**Fix:** {cell(f.get('fix'), 900)}\n")
        w(f"**Verify:** {cell(f.get('verify'), 400)}\n")
        if f.get("verification"):
            vv = f["verification"]
            ch = f" (was {f['severity_before_verification']})" if f.get("severity_before_verification") else ""
            w(f"*Verifier ({vv['by']}): {vv['verdict']}{ch} — {cell(vv['reason'], 400)}*\n")
w("### Folded duplicates\n")
w("| ID | Duplicate of | Note |\n|---|---|---|")
for f in dis:
    w(f"| {f['id']} | {f.get('duplicate_of', '-')} | {cell(f.get('dismissed_reason'), 160)} |")

w("\n---\n\n## 8. Leaks summary\n")
w("### Secret leaks\n| ID | Type | File | Masked value | Action |\n|---|---|---|---|---|")
w("| LEAK-B6-20 | rejected request values (can include passwords / reset tokens) logged by the 422 handler | `backend/main.py:887` | n/a | log only `loc`/`type`, not `input` |")
w("| SEC-B5-06 | demo seed password in source | `backend/utils/credit_report/live_sheet.py:782` | `Rmw@****` | remove or read from env; no demo seeding outside local |")
w("| SEC-B6-11 | admin password passed on the command line (shell history / ps) | repair script | n/a | prompt with getpass |")
w("\n### Memory / resource leaks\n| ID | Resource | File | Trigger | Growth |\n|---|---|---|---|---|")
for i, res, trig, gr in [
    ("SEC-B1-11", "in-process revoked-session store", "anonymous logout loop (no Redis)", "unbounded"),
    ("LEAK-B6-05", "edge worker in-memory cache", "many distinct cache keys", "unbounded per isolate"),
    ("LEAK-F1-02", "React Query cache across logout", "logout then login as another user", "previous user's data kept"),
    ("LEAK-F1-08", "realtime heartbeat timer", "idle-close then reconnect", "heartbeat cleared on the new socket"),
    ("LEAK-B5-13", "credit-report read-only engine", "concurrent first exports", "extra engines (no idle connections on NullPool)"),
]:
    f = by.get(i)
    if f:
        w(f"| {i} | {res} | `{f['file']}:{f.get('line')}` | {trig} | {gr} |")

w("\n---\n\n## 9. Dependency vulnerabilities\n")
w("| Package | Version | Advisory | Severity | Fixed in | Used at runtime? |\n|---|---|---|---|---|---|")
w("| (dashboard, npm audit) | — | none | — | — | — |")
w("\n`npm audit` on `my-dashboard`: **0 vulnerabilities** (473 packages). **pip-audit failed** (the remote end closed the "
  "connection) — Python dependencies are **not checked** this round; re-run `pip-audit -r backend/requirements.txt` with network access.\n")

w("---\n\n## 10. Fix plan (ordered by risk priority)\n")
w("| # | ID | Title | Component | Severity | Effort | Status |\n|---|---|---|---|---|---|---|")
for r in S["fix_plan"]:
    w(f"| {r['rank']} | {r['id']} | {cell(r['title'], 120)} | {r['component']} | {r['severity']} | {r['effort']} | ☐ open |")
w(f"\n**Quick wins (high, effort S):** {', '.join(S['quick_wins'])}\n")

w("---\n\n## 11. Positive observations\n")
for s in [
    "The 8 fix rounds held up: the verifiers found **no regression that re-opens a critical issue**; what remains are gaps in the coverage of earlier fixes.",
    "Link safety is consistent: every dynamic `href` on the dashboard goes through `safeHref`, no `dangerouslySetInnerHTML`, `postMessage` listeners check origin and source.",
    "Message access checks (group membership, DM scope, notifications) and report access (admin-only routes, feature grants) were checked and hold.",
    "Round-8 additions (`utils/capture_guard.py`, `job_lease.py` no_overlap) were reviewed by three agents and found sound; the gap is only that media routes don't take a concurrency slot.",
    "Extension release signing, checksum and zip-path checks are solid; XLSX exports neutralise formulas.",
    "The production build ships a CSP with `script-src 'self'`, which blocks the would-be XSS in the report preview (SEC-F5-01).",
]:
    w(f"- {s}")

w("\n---\n\n## Appendix\n")
w("- **Tools run:** npm audit (my-dashboard: 0 vulnerabilities; cursor-extension also run), eslint (my-dashboard; raw JSON in "
  "`audit/round9/raw/`), bandit on `backend/` (55 results: 8 high B324 sha1/md5 used for ids, not security; B608 and B610 "
  "false positives; B310 led to SEC-B4-08).")
w("- **Tools failed:** pip-audit — network error (remote end closed the connection); grep sweeps — hung and were stopped. "
  "Their areas are NOT confirmed clean.")
w("- **Connected tools used:** none (no Semgrep / Snyk / Sentry MCP connected).")
w("- **Tools missing:** gitleaks, trufflehog, semgrep (e.g. `winget install gitleaks`, `pip install semgrep`).")
w(f"- **Verification:** {V['confirmed']} confirmed, {V['downgraded']} downgraded, {V['upgraded']} upgraded, {V['duplicate']} "
  f"duplicates (+2 root-cause merges by the lead), 0 dismissed as false positives; {newv} new finding added by the "
  "adversarial pass (BUG-V5-01).")
w("- **Dismissed scanner results:** bandit B608 `reports_router.py:3249` (table names from information_schema, isalnum-checked); "
  "B610 `dashboard_workbook.py:1658` (`extra` is a callback parameter, not Django `.extra()`); B324 sha1/md5 (non-security identifiers).")
w("- **Not covered:** browser extensions and Cursor extension (out of scope); one-off repair scripts only partly; Sheets beyond "
  "the poll path and webhook; per-request auth cost not fully traced. Agents ran in small batches because of tool stalls and "
  "a usage limit; every batch was finished and verified.")
w("- **Methodology:** bandit / npm audit / eslint + 18 parallel expert reviews (6 security, 6 bug, 5 frontend, 1 architecture) "
  "over 27 components, merge and de-duplication (`_merge.py`), adversarial verification of every finding in 6 batches "
  "(`verify/`), verdicts applied by `_apply_verdicts.py`, scoring by `.claude/skills/code-audit/scripts/validate_findings.py`.")
w("- **Files:** `audit/round9/findings.json` (live list with statuses), `scores.json`, `findings_raw.json` (before "
  "verification), `results/` (raw agent output), `verify/` (verdicts), `inventory.json`, `components.json`.")

open(R + "AUDIT_REPORT_ROUND9.md", "w", encoding="utf-8", newline="\n").write("\n".join(o) + "\n")
print("written", len(o), "lines")
