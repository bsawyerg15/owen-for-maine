"""Run sourcing agent eval cases and grade them.

    python -m evals.sourcing.run [--name "what this run tests"] [--model M] [--effort E] [--max-budget USD]
                                 [--case NAME ...] [--trials N] [--concurrency N] [--keep]

Each trial gets its own fixture server and throwaway workspace, runs the real agent (_run, exactly as production but
pointed at the workspace), then grades the outcome. Results go to evals/results/<timestamp>/: results.jsonl (one
record per trial), transcripts/ (every message of every run, for reading what the agent did), run.json (what the run
tested: name, model, settings, git commit, prompt hash, status) and prompt/ (a copy of the prompt and runbook, so two
runs' prompts can be diffed). The eval dashboard (evals/dashboard/app.py) reads these folders and launches runs.

The agent is nondeterministic, so one trial is a smoke test; use --trials 3-5 to compare prompt or model changes and
read the pass rate, not a single result.

Before any paid trial it runs the grader self-test (selftest.py, free) for the selected cases, and refuses to
start if any grader misbehaves: results from broken graders would be meaningless.
"""
import argparse
import asyncio
import functools
import hashlib
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from agents.common import REPO_ROOT, RUNBOOK_DIR, get_source
from agents.sourcing_agent import EFFORT, MAX_BUDGET_USD, MODEL, PROMPT_PATH, _run
from evals.harness.transcript import to_json
from evals.sourcing.cases import CASES, CASES_BY_NAME, SOURCE_KEY
from evals.sourcing.fixture_server import FIXTURES_DIR, FixtureServer, routes_from_manifest
from evals.sourcing.graders import Outcome, grade, metrics
from evals.sourcing.world import build_world

RESULTS_DIR = Path(__file__).resolve().parent.parent / "results"


async def run_trial(case, trial, out_dir, agent=_run, keep=False):
    """Build the case's world, run the agent in it, grade the outcome. Returns the trial's record.

    agent is the real _run by default; selftest.py passes scripted fake agents to test the graders for free."""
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


def _read_records(out_dir):
    path = out_dir / "results.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def prompt_files():
    """The files that make up what the agent is told: the prompt template and the source's runbook."""
    return [PROMPT_PATH, RUNBOOK_DIR / get_source(SOURCE_KEY)["runbook"]]


def prompt_sha(files):
    """One hash over the prompt files, so runs with the same prompt can be grouped and a changed prompt spotted."""
    h = hashlib.sha256()
    for f in files:
        h.update(f.name.encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()[:12]


def git_info():
    def git(*args):
        try:
            return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
    commit = git("rev-parse", "--short", "HEAD")
    return {"git_commit": commit or None, "git_dirty": bool(git("status", "--porcelain")) if commit else None}


def write_manifest(out_dir, manifest):
    """Write run.json atomically: the dashboard polls it while the run is going."""
    tmp = out_dir / "run.json.tmp"
    tmp.write_text(json.dumps(manifest, indent=1))
    tmp.replace(out_dir / "run.json")


def start_run_dir(out_dir, name, cases, trials, concurrency, model, effort, max_budget_usd):
    """Create the run folder with its prompt snapshot and a 'running' run.json. Returns the manifest."""
    out_dir.mkdir(parents=True, exist_ok=True)
    snapshot = out_dir / "prompt"
    snapshot.mkdir(exist_ok=True)
    files = prompt_files()
    for f in files:
        shutil.copy2(f, snapshot / f.name)
    manifest = {
        "name": name or None,
        "model": model,
        "effort": effort,
        "max_budget_usd": max_budget_usd,
        "cases": [c.name for c in cases],
        "trials": trials,
        "concurrency": concurrency,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "finished_at": None,
        "status": "running",
        "pid": os.getpid(),
        **git_info(),
        "prompt_sha": prompt_sha(files),
        "prompt_files": [f.name for f in files],
    }
    write_manifest(out_dir, manifest)
    return manifest


def finish_run_dir(out_dir, manifest, status, records=(), error=None):
    manifest.update(status=status, finished_at=datetime.now().isoformat(timespec="seconds"),
                    trials_done=len(records), passed=sum(r["passed"] for r in records),
                    total_cost_usd=round(sum(r["metrics"]["cost_usd"] or 0 for r in records), 6))
    if error:
        manifest["error"] = error
    write_manifest(out_dir, manifest)


async def main(cases, trials, concurrency, keep, skip_grader_check=False, out_dir=None, manifest=None,
               model=MODEL, effort=EFFORT, max_budget_usd=MAX_BUDGET_USD):
    if skip_grader_check:
        print("WARNING: skipping the grader self-test; results can't be trusted. Only for debugging the harness.\n")
    else:
        from evals.sourcing.selftest import check_cases
        print("Checking the graders first (free)...")
        problems = await check_cases(cases)
        if problems:
            print("\nNot running any trials: these grader scenarios misbehaved, so results couldn't be trusted.")
            for problem in problems:
                print(f"  ✗ {problem}")
            print("\nRun pytest tests/evals/sourcing for details.")
            if manifest is not None:
                finish_run_dir(out_dir, manifest, "grader_check_failed", error="; ".join(problems))
            return 2
        print("Graders OK.\n")

    results_file = out_dir / "results.jsonl"
    semaphore = asyncio.Semaphore(concurrency)
    agent = functools.partial(_run, model=model, effort=effort, max_budget_usd=max_budget_usd)

    async def one(case, trial):
        async with semaphore:
            try:
                record = await run_trial(case, trial, out_dir, agent=agent, keep=keep)
            except Exception as e:  # a harness crash is a failed trial, not a lost run
                record = {"case": case.name, "trial": trial, "passed": False, "error": f"{type(e).__name__}: {e}",
                          "grades": [], "metrics": {"cost_usd": None, "num_turns": None, "duration_s": None},
                          "result": {"status": "harness_error"}}
        with results_file.open("a") as f:
            f.write(json.dumps(record) + "\n")
        print_trial(record)
        return record

    print(f"Running {len(cases)} case(s) x {trials} trial(s) with {model} (effort {effort}, "
          f"${max_budget_usd:.2f}/trial cap) -> {out_dir}\n", flush=True)
    records = await asyncio.gather(*(one(c, t) for c in cases for t in range(1, trials + 1)))
    print_summary(records)
    if manifest is not None:
        finish_run_dir(out_dir, manifest, "finished", records)
    return 0 if all(r["passed"] for r in records) else 1


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    parser = argparse.ArgumentParser(description="Run sourcing agent eval cases.")
    parser.add_argument("--name", help="Experiment name: what this run tests, e.g. 'tighter cover-date rule'")
    parser.add_argument("--model", default=MODEL, help=f"Model for the agent (default {MODEL})")
    parser.add_argument("--effort", default=EFFORT, choices=["low", "medium", "high", "xhigh", "max"])
    parser.add_argument("--max-budget", type=float, default=MAX_BUDGET_USD,
                        help=f"Per-trial budget cap in USD (default {MAX_BUDGET_USD}); a pricier model may need more")
    parser.add_argument("--case", nargs="+", choices=list(CASES_BY_NAME), help="Cases to run (default: all)")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--keep", action="store_true", help="Keep each trial's workspace to inspect")
    parser.add_argument("--out-dir", type=Path, help="Run folder (default: evals/results/<timestamp>)")
    parser.add_argument("--skip-grader-check", action="store_true", help="Don't run the grader self-test first (debugging only)")
    args = parser.parse_args()
    selected = [CASES_BY_NAME[n] for n in args.case] if args.case else CASES

    out_dir = args.out_dir or RESULTS_DIR / datetime.now().strftime("%Y%m%d-%H%M%S")
    manifest = start_run_dir(out_dir, args.name, selected, args.trials, args.concurrency, args.model, args.effort,
                             args.max_budget)
    # The dashboard's Stop button sends SIGTERM: treat it like Ctrl-C so the run is recorded as stopped
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        code = asyncio.run(main(selected, args.trials, args.concurrency, args.keep, args.skip_grader_check, out_dir,
                                manifest, args.model, args.effort, args.max_budget))
    except KeyboardInterrupt:
        finish_run_dir(out_dir, manifest, "stopped", _read_records(out_dir))
        print("\nStopped.")
        sys.exit(130)
    except BaseException as e:
        finish_run_dir(out_dir, manifest, "crashed", _read_records(out_dir), error=f"{type(e).__name__}: {e}")
        raise
    sys.exit(code)
