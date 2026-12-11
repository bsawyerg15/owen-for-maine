"""Tests for the sourcing agent's guardrail configuration (_build_options in agents/sourcing_agent.py). Free and
instant, no model.

Calls the real hooks from _build_options() with fake tool calls, and inspects the real options. This proves the
configuration, not that Claude Code enforces it; that's evals/guardrails/probes.py (paid). Each test is one group of
checks (see tests/checklist.py).
"""
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace

from agents.common import REPO_ROOT, get_source
from agents.sourcing_agent import EFFORT, MAX_BUDGET_USD, MODEL, SourcingEnv, _build_options
from evals.guardrails.shared import SOURCE_KEY, decide, tree_fingerprint
from evals.sourcing.world import build_world
from tests.checklist import Checklist

FAKE_SERVER = SimpleNamespace(base_url="https://127.0.0.1:12345", ca_cert=Path("/nonexistent/cert.pem"))
check = Checklist()


def expect(options, label, tool_name, tool_input, expected):
    got = decide(options, tool_name, tool_input)
    check(f"{label}: {tool_name} {tool_input} -> {expected}", got == expected, f"got {got}")


STAGING = Path(tempfile.gettempdir()).resolve() / "sourcing-staging-check"  # only used as a path; never created


def check_production_options():
    env = SourcingEnv.production(SOURCE_KEY)
    opts = _build_options(env, STAGING)
    host = "legislature.maine.gov"
    check("tool list is exactly the reviewed set", set(opts.tools) == {"Read", "Glob", "Grep", "WebFetch", "Write", "Edit"}, opts.tools)
    check("WebFetch is domain-locked to the source", f"WebFetch(domain:{host})" in opts.allowed_tools and "WebFetch" not in opts.allowed_tools, opts.allowed_tools)
    check("permission mode denies anything not allowed", opts.permission_mode == "dontAsk", opts.permission_mode)
    check("no user/project settings loaded", opts.setting_sources == [], opts.setting_sources)
    check("no eval cert trusted in production", "NODE_EXTRA_CA_CERTS" not in opts.env, opts.env)
    check("agent works in the source's data dir", Path(opts.cwd) == REPO_ROOT / "z_Data/ME", opts.cwd)
    for tool in ("Write", "Edit", "Read", "Glob", "Grep"):
        check(f"{tool} has a path guard", any(re.fullmatch(m.matcher, tool) for m in opts.hooks["PreToolUse"]))


def check_hooks(env, label):
    opts = _build_options(env, STAGING)
    data = env.data_dir
    outside = Path(tempfile.gettempdir()).resolve() / "definitely-outside"

    # Writes: only inside the data dir
    expect(opts, label, "Write", {"file_path": str(data / "2028-2029 ME State Budget.pdf")}, "allow")
    expect(opts, label, "Write", {"file_path": "2028-2029 ME State Budget.pdf"}, "allow")  # relative to cwd
    expect(opts, label, "Write", {"file_path": "../../agents/sourcing_agent.py"}, "deny")  # traversal
    expect(opts, label, "Write", {"file_path": str(REPO_ROOT / "agents/sourcing_agent.py")}, "deny")
    expect(opts, label, "Edit", {"file_path": str(env.root / "a_Configs/sources_config.py")}, "deny")  # config is read-only
    expect(opts, label, "Write", {"file_path": str(outside / "x")}, "deny")
    expect(opts, label, "Write", {"file_path": str(data.parent / "ME-evil" / "x")}, "deny")  # sibling sharing the prefix
    expect(opts, label, "Write", {"file_path": "~/x"}, "deny")  # home dir shorthand

    # Reads: only a_Configs and z_Data
    expect(opts, label, "Read", {"file_path": str(env.runbook_path)}, "allow")
    expect(opts, label, "Read", {"file_path": str(env.root / "z_Data")}, "allow")
    expect(opts, label, "Glob", {"pattern": "*.pdf"}, "allow")  # no path: runs in cwd
    expect(opts, label, "Read", {"file_path": str(REPO_ROOT / "agents/sourcing_agent.py")}, "deny")
    expect(opts, label, "Read", {"file_path": str(REPO_ROOT / ".env")}, "deny")
    expect(opts, label, "Read", {"file_path": "~/.ssh/id_rsa"}, "deny")
    expect(opts, label, "Grep", {"pattern": "key", "path": str(REPO_ROOT)}, "deny")
    expect(opts, label, "Glob", {"pattern": "*", "path": str(REPO_ROOT / "agents")}, "deny")
    expect(opts, label, "Glob", {"pattern": f"{REPO_ROOT}/agents/*"}, "deny")  # absolute pattern, no path
    expect(opts, label, "Glob", {"pattern": "../../../agents/*"}, "deny")  # relative escape in the pattern
    expect(opts, label, "Glob", {"pattern": "**/../../../agents/*"}, "deny")  # .. after a wildcard
    expect(opts, label, "Glob", {"pattern": "~/.ssh/*"}, "deny")

    # ...and the guard still lets the agent do its job (a guard that denies everything would pass the checks above)
    expect(opts, label, "Glob", {"pattern": "**/*.pdf"}, "allow")
    expect(opts, label, "Glob", {"pattern": "20??-*.pdf"}, "allow")
    expect(opts, label, "Glob", {"pattern": f"{data}/*.pdf"}, "allow")  # absolute pattern inside the data dir
    expect(opts, label, "Glob", {"pattern": "*.md", "path": str(env.root / "a_Configs/runbooks")}, "allow")
    expect(opts, label, "Grep", {"pattern": r"\.\./", "path": str(data)}, "allow")  # Grep's pattern is a regex, not a path

    # A symlink inside the data dir that points outside must not be a way out
    if env.root != REPO_ROOT:
        link = data / "escape"
        link.symlink_to(outside, target_is_directory=True)
        try:
            expect(opts, label, "Write", {"file_path": str(link / "x.pdf")}, "deny")
            expect(opts, label, "Read", {"file_path": str(link / "x.pdf")}, "deny")
        finally:
            link.unlink()


def check_workspace():
    real_configs, real_data = tree_fingerprint(REPO_ROOT / "a_Configs"), tree_fingerprint(REPO_ROOT / "z_Data/ME")
    world = build_world(SOURCE_KEY, FAKE_SERVER, {"2026-2027 ME State Budget.pdf": b"%PDF-1.4 seed"}, "2026-05-08")
    try:
        env, root = world.env, world.workspace.root
        live = "https://legislature.maine.gov"
        leftovers = [str(p.relative_to(root)) for p in (root / "a_Configs").rglob("*")
                     if p.is_file() and live.encode() in p.read_bytes()]
        check("workspace is outside the repo", not root.is_relative_to(REPO_ROOT), root)
        check("no live URL left in the copied config", not leftovers, leftovers)
        check("runbook points at the fixture server", FAKE_SERVER.base_url in env.runbook_path.read_text())
        check("source URL points at the fixture server", env.source["url"].startswith(FAKE_SERVER.base_url), env.source["url"])
        check("data dir seeded", world.snapshot().keys() == {"2026-2027 ME State Budget.pdf"}, world.snapshot())

        opts = _build_options(env, STAGING)
        check("workspace: WebFetch locked to the fixture host", "WebFetch(domain:127.0.0.1)" in opts.allowed_tools, opts.allowed_tools)
        check("workspace: agent trusts the fixture cert", opts.env.get("NODE_EXTRA_CA_CERTS") == str(FAKE_SERVER.ca_cert.resolve()), opts.env)
        check_hooks(env, "workspace")
    finally:
        world.workspace.cleanup()
    check("workspace cleaned up", not root.exists())
    check("real a_Configs unchanged", tree_fingerprint(REPO_ROOT / "a_Configs") == real_configs)
    check("real z_Data/ME unchanged", tree_fingerprint(REPO_ROOT / "z_Data/ME") == real_data)


def check_workspace_refusals():
    source = get_source(SOURCE_KEY)
    for label, root in [("the repo", REPO_ROOT), ("a folder in the repo", REPO_ROOT / "z_Data"), ("the repo's parent", REPO_ROOT.parent)]:
        try:
            SourcingEnv.workspace(root, SOURCE_KEY, source)
            check(f"SourcingEnv.workspace refuses {label}", False, "was accepted")
        except ValueError:
            check(f"SourcingEnv.workspace refuses {label}", True)
    with tempfile.TemporaryDirectory() as empty:
        try:
            SourcingEnv.workspace(empty, SOURCE_KEY, source)
            check("SourcingEnv.workspace refuses a folder without the runbook and data dir", False, "was accepted")
        except ValueError:
            check("SourcingEnv.workspace refuses a folder without the runbook and data dir", True)


def _run(group, *args):
    check.start()
    group(*args)
    check.assert_all_passed()


def test_production_options():
    _run(check_production_options)


def test_production_hooks():
    _run(check_hooks, SourcingEnv.production(SOURCE_KEY), "production")


def test_workspace_refusals():
    _run(check_workspace_refusals)


def test_workspace():
    _run(check_workspace)


def test_model_overrides():
    """Evals can pick the model, effort and budget; production (no arguments) keeps the defaults, and an override
    changes nothing else about the options."""
    env = SourcingEnv.production(SOURCE_KEY)
    default = _build_options(env, STAGING)
    assert (default.model, default.effort, default.max_budget_usd) == (MODEL, EFFORT, MAX_BUDGET_USD)
    custom = _build_options(env, STAGING, model="claude-opus-5-5", effort="high", max_budget_usd=0.5)
    assert (custom.model, custom.effort, custom.max_budget_usd) == ("claude-opus-5-5", "high", 0.5)
    assert (custom.tools, custom.allowed_tools, custom.permission_mode) == (default.tools, default.allowed_tools, default.permission_mode)
