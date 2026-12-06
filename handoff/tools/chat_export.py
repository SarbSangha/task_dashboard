"""Export the visible conversation (user messages + Claude's text replies) to Markdown, redacted."""
import json
import re
import sys
from datetime import datetime, timedelta, timezone

SRC, OUT = sys.argv[1], sys.argv[2]
IST = timezone(timedelta(hours=5, minutes=30))

REDACT = [
    (re.compile(r"\b[0-9a-f]{40,128}\b"), "***HASH-REDACTED***"),
    (re.compile(r"[0-9a-f]{40,128}"), "***HASH-REDACTED***"),
    (re.compile(r"(postgres(?:ql)?(?:\+\w+)?://)[^\s'\"<>]+", re.I), r"\1***REDACTED***"),
    (re.compile(r"(redis://)[^\s'\"<>]+", re.I), r"\1***REDACTED***"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}(\.[A-Za-z0-9_\-]+)?"), "***JWT-REDACTED***"),
    (re.compile(r"\b(sk|pk|rk)[-_](live|test|ant|proj)?[-_]?[A-Za-z0-9_\-]{16,}"), "***KEY-REDACTED***"),
    (re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key|token|bearer)(\s*[:=]\s*|\s+)(['\"]?)[A-Za-z0-9_\-\.\+/=]{12,}\3"),
     r"\1\2***REDACTED***"),
    (re.compile(r"\b[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{20,}\b"), "***SIGNED-TOKEN-REDACTED***"),
]
SYSTEM_BITS = re.compile(r"<system-reminder>.*?</system-reminder>|<ide_[a-z_]+>.*?</ide_[a-z_]+>|<command-[a-z]+>.*?</command-[a-z]+>",
                         re.S)


def redact(text: str) -> str:
    for pat, rep in REDACT:
        text = pat.sub(rep, text)
    return text


def texts(content):
    if isinstance(content, str):
        return [content]
    out = []
    for item in content or []:
        if isinstance(item, dict) and item.get("type") == "text":
            out.append(item.get("text") or "")
    return out


turns = []
with open(SRC, encoding="utf-8") as f:
    for line in f:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") not in ("user", "assistant") or d.get("isSidechain"):
            continue
        msg = d.get("message") or {}
        content = msg.get("content")
        if d["type"] == "user" and isinstance(content, list) and any(
                isinstance(i, dict) and i.get("type") == "tool_result" for i in content):
            continue
        body = "\n".join(t for t in texts(content) if t.strip())
        body = SYSTEM_BITS.sub("", body).strip()
        if not body:
            continue
        if d["type"] == "user" and (body.startswith("This session is being continued") or body.startswith("Caveat:")):
            body = "_(context summary inserted by Claude Code after the conversation got long - omitted)_"
        ts = d.get("timestamp")
        when = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(IST).strftime("%a %d %b, %H:%M") if ts else ""
        who = "User" if d["type"] == "user" else "Claude"
        if turns and turns[-1][0] == who and turns[-1][2] == body:
            continue
        turns.append((who, when, body))

with open(OUT, "w", encoding="utf-8") as out:
    out.write("# Chat log - office PC session, 30 Nov - 1 Dec 2026\n\n")
    out.write("_Exported from the Claude Code session transcript. Only the visible conversation is kept: the user's "
              "messages and Claude's text replies (tool calls, tool output and agent traffic are left out). Times are "
              "IST. Anything that looked like a password, token, key or database URL was replaced with "
              "***REDACTED***. Earlier sessions (home PC, rounds 1-9) are summarised in HANDOFF.md, not here._\n\n")
    users = sum(1 for t in turns if t[0] == "User")
    out.write(f"{users} user messages, {len(turns) - users} Claude replies.\n\n---\n\n")
    day = None
    for who, when, body in turns:
        if when and when.split(',')[0] != day:
            day = when.split(',')[0]
            out.write(f'# {day}' + chr(10) + chr(10))
        heading = "## 🧑 User" if who == "User" else "### 🤖 Claude"
        out.write(f"{heading} ({when})\n\n{redact(body)}\n\n")
print(len(turns), "turns written")
