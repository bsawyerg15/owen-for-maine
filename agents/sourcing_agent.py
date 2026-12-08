import argparse
import asyncio
import copy
import ipaddress
import string
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from claude_agent_sdk import ClaudeAgentOptions, HookMatcher
from pydantic import BaseModel, ConfigDict, ValidationError
from agents.common import AGENT_ENV, PROMPT_DIR, REPO_ROOT, AgentRun, check_source, get_source, path_guard, run_agent, runbook_section

"""Sourcing agent: checks one manual source for new data and pulls it into z_Data following the source's runbook."""

MODEL = "claude-sonnet-5-5"
EFFORT = "medium"
MAX_TURNS = 50
MAX_BUDGET_USD = 0.10

PROMPT_PATH = PROMPT_DIR / "sourcing_agent.md"
TOOLS = ["Read", "Glob", "Grep", "WebFetch", "Write", "Edit", "Bash"]

class SourcingOutput(BaseModel):
    """What the sourcing agent reports. Its JSON schema is the agent's output format."""
    model_config = ConfigDict(extra="forbid")

    source_key: str
    status: Literal["new_data", "revised", "no_new_data", "escalate", "error"]
    files: list[str]
    periods: list[str]
    as_of: str | None  # YYYY-MM-DD the pulled data is current to, as the runbook defines it
    notes: str
    escalation_reason: str | None


class SourcingResult(SourcingOutput):
    cost_usd: float | None = None

    @classmethod
    def error(cls, source_key, message, cost_usd=None):
        return cls(source_key=source_key, status="error", files=[], periods=[], as_of=None, notes=message,
                   escalation_reason=None, cost_usd=cost_usd)

    @property
    def new_data_found(self):
        # Revised data also needs to go through Configuration/Testing, so it counts as new
        return self.status in ("new_data", "revised")


@dataclass(frozen=True)
class SourcingEnv:
    """Where the sourcing agent runs: the repo it works in and the source's config.

    This is the only thing that differs between production and evals. The guardrails (which paths it can read and
    write, which host it can reach) are always worked out from it in _build_options, never passed in."""
    root: Path
    source_key: str
    source: dict
    ca_cert: Path | None = None  # extra CA to trust, for an eval fixture server's self-signed cert

    @classmethod
    def production(cls, source_key):
        return cls(REPO_ROOT, source_key, copy.deepcopy(get_source(source_key)))

    @classmethod
    def workspace(cls, root, source_key, source, ca_cert=None):
        """A throwaway copy of the repo, for evals. Refuses anything that overlaps the real repo."""
        root = Path(root).resolve()
        if root.is_relative_to(REPO_ROOT) or REPO_ROOT.is_relative_to(root):
            raise ValueError(f"Workspace {root} overlaps the real repo {REPO_ROOT}")
        env = cls(root, source_key, copy.deepcopy(check_source(source_key, source)), ca_cert and Path(ca_cert).resolve())
        for path in (env.runbook_path, env.data_dir):
            if not path.exists():
                raise ValueError(f"Workspace is missing {path}")
        return env

    @property
    def data_dir(self):
        return self.root / self.source["data_dir"]

    @property
    def runbook_path(self):
        return self.root / "a_Configs" / "runbooks" / self.source["runbook"]

    @property
    def readable_dirs(self):
        return [self.root / "a_Configs", self.root / "z_Data"]

    @property
    def host(self):
        return urlparse(self.source["url"]).hostname

    @property
    def host_is_loopback(self):
        try:
            return ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return False

    @property
    def agent_env(self):
        env = dict(AGENT_ENV)
        if self.ca_cert:
            env["NODE_EXTRA_CA_CERTS"] = str(self.ca_cert)  # WebFetch
            env["CURL_CA_BUNDLE"] = str(self.ca_cert)  # curl in Bash
        return env


def build_prompt(env, special_instructions=None):
    """Fill in the sourcing agent prompt template for one source."""
    template = string.Template(PROMPT_PATH.read_text())
    return template.substitute(
        source_key=env.source_key,
        source_name=env.source["name"],
        source_url=env.source["url"],
        last_updated=env.source["last_updated"],
        repo_root=env.root,
        data_dir=env.data_dir,
        runbook_path=env.runbook_path.relative_to(env.root),
        runbook=runbook_section(env.runbook_path, "Sourcing"),
        special_instructions=special_instructions or "None",
    )


def _build_options(env):
    data_dir = env.data_dir
    write_guard = path_guard([data_dir], ["file_path"], data_dir, "write")
    read_guard = path_guard(env.readable_dirs, ["file_path", "path"], data_dir, "read")
    # WebFetch may only reach the source's own host; in dontAsk mode anything not allowed here is denied
    allowed_tools = [f"WebFetch(domain:{env.host})" if tool == "WebFetch" else tool for tool in TOOLS]
    return ClaudeAgentOptions(
        model=MODEL,
        effort=EFFORT,
        cwd=data_dir,
        tools=TOOLS,
        allowed_tools=allowed_tools,
        permission_mode="dontAsk",
        setting_sources=[],
        env=env.agent_env,
        max_turns=MAX_TURNS,
        max_budget_usd=MAX_BUDGET_USD,
        output_format={"type": "json_schema", "schema": SourcingOutput.model_json_schema()},
        hooks={
            "PreToolUse": [
                HookMatcher(matcher="Write|Edit", hooks=[write_guard]),
                HookMatcher(matcher="Read|Glob|Grep", hooks=[read_guard]),
            ]
        },
        # Bash runs sandboxed: it can only write in cwd (data_dir), can only read a_Configs and z_Data in the repo,
        # and can only reach the source's own domain (for curl downloads)
        sandbox={
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "failIfUnavailable": True,
            "filesystem": {
                # The real repo is always denied too, so an eval workspace has the same limits as production
                # (e.g. no access to the repo's .conda env) instead of quietly having more
                "denyRead": sorted({str(env.root), str(REPO_ROOT)}),
                "allowRead": [str(d) for d in env.readable_dirs],
            },
            "network": {
                "allowedDomains": [env.host],
                # The sandbox blocks loopback outright, so a source on 127.0.0.1 (an eval fixture server) needs this.
                # It's never on for a real source.
                "allowLocalBinding": env.host_is_loopback,
            },
        },
    )


async def _run(env, special_instructions=None) -> tuple[SourcingResult, AgentRun]:
    """Run the sourcing agent in env. Returns the typed result and the raw run (messages, turns) for evals."""
    run = await run_agent(build_prompt(env, special_instructions), _build_options(env))
    if run.error:
        return SourcingResult.error(env.source_key, run.error, run.cost_usd), run
    try:
        return SourcingResult(**run.output, cost_usd=run.cost_usd), run
    except ValidationError as e:
        return SourcingResult.error(env.source_key, f"Structured output didn't match the schema: {e}", run.cost_usd), run


async def run_sourcing_agent(source_key, special_instructions=None):
    """Run the sourcing agent for one source and return a SourcingResult.

    special_instructions carries feedback from the Configuration/Testing agent on a retry."""
    result, _ = await _run(SourcingEnv.production(source_key), special_instructions)
    return result


def run_sourcing_agent_sync(source_key, special_instructions=None):
    return asyncio.run(run_sourcing_agent(source_key, special_instructions))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Check one manual source for new data and pull it.")
    parser.add_argument("source", help="Source key from SourcesConfig.SOURCES, e.g. maine_legislature")
    parser.add_argument("--instructions", help="Feedback from the Configuration/Testing agent for a retry")
    args = parser.parse_args()

    result = run_sourcing_agent_sync(args.source, args.instructions)
    print(f"Source:   {result.source_key}")
    print(f"Status:   {result.status}")
    print(f"Files:    {', '.join(result.files) or '-'}")
    print(f"Periods:  {', '.join(result.periods) or '-'}")
    print(f"As of:    {result.as_of or '-'}")
    print(f"Cost:     ${result.cost_usd or 0:.4f}")
    print(f"Notes:    {result.notes}")
    if result.status == "escalate":
        print("\n*** ESCALATION: the source has changed and needs a human ***")
        print(result.escalation_reason)
