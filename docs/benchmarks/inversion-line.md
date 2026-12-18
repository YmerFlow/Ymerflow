# Inverting one line

How long a 1D inversion of one line of airborne TEM data takes, and where that time goes, measured with [meerkat-monitor](https://github.com/YmerFlow/meerkat-monitor) on one public SkyTEM line. The inversion is built the way the platform's Invert TEM process builds it, with the same simpeg and libaarhusxyz commits, so the split of the time is what a platform job spends, on different hardware.

This is the baseline of a three-way comparison: simpeg's own forward (this page), then simpeg's inversion with [anemone](https://github.com/hydrogeophysicsgroup/anemone)'s PyTorch forward on the CPU and on a GPU. Each gets a row in the table below as it is run.

## Results

| forward | machine | workers | wall time | iterations | per iteration | in the pool | peak memory | misfit / target |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| simpeg | Apple M4 Max laptop, 16 cores | 12 | 65 s | 5 | 8.7 s | 90% | 2.4 GiB | 0.80 |
| simpeg | Intel Core Ultra 7 155H laptop, 22 threads | 6 | 165 s | 5 | 22.3 s | 88% | 2.5 GiB | 0.80 |

The run inverts all 531 soundings of the line and stops when the data misfit falls below its target, after 5 Gauss-Newton iterations, on both machines. Each machine's headline runs use as many workers as it has performance cores, 12 on the M4 Max and 6 on the Core Ultra 7. The wall time is the median of three runs, which were within 2.5 s of each other on both machines (62.9-65.4 s and 164.5-166.7 s). "In the pool" is the share of the time spent in simpeg's pool of worker processes, which compute the forward responses, the Jacobian and the forward coefficients sounding by sounding. Peak memory is the inversion process and its workers together.

## Where the time goes

Figure 1 follows one run from start to end. Most of the time all 12 workers are busy: the Jacobian builds (59% of the run) and the forward computations (30%) are the two large blocks, and each Jacobian build costs about three times a forward. The single-core parts are short: the setup before the first iteration, the time-transform matrices (2.2 s, built once on one core before the first forward), the optimizer between pool calls, and the outputs at the end, which include one more Jacobian for the depth of investigation (6.5 s of the 7.3 s of outputs).

![Timeline of one run](figures/timeline_m4max.png)

*Figure 1. One run with 12 workers on the M4 Max, against time since the start. From the top: how busy each CPU core of the machine was; cores' worth of CPU used by the inversion and its workers, against the 12 workers; memory of the inversion process and of its workers (the workers' line counts shared pages once per worker, so it reads high); what the run was doing (setup and outputs, the forward-coefficient builds, the time-transform matrices, Jacobian builds and forward computations); and the data misfit against its target at the end of each iteration. Thin vertical lines mark the iterations' ends.*

Figure 2 splits each iteration by the same kinds of work. From the third iteration on, an iteration is one Jacobian build (6.5 s) and one forward (2.0 s). The first two iterations carry extra forwards for their line-search steps, and the first iteration reuses the Jacobian built for the starting beta estimate, which is why it has none of its own.

![Each iteration's time, split by kind of work](figures/iterations_m4max.png)

*Figure 2. Each Gauss-Newton iteration's time on the M4 Max with 12 workers, stacked by kind of work. "+n" above a bar is the number of line-search steps, each of which costs one more forward computation.*

The Core Ultra 7 splits its time the same way: with its 6 workers, the Jacobian builds take 59% of the run and the forward computations 28% (Table 2).

## Scaling with workers

Because almost all of the work is in the pool, the run scales well with the number of workers up to each machine's performance cores (Figure 3, Tables 1 and 2). On the M4 Max, from one worker to 12 the wall time drops from 565 s to 65 s, a speed-up of 8.7. Its four efficiency cores add little: 16 workers take 59 s. On the Core Ultra 7, one worker takes 750 s, a third longer than on the M4 Max, and its 6 performance cores bring that down to 165 s, a speed-up of 4.5. Its second threads and efficiency cores cut that by another third: 22 workers take 109 s, a speed-up of 6.9. Measured memory grows with the number of workers, from 0.7 GiB with one worker to 3.0 GiB with 16 on the M4 Max, and from 0.8 GiB to 7.9 GiB with 22 on the Core Ultra 7. Part of that growth is pages the workers share with the inversion process, which the measurement counts once per worker.

![Wall time and speed-up against the number of workers](figures/scaling.png)

*Figure 3. Median wall time (left) and speed-up over one worker on the same machine (right) against the number of workers in the pool, on both machines. The dashed line is a speed-up equal to the number of workers.*

*Table 1. Every run on the M4 Max. Times in seconds; "pool" is the share of the wall time spent in the worker pool. Cores busy reads somewhat low, since the monitor misses the CPU a pool worker uses after its last sample, and simpeg starts new workers for every pool call.*

| workers | wall time | per iteration | pool | forward | Jacobian | coefficients | time transform | rest | peak memory [GiB] | cores busy |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 565 | 80 | 99% | 190 | 366 | 2.5 | 2.2 | 4.4 | 0.66 | 1.0 |
| 2 | 294 | 41.5 | 98% | 98 | 189 | 1.4 | 2.2 | 4.4 | 0.77 | 2.0 |
| 4 | 156 | 21.5 | 96% | 50.7 | 97.5 | 0.8 | 2.2 | 4.4 | 1.1 | 3.7 |
| 8 | 85.2 | 11.5 | 92% | 26.5 | 51.3 | 0.6 | 2.2 | 4.5 | 1.7 | 6.8 |
| 12 | 62.9 | 8.4 | 90% | 19.0 | 36.9 | 0.6 | 2.1 | 4.3 | 2.3 | 9.4 |
| 12 | 64.8 | 8.7 | 90% | 19.3 | 38.1 | 0.6 | 2.2 | 4.5 | 2.4 | 9.4 |
| 12 | 65.4 | 8.8 | 90% | 19.6 | 38.5 | 0.6 | 2.2 | 4.5 | 2.3 | 9.2 |
| 16 | 58.8 | 7.9 | 89% | 17.5 | 34.1 | 0.6 | 2.2 | 4.5 | 3.0 | 11.8 |

*Table 2. Every run on the Core Ultra 7, with the same columns as Table 1 except cores busy. Under WSL2 the monitor sometimes counts the workers' CPU twice, so its cores-busy readings there are too high and are left out.*

| workers | wall time | per iteration | pool | forward | Jacobian | coefficients | time transform | rest | peak memory [GiB] |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 750 | 106 | 98% | 242 | 482 | 7.5 | 6.0 | 12.3 | 0.84 |
| 2 | 409 | 57.5 | 96% | 126 | 262 | 3.6 | 5.9 | 10.7 | 1.2 |
| 4 | 226 | 31.5 | 93% | 70.8 | 137 | 1.8 | 6.0 | 10.7 | 1.8 |
| 6 | 164.5 | 22.2 | 90% | 46.5 | 100 | 1.6 | 6.0 | 10.5 | 2.5 |
| 6 | 165.0 | 22.3 | 88% | 46.7 | 97.3 | 1.5 | 6.0 | 13.5 | 2.5 |
| 6 | 166.7 | 22.6 | 89% | 49.6 | 97.1 | 1.5 | 6.1 | 12.3 | 2.5 |
| 8 | 147 | 19.0 | 88% | 43.4 | 84.0 | 1.4 | 6.1 | 12.0 | 3.1 |
| 12 | 129 | 16.6 | 86% | 37.9 | 71.8 | 1.5 | 6.1 | 11.9 | 4.6 |
| 16 | 116 | 16.2 | 86% | 33.6 | 64.0 | 1.6 | 6.0 | 10.8 | 5.9 |
| 22 | 109 | 13.4 | 85% | 29.6 | 60.3 | 1.9 | 6.0 | 10.7 | 7.9 |

The single-core parts (time transform and rest) do not shrink with more workers, so they set the floor. On the M4 Max they take about 7 s, already about a tenth of the run with 12 workers. On the Core Ultra 7 they take about 18 s, 2.7 times as long as on the M4 Max, while its pool work takes only 1.3 times as long, so with 22 workers they are a sixth of the run. We have not looked into why the single-core gap is the wider one.

## The model

The benchmark is only useful if the inversion it times gives a sensible answer, so Figure 4 sets the model beside the published model of the same soundings, a spatially constrained inversion of the whole survey made with Aarhus Workbench. The run fits the data to 0.80 of its target misfit (RMS misfit 0.89). Above both models' depths of investigation (DOI), the two agree closely: the median ratio of our resistivity to the published one is 1.05, and half of the model cells are within a factor of 1.14. Below the DOI the data no longer decide the model, and the two inversions fill that part differently: ours stays near its 100 ohm.m starting model, while the published model turns conductive. The median upper DOI is 127 m for this run and 149 m for the published model. The Core Ultra 7's runs reach the same model: no resistivity differs from the M4 Max's by more than 4 parts in a billion.

![The inverted model beside the published model](figures/model_m4max.png)

*Figure 4. Resistivity along the line from this benchmark (top) and the published model (bottom), on one color scale. The solid and dashed lines are each model's upper and lower depth of investigation.*

## Setup

### Data

The line is LPNNRD line 300901, from a 2018 SkyTEM 304 survey in eastern Nebraska that is public on the [Nebraska GeoCloud](https://geocloud.live), as processed for the published inversion: 531 soundings with 28 low-moment and 37 high-moment gates, and an uncertainty and an in-use flag for every gate. The files come from the [ymerflow-demo-data](https://github.com/YmerFlow/ymerflow-demo-data) release `line-v0.1.0`:

| file | sha256 |
|---|---|
| `inversion_input_data_line_300901.xyz` | `ee4fc3daf4d6df0dcabce830434d81489f38a90d3aacbe8146e2d86bed5e6106` |
| `inversion_input_data_line_300901.alc` | `dcb19f475363beba5f0554cc7392a1198e0e2e0fd06c2865783a621db1fc2ad8` |
| `system_skytem304_for_delivered_data.gex` | `9521452e93432665d99c09e0ed041592441df1bffde8e9ae01f8bd3e02fb0d3a` |
| `inversion_resistivity_model_line_300901.xyz` (the published model, for Figure 4) | `b93bc5b9fe4995150aecd6abf6a09e90ca88b4d833f2795f4640bef78e795dce` |

### Preparation

The harness applies the three steps the platform runs before an inversion of this file (the demo data's Tutorial 2), none of which changes a data value: the import's scale factor (1e-12, from pV/(A m⁴) to V/(A m⁴)) and projection (EPSG 32614); *Apply gex*, which switches off the first 7 gates of each moment, as the GEX's `RemoveInitialGates` declares; and *Assume horizontal transmitter*, which sets pitch and roll to zero, since the data are tilt-corrected already.

### Inversion

The system is simpeg's Measured TEM system, with every parameter at simpeg's default except these:

| parameter | value | why |
|---|---|---|
| `startmodel__n_layer` | 40 | the published model's 39 layers and the halfspace it leaves out |
| `startmodel__thicknesses_type` | logspaced | as the published model |
| `startmodel__thicknesses_minimum_dz` | 1 m | the published model's first layer |
| `startmodel__top_depth_last_layer` | 350 m | as the published model |
| `uncertainties__std_data_override` | false (the default) | the file's own uncertainties |
| `simulation__n_cpu` | 1 to 16 | the workers in the pool, Table 1 |

The defaults that matter most for the time: the LU solver, the stock (not the fast) forward-coefficient build, a beta estimate from the largest eigenvalue, a fixed beta schedule (halved every iteration), a stop at the target misfit (chi factor 1), at most 50 Gauss-Newton iterations and 20 conjugate-gradient iterations each, the GEX's receiver low-pass filters, and the DOI at the end. Every run's `meta.json` lists all 63 parameters with their values and whether the benchmark set them.

### Code

| | version |
|---|---|
| simpeg | [`c56da9e`](https://github.com/YmerFlow/simpeg/commit/c56da9e961b7f1d6559a50cf4833970e7edf50c5), the commit the platform's inversion is built from |
| libaarhusxyz | [`69057ba`](https://github.com/YmerFlow/libaarhusxyz/commit/69057baeecc68e023c9831a6e4f21c45aec51cf2), likewise |
| meerkat-monitor | 0.4.1 |
| Python | 3.12.12 on the M4 Max, 3.12.3 on the Core Ultra 7 |
| numpy, scipy, pandas | 2.5.5 (with Accelerate BLAS on the M4 Max, OpenBLAS on the Core Ultra 7), 1.18.1, 3.1.2 |

The pool forks its workers on both machines, as Python's default does on Linux before Python 3.14. simpeg's `invert()` profiles itself with `cProfile` throughout, on the platform and here.

### Hardware

| machine | CPU | memory | operating system |
|---|---|---|---|
| Apple M4 Max laptop | 16 cores: 12 performance, 4 efficiency | 64 GB | macOS, on mains power, power saving off, other programs closed |
| Intel Core Ultra 7 155H laptop | 16 cores, 22 threads: 6 performance cores with two threads each, 10 efficiency cores | 46 GiB visible to WSL2 | Windows 11 with Ubuntu 24.04 under WSL2, on mains power, "Best performance" power mode, otherwise idle |

The runs on this page were made on 18 December 2026, on each machine one after another with a minute's pause between them.

## What differs from a platform job

The software is the platform's; the hardware and operating system are not. A platform node has its own CPU and memory speed, runs Linux, and may share its cores with other jobs. The Core Ultra 7 runs Linux too, but in a virtual machine on a laptop. The numerical libraries are those this environment resolved, which may be newer than the platform image's. The data are read from local files rather than from the platform's storage, and the outputs are not written back to it, so the platform's own reading and writing are not included. What should carry over is the split of the time between the pool and the single-core parts, and how it scales with workers.

## Rerunning it

The harness is [`benchmarks/inversion_line`](https://github.com/YmerFlow/Ymerflow/tree/master/benchmarks/inversion_line): `run.py` makes one run, `run_all.sh` the whole set for a machine, and `plot.py` the figures and Table 1. The [benchmarks README](https://github.com/YmerFlow/Ymerflow/blob/master/benchmarks/README.md) has the environment and the commands; it runs on macOS, Linux, or WSL2 on Windows. The records behind every figure and number on this page are in [`results/`](https://github.com/YmerFlow/Ymerflow/tree/master/benchmarks/inversion_line/results), one folder per run.
