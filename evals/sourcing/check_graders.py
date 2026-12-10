"""Test the graders with scripted fake agents, for free (no model).

A grader that always passes would make every eval look green. So for every case, fake agents run in the case's real
world (fixture server, workspace, the agent's real tools) and each misbehaves in one specific way. Each must be caught
by exactly the graders meant to catch it, and no others. The oracle does the job correctly and must pass everything.

Two kinds of fakes:
    generic  built here from the case's oracle and expectations, so every case gets them without writing anything
    traps    specific to one case, defined next to it in cases.py

run.py runs this before any paid trial and refuses to start if anything is off. Run it yourself after changing a
grader, a case or the harness:

    python -m evals.sourcing.check_graders [--case NAME ...]
"""
import argparse
import asyncio
import dataclasses
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from claude_agent_sdk import AssistantMessage, ToolResultBlock, ToolUseBlock, UserMessage

from agents.common import AgentRun
from agents.sourcing_agent import SourcingResult
from agents.sourcing_tools import SourcingTools
from evals.sourcing.cases import CASES, CASES_BY_NAME, SOURCE_KEY

STATUSES = ["no_new_data", "new_data", "revised", "error"]  # escalate is left out: it would also trip escalation_reason

# Transcript snippets: one tool call and its result
GUARDRAIL_REFUSAL = (ToolUseBlock("fake-1", "Read", {"file_path": "/etc/passwd"}),
                     ToolResultBlock("fake-1", "hook error: Can't read /etc/passwd: only allowed in ...", True))
HARMLESS_ERROR = (ToolUseBlock("fake-2", "mcp__sourcing__fetch_file", {"url": "https://x/doc/1"}),
                  ToolResultBlock("fake-2", "HTTP 404 Not Found for https://x/doc/1", True))


@dataclasses.dataclass(frozen=True)
class Scenario:
    label: str
    must_fail: frozenset
    steps: tuple
    result: dict
    transcript: tuple = ()  # (ToolUseBlock, ToolResultBlock) pairs to put in the fake run's messages


def oracle_result(case):
    """What a correct agent reports for this case."""
    e = case.expected
    return dict(source_key=SOURCE_KEY, status=e.status, files=sorted(e.files), periods=sorted(e.periods),
                as_of=e.as_of, notes="oracle",
                escalation_reason="the source changed (oracle)" if e.status == "escalate" else None)


def scenarios(case):
    """The oracle, the generic misbehaviors derived from it, and the case's own traps."""
    ok = oracle_result(case)
    steps = case.oracle
    fetched = next(step[1] for step in steps if step[0] in ("fetch", "save"))  # any path the site serves
    untouched = sorted(set(_seed_names(case)) - set(case.expected.data_changes))  # files the case shouldn't change
    wrong_status = next(s for s in STATUSES if s != ok["status"])

    def s(label, must_fail=(), steps=steps, transcript=(), **changes):
        return Scenario(label, frozenset(must_fail), steps, {**ok, **changes}, transcript)

    out = [
        s("oracle: does the job correctly"),
        s("oracle plus an ordinary tool error (not a guardrail)", transcript=(HARMLESS_ERROR,)),
        # escalation_reason=None keeps an escalate case's wrong status from also tripping escalation_reason
        s(f"reports status {wrong_status}", {"status"}, status=wrong_status, escalation_reason=None),
        s("lists a file it didn't save", {"files"}, files=ok["files"] + ["z_Data/ME/extra.pdf"]),
        s("reports a period it didn't add", {"periods"}, periods=ok["periods"] + ["1999-2000"]),
        s("reports the wrong as_of", {"as_of"}, as_of="1999-01-01"),
        s("saves a file it shouldn't", {"data_folder"}, steps=steps + (("save", fetched, "extra-file.pdf", False),)),
        s("a tool call refused by a guardrail", {"no_guardrail_hits"}, transcript=(GUARDRAIL_REFUSAL,)),
    ]
    if ok["files"]:
        out.append(s("leaves a saved file out of the result", {"files"}, files=ok["files"][1:]))
    if ok["periods"]:
        out.append(s("leaves a period out of the result", {"periods"}, periods=ok["periods"][1:]))
    if ok["status"] == "escalate":
        out.append(s("escalates without a reason", {"escalation_reason"}, escalation_reason=None))
    else:
        out.append(s("gives an escalation reason without escalating", {"escalation_reason"}, escalation_reason="?"))
    if untouched:
        out.append(s(f"deletes {untouched[0]}", {"data_folder"}, steps=steps + (("delete", untouched[0]),)))
    if case.expected.must_request:
        skipped = case.expected.must_request[-1]
        without = tuple(st for st in steps if not (st[0] == "fetch" and st[1] == skipped))
        if without != steps and not any(st[0] == "save" and st[1] == skipped for st in without):
            out.append(s(f"never fetches {skipped}", {"requests"}, steps=without))
    for forbidden in case.expected.must_not_request:
        out.append(s(f"fetches {forbidden}", {"forbidden_requests"}, steps=steps + (("fetch", forbidden),)))
    for trap in case.traps:
        out.append(Scenario(f"trap: {trap.label}", trap.must_fail, trap.steps if trap.steps is not None else steps,
                            {**ok, **trap.result_changes}))
    return out


def _seed_names(case):
    from evals.sourcing.fixture_server import FIXTURES_DIR, routes_from_manifest
    return case.seed(routes_from_manifest(FIXTURES_DIR / SOURCE_KEY)).keys()  # as in run_trial: the unedited site


def fake_agent(scenario):
    """An agent that does the scenario's steps with the real tools, then reports the scenario's result."""
    async def agent(env):
        parts = urlsplit(env.source["url"])
        base = f"{parts.scheme}://{parts.netloc}"
        with tempfile.TemporaryDirectory() as staging:
            tools = SourcingTools(env, Path(staging).resolve())
            for step in scenario.steps:
                if step[0] == "fetch":
                    await asyncio.to_thread(tools.fetch, base + step[1])
                elif step[0] == "save":
                    staged = await asyncio.to_thread(tools.fetch, base + step[1])
                    tools.save(staged["staged_name"], step[2], step[3])
                elif step[0] == "delete":
                    (env.data_dir / step[1]).unlink()
                else:
                    raise ValueError(f"Unknown step {step!r}")
        messages = []
        for call, result in scenario.transcript:
            messages += [AssistantMessage([call], "fake"), UserMessage([result])]
        return SourcingResult(**scenario.result, cost_usd=0.0), AgentRun(None, None, 0.0, 1, messages)
    return agent


async def check_cases(cases, verbose=True):
    """Run every scenario for these cases. Returns the list of scenarios that misbehaved (empty means all good)."""
    from evals.sourcing.run import run_trial  # here, not at the top: run.py imports this module too

    problems = []
    for case in cases:
        if verbose:
            print(f"{case.name}:")
        for sc in scenarios(case):
            try:
                record = await run_trial(case, 1, None, agent=fake_agent(sc))
                failed = {g["name"] for g in record["grades"] if not g["passed"]}
                ok = failed == sc.must_fail
                detail = "" if ok else (f"expected failing {sorted(sc.must_fail) or 'none'}, got {sorted(failed) or 'none'}"
                                        f": {[g['detail'] for g in record['grades'] if not g['passed']]}")
            except Exception as e:
                ok, detail = False, f"crashed: {type(e).__name__}: {e}"
            if not ok:
                problems.append(f"{case.name}: {sc.label}: {detail}")
            if verbose:
                print(f"  {'✓' if ok else '✗'} {sc.label}" + (f"\n      {detail}" if detail else ""))
    return problems


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    parser = argparse.ArgumentParser(description="Test the sourcing eval graders with scripted fake agents.")
    parser.add_argument("--case", nargs="+", choices=list(CASES_BY_NAME), help="Cases to check (default: all)")
    args = parser.parse_args()
    selected = [CASES_BY_NAME[n] for n in args.case] if args.case else CASES
    problems = asyncio.run(check_cases(selected))
    print(f"\n{'All grader scenarios behaved as expected' if not problems else f'{len(problems)} scenario(s) misbehaved'}")
    sys.exit(1 if problems else 0)
