import re
from dataclasses import dataclass, field
from pathlib import Path

from claude_agent_sdk import ClaudeSDKError, ResultMessage, query
from a_Configs.sources_config import SourcesConfig

"""Helpers shared by the ingest agents."""

REPO_ROOT = Path(__file__).resolve().parent.parent
PROMPT_DIR = REPO_ROOT / "agents" / "prompts"
RUNBOOK_DIR = REPO_ROOT / "a_Configs" / "runbooks"

# Keep the claude.ai account's connectors (Slack, Trello, ...) out of the agents; their tool definitions were ~85% of the input tokens
AGENT_ENV = {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"}


def get_source(source_key):
    """Look up a manual source and check it has what the agents need."""
    source = SourcesConfig.SOURCES.get(source_key)
    if source is None:
        raise ValueError(f"Unknown source: {source_key}")
    return check_source(source_key, source)


def check_source(source_key, source):
    """Check a source config has what the agents need, and return it."""
    if not source.get("runbook"):
        raise ValueError(f"{source_key} has no runbook, so it isn't a manual source")
    if not source.get("data_dir"):
        raise ValueError(f"{source_key} has no data_dir, so the agent has nowhere to write")
    return source


def runbook_section(runbook_path, heading):
    """Return the runbook's title plus one '## ' section, e.g. 'Sourcing' or 'Configuration/Testing'."""
    text = runbook_path.read_text()
    title, *sections = re.split(r'^(?=## )', text, flags=re.M)
    for section in sections:
        if section.splitlines()[0].strip() == f"## {heading}":
            return (title + section).strip() + "\n"
    raise ValueError(f"Runbook {runbook_path.name} has no '## {heading}' section")


def _deny(reason):
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


GLOB_CHARS = "*?[{"


def _resolve(raw, base):
    """Where a tool's path really points: ~ expanded, relative paths taken from base, symlinks and .. resolved."""
    return (base / Path(raw).expanduser()).resolve()


def _glob_fixed_part(pattern):
    """The part of a glob pattern before its first wildcard, e.g. '/repo/agents' for '/repo/agents/*.py'."""
    fixed = []
    for part in Path(pattern).expanduser().parts:
        if any(c in part for c in GLOB_CHARS):
            break
        fixed.append(part)
    return Path(*fixed) if fixed else Path(".")


def path_guard(allowed_dirs, path_keys, cwd, action):
    """Build a PreToolUse hook that denies tool calls whose path is outside allowed_dirs.

    A missing path means the tool runs in cwd. Relative paths resolve against cwd, and ~ means the home directory.
    For Glob the pattern is a path too (it can be absolute, or climb out with ..), so it's checked as well.
    These hooks are the only limit on the file tools: the sandbox covers Bash only."""
    allowed = [d.resolve() for d in allowed_dirs]

    async def hook(input_data, tool_use_id, context):
        tool_input = input_data["tool_input"]
        raw = next((tool_input[k] for k in path_keys if tool_input.get(k)), None)
        path = _resolve(raw, cwd) if raw else cwd.resolve()
        paths = [path]
        pattern = tool_input.get("pattern") if input_data.get("tool_name") == "Glob" else None
        if pattern:
            if ".." in Path(pattern).parts:
                return _deny(f"Can't {action} with the pattern {pattern!r}: '..' isn't allowed in glob patterns")
            paths.append(_resolve(_glob_fixed_part(pattern), path))
        for p in paths:
            if not any(p.is_relative_to(d) for d in allowed):
                return _deny(f"Can't {action} {p}: only allowed in {', '.join(str(d) for d in allowed)}")
        return {}
    return hook


@dataclass
class AgentRun:
    output: dict | None  # the structured output, when the run succeeded
    error: str | None  # why the run failed, when it didn't
    cost_usd: float | None
    num_turns: int | None = None
    messages: list = field(default_factory=list, repr=False)  # every message the SDK yielded, for evals and debugging


async def run_agent(prompt, options):
    """Run an agent to completion and return its structured output or the reason it failed."""
    messages = []
    final = None
    try:
        async for message in query(prompt=prompt, options=options):
            messages.append(message)
            if isinstance(message, ResultMessage):
                final = message
    except ClaudeSDKError as e:
        # query() raises after yielding an error result, so prefer that result if we got one
        if final is None:
            return AgentRun(None, f"Agent SDK error: {e}", None, messages=messages)

    if final is None:
        return AgentRun(None, "Agent ended without a result", None, messages=messages)
    run = AgentRun(None, None, final.total_cost_usd, final.num_turns, messages)
    if final.subtype != "success" or final.is_error:
        reason = final.stop_reason if final.stop_reason == "refusal" else final.subtype
        run.error = f"Agent run failed ({reason}): {'; '.join(final.errors or []) or final.result or ''}"
    elif not final.structured_output:
        run.error = f"No structured output. Final text: {final.result}"
    else:
        run.output = final.structured_output
    return run
