# Benchmarks

Runnable code behind the pages in [docs/benchmarks](../docs/benchmarks/index.md). Each benchmark downloads its own public data, checks it against published checksums, and writes everything it measured to a results folder that the page's figures and numbers are drawn from.

| folder | benchmark | page |
|---|---|---|
| `inversion_line/` | one line of SkyTEM data inverted with simpeg, monitored with meerkat-monitor | [Inverting one line](../docs/benchmarks/inversion-line.md) |

## Environment

Python 3.12 with the packages in `requirements.txt`: simpeg and libaarhusxyz at the commits the platform's inversion is built from, meerkat-monitor and matplotlib. git has to be installed for pip to fetch the two pinned packages.

```bash
python3.12 -m venv benchmark-env
benchmark-env/bin/pip install -r benchmarks/requirements.txt
```

macOS and Linux work as they are. On Windows, run the benchmarks under WSL2 (`wsl --install -d Ubuntu-24.04`), because Windows cannot fork processes: every simulation worker would start a new Python and import simpeg again, a cost the platform never pays, and `run.py` stops with a message instead.

## Running the inversion benchmark

One run, with 12 workers in the simulation pool:

```bash
benchmark-env/bin/python -u benchmarks/inversion_line/run.py --n-cpu 12
```

The first run downloads four files (about 2 MB) from the [ymerflow-demo-data](https://github.com/YmerFlow/ymerflow-demo-data) release `line-v0.1.0` into `benchmarks/inversion_line/data/`. A run takes a few minutes. Its memory grows with the number of workers, from under 1 GB with one worker to about 8 GB with 22 under Linux. Its records go to `benchmarks/inversion_line/results/<cpu>/simpeg_<workers>w_<date and time>/`.

The whole set for one machine (three runs at the headline worker count, then a sweep) takes about an hour:

```bash
benchmarks/inversion_line/run_all.sh benchmark-env/bin/python 12 1 2 4 8 16
```

Figures and the table of numbers from one machine's runs:

```bash
cd benchmarks/inversion_line
../../benchmark-env/bin/python plot.py results/apple-m4-max --headline 12 --label m4max --figures ../../docs/benchmarks/figures
```

With a second machine's results copied into `results/`, run `plot.py` on its folder first, then add it to the first machine's with `--compare`. Both machines then go on one scaling figure, `scaling.png`:

```bash
../../benchmark-env/bin/python plot.py results/intel-core-ultra-7-155h --headline 6 --label core-ultra-7 --figures <scratch folder>
../../benchmark-env/bin/python plot.py results/apple-m4-max --headline 12 --label m4max --figures ../../docs/benchmarks/figures --compare results/intel-core-ultra-7-155h
```

For a laptop, plug it in and switch power saving off before running; the runs record whether the machine was on mains power. Close what else is running: the monitor records CPU use per core for the whole machine, and so does the clock.

A quick check that everything works, every tenth sounding for two iterations, goes to `results/_quick/`, which is not committed:

```bash
benchmark-env/bin/python -u benchmarks/inversion_line/run.py --n-cpu 4 --every 10 --max-iter 2
```

## What a run records

| file | contents |
|---|---|
| `meta.json` | worker count, data files and checksums, hardware by type, Python and package versions with the simpeg and libaarhusxyz commits, BLAS, thread settings, process start method, and every inversion parameter with whether the benchmark set it or it is simpeg's default |
| `monitor.csv` | meerkat-monitor's samples: memory of the inversion process and of its pool workers [GiB], CPU time, cores busy, use of every CPU core [%], GPU use where there is one; `t` is seconds since the start |
| `spans.csv` | named spans [s]: each setup step, the beta estimate, each Gauss-Newton iteration, each forward computation, Jacobian build, forward-coefficient build and time-transform build, and the outputs |
| `iterations.csv` | for each Gauss-Newton iteration: start and end [s], beta, the data misfit and its target, the RMS misfit, the model norm, line-search steps and the number of J v and J^T v products |
| `summary.json` | the numbers the page quotes, written by `plot.py` |
| `model_l2.npz` | the inverted model; not committed (`.gitignore`), so the model figure needs a run of its own to redraw |

The hardware is described by type (CPU model, core count, memory, GPU); a run records no host name and no paths.
