"""Tests for the eval dashboard's data layer and run launcher (evals/dashboard/), and the run.json that run.py writes.
Free and instant: fake run folders in a temp dir, no model, no processes started."""
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from evals.dashboard import data
from evals.dashboard.launch import build_command, run_env, start_run
from evals.sourcing.run import finish_run_dir, start_run_dir


def record(case, trial, passed, cost=0.04, failed=(), status="no_new_data", **metrics):
    return {"case": case, "trial": trial, "passed": passed,
            "grades": [{"name": g, "passed": g not in failed, "detail": "x" if g in failed else ""}
                       for g in ("status", "files", "data_folder")],
            "metrics": {"cost_usd": cost, "num_turns": 5, "duration_s": 10.0, **metrics},
            "result": {"status": status, "notes": "n"}, "transcript": None}


def write_run(folder, records, manifest=None, transcript_model=None):
    folder.mkdir(parents=True)
    (folder / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    if manifest is not None:
        (folder / "run.json").write_text(json.dumps(manifest))
    if transcript_model:
        (folder / "transcripts").mkdir()
        (folder / "transcripts" / "a-1.json").write_text(json.dumps([
            {"type": "SystemMessage"}, {"type": "AssistantMessage", "model": transcript_model, "content": []}]))


def manifest(**kw):
    return {"name": "my experiment", "model": "claude-opus-5-5", "effort": "medium", "max_budget_usd": 0.2,
            "cases": ["no_new_data", "new_biennium"], "trials": 2, "started_at": "2026-12-11T10:00:00",
            "finished_at": "2026-12-11T10:05:00", "status": "finished", "pid": None, "git_commit": "abc1234",
            "git_dirty": False, "prompt_sha": "aaa", **kw}


@pytest.fixture
def results(tmp_path):
    # Legacy run: no run.json, model only in a transcript, start time from the folder name
    write_run(tmp_path / "20261209-120000", [record("no_new_data", 1, True, input_tokens=4)],
              transcript_model="claude-sonnet-5-5")
    # New-format run, 3 of 4 passed
    write_run(tmp_path / "20261211-100000",
              [record("no_new_data", 1, True), record("no_new_data", 2, True), record("new_biennium", 1, True),
               record("new_biennium", 2, False, cost=0.1, failed=("status", "files"))],
              manifest(prompt_sha="bbb"))
    # "Running" but its process is gone: crashed. Half-written last line, as if killed mid-write
    write_run(tmp_path / "20261211-110000", [record("no_new_data", 1, False, status="error")],
              manifest(name="died", status="running", pid=99999999, started_at="2026-12-11T11:00:00",
                       finished_at=None, prompt_sha="bbb"))
    with (tmp_path / "20261211-110000" / "results.jsonl").open("a") as f:
        f.write('{"case": "no_ne')
    (tmp_path / "not-a-run").mkdir()  # empty folder: ignored
    return tmp_path


def test_load_runs(results):
    runs = data.load_runs(results)
    assert list(runs["run_id"]) == ["20261209-120000", "20261211-100000", "20261211-110000"]  # oldest first

    legacy, new, crashed = (runs.iloc[i] for i in range(3))
    assert legacy["legacy"] and legacy["name"] == "(legacy) 20261209-120000"
    assert legacy["model"] == "claude-sonnet-5-5"  # from the transcript
    assert legacy["started_at"].isoformat() == "2026-12-09T12:00:00"

    assert not new["legacy"] and new["name"] == "my experiment" and new["model"] == "claude-opus-5-5"
    assert (new["n_trials"], new["passed"], new["expected_trials"]) == (4, 3, 4)
    assert new["pass_rate"] == 0.75 and new["total_cost"] == pytest.approx(0.22)
    assert 0 < new["pass_low"] < 0.75 < new["pass_high"] <= 1
    assert not new["prompt_changed"]  # the first run with a prompt hash has nothing to differ from

    assert crashed["status"] == "crashed"  # pid is dead
    assert crashed["n_trials"] == 1  # the half-written line is skipped
    assert not crashed["prompt_changed"]  # same hash as the run before
    assert runs["label"].is_unique and runs.iloc[1]["label"] == "#2 my experiment"


def test_prompt_changed(results):
    write_run(results / "20261211-120000", [record("no_new_data", 1, True)],
              manifest(name="new prompt", started_at="2026-12-11T12:00:00", prompt_sha="ccc"))
    assert data.load_runs(results).iloc[-1]["prompt_changed"]


def test_load_trials(results):
    t = data.load_trials(results / "20261211-100000")
    assert len(t) == 4
    failed = t[~t["passed"]].iloc[0]
    assert failed["failed_graders"] == ["status", "files"] and failed["failure"] == "status, files"
    errored = data.load_trials(results / "20261211-110000").iloc[0]
    assert errored["failure"].startswith("agent error")


def test_legacy_tokens_from_transcript(tmp_path):
    transcript = tmp_path / "t.json"
    transcript.write_text(json.dumps([{"type": "ResultMessage", "usage": {
        "input_tokens": 4, "output_tokens": 700, "cache_read_input_tokens": 13000, "cache_creation_input_tokens": 5000}}]))
    rec = record("no_new_data", 1, True)
    rec["transcript"] = str(transcript)
    write_run(tmp_path / "run", [rec])
    row = data.load_trials(tmp_path / "run").iloc[0]
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"], row["cache_write_tokens"]) == (4, 700, 13000, 5000)


def test_wilson_interval():
    assert data.wilson_interval(0, 0) == (None, None)
    low, high = data.wilson_interval(3, 3)
    assert high == pytest.approx(1.0) and 0.3 < low < 0.5  # 3/3 is consistent with a ~44% true rate
    low, high = data.wilson_interval(21, 21)
    assert low > 0.8


def test_empty_results_dir(tmp_path):
    assert data.load_runs(tmp_path / "missing").empty


def test_run_manifest(tmp_path):
    cases = [SimpleNamespace(name="no_new_data"), SimpleNamespace(name="new_biennium")]
    m = start_run_dir(tmp_path / "run", "try opus", cases, 3, 2, "claude-opus-5-5", "high", 0.25)
    on_disk = json.loads((tmp_path / "run" / "run.json").read_text())
    assert on_disk == m
    assert (m["name"], m["model"], m["effort"], m["max_budget_usd"], m["trials"]) == ("try opus", "claude-opus-5-5", "high", 0.25, 3)
    assert m["cases"] == ["no_new_data", "new_biennium"] and m["status"] == "running" and m["pid"]
    assert len(m["prompt_sha"]) == 12 and m["git_commit"]
    snapshot = data.prompt_snapshot(tmp_path / "run")
    assert set(snapshot) == set(m["prompt_files"]) == {"sourcing_agent.md", "maine_legislature.md"}

    finish_run_dir(tmp_path / "run", m, "finished", [record("no_new_data", 1, True), record("no_new_data", 2, False)])
    done = json.loads((tmp_path / "run" / "run.json").read_text())
    assert (done["status"], done["trials_done"], done["passed"]) == ("finished", 2, 1)
    assert done["finished_at"] and done["total_cost_usd"] == pytest.approx(0.08)


def test_build_command_matches_run_cli(tmp_path):
    """run.py's own parser accepts the dashboard's command line. --help goes last, so argparse checks every argument
    first (exit 2 on a bad one) and then exits 0 without running anything."""
    command = build_command("x", "claude-haiku-5-5", "low", 0.1, ["no_new_data"], 1, 1, tmp_path / "r")
    assert command[1:3] == ["-m", "evals.sourcing.run"]
    probe = subprocess.run([sys.executable, "-c",
                            "import sys, runpy;"
                            "sys.argv = ['run'] + sys.argv[1:] + ['--help'];"
                            "runpy.run_module('evals.sourcing.run', run_name='__main__')", *command[3:]],
                           capture_output=True, text=True, timeout=60)
    assert probe.returncode == 0, probe.stderr


def test_start_run_requires_a_name(tmp_path):
    with pytest.raises(ValueError):
        start_run("   ", "claude-haiku-5-5", "low", 0.1, [], 1, 1, results_dir=tmp_path)
    assert not any(tmp_path.iterdir())  # nothing created


def test_run_env_drops_debugger_hooks():
    """A dashboard opened from VS Code's JavaScript Debug Terminal must not pass its Node debugger hook to runs: it
    makes the Claude Code CLI exit 1 silently, failing every trial."""
    env = run_env({"PATH": "/bin", "NODE_OPTIONS": "--require bootloader.js", "VSCODE_INSPECTOR_OPTIONS": "{}"})
    assert env["PATH"] == "/bin" and "NODE_OPTIONS" not in env and "VSCODE_INSPECTOR_OPTIONS" not in env
    assert env["PYTHONUNBUFFERED"] == "1"
