"""Figures and numbers from one machine's runs of run.py.

Reads every run folder under one machine's results folder, writes each run's numbers to its
``summary.json``, and draws from them:

- ``timeline_<label>.png``: one run on one time axis: CPU use per core, memory, the forward,
  Jacobian and coefficient builds, and the data misfit against its target;
- ``iterations_<label>.png``: each Gauss-Newton iteration's time, split by what it was spent on;
- ``scaling_<label>.png``: wall time and speed-up against the number of workers; with
  ``--compare``, ``scaling.png``, the same for this machine and the other machines given;
- ``model_<label>.png``: the inverted model beside the published one.

The single-run figures use the median run (by wall time) at the headline worker count. A
markdown table of all runs is printed for the page.

Usage
-----
    python plot.py results/apple-m4-max --headline 12 --label m4max --figures ../../docs/benchmarks/figures

With a second machine, run it on that machine's folder first, then add it to the first's:

    python plot.py results/<second cpu> --headline 6 --label <second> --figures <folder>
    python plot.py results/apple-m4-max --headline 12 --label m4max --figures ../../docs/benchmarks/figures \\
        --compare results/<second cpu>
"""
import argparse
import json
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt     # noqa: E402
import numpy as np                  # noqa: E402
import pandas as pd                 # noqa: E402

HERE = Path(__file__).resolve().parent

# Colors for a light page: neutral ink, one hue per kind of work
SURFACE, INK, INK2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e4e3df"
C_MAIN, C_WORKERS, C_FWD, C_JAC, C_COEF, C_TT, C_REST = ("#2a78d6", "#eb6834", "#1baf7a", "#eda100",
                                                         "#9d5bd2", "#d6457c", "#9b9a96")
BLUES = ["#fcfcfb", "#cde2fb", "#86b6ef", "#3987e5", "#1c5cab", "#0d366b"]   # 0-100 % busy

plt.rcParams.update({"figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "axes.edgecolor": GRID,
                     "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2,
                     "text.color": INK, "font.size": 10, "axes.spines.top": False,
                     "axes.spines.right": False, "savefig.dpi": 200})

# What a moment of the run was spent on, highest priority first: the coefficient and
# time-transform builds run inside a forward or Jacobian call, and their time counts as
# theirs, not twice
KINDS = [("coefficients", C_COEF, "forward coefficients (pool)"),
         ("time_transform", C_TT, "time-transform matrices (one core)"),
         ("jacobian", C_JAC, "Jacobian (pool)"),
         ("forward", C_FWD, "forward (pool)")]
POOL_KINDS = ("coefficients", "jacobian", "forward")      # the work done by the worker pool
# The steps invert() runs on one core before the first iteration, and after the last
SETUP_SPANS = ("make_thicknesses", "make_misfit", "make_regularization", "make_startmodel", "outputs")


def load_run(folder):
    """Read one run's records into a dict of DataFrames plus its metadata."""
    return dict(folder=folder,
                meta=json.loads((folder / "meta.json").read_text()),
                monitor=pd.read_csv(folder / "monitor.csv"),
                spans=pd.read_csv(folder / "spans.csv"),
                iterations=pd.read_csv(folder / "iterations.csv"))


def exclusive_time(spans, t_start, t_end, step=0.001):
    """Seconds of [t_start, t_end] spent on each kind of work, each moment counted once.

    Parameters
    ----------
    spans : DataFrame
        Columns ``name``, ``start``, ``end`` [s].
    t_start, t_end : float
        The window [s].
    step : float
        Time resolution [s].

    Returns
    -------
    dict
        Kind name -> seconds, plus ``rest`` for time in none of them.
    """
    t = np.arange(t_start, t_end, step)
    taken = np.zeros(len(t), dtype=bool)       # moments already given to a higher kind
    out = {}
    for kind, _, _ in KINDS:
        busy = np.zeros(len(t), dtype=bool)
        for s in spans[spans.name == kind].itertuples():
            busy |= (t >= s.start) & (t < s.end)
        busy &= ~taken
        out[kind] = busy.sum() * step
        taken |= busy
    out["rest"] = (~taken).sum() * step
    return out


def summarize(run):
    """The numbers the page quotes, for one run."""
    spans, its, mon, meta = run["spans"], run["iterations"], run["monitor"], run["meta"]
    inv = spans[spans.name == "invert()"].iloc[0]
    window = mon[(mon.t >= inv.start) & (mon.t <= inv.end)]
    split = exclusive_time(spans, inv.start, inv.end)
    wall = inv.end - inv.start
    s = dict(
        n_cpu=meta["n_cpu"], n_soundings=meta["n_soundings"], wall_s=wall,
        setup_s=float(its.start.iloc[0] - inv.start),            # to the first iteration
        outputs_s=float(spans[spans.name == "outputs"].pipe(lambda d: (d.end - d.start).sum())),
        iterations=len(its),
        per_iteration_median_s=float((its.end - its.start).median()),
        final_misfit_ratio=float(its.misfit_ratio.iloc[-1]),
        reached_target=bool(its.misfit_ratio.iloc[-1] <= 1.0),
        final_rms=float(its.rms.iloc[-1]),
        jv_per_iteration_median=float(its.jvec.median()),
        line_search_steps=int(its.line_search_steps.sum()),
        forward_builds=int((spans.name == "forward").sum()),
        jacobian_builds=int((spans.name == "jacobian").sum()),
        coefficient_builds=int((spans.name == "coefficients").sum()),
        peak_memory_parent_gib=float(window.memory_rss.max()),
        peak_memory_workers_gib=float(window.memory_rss_children.max()),
        peak_memory_job_gib=float(window.memory_rss_job.max()),
        mean_cores_busy=float(window.cpu_cores_busy.mean()),
        # Cores' worth of CPU the rest of the machine used meanwhile: everything the per-core
        # samples saw, less the inversion and its workers. It also holds the work a pool
        # worker did after its last sample (the monitor cannot see a worker that has already
        # exited), so it reads above zero even on an idle machine and grows with the number of
        # workers; compare it between runs with the same number of workers.
        background_cores=float((window.filter(like="machine_core").sum(axis=1) / 100
                                - window.cpu_cores_busy).mean()),
    )
    for kind, seconds in split.items():
        s[f"{kind}_s"] = seconds
    s["pool_pct"] = 100 * sum(split[k] for k in POOL_KINDS) / wall
    return s


def iteration_split(run):
    """Each iteration's seconds by kind of work, one row per iteration."""
    rows = []
    for it in run["iterations"].itertuples():
        rows.append(dict(iteration=it.iteration, **exclusive_time(run["spans"], it.start, it.end)))
    return pd.DataFrame(rows)


def plain_log_axis(ax, axis="y"):
    """Label a log axis 0.1, 1, 10 rather than 10^-1, 10^0, 10^1."""
    fmt = matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:g}")
    getattr(ax, f"{axis}axis").set_major_formatter(fmt)
    getattr(ax, f"{axis}axis").set_minor_formatter(matplotlib.ticker.NullFormatter())


def machine_name(cpu):
    """A CPU name without the trademark marks Linux reports ("Intel(R) Core(TM) Ultra 7 155H")."""
    return " ".join(cpu.replace("(R)", "").replace("(TM)", "").split())


def describe(meta):
    """One line naming the hardware, for figure titles."""
    m = meta["machine"]
    return f"{machine_name(m['cpu'])}, {meta['n_cpu']} workers, {meta['n_soundings']} soundings"


def plot_timeline(run, path):
    """CPU per core, memory, pool work and misfit of one run against one time axis."""
    mon, spans, its, meta = run["monitor"], run["spans"], run["iterations"], run["meta"]
    inv = spans[spans.name == "invert()"].iloc[0]
    fig, axs = plt.subplots(5, 1, figsize=(11, 10.5), sharex=True,
                            gridspec_kw=dict(height_ratios=[3, 1.3, 2, 1.3, 1.6], hspace=0.25))
    ax_cpu, ax_busy, ax_mem, ax_work, ax_fit = axs

    # Per-core use as a heat strip, one row per core, darker = busier [%]
    cores = sorted((c for c in mon.columns if c.startswith("machine_core")),
                   key=lambda c: int(c[len("machine_core"):-len("_pct")]))
    t = mon.t.to_numpy()
    cmap = matplotlib.colors.LinearSegmentedColormap.from_list("busy", BLUES)
    im = ax_cpu.imshow(mon[cores].to_numpy().T, aspect="auto", cmap=cmap, vmin=0, vmax=100,
                       origin="lower", interpolation="nearest",
                       extent=[t[0] - (t[1] - t[0]), t[-1], -0.5, len(cores) - 0.5])
    ax_cpu.set_ylabel("CPU core")
    ax_cpu.set_yticks([0, len(cores) - 1], [1, len(cores)])
    cb = fig.colorbar(im, ax=ax_cpu, pad=0.01, fraction=0.025)
    cb.set_label("busy [%]", color=INK2)
    cb.outline.set_visible(False)
    ax_cpu.set_title(f"Inverting one line: {describe(meta)}", loc="left", fontsize=12)

    # Cores' worth of CPU the inversion and its workers used, against the pool size: the
    # gap between the two is idle capacity
    ax_busy.plot(t, mon.cpu_cores_busy, color=C_MAIN, lw=2, label="inversion and its workers")
    ax_busy.axhline(meta["n_cpu"], color=INK2, lw=1, ls="--", label=f"{meta['n_cpu']} workers")
    ax_busy.set_ylabel("cores busy")
    ax_busy.set_ylim(0, max(meta["n_cpu"], np.nanmax(mon.cpu_cores_busy)) * 1.5)   # room for the legend
    ax_busy.grid(axis="y", color=GRID, lw=0.8)
    ax_busy.legend(loc="upper left", frameon=False, fontsize=9, ncol=2)

    # Memory [GiB]: the inversion's own process and its pool workers (shared pages counted
    # once per worker, so the workers' line reads high)
    ax_mem.plot(t, mon.memory_rss, color=C_MAIN, lw=2, label="inversion process")
    ax_mem.plot(t, mon.memory_rss_children, color=C_WORKERS, lw=2, label="pool workers")
    ax_mem.set_ylabel("memory [GiB]")
    ax_mem.grid(axis="y", color=GRID, lw=0.8)
    ax_mem.legend(loc="upper left", frameon=False, fontsize=9)

    # What the run was doing: one band per kind of simulation work, and on top the setup
    # steps before the first iteration and the outputs after the last (both on one core)
    rows = list(reversed(KINDS)) + [("setup", C_REST, None)]
    n = len(rows)
    for row, (kind, color, _) in enumerate(rows):
        names = SETUP_SPANS if kind == "setup" else (kind,)
        for s in spans[spans.name.isin(names)].itertuples():
            ax_work.axvspan(s.start, s.end, ymin=(row + 0.15) / n, ymax=(row + 0.85) / n, lw=0, color=color)
    ax_work.set_yticks([(i + 0.5) / n for i in range(n)],
                       [k.replace("_", " ") if k != "setup" else "setup, outputs" for k, _, _ in rows])
    ax_work.set_ylim(0, 1)
    ax_work.spines["left"].set_visible(False)
    ax_work.tick_params(axis="y", length=0)

    # Data misfit against its target at the end of each iteration
    ax_fit.plot(its.end, its.misfit_ratio, color=C_MAIN, lw=2, marker="o", ms=4)
    ax_fit.axhline(1, color=INK2, lw=1, ls="--")
    ax_fit.set_yscale("log")
    plain_log_axis(ax_fit)
    ax_fit.set_ylabel("misfit / target")
    ax_fit.grid(axis="y", color=GRID, lw=0.8)
    ax_fit.set_xlabel("time since start [s]")

    for ax in axs:
        for end in its.end:                       # thin lines at each iteration's end
            ax.axvline(end, color=GRID, lw=0.8, zorder=0)
    ax_fit.set_xlim(inv.start, inv.end)
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def plot_iterations(run, path):
    """Each iteration's time, stacked by kind of work."""
    split = iteration_split(run)
    fig, ax = plt.subplots(figsize=(9, 4))
    bottom = np.zeros(len(split))
    for kind, color, label in KINDS[::-1] + [("rest", C_REST, "optimizer and the rest (one core)")]:
        ax.bar(split.iteration, split[kind], bottom=bottom, color=color, label=label, width=0.7,
               edgecolor=SURFACE, linewidth=1)
        bottom += split[kind].to_numpy()
    # Each line-search step is one more forward computation, which is why some bars carry
    # twice the forward time of their neighbors
    for it, top in zip(run["iterations"].itertuples(), bottom):
        if it.line_search_steps:
            ax.annotate(f"+{it.line_search_steps}", (it.iteration, top), xytext=(0, 2),
                        textcoords="offset points", ha="center", va="bottom", fontsize=7, color=INK2)
    ax.set_xlabel("Gauss-Newton iteration (+n: line-search steps)")
    ax.xaxis.set_major_locator(matplotlib.ticker.MaxNLocator(integer=True))
    ax.set_ylabel("time [s]")
    ax.grid(axis="y", color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    ax.legend(frameon=False, fontsize=9, loc="upper left", bbox_to_anchor=(1.01, 1))
    ax.set_title(f"Where each iteration's time goes: {describe(run['meta'])}", loc="left", fontsize=12)
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def plot_scaling(machines, path):
    """Median wall time and speed-up against the number of workers, one line per machine.

    Parameters
    ----------
    machines : list of (str, DataFrame)
        Each machine's name and its table of run summaries (``n_cpu``, ``wall_s`` [s]).
    path : Path
        Where the figure is written.
    """
    fig, (ax_t, ax_s) = plt.subplots(1, 2, figsize=(10, 4))
    colors = [C_MAIN, C_WORKERS, C_FWD, C_JAC]
    ticks = set()
    for (name, table), color in zip(machines, colors):
        # The median of the runs at each worker count
        med = table.groupby("n_cpu").wall_s.median()
        ticks |= set(med.index)
        ax_t.plot(med.index, med.values, color=color, lw=2, marker="o", label=name)
        if 1 in med.index:
            # Speed-up over this machine's own one-worker run
            ax_s.plot(med.index, med.loc[1] / med.values, color=color, lw=2, marker="o", label=name)
    ticks = sorted(ticks)
    ax_s.plot(ticks, ticks, color=INK2, lw=1, ls="--", label="ideal")
    ax_t.set_ylabel("wall time [s]")
    ax_t.set_ylim(bottom=0)
    ax_s.set_ylabel("speed-up over one worker")
    ax_s.legend(frameon=False, fontsize=9, loc="upper left")     # names both panels' lines
    for ax in (ax_t, ax_s):
        ax.set_xlabel("workers")
        ax.set_xticks(ticks)
        ax.grid(color=GRID, lw=0.8)
        ax.set_axisbelow(True)
    title = "Scaling with the number of workers"
    if len(machines) == 1:
        title += f": {machines[0][0]}"
    fig.suptitle(title, x=0.02, ha="left", fontsize=12)
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def load_summaries(results):
    """Another machine's CPU name and run summaries, as plot.py wrote them on that folder."""
    folders = [f for f in sorted(results.iterdir()) if (f / "summary.json").exists()]
    if not folders:
        sys.exit(f"no summary.json in {results}: run plot.py on that folder first")
    table = pd.DataFrame([json.loads((f / "summary.json").read_text()) for f in folders])
    meta = json.loads((folders[0] / "meta.json").read_text())
    return machine_name(meta["machine"]["cpu"]), table


def distance_km(x, y):
    """Distance along the line from its first sounding [km], from easting and northing [m]."""
    return np.r_[0.0, np.cumsum(np.hypot(np.diff(x), np.diff(y)))] / 1000


def plot_model(run, published_path, path):
    """The inverted model above the published model, on one color scale."""
    import libaarhusxyz
    ours = np.load(run["folder"] / "model_l2.npz")
    pub = libaarhusxyz.XYZ(str(published_path))
    pub.normalize(naming_standard="libaarhusxyz")
    pub_res = pub.layer_data["resistivity"].to_numpy(float)              # [ohm.m]
    pub_top = pub.layer_params["dep_top"].to_numpy(float)                # [m]

    max_depth = 400                                                      # [m] shown
    norm = matplotlib.colors.LogNorm(vmin=1, vmax=1000)                  # [ohm.m]
    fig, axs = plt.subplots(2, 1, figsize=(11, 6), sharex=True, sharey=True,
                            gridspec_kw=dict(hspace=0.15))
    pub_fl = pub.flightlines
    panels = [(axs[0], ours["x"], ours["y"], ours["resistivity"], ours["dep_top"],
               ours["doi_upper"], ours["doi_lower"], "this benchmark (simpeg)"),
              (axs[1], pub_fl.x.to_numpy(float), pub_fl.y.to_numpy(float), pub_res, pub_top,
               pub_fl.doi_upper.to_numpy(float), pub_fl.doi_lower.to_numpy(float), "published model")]
    for ax, x, y, res, top, doi_up, doi_low, title in panels:
        # Layer edges in depth: the given tops, then the last layer's top extended to the
        # bottom of the plot (the halfspace, or the deepest published layer)
        edges = np.r_[top, max_depth]
        d = distance_km(x, y)
        d_edges = np.r_[d[0], (d[1:] + d[:-1]) / 2, d[-1]]
        mesh = ax.pcolormesh(d_edges, edges, res[:, :len(edges) - 1].T, norm=norm, cmap="turbo_r")
        # Depth of investigation: below it the data no longer decide the model
        ax.plot(d, doi_up, color=INK, lw=1.2, label="DOI, upper")
        ax.plot(d, doi_low, color=INK, lw=1.2, ls="--", label="DOI, lower")
        ax.set_title(title, loc="left", fontsize=10)
        ax.set_ylabel("depth [m]")
    axs[0].legend(loc="lower right", frameon=False, fontsize=8)
    axs[0].set_ylim(max_depth, 0)

    # How alike the two models are where both are constrained: published layer midpoints
    # above both upper DOIs, our resistivity read at the same depth
    mid = (pub_top[:-1] + pub_top[1:]) / 2                                # [m]
    ours_at = ours["resistivity"][:, np.searchsorted(ours["dep_top"], mid) - 1]
    above = mid[None, :] < np.minimum(ours["doi_upper"], pub_fl.doi_upper.to_numpy(float))[:, None]
    ratio = np.log10(ours_at / pub_res[:, :len(mid)])[above]
    print(f"above both upper DOIs: median DOI ours {np.nanmedian(ours['doi_upper']):.0f} m, "
          f"published {np.nanmedian(pub_fl.doi_upper):.0f} m; ours / published resistivity: "
          f"median {10 ** np.nanmedian(ratio):.2f}, half of the cells within a factor "
          f"{10 ** np.nanmedian(np.abs(ratio)):.2f}")
    axs[1].set_xlabel("distance along the line [km]")
    cb = fig.colorbar(mesh, ax=axs, pad=0.01, fraction=0.03)
    cb.set_label("resistivity [ohm.m]", color=INK2)
    cb.outline.set_visible(False)
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("results", type=Path, help="one machine's results folder")
    p.add_argument("--headline", type=int, required=True, help="worker count of the headline runs")
    p.add_argument("--label", required=True, help="short machine name for figure file names")
    p.add_argument("--figures", type=Path, required=True, help="where the figures go")
    p.add_argument("--compare", type=Path, nargs="+", default=[],
                   help="other machines' results folders (plot.py run on them first) to add to "
                        "the scaling figure, which is then written as scaling.png")
    a = p.parse_args()

    runs = [load_run(f) for f in sorted(a.results.iterdir()) if (f / "meta.json").exists()]
    if not runs:
        sys.exit(f"no runs in {a.results}")
    rows = []
    for run in runs:
        s = summarize(run)
        (run["folder"] / "summary.json").write_text(json.dumps(s, indent=1))
        rows.append(dict(run=run["folder"].name, **s))
    table = pd.DataFrame(rows).sort_values(["n_cpu", "wall_s"])

    # The median headline run gives the single-run figures
    head = table[table.n_cpu == a.headline]
    if head.empty:
        sys.exit(f"no run with {a.headline} workers")
    median_name = head.iloc[(len(head) - 1) // 2].run
    median = next(r for r in runs if r["folder"].name == median_name)

    a.figures.mkdir(parents=True, exist_ok=True)
    plot_timeline(median, a.figures / f"timeline_{a.label}.png")
    plot_iterations(median, a.figures / f"iterations_{a.label}.png")
    # Scaling: this machine, then any others; with others it is no longer one machine's figure
    machines = [(machine_name(median["meta"]["machine"]["cpu"]), table)]
    machines += [load_summaries(folder) for folder in a.compare]
    scaling_name = "scaling.png" if a.compare else f"scaling_{a.label}.png"
    plot_scaling(machines, a.figures / scaling_name)
    if (median["folder"] / "model_l2.npz").exists():
        sys.path.insert(0, str(HERE))
        from run import fetch             # the published model comes from the same release
        published = fetch(HERE / "data")["model"]
        plot_model(median, published, a.figures / f"model_{a.label}.png")
    else:
        print("no model_l2.npz in the median run (not committed); the model figure needs a rerun")

    # A table for the page
    cols = ["n_cpu", "wall_s", "iterations", "per_iteration_median_s", "pool_pct",
            "forward_s", "jacobian_s", "coefficients_s", "time_transform_s", "rest_s", "peak_memory_job_gib",
            "mean_cores_busy", "final_misfit_ratio"]
    print(f"median headline run: {median_name}\n")
    print(markdown_table(table[["run"] + cols]))


def markdown_table(df):
    """A DataFrame as a markdown table, numbers to three significant figures."""
    cell = lambda v: f"{v:.3g}" if isinstance(v, float) else str(v)    # noqa: E731
    lines = ["| " + " | ".join(df.columns) + " |", "|" + "---|" * len(df.columns)]
    lines += ["| " + " | ".join(cell(v) for v in row) + " |" for row in df.itertuples(index=False)]
    return "\n".join(lines)


if __name__ == "__main__":
    main()
