# Benchmarks

Measured runs of YmerFlow's processing code on public data, with the code that produced every number. Each benchmark downloads its data from a public release, checks it against published checksums, and records what it measured (CPU per core, memory, what each part of the run was doing, and when) with [meerkat-monitor](https://github.com/YmerFlow/meerkat-monitor). The figures and tables on each page are drawn from those records, which are committed next to the code in [`benchmarks/`](https://github.com/YmerFlow/Ymerflow/tree/master/benchmarks).

| benchmark | what it measures |
|---|---|
| [Inverting one line](inversion-line.md) | A 1D laterally constrained inversion of one line of SkyTEM data with simpeg, as the platform's Invert TEM process builds it: where the time goes, how it scales with the number of workers, and the memory it needs |

## Rerunning a benchmark

Every benchmark runs on a laptop or workstation with Python 3.12, on macOS or Linux, or under WSL2 on Windows. The environment and the commands are in the [benchmarks README](https://github.com/YmerFlow/Ymerflow/blob/master/benchmarks/README.md). Your times will differ from the ones published here by as much as your hardware does; the split of the time between the parts of the run should not.
