# Monitored inversion benchmark: one public line, simpeg baseline

**State:** decided 2026-12-13, implemented 2026-12-18 in YmerFlow/Ymerflow#154; where the implementation differs from the plan is under *As implemented* at the end
**Labels:** docs, benchmark, inversion
**Tracking:** YmerFlow/ymerflow-business#204

## Motivation

How long does an inversion take, and where does the time go? Today the answer is spread over platform job logs and the sizing tables in the demo data's tutorials, none of which says which part of the run the time went to. This plan builds one monitored inversion of one public line, recorded with meerkat-monitor, as a page on the docs site that can be linked to, with the code that made its numbers next to it in this repository.

It is the first of three runs of the same inversion:

1. simpeg's forward, as production builds it (this plan);
2. simpeg's inversion with anemone's PyTorch forward on the CPU (YmerFlow/ymerflow-business#198);
3. the same on a GPU.

This plan builds (1) and leaves the hooks (2) and (3) plug into. They get their own steps once #198 says how anemone fits under simpeg's inversion.

## What exists

### The production path

- `invert_tem` in aem-processes (`aem_processes/inversion_process.py`, production pin d99e21b) loads the dataset, normalizes it to libaarhusxyz names, takes the system class from the `simpeg.static_instrument` entry point (`Measured TEM`), sets every parameter as a class attribute (`load_system_from_base`), subclasses it so `make_directives` adds its `ReportingDirective`, calls `load_gex(gex)`, instantiates the class on the data and calls `invert()` inside the resource monitor.
- simpeg (production pin c56da9e): `XYZSystem.invert()` wraps the whole run in `cProfile` and prints a `##PHASE##` time for each setup step. `make_simulation()` builds `Simulation1DLayeredStitched`, or its `Simulation1DLayeredStitchedFastCoeff` subclass when `simulation__fast_coefficients` is set. Every forward call and every Jacobian build opens a fresh `multiprocessing.Pool(n_cpu)`, maps the soundings over it and closes it. The Gauss-Newton and conjugate-gradient steps run in the parent process on one core.
- libaarhusxyz production pin: 69057ba.
- At d99e21b the inversion process imports the monitor as `emerald_monitor`, and its `[all]` extra installs it from the old repository URL, which now serves the renamed package (`meerkat_monitor`). An image built from that pin since the rename would run without a resource monitor, because the import failure is caught. aem-processes master already imports `meerkat_monitor`. This doesn't change the benchmark; it is noted for whoever next moves the production pin.

### The prototype

A local prototype of this benchmark ran on the raw delivered data of LPNNRD line 300901 (8,995 soundings), with meerkat-monitor around `invert()`, a directive that marks each Gauss-Newton iteration, and wrappers on the simulation's forward and Jacobian calls. The raw line needed block averaging (30 soundings into one, giving 300), a flat 3% error and the 1e-12 scale factor, and it never reached its target misfit.

| run | soundings | workers | iterations | wall time | in the pool | per iteration, median | final misfit / target |
|---|---:|---:|---:|---:|---:|---:|---:|
| 10 iterations | 300 | 8 | 10 | 88 s | 97% | 7.2 s (1.7 s forward, 5.3 s Jacobian) | 4,340 |
| run on | 300 | 8 | 75 | 721 s | 98% | 9.2 s (3.5 s forward, 5.8 s Jacobian) | 59 |

Hardware: Apple M4 Max laptop, 16 cores (12 performance, 4 efficiency), 64 GB. Mean CPU over all cores was 47-50%, the parent process peaked at 0.45 GiB and the pool workers at 1.3 GiB.

The prototype ran its own psutil sampler beside meerkat-monitor, because meerkat-monitor then read only its own process. Version 0.4 samples the pool workers (count, memory, CPU time) and per-core use itself, so the side sampler goes.

### The processed line

The ymerflow-demo-data release `line-v0.1.0` has the contractor's inversion input for the same line: `inversion_input_data_line_300901.xyz` and `.alc`, with `system_skytem304_for_delivered_data.gex`, and `sha256` for each in the repository's `manifest.json`. It has 531 soundings, 28 low-moment and 37 high-moment gates, and a per-gate STD and in-use flag, so it needs none of the prototype's preparation. The published model sits beside it. A local inversion of this file on a development simpeg branch, with 4 workers, reached its target misfit in 162 s.

On the platform, the demo data's Tutorial 2 puts it through three steps before the inversion: import with the scale factor 1e-12 (the file is in pV/(A m⁴)) and EPSG 32614; *Apply gex*, which disables the first `RemoveInitialGates` gates of each moment (7 and 7 on this system); and *Assume horizontal transmitter*, which sets pitch and roll to zero, since the export is tilt-corrected and has no tilt columns.

YmerFlow/ymerflow-business#206: without STD columns, the Measured TEM sounding filter turns every sounding into a copy of sounding 1. This file has STD columns, so the benchmark doesn't hit it.

### meerkat-monitor 0.4

`ResourceMonitor(logging_interval, gpu, children, per_core)` samples on a background thread: this process's memory and CPU time, the child processes' count, memory and CPU time, each core's use, and GPU memory and use where a source exists (PyTorch, JAX, NVIDIA, AMD, Apple). `mark(name, t0, t1)` records a named span against the same clock and `section(name)` records one around a `with` block, waiting for queued PyTorch GPU work at both ends so GPU time is not cut short. `get_logs()` and `get_section_summary()` return DataFrames.

### The docs site

`pages/build.py` publishes every `docs/**/*.md` except plans, bug notes and the tutorial writing guide, and a new folder under `docs/` becomes its own section in the navigation. It copies only the Markdown pages: an image next to a page is not published, and no published page has one yet.

## Questions

All nine were decided on 2026-12-13: option (a) in each.

### 1. Where it lives

Ruled out already: ymerflow-demo-data (that repository is for data), aem-processes, and `docs/tutorials`, which covers the web interface only.

| | option | trade-off |
|---|---|---|
| a | a `docs/benchmarks/` section on the docs site, one page per benchmark, and the runnable harness in `benchmarks/` at the repository root | one place to link to; the page and the code that made its numbers are in the same repository and the same review; adds one top-level folder |
| b | the page under `docs/physics/`, the harness in `benchmarks/` | no new section, but the physics pages describe methods, and a run on one laptop would sit among them |
| c | a separate public repository for benchmarks | its own README and history; not on the docs site, so it is a second place to find, and the page can't be reviewed with the code it describes in one pull request |

Decided: a. With it, the AEM inversion physics page links to the benchmark, and so does the demo data's "Sizing a job" tutorial (a one-line link, in a small pull request there).

### 2. One page or one per run

| | option | trade-off |
|---|---|---|
| a | one page for the benchmark ("Inverting one line"), with a comparison table at the top that gains a row as each forward is run, and one section per forward below it | one link answers "how do they compare"; the page grows as (2) and (3) land |
| b | one page per run (simpeg, anemone CPU, anemone GPU) and a comparison page once there are three | each page is complete on its own and its link never changes meaning; the comparison is a fourth page to keep in step |

Decided: a. A `docs/benchmarks/index.md` lists the benchmarks and says how to rerun them, so later benchmarks (a survey block, a larger node) have a place to go.

### 3. How close to production

| | option | trade-off |
|---|---|---|
| a | as production runs it, on this machine: the production pins, workers forked as on Linux (macOS starts them by spawning, which re-imports simpeg in every worker of every pool, a cost production never pays), `cProfile` left on as `invert()` has it, thread settings as the environment leaves them | the numbers are what a platform job pays, apart from the hardware; the page says what differs from a platform node |
| b | cleaned up: `cProfile` off, one BLAS thread per worker | cleaner per-call times, but not what production pays, and the page would need to say how it differs |
| c | inside the production runner image, under Docker | the exact production stack, but in a Linux virtual machine on macOS, with no access to the Apple GPU, so the GPU run (3) couldn't be compared on the same footing |

Decided: a. The run records Python, numpy, scipy and torch versions, the simpeg, libaarhusxyz and meerkat-monitor versions, the start method and the thread environment, so any difference can be found later.

### 4. Inversion parameters

| | option | trade-off |
|---|---|---|
| a | simpeg's defaults at c56da9e, which is what a submission that leaves the form alone gets, plus what the data and the comparison require: the published layering (40 layers, log spaced, 1 m first layer, top of the last layer at 350 m), the gate filter from the GEX (low moment 7-28, high moment 7-37), the data's own STD (`std_data_override` off) and the worker count | defensible to anyone reading the page; the model can be set against the published one |
| b | the settings production line runs on other surveys use (fast coefficients, misfit-driven beta, other layering and length scales) | closer to some real jobs, but those are one survey's modelling choices; layering in particular is decided per survey and has no business being a benchmark default |
| c | the table in the demo data's Tutorials 1 and 2 | written against an earlier system ("Dual moment TEM") and image; some names and values don't carry over to c56da9e (`alpha_r` is 1 there and 25 here) |

Decided: a. (Implementation note: the Measured TEM system at c56da9e has no gate-filter parameters; the GEX's initial gates are switched off through the in-use flags by the *Apply gex* step of question 5, which leaves the same gates in use.) Within it, `simulation__fast_coefficients` stays at its default (off). It changes only the time of the coefficient build, which the timeline shows as its own span, and a production run that turns it on can read that span off the page. The full parameter list, each with its source, goes on the page.

### 5. Data preparation

| | option | trade-off |
|---|---|---|
| a | the harness does the platform's three steps itself, a few commented lines each naming the platform step it stands in for | needs only simpeg and libaarhusxyz; the steps are short and easy to check against Tutorial 2 |
| b | the harness runs aem-processes' import and processing classes locally | the same code path as the platform, but pulls in the platform's whole processing stack and its storage layer for three steps that change no data values |

Decided: a. The harness downloads the three files from the release itself and checks each `sha256` against the value from the manifest, so a rerun can't silently use different data.

### 6. When a run stops, and how many runs

| | option | trade-off |
|---|---|---|
| a | run to the target misfit, with simpeg's default cap of 50 iterations; three runs at the headline worker count, the page shows the median run and the spread | the time to an answer anyone would use; three runs show whether the numbers are stable; the forwards in (2) and (3) may take a different number of iterations, so they are compared per iteration and per call as well as in total |
| b | a fixed number of iterations (say 10) | equal work for every forward, but a model nobody would use, and the total time means nothing to a reader |
| c | one run | quickest; no idea of the spread |

Decided: a.

### 7. How many workers

| | option | trade-off |
|---|---|---|
| a | one run each at 1, 2, 4, 8, 12 and 16 workers, with the headline at 12 (the performance cores) | shows how the pool scales on this machine, which is what job sizing needs and what the GPU run will be measured against; about an hour of runs in the background |
| b | only 12 workers | quickest; no scaling |
| c | the worker count of a platform pod | ties the number to a node type this machine is not |

Decided: a.

### 8. What gets committed

| | option | trade-off |
|---|---|---|
| a | the figures, and for each run the small records the figures are made from: the monitor samples, the spans, the per-iteration numbers, a summary and the run metadata (under 1 MB a run); not the models | every figure can be redrawn and every number checked without rerunning; the models are a rerun away |
| b | the figures and a summary only | smallest; the figures can only be rebuilt by rerunning |
| c | everything, the models included | complete, but a few MB a run of data that belongs in a data repository |

Decided: a.

### 9. A second machine

| | option | trade-off |
|---|---|---|
| a | the same runs on a second machine as well: an x86 Lenovo laptop with an Intel Core Ultra 7 155H (6 performance cores with two threads each, 10 efficiency cores, 22 threads), 46 GB of memory visible to WSL2, and an NVIDIA RTX 500 Ada laptop GPU (4 GB, 40 W), running Windows, with the harness under WSL2 | a second row in the comparison table, on x86 Linux, closer to a platform node than the M4 Max laptop; its GPU runs PyTorch through CUDA and so can run the GPU step (3) at all, in float32 and in float64; another environment to set up |
| b | the laptop only | one environment; one hardware point, on Apple silicon, which no platform node is |

Decided: a. The harness runs under WSL2 there and never natively on Windows: Windows has no fork, so every worker of every pool would start a fresh Python and import simpeg again, a cost production never pays. The page describes both machines by type only (CPU, cores, memory, GPU).

## Design

With the answers above.

### Files

```
benchmarks/
  README.md                      what the benchmarks are, the environment they need, how to rerun
  requirements.txt               pinned simpeg, libaarhusxyz, meerkat-monitor
  inversion_line/
    run.py                       fetch and check the data, prepare it, build the system, invert under the monitor
    plot.py                      figures and a summary from one or more run folders
    results/<forward>_<n>w_<run>/  committed run records (question 8)
docs/benchmarks/
  index.md                       the list of benchmarks, how to rerun one
  inversion-line.md              the page
  figures/                       the page's figures, written by plot.py
pages/build.py                   also copy image files from published docs folders
docs/physics/aem-inversion.md    link to the page
```

### The run (`run.py`)

1. Download the GEX and the XYZ and ALC of the processed line from the `line-v0.1.0` release into a cache folder and check their `sha256`.
2. Read and normalize the data. Set the scale factor (1e-12) and projection (EPSG 32614), disable the GEX's initial gates in each moment's in-use flags, and set the tilt columns to zero.
3. Build the system as `invert_tem` does: the `Measured TEM` class, the parameters flattened and set as class attributes, `load_gex`, then the class on the data. The subclass adds the monitoring directive in `make_directives` and picks the forward in `make_simulation` (below).
4. Check that the filtered data still has 531 distinct sounding positions, so a regression of #206 stops the run instead of producing a fast wrong benchmark.
5. Start `ResourceMonitor` (every 0.25 s, children and per-core on, GPU on so the same code serves (3)), run `invert()` inside a section, stop the monitor, write the records.

Arguments: `--forward` (only `simpeg` for now), `--n-cpu`, `--repeat`, `--out`. Workers are forked, set once at the start of the run. Where the platform has no fork (native Windows), the harness stops with a message pointing to WSL2 rather than measuring a start-up cost production doesn't have.

On the second machine the runs are the same: three at the headline worker count (its performance cores, 6) and a sweep at 1, 2, 4, 6, 8, 12, 16 and 22 workers, which also shows what its second threads and efficiency cores add. Neither machine pins workers to cores; the operating system places them, as it does on a platform node.

Both machines are laptops, so both run on mains power with power saving off (on Windows, the "Best performance" power mode), and the page says so.

### The hooks

- A simpeg directive, added last in `make_directives`: one span from the start of `invert()` to the end of the beta estimate, one span per Gauss-Newton iteration, and for each iteration beta, phi_d and its target, phi_m, the number of line-search steps and the number of conjugate-gradient products. It reads them from the inversion objects, so it works whatever the forward is.
- The forward is chosen in `make_simulation(survey, thicknesses)`, the one place the system builds it. A small table in `run.py` maps a forward name to a function returning the simulation. `simpeg` returns what c56da9e's own `make_simulation` returns; anemone's entries return a simulation that wraps anemone behind the same interface.
- Spans on the simulation object that `make_simulation` returns, wrapped on that instance rather than on simpeg's classes: the coefficient build, each forward call and each Jacobian build. The `Jvec` and `Jtvec` products are counted, not spanned, since there are thousands of them. Because the wrapping is on the instance, an anemone simulation gets the same spans as long as it exposes the same method names.
- Production's `ReportingDirective` is not used: it lives in aem-processes, prints the numbers the monitoring directive already records, and costs nothing measurable.

### The figures (`plot.py`)

- A timeline: per-core CPU as a heat strip, memory of the parent process and of the pool workers, the forward and Jacobian spans, and the data misfit against its target, on one time axis.
- Each iteration's time split into forward, Jacobian, and the rest (the single-core optimizer in the parent).
- Worker scaling: wall time and time per iteration against the number of workers.
- The model as a section beside the published model, as the check that the benchmark inverted to a sensible answer.

The figures follow the docs site's light theme. Axes on resistivity show the values in ohm.m on a log scale.

### The page

Setup (data, system, parameters with their sources, code versions), hardware, the comparison table (one row for now), the figures with a sentence on each, the numbers, what differs from a platform job (hardware, macOS, a laptop's power management), and how to rerun it. It names the code by version and the data by release and checksum. It names no client, survey contractor or person.

## Environment

The harness needs its own virtual environment: Python 3.12 with

- `simpeg @ git+https://github.com/YmerFlow/simpeg.git@c56da9e961b7f1d6559a50cf4833970e7edf50c5`
- `libaarhusxyz[normalisation] @ git+https://github.com/YmerFlow/libaarhusxyz.git@69057baeecc68e023c9831a6e4f21c45aec51cf2`
- `meerkat-monitor>=0.4.1`
- `matplotlib`

numpy, scipy and pandas come in with those, at whatever versions they resolve to; the run records them. `benchmarks/requirements.txt` holds the same list. anemone and torch are added when (2) is built; on the second machine torch is the CUDA build. The second machine needs WSL2 with a Linux distribution and the same environment inside it. Anyone else rerunning the benchmark needs only Python 3.12, git and `pip install -r benchmarks/requirements.txt`, on macOS or Linux, or WSL2 on Windows.

## Steps

1. This plan, with the questions answered.
2. `run.py` and `plot.py`, a short smoke run (every tenth sounding, 2 iterations) to check the hooks and the figures.
3. The full runs in the background on both machines, the page, the build change, the links.
4. A pull request with the page, the harness and the records. A link from the demo data's "Sizing a job" tutorial, in its own small pull request there.

## Done when

- The page is on the docs site, linked from the AEM inversion physics page and the "Sizing a job" tutorial.
- `benchmarks/inversion_line/run.py` reproduces its numbers from a clean environment, from the release data, with one command, checked on both machines.
- The comparison table has a row for each machine.
- The run reached its target misfit and its model resembles the published one.

## Later, not decided here

- How anemone fits under simpeg's inversion (a simpeg simulation wrapping anemone, with the Jacobian from autograd or from anemone) is #198's question. The hook it needs is the `make_simulation` entry above.
- The GPU run needs a GPU that suits the forward. On the M4 Max PyTorch reaches the GPU through Metal (MPS), which has no float64; a TEM forward may need float64 for the dynamic range of the Hankel transform. The second machine's GPU has float64 through CUDA, but like every workstation and gaming GPU it runs float64 at 1/64 of its float32 rate, which may leave it slower than the M4 Max's CPU cores in float64. So whether anemone works in float32 decides what (3) shows: in float32 both GPUs give a real GPU number; if it needs float64, the second machine shows the code running on a GPU, and a GPU speed number needs a data-center GPU (full-rate float64), which means a cloud node and a decision on its cost.
- More benchmarks (a survey block, a platform node, a spatially constrained inversion) go in the same section once this one is done.

## As implemented

- The monitor samples every 0.5 s (`--interval`), not every 0.25 s.
- There is no `--repeat`: `run.py` makes one run, and `run_all.sh` makes a machine's whole set (three headline runs, then the sweep, a minute apart). `--every` and `--max-iter` make the quick check, which writes to `results/_quick/`.
- The gate filter comes from the in-use flags, as noted under question 4.
- The time-transform matrices, built once on one core before the first forward, have a span of their own, so the figures show them apart from the forward.
- The second machine's records are drawn with the first's on one scaling figure (`plot.py --compare`). Its cores-busy readings are left off the page: under WSL2, meerkat-monitor 0.4.1 sometimes counts the pool workers' CPU twice, because psutil's process start times shift by a second there. That double count, and the CPU of short-lived workers it misses on every platform, were passed to the meerkat-monitor work.
- Under WSL2 psutil also read a plugged-in laptop as on battery, so the second machine's run records say `on_mains_power: false`. Windows reported mains power and an unchanged charge around the runs, and `run.py` now reads the mains supply directly.
