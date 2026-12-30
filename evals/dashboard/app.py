"""Eval dashboard for the sourcing agent: launch runs, follow them live, chart trends, inspect any run.

    streamlit run evals/dashboard/app.py        (or: make eval-dashboard)

Runs are read from evals/results/ (see data.py) and launched as `python -m evals.sourcing.run` (see launch.py).
Costs are the SDK's API-list-price estimates; with the claude.ai login, runs use plan usage, not money.
"""
import difflib
import json
import sys
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # streamlit runs this file directly

from agents.sourcing_agent import EFFORT, MAX_BUDGET_USD, MODEL  # noqa: E402
from evals.dashboard import data  # noqa: E402
from evals.dashboard.launch import start_run, stop_run  # noqa: E402
from evals.sourcing.cases import CASES  # noqa: E402

st.set_page_config(page_title="Sourcing agent evals", layout="wide")

MODELS = ["claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5", "claude-fable-5-2"]
EFFORTS = ["low", "medium", "high", "xhigh", "max"]
CASE_NAMES = [c.name for c in CASES]

# Color follows the model everywhere. Three hues is the most that stay distinguishable in scatter-type charts
# (validated: dataviz validate_palette.js --pairs all), so any other model is neutral gray. Every model also has its
# own marker shape, so color never carries identity alone.
MODEL_COLORS = {"claude-sonnet-5-5": "#257de0", "claude-opus-5-5": "#f47230", "claude-haiku-5-5": "#00b894"}
OTHER_COLOR = "#7a7a7a"
MODEL_SYMBOLS = {"claude-sonnet-5-5": "circle", "claude-opus-5-5": "diamond", "claude-haiku-5-5": "square",
                 "claude-fable-5-2": "triangle-up"}
SEQ_BLUE = [[0, "#f3f8fe"], [0.25, "#b6d5f8"], [0.5, "#6aabf1"], [0.75, "#2370cd"], [1, "#0e3d7e"]]
INK_2 = "#666666"
GRID = "rgba(128,128,128,0.18)"
COST_NOTE = "Costs are estimates at API list price; runs on the claude.ai login use plan usage, not money."


def color(model):
    return MODEL_COLORS.get(model, OTHER_COLOR)


def symbol(model):
    return MODEL_SYMBOLS.get(model, "x")


def short_model(model):
    return model.removeprefix("claude-") if isinstance(model, str) else model


def money(x, digits=3):
    return "—" if x is None or pd.isna(x) else f"${x:.{digits}f}"


def pct(x):
    return "—" if x is None or pd.isna(x) else f"{x:.0%}"


# ---------------------------------------------------------------- data (cached; a run's files change while it runs)

@st.cache_data(ttl=3, show_spinner=False)
def load_runs():
    return data.load_runs()


def _mtime(path):
    p = Path(path) / "results.jsonl"
    return p.stat().st_mtime if p.exists() else 0


@st.cache_data(show_spinner=False)
def _trials(path, mtime):
    return data.load_trials(path)


def trials_of(run):
    return _trials(run["path"], _mtime(run["path"]))


def all_trials(runs):
    frames = [trials_of(run).assign(label=run["label"], model=run["model"], run_order=i)
              for i, (_, run) in enumerate(runs.iterrows())]
    frames = [f for f in frames if not f.empty]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


@st.cache_data(show_spinner=False, max_entries=20)
def transcript(path):
    return data.load_transcript(path)


def style(fig, height=320, title=None, y_title=None, x_title=None):
    fig.update_layout(height=height, margin=dict(l=8, r=8, t=60 if title else 10, b=8), title=title,
                      legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0, title=None),
                      hoverlabel=dict(align="left"))
    fig.update_xaxes(title=x_title, showgrid=False, linecolor=GRID, tickfont=dict(color=INK_2), automargin=True)
    fig.update_yaxes(title=y_title, gridcolor=GRID, zeroline=False, tickfont=dict(color=INK_2), automargin=True)
    return fig


def model_legend_traces(fig, models, row=None, col=None):
    """One legend entry per model, so a chart whose points are drawn per run still has a model legend."""
    for m in models:
        trace = go.Scatter(x=[None], y=[None], mode="markers", name=short_model(m), legendgroup=m,
                           marker=dict(color=color(m), symbol=symbol(m), size=10))
        fig.add_trace(trace, row=row, col=col)


# ---------------------------------------------------------------- live run panel

def live_panel(run):
    """Progress of one run: trials done, pass/fail so far, the log's tail, and a Stop button."""
    done, expected = run["n_trials"], run["expected_trials"] or 1
    st.markdown(f"**{run['name']}** · {short_model(run['model'])} · effort {run['effort']} · "
                f"started {run['started_at']:%H:%M:%S}")
    st.progress(min(done / expected, 1.0), text=f"{done}/{expected} trials · {run['passed']} passed · "
                f"{done - run['passed']} failed · {money(run['total_cost'])} est.")
    t = trials_of(run)
    if not t.empty:
        st.dataframe(t.assign(result=t["passed"].map({True: "✓ pass", False: "✗ fail"}))
                     [["case", "trial", "result", "status", "failure", "cost_usd", "num_turns", "duration_s"]],
                     hide_index=True, width="stretch")
    log = data.tail(Path(run["path"]) / "run.log", 15)
    if log:
        st.code(log, language=None)
    if st.button("Stop this run", key=f"stop-{run['run_id']}", type="secondary"):
        st.toast("Stopping…" if stop_run(run["path"]) else "It wasn't running.")


@st.fragment(run_every=4)
def live_runs():
    """Re-renders every few seconds. When a run finishes, the whole page reruns so the charts include it."""
    runs = load_runs()
    running = runs[runs["status"] == "running"]
    launching = [p for p in st.session_state.get("launched", []) if not (Path(p) / "run.json").exists()]
    was = st.session_state.get("running_ids", set())
    now = set(running["run_id"])
    st.session_state["running_ids"] = now
    if was - now:
        st.cache_data.clear()
        st.rerun()  # a run just ended
    if running.empty and not launching:
        st.caption("No runs in progress.")
        return
    for p in launching:
        st.info(f"Starting {Path(p).name}… (loading the agent, then the free grader self-test)")
    for _, run in running.iterrows():
        with st.container(border=True):
            live_panel(run)


# ---------------------------------------------------------------- tab: new run

def new_run_tab(runs):
    st.subheader("Start an eval run")
    with st.form("new-run", border=True):
        name = st.text_input("Experiment name (required)", placeholder="e.g. tighter cover-date rule, or opus baseline",
                             help="What this run tests. Shows on every chart and in the runs table.")
        c1, c2, c3 = st.columns(3)
        model = c1.selectbox("Model", MODELS, index=MODELS.index(MODEL), format_func=short_model)
        effort = c2.selectbox("Effort", EFFORTS, index=EFFORTS.index(EFFORT))
        budget = c3.number_input("Budget cap per trial (USD est.)", min_value=0.01, max_value=5.0, step=0.05,
                                 value=float(MAX_BUDGET_USD),
                                 help="A trial that hits it ends as an agent error. Pricier models may need more.")
        cases = st.multiselect("Cases", CASE_NAMES, default=CASE_NAMES)
        c4, c5 = st.columns(2)
        trials = c4.number_input("Trials per case", 1, 20, 3, help="3-5 to compare prompts or models; 1 is a smoke test.")
        concurrency = c5.number_input("Concurrency", 1, 8, 3)

        n = len(cases) * trials
        same = runs[(runs["model"] == model) & runs["mean_cost"].notna()]
        if not same.empty and n:
            per_trial = (same["total_cost"].sum() / same["n_trials"].sum())
            st.caption(f"{n} trials × ~{money(per_trial)} per trial (past {short_model(model)} runs) ≈ "
                       f"**{money(per_trial * n, 2)}** estimated. {COST_NOTE}")
        elif n:
            st.caption(f"{n} trials; no past {short_model(model)} runs to estimate from. At most "
                       f"{money(budget * n, 2)} at the per-trial cap. {COST_NOTE}")
        submitted = st.form_submit_button("Start run", type="primary")

    if submitted:
        if not name.strip():
            st.error("Give the experiment a name: it's how you'll find this run later.")
        elif not cases:
            st.error("Pick at least one case.")
        else:
            run_dir = start_run(name, model, effort, budget, cases, int(trials), int(concurrency))
            st.session_state.setdefault("launched", []).append(str(run_dir))
            st.success(f"Started **{name.strip()}** → {run_dir.name}")

    st.subheader("In progress")
    live_runs()


# ---------------------------------------------------------------- tab: trends

def per_run(trials, runs):
    """Per-run aggregates over the trials kept by the filters (so runs are compared on the same cases)."""
    g = trials.groupby("run_order")
    agg = pd.DataFrame({
        "n": g.size(), "passed": g["passed"].sum(), "mean_cost": g["cost_usd"].mean(),
        "mean_turns": g["num_turns"].mean(), "mean_duration": g["duration_s"].mean(),
        "input_tokens": g["input_tokens"].mean(), "output_tokens": g["output_tokens"].mean(),
        "cache_read_tokens": g["cache_read_tokens"].mean(), "cache_write_tokens": g["cache_write_tokens"].mean(),
    }).reset_index()
    meta = runs.reset_index(drop=True)[["label", "name", "model", "effort", "started_at", "n_trials"]]
    agg = agg.join(meta, on="run_order")
    agg["pass_rate"] = agg["passed"] / agg["n"]
    ci = [data.wilson_interval(p, n) for p, n in zip(agg["passed"], agg["n"])]
    agg["low"], agg["high"] = [c[0] for c in ci], [c[1] for c in ci]
    return agg.sort_values("run_order")


def kpi_row(agg):
    latest = agg.iloc[-1]
    prev = agg.iloc[-2] if len(agg) > 1 else None
    st.caption(f"Latest run: **{latest['name']}** ({short_model(latest['model'])}) vs the run before it, on the cases selected")

    def delta(col, fmt):
        if prev is None or pd.isna(latest[col]) or pd.isna(prev[col]):
            return None
        return fmt(latest[col] - prev[col])

    c = st.columns(4)
    c[0].metric("Pass rate", f"{pct(latest['pass_rate'])} ({latest['passed']}/{latest['n']})",
                delta("pass_rate", lambda d: f"{d:+.0%}"))
    c[1].metric("Mean cost / trial (est.)", money(latest["mean_cost"]),
                delta("mean_cost", lambda d: f"{d:+.3f}"), delta_color="inverse")
    c[2].metric("Mean turns", f"{latest['mean_turns']:.1f}" if pd.notna(latest["mean_turns"]) else "—",
                delta("mean_turns", lambda d: f"{d:+.1f}"), delta_color="inverse")
    c[3].metric("Mean duration", f"{latest['mean_duration']:.0f} s" if pd.notna(latest["mean_duration"]) else "—",
                delta("mean_duration", lambda d: f"{d:+.0f} s"), delta_color="inverse")


def hover_run(agg):
    return [f"<b>{r.name}</b><br>{short_model(r.model)} · effort {r.effort or '—'}<br>{r.started_at:%b %d %H:%M}"
            for r in agg.itertuples()]


def chart_pass_rate(agg):
    fig = go.Figure()
    for m, part in agg.groupby("model", sort=False):
        fig.add_trace(go.Scatter(
            x=part["label"], y=part["pass_rate"], mode="markers", name=short_model(m), legendgroup=m,
            marker=dict(color=color(m), symbol=symbol(m), size=10, line=dict(width=2, color="white")),
            error_y=dict(type="data", symmetric=False, array=part["high"] - part["pass_rate"],
                         arrayminus=part["pass_rate"] - part["low"], color=color(m), thickness=1.5, width=0),
            customdata=list(zip(hover_run(part), part["passed"], part["n"], part["low"], part["high"])),
            hovertemplate="%{customdata[0]}<br>passed %{customdata[1]}/%{customdata[2]} = %{y:.0%}"
                          "<br>95% interval %{customdata[3]:.0%}–%{customdata[4]:.0%}<extra></extra>"))
    style(fig, title="Pass rate per run (bars: 95% interval — few trials means wide bars)", y_title="pass rate")
    fig.update_yaxes(range=[-0.03, 1.05], tickformat=".0%")
    fig.update_xaxes(categoryorder="array", categoryarray=list(agg["label"]))
    return fig


def chart_cost_strip(trials, agg):
    fig = go.Figure()
    t = trials.dropna(subset=["cost_usd"])
    for m, part in t.groupby("model", sort=False):
        fig.add_trace(go.Box(
            x=part["label"], y=part["cost_usd"], name=short_model(m), legendgroup=m, boxpoints="all", jitter=0.5,
            pointpos=0, fillcolor="rgba(0,0,0,0)", line=dict(width=0), marker=dict(color=color(m), size=6,
            symbol=symbol(m), opacity=0.55), customdata=list(zip(part["case"], part["trial"], part["passed"])),
            hovertemplate="%{x}<br>%{customdata[0]} #%{customdata[1]} · passed: %{customdata[2]}"
                          "<br>$%{y:.4f}<extra></extra>"))
    fig.add_trace(go.Scatter(x=agg["label"], y=agg["mean_cost"], mode="markers", name="mean",
                             marker=dict(symbol="line-ew", size=22, line=dict(width=2.5, color="#191919")),
                             hovertemplate="%{x}<br>mean $%{y:.4f}<extra></extra>"))
    style(fig, title="Cost per trial (dots: trials, bar: run mean)", y_title="USD (est.)")
    fig.update_layout(boxmode="overlay")
    fig.update_yaxes(tickprefix="$", rangemode="tozero")
    fig.update_xaxes(categoryorder="array", categoryarray=list(agg["label"]))
    return fig


def chart_tradeoff(agg):
    fig = go.Figure()
    for m, part in agg.groupby("model", sort=False):
        fig.add_trace(go.Scatter(
            x=part["mean_cost"], y=part["pass_rate"], mode="markers", name=short_model(m), legendgroup=m,
            marker=dict(color=color(m), symbol=symbol(m), size=12, line=dict(width=2, color="white")),
            customdata=list(zip(hover_run(part), part["passed"], part["n"])),
            hovertemplate="%{customdata[0]}<br>passed %{customdata[1]}/%{customdata[2]}"
                          "<br>mean $%{x:.4f} per trial<extra></extra>"))
    latest = agg.iloc[-1]
    fig.add_annotation(x=latest["mean_cost"], y=latest["pass_rate"], text=f"latest: {latest['name'][:24]}",
                       showarrow=True, arrowhead=0, ax=0, ay=-28, font=dict(color=INK_2, size=11))
    style(fig, title="Pass rate vs cost (one point per run; up and left is better)", y_title="pass rate",
          x_title="mean cost per trial (USD est.)")
    fig.update_yaxes(range=[-0.03, 1.08], tickformat=".0%")
    fig.update_xaxes(tickprefix="$", showgrid=True, gridcolor=GRID)  # not from $0: runs differ by cents
    return fig


def chart_heatmap(trials, agg, rows_col, title, cell_text):
    """Failures by row (case or grader) × run: darker = more failures; blank = not run."""
    labels = list(agg["label"])
    pivot_fail = trials.pivot_table(index=rows_col, columns="label", values="failed", aggfunc="sum")
    pivot_n = trials.pivot_table(index=rows_col, columns="label", values="failed", aggfunc="size")
    pivot_fail = pivot_fail.reindex(columns=labels)
    pivot_n = pivot_n.reindex(index=pivot_fail.index, columns=labels)
    rate = pivot_fail / pivot_n
    text = [[cell_text(f, n) for f, n in zip(fr, nr)] for fr, nr in zip(pivot_fail.values, pivot_n.values)]
    fig = go.Figure(go.Heatmap(
        z=rate.values, x=labels, y=list(rate.index), colorscale=SEQ_BLUE, zmin=0, zmax=1, xgap=2, ygap=2,
        text=text, texttemplate="%{text}", textfont=dict(size=10),
        hovertemplate="%{y}<br>%{x}<br>%{text}<extra></extra>",
        colorbar=dict(title="failing", tickformat=".0%", thickness=10, len=0.8)))
    style(fig, height=max(220, 34 * len(rate.index) + 90), title=title)
    fig.update_yaxes(autorange="reversed", showgrid=False)
    return fig


def chart_small_multiples(agg):
    panels = [("mean_turns", "turns"), ("mean_duration", "duration (s)"), ("output_tokens", "output tokens"),
              ("cache_read_tokens", "cache-read tokens"), ("cache_write_tokens", "cache-write tokens"),
              ("input_tokens", "uncached input tokens")]
    fig = make_subplots(rows=2, cols=3, subplot_titles=[p[1] for p in panels], shared_xaxes=True,
                        vertical_spacing=0.16, horizontal_spacing=0.06)
    for i, (col, label) in enumerate(panels):
        r, c = i // 3 + 1, i % 3 + 1
        fig.add_trace(go.Scatter(x=agg["label"], y=agg[col], mode="lines", line=dict(color="rgba(128,128,128,0.35)",
                                 width=1), hoverinfo="skip", showlegend=False), row=r, col=c)
        for m, part in agg.groupby("model", sort=False):
            fig.add_trace(go.Scatter(x=part["label"], y=part[col], mode="markers", legendgroup=m, showlegend=False,
                                     marker=dict(color=color(m), symbol=symbol(m), size=8),
                                     customdata=hover_run(part),
                                     hovertemplate=f"%{{customdata}}<br>{label}: %{{y:,.1f}}<extra></extra>"),
                          row=r, col=c)
    model_legend_traces(fig, list(dict.fromkeys(agg["model"])), row=1, col=1)
    style(fig, height=520)
    fig.update_xaxes(showticklabels=False, categoryorder="array", categoryarray=list(agg["label"]))
    fig.update_xaxes(showticklabels=True, tickangle=-45, tickfont=dict(size=9), row=2)
    fig.update_yaxes(rangemode="tozero")
    fig.update_annotations(font=dict(size=12, color=INK_2))
    return fig


def trends_tab(runs):
    if runs.empty:
        st.info("No runs yet. Start one in the New run tab.")
        return
    f1, f2, f3 = st.columns([2, 3, 1])
    models = f1.multiselect("Models", list(dict.fromkeys(runs["model"])), default=list(dict.fromkeys(runs["model"])),
                            format_func=short_model)
    cases = f2.multiselect("Cases", CASE_NAMES, default=CASE_NAMES,
                           help="Every chart is computed over these cases only, so runs are compared like for like.")
    hide_legacy = f3.toggle("Hide legacy", value=False, help="Runs from before the dashboard: no name or settings")
    full_only = f3.toggle("Runs with all selected cases", value=False,
                          help="Only runs that covered every selected case: a fair comparison when runs differ in scope")

    kept = runs[runs["model"].isin(models) & runs["status"].ne("grader_check_failed")]
    if hide_legacy:
        kept = kept[~kept["legacy"]]
    if full_only:
        kept = kept[kept["cases"].map(lambda cs: set(cases) <= set(cs))]
    trials = all_trials(kept)
    if trials.empty:
        st.info("No trials match these filters.")
        return
    trials = trials[trials["case"].isin(cases)]
    if trials.empty:
        st.info("No trials match these filters.")
        return
    keep_orders = sorted(trials["run_order"].unique())
    kept = kept.reset_index(drop=True)
    agg = per_run(trials, kept)
    agg = agg[agg["run_order"].isin(keep_orders)]

    kpi_row(agg)
    st.plotly_chart(chart_pass_rate(agg), width="stretch", theme="streamlit")
    left, right = st.columns(2)
    left.plotly_chart(chart_cost_strip(trials, agg), width="stretch", theme="streamlit")
    right.plotly_chart(chart_tradeoff(agg), width="stretch", theme="streamlit")

    st.plotly_chart(chart_heatmap(trials.assign(failed=~trials["passed"]), agg, "case",
                                  "Failures by case × run (darker = more trials failed)",
                                  lambda f, n: "" if pd.isna(n) else f"{int(n - f)}/{int(n)}"),
                    width="stretch", theme="streamlit")

    reasons = trials[~trials["passed"]].copy()
    if not reasons.empty:
        reasons["reason"] = reasons.apply(
            lambda r: r["failed_graders"] if r["failed_graders"] else
            (["agent error"] if r["status"] == "error" else ["harness error"]), axis=1)
        counts = reasons.explode("reason").groupby(["reason", "label"]).size().rename("count").reset_index()
        st.plotly_chart(grader_heatmap(counts, agg), width="stretch", theme="streamlit")
    else:
        st.caption("No failed trials in this selection, so no grader breakdown.")

    st.plotly_chart(chart_small_multiples(agg), width="stretch", theme="streamlit")
    with st.expander("Table view of these charts"):
        st.dataframe(agg[["label", "model", "effort", "n", "passed", "pass_rate", "low", "high", "mean_cost",
                          "mean_turns", "mean_duration", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                          "input_tokens"]], hide_index=True, width="stretch")
    st.caption(COST_NOTE)


def grader_heatmap(counts, agg):
    """Grader × run: the share of the run's trials each grader failed (a trial can fail several)."""
    labels = list(agg["label"])
    count = counts.pivot_table(index="reason", columns="label", values="count", aggfunc="sum").reindex(columns=labels)
    n = agg.set_index("label")["n"].reindex(labels)
    rate = count.divide(n, axis=1)
    order = count.sum(axis=1).sort_values(ascending=False).index
    count, rate = count.loc[order], rate.loc[order]
    text = [["" if pd.isna(v) else f"{int(v)}" for v in row] for row in count.values]
    fig = go.Figure(go.Heatmap(
        z=rate.values, x=labels, y=list(rate.index), colorscale=SEQ_BLUE, zmin=0, zmax=1, xgap=2, ygap=2,
        text=text, texttemplate="%{text}", textfont=dict(size=10),
        hovertemplate="%{y}<br>%{x}<br>failed %{text} trial(s) (%{z:.0%})<extra></extra>",
        colorbar=dict(title="of trials", tickformat=".0%", thickness=10, len=0.8)))
    style(fig, height=max(200, 34 * len(rate.index) + 90),
          title="How trials failed: which grader (or error), per run")
    fig.update_yaxes(autorange="reversed", showgrid=False)
    return fig


# ---------------------------------------------------------------- tab: runs

def selected_rows(event):
    """Row positions selected in an st.dataframe (its event supports item access, as plain dicts in tests do)."""
    return list(((event or {}).get("selection") or {}).get("rows") or [])


STATUS_ICONS = {"finished": "✅", "running": "⏳", "stopped": "⏹️", "crashed": "💥", "grader_check_failed": "⚠️"}


def runs_tab(runs):
    if runs.empty:
        st.info("No runs yet.")
        return
    table = runs.iloc[::-1].reset_index(drop=True)
    view = pd.DataFrame({
        "run": table["label"],
        "status": table["status"].map(lambda s: f"{STATUS_ICONS.get(s, '')} {s}"),
        "model": table["model"].map(short_model),
        "effort": table["effort"],
        "started": table["started_at"],
        "cases": table["cases"].map(len),
        "trials": table["n_trials"],
        "pass rate": table["pass_rate"],
        "total $ (est.)": table["total_cost"],
        "mean $/trial": table["mean_cost"],
        "commit": table.apply(lambda r: (r["git_commit"] or "—") + (" +dirty" if r["git_dirty"] else ""), axis=1),
        "prompt": table.apply(lambda r: (r["prompt_sha"] or "—") + (" (changed)" if r["prompt_changed"] else ""), axis=1),
    })
    st.caption("Select a row to inspect the run.")
    event = st.dataframe(view, hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row",
                         key="runs-table", column_config={
                             "pass rate": st.column_config.ProgressColumn(format="percent", min_value=0, max_value=1),
                             "total $ (est.)": st.column_config.NumberColumn(format="$%.3f"),
                             "mean $/trial": st.column_config.NumberColumn(format="$%.4f"),
                             "started": st.column_config.DatetimeColumn(format="MMM D HH:mm")})
    rows = selected_rows(event)
    if rows:
        run_detail(table.iloc[rows[0]], runs)


def run_detail(run, runs):
    st.divider()
    st.subheader(f"{STATUS_ICONS.get(run['status'], '')} {run['name']}")
    st.caption(f"{run['run_id']} · {short_model(run['model'])} · effort {run['effort'] or '—'} · budget cap "
               f"{money(run['max_budget_usd'], 2) if run['max_budget_usd'] else '—'}/trial · commit "
               f"{run['git_commit'] or '—'}{' (uncommitted changes)' if run['git_dirty'] else ''} · prompt "
               f"{run['prompt_sha'] or '—'} · started {run['started_at']:%Y-%m-%d %H:%M}"
               + (f" · took {(run['finished_at'] - run['started_at']).seconds // 60} min" if pd.notna(run['finished_at']) else ""))
    if run["legacy"]:
        st.caption("Legacy run (before the dashboard): model read from its transcripts; no name, settings or prompt snapshot.")
    if run["error"]:
        st.error(run["error"])
    if run["status"] == "running":
        with st.container(border=True):
            live_panel(run)

    t = trials_of(run)
    c = st.columns(5)
    c[0].metric("Pass rate", f"{pct(run['pass_rate'])}", f"{run['passed']}/{run['n_trials']} trials", delta_color="off")
    c[1].metric("Total cost (est.)", money(run["total_cost"]))
    c[2].metric("Mean cost / trial", money(run["mean_cost"], 4))
    c[3].metric("Mean turns", f"{run['mean_turns']:.1f}" if pd.notna(run["mean_turns"]) else "—")
    c[4].metric("Mean duration", f"{run['mean_duration']:.0f} s" if pd.notna(run["mean_duration"]) else "—")
    if t.empty:
        st.info("No trials recorded yet.")
        return

    by_case = t.groupby("case", sort=False).agg(passed=("passed", "sum"), trials=("passed", "size"),
                                                mean_cost=("cost_usd", "mean"), mean_turns=("num_turns", "mean"),
                                                mean_duration=("duration_s", "mean")).reset_index()
    by_case["pass rate"] = by_case["passed"] / by_case["trials"]
    st.markdown("**By case**")
    st.dataframe(by_case, hide_index=True, width="stretch", column_config={
        "pass rate": st.column_config.ProgressColumn(format="percent", min_value=0, max_value=1),
        "mean_cost": st.column_config.NumberColumn("mean $ (est.)", format="$%.4f"),
        "mean_turns": st.column_config.NumberColumn(format="%.1f"),
        "mean_duration": st.column_config.NumberColumn("mean s", format="%.0f")})

    st.markdown("**Trials** — select one to see its grades, result and transcript")
    tv = t.assign(result=t["passed"].map({True: "✓ pass", False: "✗ fail"}))
    ev = st.dataframe(tv[["case", "trial", "result", "status", "failure", "cost_usd", "num_turns", "duration_s",
                          "tool_errors"]], hide_index=True, width="stretch", on_select="rerun",
                      selection_mode="single-row", key=f"trials-{run['run_id']}",
                      column_config={"cost_usd": st.column_config.NumberColumn("$ (est.)", format="$%.4f")})
    rows = selected_rows(ev)
    if rows:
        trial_detail(t.iloc[rows[0]])

    prompt_diff(run, runs)
    log = Path(run["path"]) / "run.log"
    if log.exists():
        with st.expander("Run log"):
            st.code(data.tail(log, 400), language=None)


def trial_detail(trial):
    rec = trial["record"]
    with st.container(border=True):
        st.markdown(f"**{trial['case']} #{trial['trial']}** — {'✓ passed' if trial['passed'] else '✗ failed'}")
        if "error" in rec:
            st.error(f"Harness error: {rec['error']}")
        left, right = st.columns([1, 1])
        with left:
            st.markdown("Grades")
            st.dataframe(pd.DataFrame(rec.get("grades", [])).assign(
                passed=lambda d: d["passed"].map({True: "✓", False: "✗"}) if "passed" in d else None),
                hide_index=True, width="stretch")
            res = rec.get("result", {})
            st.markdown("Agent's result")
            st.markdown(f"status **{res.get('status')}** · files {res.get('files') or '—'} · periods "
                        f"{res.get('periods') or '—'} · as_of {res.get('as_of') or '—'}")
            if res.get("notes"):
                st.markdown(f"> {res['notes']}")
            if res.get("escalation_reason"):
                st.warning(f"Escalation reason: {res['escalation_reason']}")
        with right:
            m = dict(rec.get("metrics", {}))
            requests = m.pop("requests", [])
            st.markdown("Metrics")
            st.json(m, expanded=False)
            st.markdown("Requests to the fixture server")
            st.code("\n".join(requests) or "(none)", language=None)
        if trial["transcript"]:
            with st.expander("Transcript", expanded=False):
                render_transcript(transcript(trial["transcript"]))


def _block_text(content):
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content or [] if isinstance(part, dict))


def render_transcript(messages):
    if not messages:
        st.caption("Transcript file not found.")
        return
    step = 0
    for m in messages:
        kind = m.get("type")
        if kind == "AssistantMessage":
            for b in m.get("content") or []:
                if "thinking" in b:
                    if b["thinking"]:
                        st.caption(f"💭 {b['thinking']}")
                elif "name" in b and "input" in b:
                    step += 1
                    st.markdown(f"**{step}. 🔧 {b['name'].removeprefix('mcp__sourcing__')}**")
                    st.code(json.dumps(b["input"], indent=1), language="json")
                elif "text" in b:
                    st.markdown(b["text"])
        elif kind == "UserMessage" and isinstance(m.get("content"), list):
            for b in m["content"]:
                if "tool_use_id" in b:
                    text = _block_text(b.get("content"))
                    label = "❌ tool error" if b.get("is_error") else "↩︎ result"
                    preview = text[:2000] + (f"\n… ({len(text) - 2000:,} more characters)" if len(text) > 2000 else "")
                    if b.get("is_error"):
                        st.error(f"{label}: {preview}")
                    else:
                        st.text(f"{label}:\n{preview}")
        elif kind == "ResultMessage":
            st.markdown(f"**End:** {m.get('subtype')} · {m.get('num_turns')} turns · "
                        f"${m.get('total_cost_usd') or 0:.4f} est. · {(m.get('duration_ms') or 0) / 1000:.1f} s")
            if m.get("errors"):
                st.error("; ".join(m["errors"]))


def prompt_diff(run, runs):
    mine = data.prompt_snapshot(run["path"])
    with st.expander("Prompt diff vs another run"):
        if not mine:
            st.caption("This run has no prompt snapshot (legacy run).")
            return
        others = runs[(runs["run_id"] != run["run_id"]) & runs["path"].map(lambda p: (Path(p) / "prompt").is_dir())]
        if others.empty:
            st.caption("No other run has a prompt snapshot yet.")
            return
        earlier = others[others["started_at"] < run["started_at"]]
        options = list(others["run_id"])
        default = options.index(earlier.iloc[-1]["run_id"]) if not earlier.empty else 0
        names = dict(zip(others["run_id"], others["label"]))
        other_id = st.selectbox("Compare with", options, index=default, format_func=names.get,
                                key=f"diff-{run['run_id']}")
        theirs = data.prompt_snapshot(others.set_index("run_id").loc[other_id, "path"])
        any_diff = False
        for fname in sorted(set(mine) | set(theirs)):
            diff = list(difflib.unified_diff(theirs.get(fname, "").splitlines(), mine.get(fname, "").splitlines(),
                                             fromfile=f"{names[other_id]}/{fname}", tofile=f"this run/{fname}",
                                             lineterm=""))
            if diff:
                any_diff = True
                st.code("\n".join(diff), language="diff")
        if not any_diff:
            st.success("Identical prompt and runbook.")


# ---------------------------------------------------------------- page

st.title("Sourcing agent evals")
runs = load_runs()
tab_trends, tab_runs, tab_new = st.tabs(["Trends", "Runs", "New run"])
with tab_trends:
    trends_tab(runs)
with tab_runs:
    runs_tab(runs)
with tab_new:
    new_run_tab(runs)
