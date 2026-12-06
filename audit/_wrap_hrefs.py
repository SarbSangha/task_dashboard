# Wraps the listed dynamic href={...} attributes in safeHref(...) and adds the import (SEC-015).
import os, re, shutil, sys
SRC = "my-dashboard/src"
W = "components/leftsidebar/compofleftsidebar"
TARGETS = [  # (file relative to src, approx line of the sink)
 (f"{W}/workspace/tabs/claude-capture/ClaudeConversationDetailDrawer.jsx", 32),
 (f"{W}/workspace/CompanyMemberPreview.jsx", 499),
 (f"{W}/workspace/Tools.jsx", 4508), (f"{W}/workspace/Tools.jsx", 4526),
 (f"{W}/workspace/tabs/grammarly-docs-capture/GrammarlyDocsSessionDetailDrawer.jsx", 30),
 (f"{W}/workspace/tabs/figma-capture/FigmaUsageDashboard.jsx", 126),
 (f"{W}/workspace/tabs/heygen-capture/GenerationDetailPanel.jsx", 128),
 (f"{W}/workspace/tabs/freepik-capture/GenerationDetailPanel.jsx", 133),
 (f"{W}/workspace/tabs/chatgpt-capture/ConversationInsightsPanel.jsx", 239),
 (f"{W}/inbox/InboxCard.jsx", 427), (f"{W}/inbox/InboxCard.jsx", 757),
 (f"{W}/inbox/TaskDetailModal.jsx", 316), (f"{W}/inbox/TaskDetailModal.jsx", 382),
 (f"{W}/outbox/OutboxTaskCard.jsx", 331), (f"{W}/outbox/OutboxTaskCard.jsx", 654),
 ("components/taskWorkflow/TaskWorkflow.jsx", 652),
 ("components/reports/usageSpend/OutputPreviewModal.jsx", 253),
 (f"{W}/trending/TrendingsPanel.jsx", 1257),
 (f"{W}/trending/kling/KlingGenerationDrawer.jsx", 262),
 (f"{W}/trending/kling/KlingCardMenu.jsx", 122),
 ("components/reports/sections/UserDetail.jsx", 266),
]
HREF = re.compile(r"href=\{(?!safeHref\()(.+?)\}(?=[\s>/]|$)")
backup_root = "audit/baseline/files"
changed = {}
for rel, line in TARGETS:
    path = os.path.join(SRC, rel)
    if path not in changed:
        dst = os.path.join(backup_root, path)
        if not os.path.exists(dst):
            os.makedirs(os.path.dirname(dst), exist_ok=True); shutil.copy2(path, dst)
        changed[path] = open(path, encoding="utf-8").read().split("\n")
    lines = changed[path]
    # nearest href={...} to the reported line, within 5 lines
    best = None
    for i in range(max(0, line - 6), min(len(lines), line + 5)):
        if HREF.search(lines[i]) and (best is None or abs(i + 1 - line) < abs(best + 1 - line)):
            best = i
    if best is None:
        print("NOT FOUND", path, line); sys.exit(1)
    before = lines[best]
    expr = HREF.search(before).group(1)
    inner = expr[:-len(" || undefined")] if expr.endswith(" || undefined") else expr
    lines[best] = before.replace(f"href={{{expr}}}", f"href={{safeHref({inner})}}", 1)
    print(f"{rel}:{best + 1}: href={{{expr}}} -> href={{safeHref({inner})}}")
for path, lines in changed.items():
    text = "\n".join(lines)
    if "utils/safeUrl" not in text:
        depth = os.path.relpath(os.path.join(SRC, "utils"), os.path.dirname(path)).replace("\\", "/")
        imports = [m.end() for m in re.finditer(r"^import[^\n]*;\s*$", text, re.M)]
        if not imports:
            print("NO IMPORTS", path); sys.exit(1)
        at = imports[-1]
        text = text[:at] + f"\nimport {{ safeHref }} from '{depth}/safeUrl';" + text[at:]
    open(path, "w", encoding="utf-8", newline="").write(text)
print(f"\n{len(TARGETS)} sinks wrapped in {len(changed)} files")
