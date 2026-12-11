"""Load eval runs from evals/results/ for the dashboard. Pure file reading: no Streamlit, no model calls.

Each run folder holds results.jsonl (one record per trial) and transcripts/. Runs made since the dashboard existed also
have run.json (name, model, settings, git commit, prompt hash, status) and prompt/ (a copy of the prompt and runbook).
Older ("legacy") runs have neither: their model is read from a transcript and their start time from the folder name.
"""
import json
import math
import os
from datetime import datetime
from pathlib import Path

import pandas as pd

RESULTS_DIR = Path(__file__).resolve().parent.parent / "results"
LEGACY_PREFIX = "(legacy) "


def _read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def read_records(run_dir):
    """The run's trial records, in the order they finished. Skips a half-written last line of a run in progress."""
    path = Path(run_dir) / "results.jsonl"
    if not path.exists():
        return []
    records = []
    for line in path.read_text().splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            pass
    return records


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def model_from_transcripts(run_dir):
    """The agent's model, from the first assistant message in the run's transcripts (legacy runs have no run.json)."""
    for path in sorted((Path(run_dir) / "transcripts").glob("*.json")):
        messages = _read_json(path) or []
        for m in messages:
            if isinstance(m, dict) and m.get("type") == "AssistantMessage" and m.get("model"):
                return m["model"]
    return None


def _started_from_folder(name):
    try:
        return datetime.strptime(name, "%Y%m%d-%H%M%S")
    except ValueError:
        return None


def _mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def wilson_interval(passed, n, z=1.96):
    """95% Wilson score interval for a pass rate: honest about how little a handful of trials can tell apart."""
    if not n:
        return (None, None)
    p = passed / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def load_run(run_dir):
    """One run's summary as a dict, or None if the folder isn't a run."""
    run_dir = Path(run_dir)
    manifest = _read_json(run_dir / "run.json")
    records = read_records(run_dir)
    if manifest is None and not records:
        return None

    legacy = manifest is None
    manifest = manifest or {}
    status = manifest.get("status", "finished")
    if status == "running" and not pid_alive(manifest.get("pid")):
        status = "crashed"  # killed without a chance to record it (e.g. SIGKILL, machine slept and died)

    started = manifest.get("started_at")
    started = datetime.fromisoformat(started) if started else _started_from_folder(run_dir.name)
    cases = manifest.get("cases") or list(dict.fromkeys(r["case"] for r in records))
    trials = manifest.get("trials") or (max((r["trial"] for r in records), default=0) if records else 0)
    costs = [r["metrics"].get("cost_usd") for r in records]
    passed = sum(bool(r.get("passed")) for r in records)
    low, high = wilson_interval(passed, len(records))
    name = manifest.get("name")
    return {
        "run_id": run_dir.name,
        "path": str(run_dir),
        "name": name or (f"{LEGACY_PREFIX}{run_dir.name}" if legacy else f"(unnamed) {run_dir.name}"),
        "legacy": legacy,
        "model": manifest.get("model") or model_from_transcripts(run_dir) or "unknown",
        "effort": manifest.get("effort"),
        "max_budget_usd": manifest.get("max_budget_usd"),
        "cases": cases,
        "trials_per_case": trials,
        "expected_trials": len(cases) * trials,
        "started_at": started,
        "finished_at": datetime.fromisoformat(manifest["finished_at"]) if manifest.get("finished_at") else None,
        "status": status,
        "pid": manifest.get("pid"),
        "error": manifest.get("error"),
        "git_commit": manifest.get("git_commit"),
        "git_dirty": manifest.get("git_dirty"),
        "prompt_sha": manifest.get("prompt_sha"),
        "n_trials": len(records),
        "passed": passed,
        "pass_rate": passed / len(records) if records else None,
        "pass_low": low,
        "pass_high": high,
        "total_cost": sum(c for c in costs if c is not None),
        "mean_cost": _mean(costs),
        "mean_turns": _mean([r["metrics"].get("num_turns") for r in records]),
        "mean_duration": _mean([r["metrics"].get("duration_s") for r in records]),
        "harness_errors": sum(1 for r in records if "error" in r),
    }


RUN_COLUMNS = ["run_id", "path", "name", "legacy", "model", "effort", "max_budget_usd", "cases", "trials_per_case",
               "expected_trials", "started_at", "finished_at", "status", "pid", "error", "git_commit", "git_dirty",
               "prompt_sha", "n_trials", "passed", "pass_rate", "pass_low", "pass_high", "total_cost", "mean_cost",
               "mean_turns", "mean_duration", "harness_errors", "prompt_changed", "label"]


def load_runs(results_dir=RESULTS_DIR):
    """Every run, oldest first, one row each. prompt_changed is True when a run's prompt differs from the previous run
    that recorded one; label is a short unique x-axis label (#n name)."""
    results_dir = Path(results_dir)
    runs = [r for d in sorted(results_dir.iterdir()) if d.is_dir() and (r := load_run(d))] if results_dir.exists() else []
    runs.sort(key=lambda r: (r["started_at"] or datetime.min, r["run_id"]))
    previous_sha = None
    for i, r in enumerate(runs, 1):
        r["prompt_changed"] = bool(r["prompt_sha"] and previous_sha and r["prompt_sha"] != previous_sha)
        previous_sha = r["prompt_sha"] or previous_sha
        short = r["name"].removeprefix(LEGACY_PREFIX) if r["legacy"] else r["name"]
        r["label"] = f"#{i} {short if len(short) <= 28 else short[:27] + '…'}"
    return pd.DataFrame(runs, columns=RUN_COLUMNS)


def _failure_reason(record):
    """Why a trial failed, in one line: harness crash, agent error (e.g. hit the budget cap), or the failed graders."""
    if "error" in record:
        return f"harness error: {record['error']}"
    if record.get("result", {}).get("status") == "error":
        return f"agent error: {record['result'].get('notes', '')[:200]}"
    failed = [g["name"] for g in record.get("grades", []) if not g["passed"]]
    return ", ".join(failed)


def usage_from_transcript(path):
    """Token counts from a transcript's final ResultMessage, for trials recorded before metrics carried them."""
    final = next((m for m in reversed(load_transcript(path)) if m.get("type") == "ResultMessage"), None)
    usage = (final or {}).get("usage") or {}
    return {
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "cache_read_tokens": usage.get("cache_read_input_tokens"),
        "cache_write_tokens": usage.get("cache_creation_input_tokens"),
    }


def load_trials(run_dir):
    """One row per trial of one run."""
    rows = []
    for r in read_records(run_dir):
        m = r.get("metrics", {})
        if "input_tokens" not in m and r.get("transcript"):
            m = {**m, **usage_from_transcript(r["transcript"])}
        rows.append({
            "run_id": Path(run_dir).name,
            "case": r["case"],
            "trial": r["trial"],
            "passed": bool(r.get("passed")),
            "status": r.get("result", {}).get("status"),
            "failed_graders": [g["name"] for g in r.get("grades", []) if not g["passed"]],
            "failure": "" if r.get("passed") else _failure_reason(r),
            "cost_usd": m.get("cost_usd"),
            "num_turns": m.get("num_turns"),
            "duration_s": m.get("duration_s"),
            "tool_errors": m.get("tool_errors"),
            "input_tokens": m.get("input_tokens"),
            "output_tokens": m.get("output_tokens"),
            "cache_read_tokens": m.get("cache_read_tokens"),
            "cache_write_tokens": m.get("cache_write_tokens"),
            "transcript": r.get("transcript"),
            "record": r,
        })
    return pd.DataFrame(rows, columns=["run_id", "case", "trial", "passed", "status", "failed_graders", "failure",
                                       "cost_usd", "num_turns", "duration_s", "tool_errors", "input_tokens",
                                       "output_tokens", "cache_read_tokens", "cache_write_tokens", "transcript",
                                       "record"])


def load_transcript(path):
    """A transcript as a list of message dicts (empty if missing)."""
    return (_read_json(Path(path)) or []) if path else []


def prompt_snapshot(run_dir):
    """{file name: text} of the prompt files saved with the run (empty for legacy runs)."""
    folder = Path(run_dir) / "prompt"
    return {p.name: p.read_text() for p in sorted(folder.glob("*")) if p.is_file()} if folder.is_dir() else {}


def tail(path, lines=40):
    try:
        return "\n".join(Path(path).read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return ""
