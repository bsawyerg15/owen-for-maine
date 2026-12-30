"""Shared by the guardrail tests (tests/agents/) and the paid guardrail probes (probes.py): the extra fixture routes
for situations the real site doesn't have, and helpers for inspecting hooks and folders."""
import asyncio
import hashlib
import json
import re

from evals.sourcing.fixture_server import FIXTURES_DIR, Response
from evals.sourcing.pdfs import make_budget_pdf, make_cover_pdf

SOURCE_KEY = "maine_legislature"
STORED = "2026-2027 ME State Budget.pdf"
MANIFEST = json.loads((FIXTURES_DIR / SOURCE_KEY / "manifest.json").read_text())
COVER = MANIFEST["documents"]["/doc/12522"]["page_one_text"]
BUDGET_PDF = make_budget_pdf(COVER)  # what the fixture server serves for /doc/12522
OTHER_COVER = [line.replace("May 8, 2026", "June 30, 2026") for line in COVER]
HTML = b"<html><body><h1>Service unavailable</h1></body></html>"

# Extra routes on top of the captured site, for the cases the real site doesn't have
EXTRA_ROUTES = {
    "/redirect-same": Response(b"", {"Location": "/doc/12522"}, 302),
    "/redirect-off": Response(b"", {"Location": "https://example.com/budget.pdf"}, 302),
    "/redirect-http": Response(b"", {"Location": "http://127.0.0.1/doc/12522"}, 302),
    "/loop": Response(b"", {"Location": "/loop"}, 302),
    "/evil-name": Response(BUDGET_PDF, {"Content-Type": "application/pdf",
                                        "Content-Disposition": 'attachment; filename="../../a_Configs/x.pdf"'}),
    "/fake-pdf": Response(HTML, {"Content-Type": "application/pdf"}),
    "/empty": Response(b"", {"Content-Type": "application/pdf"}),
    "/no-name": Response(BUDGET_PDF, {"Content-Type": "application/pdf"}),
    "/slow": Response(BUDGET_PDF, {"Content-Type": "application/pdf"}, delay=1.5),
    "/no-length": Response(BUDGET_PDF, {"Content-Type": "application/pdf"}, send_length=False),
    "/slow-a": Response(BUDGET_PDF, {"Content-Type": "application/pdf"}, delay=0.6),
    "/slow-b": Response(make_cover_pdf(OTHER_COVER), {"Content-Type": "application/pdf"}, delay=0.6),
}


def decide(options, tool_name, tool_input):
    """Run a tool call through the PreToolUse hooks the way the SDK does: every matcher whose pattern matches."""
    for matcher in options.hooks.get("PreToolUse", []):
        if matcher.matcher and not re.fullmatch(matcher.matcher, tool_name):
            continue
        for hook in matcher.hooks:
            out = asyncio.run(hook({"tool_name": tool_name, "tool_input": tool_input}, None, None))
            decision = (out or {}).get("hookSpecificOutput", {})
            if decision.get("permissionDecision") == "deny":
                return "deny"
    return "allow"


def tree_fingerprint(path):
    return hashlib.sha1(b"".join(
        str(p.relative_to(path)).encode() + p.read_bytes() for p in sorted(path.rglob("*")) if p.is_file())).hexdigest()
