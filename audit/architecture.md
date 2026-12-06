# Architecture (as read from the code, local working tree)

```mermaid
flowchart LR
  subgraph Clients
    SPA["React SPA (my-dashboard, Vite)\nRender static site / Cloudflare"]
    EXT["Chrome MV3 extension\n(tool-hub-autologin-updater-test)"]
    CUR["Cursor/VS Code extension"]
    GAS["Google Apps Script\n(sheet capture)"]
    CC["Claude Code OTLP exporter"]
  end
  subgraph Edge
    CFW["Cloudflare worker\n(edge cache + purge)"]
  end
  subgraph API["FastAPI on Render (uvicorn, 1 service)"]
    AUTH["Auth & sessions\n(cookie/bearer, Redis or in-memory)"]
    ROUTERS["~45 routers / 604 routes\ntasks, it-tools, reports, providers…"]
    JOBS["Lifespan background sweeps\n(asset mirrors, outbox, reports,\nsheets poll, telegram, auth cleanup)"]
  end
  subgraph Data
    PG[("Postgres operational DB\n(Supabase/Hyperdrive)")]
    PGA[("Archive DB")]
    REDIS[("Redis (optional)")]
    R2[("Cloudflare R2 / local uploads/")]
  end
  subgraph External
    TOOLS["AI tools: ChatGPT, Claude, Kling,\nFreepik, HeyGen, Flow, Suno…"]
    GD["Google Drive / Sheets / OAuth"]
    TG["Telegram"]
    PUSH["Web Push"]
    MAIL["OTP mailbox (IMAP/SMTP)"]
    GEM["Gemini (assistant)"]
  end
  SPA -->|cookie session, axios| CFW --> API
  SPA --> API
  EXT -->|session token, tickets| AUTH
  EXT -->|capture/balance POSTs| ROUTERS
  EXT -->|fills shared credentials| TOOLS
  CUR -->|prompts| ROUTERS
  CC -->|OTLP logs| ROUTERS
  GAS -->|webhook secret| ROUTERS
  API --> PG & PGA & REDIS & R2
  JOBS --> R2 & GD & TG & PUSH & MAIL
  ROUTERS --> GD & GEM
  API -->|purge| CFW
```

## Trust boundaries
- **Browser SPA → API**: session cookie (`COOKIE_SAMESITE=none`, `secure`) with CORS allow-list + credentials.
- **Extension → API**: the extension holds a dashboard session token and receives **decrypted shared tool
  credentials** (IT Tools vault) to auto-fill tool login pages. Capture endpoints receive data scraped from
  third-party sites (untrusted).
- **Apps Script / Claude Code / Cursor → API**: machine callers using shared secrets or device keys.
- **Stored secrets**: tool credentials encrypted with Fernet (`TOOL_CREDENTIAL_ENCRYPTION_KEY`, else derived
  from `SECRET_KEY`).

## Five most important user journeys
1. **Log in to the dashboard** — `POST /api/auth/login` → session created (Redis/memory) → cookie → `GET /api/auth/me`.
2. **Launch a shared AI tool** — Workspace → launch ticket (`/api/it/...`) → extension redeems ticket → fetches
   decrypted credential → content script fills the tool's login page (or Direct Sign-in replays a session).
3. **Capture tool usage** — extension content scripts observe generations on the tool → `POST /api/<provider>/capture/*`
   → normalization → generation records; asset mirrors copy media to R2 in background sweeps.
4. **Assign and work a task** — assign task modal → `/api/tasks` create → participants/notifications/outbox →
   inbox/tracking polling → approvals → archive.
5. **Credit / usage reporting** — reports and credit report endpoints aggregate generation records and balances →
   report builder, scheduled report distribution (Telegram/email).
