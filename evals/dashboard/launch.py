"""Start and stop eval runs from the dashboard.

A run is `python -m evals.sourcing.run` in its own process (and process group), exactly as from the terminal, so the
grader self-test gate and everything else run.py does still apply. Its output goes to <run>/run.log; run.py itself
writes run.json, which is how the dashboard follows it.
"""
import os
import signal
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from agents.common import REPO_ROOT
from evals.dashboard.data import RESULTS_DIR, _read_json


# Set by VS Code's JavaScript Debug Terminal (a "node-terminal" launch config) to hook a debugger into every Node
# process. The Claude Code CLI, which the Agent SDK runs for each trial, then exits 1 without a message, so every
# trial fails as "Agent SDK error". Runs never need them, so they're dropped whatever started the dashboard
DEBUGGER_ENV_VARS = ("NODE_OPTIONS", "VSCODE_INSPECTOR_OPTIONS")


def run_env(environ=None):
    """The environment for a run: the dashboard's own, minus debugger hooks, with output unbuffered for run.log."""
    env = {k: v for k, v in (os.environ if environ is None else environ).items() if k not in DEBUGGER_ENV_VARS}
    return {**env, "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}


def new_run_dir(results_dir=RESULTS_DIR):
    run_dir = Path(results_dir) / datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = 1
    while run_dir.exists():  # two launches in the same second
        run_dir = run_dir.with_name(f"{run_dir.name.split('_')[0]}_{suffix}")
        suffix += 1
    return run_dir


def build_command(name, model, effort, max_budget_usd, cases, trials, concurrency, out_dir):
    command = [sys.executable, "-m", "evals.sourcing.run", "--name", name, "--model", model, "--effort", effort,
               "--max-budget", str(max_budget_usd), "--trials", str(trials), "--concurrency", str(concurrency),
               "--out-dir", str(out_dir)]
    if cases:
        command += ["--case", *cases]
    return command


def start_run(name, model, effort, max_budget_usd, cases, trials, concurrency, results_dir=RESULTS_DIR):
    """Launch a run in the background and return its folder. The process outlives the dashboard."""
    name = name.strip()
    if not name:
        raise ValueError("An experiment name is required")
    run_dir = new_run_dir(results_dir)
    run_dir.mkdir(parents=True)
    env = run_env()
    with (run_dir / "run.log").open("w") as log:
        subprocess.Popen(build_command(name, model, effort, max_budget_usd, cases, trials, concurrency, run_dir),
                         cwd=REPO_ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         start_new_session=True)
    return run_dir


def stop_run(run_dir):
    """Ask a running run to stop (SIGTERM to its whole process group, so the agent's CLI processes stop too).
    run.py records it as 'stopped' with the trials finished so far. Returns False if it wasn't running."""
    manifest = _read_json(Path(run_dir) / "run.json") or {}
    pid = manifest.get("pid")
    if manifest.get("status") != "running" or not pid:
        return False
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except ProcessLookupError:
        return False
    return True
