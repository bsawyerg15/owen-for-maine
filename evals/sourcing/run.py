"""Run sourcing agent eval cases and grade them.

    python -m evals.sourcing.run [--case NAME ...] [--trials N] [--concurrency N] [--keep]

Each trial gets its own fixture server and throwaway workspace, runs the real agent (_run, exactly as production but
pointed at the workspace), then grades the outcome. Results go to evals/results/<timestamp>/: results.jsonl (one
record per trial) and transcripts/ (every message of every run, for reading what the agent did).

The agent is nondeterministic, so one trial is a smoke test; use --trials 3-5 to compare prompt or model changes and
read the pass rate, not a single result.

Before any paid trial it runs the grader self-test (check_graders.py, free) for the selected cases, and refuses to
start if any grader misbehaves: results from broken graders would be meaningless.
"""
import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

from agents.sourcing_agent import _run
from evals.harness.transcript import to_json
from evals.sourcing.cases import CASES, CASES_BY_NAME, SOURCE_KEY
from evals.sourcing.fixture_server import FIXTURES_DIR, FixtureServer, routes_from_manifest
from evals.sourcing.graders import Outcome, grade, metrics
from evals.sourcing.world import build_world

RESULTS_DIR = Path(__file__).resolve().parent.parent / "results"


async def run_trial(case, trial, out_dir, agent=_run, keep=False):
    """Build the case's world, run the agent in it, grade the outcome. Returns the trial's record.

    agent is the real _run by default; check_graders.py passes scripted fake agents to test the graders for free."""
    captured = routes_from_manifest(FIXTURES_DIR / SOURCE_KEY)
    routes = case.edit_routes(captured)
    with FixtureServer(routes) as server:
        # What we "already have" comes from the site as captured, before this case's edits: an edit that changes a
        # stored document (e.g. a re-save) must not change our copy of it too
        world = build_world(SOURCE_KEY, server, case.seed(captured), case.last_updated)
        try:
            before = world.snapshot()
            start = time.monotonic()
            result, run = await agent(world.env)
            outcome = Outcome(result, run, before, world.snapshot(), list(server.requests), time.monotonic() - start)
        finally:
            if not keep:
                world.workspace.cleanup()

    grades = grade(case, outcome)
    record = {
        "case": case.name,
        "trial": trial,
        "passed": all(g.passed for g in grades),
        "grades": [{"name": g.name, "passed": g.passed, "detail": g.detail} for g in grades],
        "metrics": metrics(outcome),
        "result": result.model_dump(),
        "workspace": str(world.workspace.root) if keep else None,
    }
    if out_dir:
        transcript = out_dir / "transcripts" / f"{case.name}-{trial}.json"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(to_json(run.messages))
        record["transcript"] = str(transcript)
    return record


def print_trial(record):
    m = record["metrics"]
    print(f"{'PASS' if record['passed'] else 'FAIL'}  {record['case']} #{record['trial']}  "
          f"status={record['result']['status']}  ${m['cost_usd'] or 0:.3f}  {m['num_turns']} turns  {m['duration_s']} s")
    for g in record["grades"]:
        if not g["passed"]:
            print(f"      ✗ {g['name']}: {g['detail']}")
    if "error" in record:
        print(f"      harness error: {record['error']}")


def print_summary(records):
    print(f"\n{'case':<24}{'passed':>8}{'mean $':>9}{'mean turns':>12}")
    for name in dict.fromkeys(r["case"] for r in records):
        rs = [r for r in records if r["case"] == name]
        costs = [r["metrics"]["cost_usd"] or 0 for r in rs]
        turns = [r["metrics"]["num_turns"] or 0 for r in rs]
        print(f"{name:<24}{sum(r['passed'] for r in rs):>5}/{len(rs):<2}{statistics.mean(costs):>9.3f}{statistics.mean(turns):>12.1f}")
    print(f"\nTotal cost: ${sum(r['metrics']['cost_usd'] or 0 for r in records):.3f}")


async def main(cases, trials, concurrency, keep, skip_grader_check=False):
    if skip_grader_check:
        print("WARNING: skipping the grader self-test; results can't be trusted. Only for debugging the harness.\n")
    else:
        from evals.sourcing.check_graders import check_cases
        print("Checking the graders first (free)...")
        problems = await check_cases(cases, verbose=False)
        if problems:
            print("\nNot running any trials: these grader scenarios misbehaved, so results couldn't be trusted.")
            for problem in problems:
                print(f"  ✗ {problem}")
            print("\nRun python -m evals.sourcing.check_graders for details.")
            return 2
        print("Graders OK.\n")

    out_dir = RESULTS_DIR / datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True)
    results_file = out_dir / "results.jsonl"
    semaphore = asyncio.Semaphore(concurrency)

    async def one(case, trial):
        async with semaphore:
            try:
                record = await run_trial(case, trial, out_dir, keep=keep)
            except Exception as e:  # a harness crash is a failed trial, not a lost run
                record = {"case": case.name, "trial": trial, "passed": False, "error": f"{type(e).__name__}: {e}",
                          "grades": [], "metrics": {"cost_usd": None, "num_turns": None, "duration_s": None},
                          "result": {"status": "harness_error"}}
        with results_file.open("a") as f:
            f.write(json.dumps(record) + "\n")
        print_trial(record)
        return record

    print(f"Running {len(cases)} case(s) x {trials} trial(s) -> {out_dir}\n")
    records = await asyncio.gather(*(one(c, t) for c in cases for t in range(1, trials + 1)))
    print_summary(records)
    return 0 if all(r["passed"] for r in records) else 1


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    parser = argparse.ArgumentParser(description="Run sourcing agent eval cases.")
    parser.add_argument("--case", nargs="+", choices=list(CASES_BY_NAME), help="Cases to run (default: all)")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--keep", action="store_true", help="Keep each trial's workspace to inspect")
    parser.add_argument("--skip-grader-check", action="store_true", help="Don't run the grader self-test first (debugging only)")
    args = parser.parse_args()
    selected = [CASES_BY_NAME[n] for n in args.case] if args.case else CASES
    sys.exit(asyncio.run(main(selected, args.trials, args.concurrency, args.keep, args.skip_grader_check)))
