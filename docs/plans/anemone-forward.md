# anemone's forward inside invert_tem

**State:** questions 1-7 decided 2026-12-26; to be committed before implementation starts
**Labels:** inversion, simulation, gpu, benchmark
**Tracking:** YmerFlow/ymerflow-business#198 (its steps 1-3), YmerFlow/ymerflow-business#204 (the benchmark entry), YmerFlow/ymerflow-business#187 (altitude inversion, which the height derivative here serves)

## Motivation

invert_tem spends most of its time in simpeg's 1D forward and its Jacobian. On the public benchmark line (531 soundings, 40 layers, 5 Gauss-Newton iterations) about 59% of the run is Jacobian builds and 28% forward computations, on an M4 Max laptop (65 s with 12 workers) and on an Intel Core Ultra 7 155H laptop under WSL2 (165 s with 6 workers) (`docs/benchmarks/inversion-line.md`).

anemone is a 1D TEM forward written in PyTorch. One call evaluates a batch of models, on a CPU or a GPU, and it has an analytic Jacobian. This plan puts it behind simpeg's simulation interface, so invert_tem's stitched inversion, and the inversion benchmark, can run with it unchanged on either kind of hardware. It covers four things: the simulation class and how invert_tem picks it, the forward's derivative with respect to flight height (the part of altitude inversion that belongs to the forward), a gate-by-gate comparison of anemone with simpeg and Workbench on the benchmark line, and an `anemone` entry in the benchmark. The float32-against-float64 question has its own plan (`docs/plans/float32-precision.md`, on its own branch for now); this one leaves room for it with a precision and a device option.

## What exists

### What invert_tem asks of its simulation

Read in the YmerFlow/simpeg fork at c56da9e, the commit production and the benchmark build the inversion from (the head of `integration-20261120`; `ymerflow-master` is 21 commits behind it and has the same stitched simulation).

- `XYZSystem.make_simulation(survey, thicknesses)` (`static_instrument/base.py`) is the one place the system builds the forward. It returns `Simulation1DLayeredStitched`, or its `FastCoeff` subclass when `simulation__fast_coefficients` is set (one coefficient build at the lowest height, rescaled per sounding by `exp(-2 lambda (h - h0))`), with `sigmaMap=ExpMap`: the model is the natural log of conductivity, sounding-major (`n_sounding x n_layer`). The benchmark already swaps the simulation here, through its `FORWARDS` table.
- The survey has, for each sounding, one source per channel (low moment, then high moment), each with one receiver at that channel's gate times. The data vector is sounding-major in that order. Every gate of the GEX is in the survey, in use or not; gates not in use get an infinite uncertainty, so a weight of 0.
- `MeasuredTEMXYZSystem.make_system` (`dual.py`) puts the source at the sounding's x, y and altitude, and the receiver at the GEX's `RxCoilPosition` from it, `|z|` added to the height. With an offset receiver the source is a point magnetic dipole of unit moment at the loop center (a `CircularLoop` only for central-loop systems). The data are `-dB/dt`, scaled to V/(A m⁴), times the gate factor and a cos² tilt correction. Tilt is a correction to the data; the forward is always for a level system.
- simpeg applies both receiver filters the GEX declares (coil and board, `receiver_filters`), reading an order between 0 and 1 as a Gaussian-RLC filter (`gex_low_pass_response` in `time_domain/receivers.py`). It samples each gate at its center and has no front gate yet (YmerFlow/simpeg#47 and #49 are the plans for those).
- What the inversion calls on the simulation:
  - `dpred` / `fields`, which call `forward(m)`: every misfit evaluation and line-search step.
  - `Jvec` and `Jtvec`: the conjugate-gradient products and the beta estimate. Both go through `getJ_sigma`, a block-diagonal sparse matrix of d(data)/d(sigma) built from `getJ(m)`, then multiply by the ExpMap's derivative, which is diag(sigma). `getJ` runs once per model and is cached in `_J` until the model changes.
  - `getJtJdiag`, only with IRLS (`UpdatePreconditioner`).
  - The DOI (`doi_utils.stitched_cumulative_sensitivity`) reads `getJ(m)[i]["ds"]`, one `(n_data, n_layer)` array of d(data)/d(sigma) per sounding, plus `sigma`, `n_sounding`, `n_layer` and `survey.vnD_by_sounding`. Rows of data not in use are dropped before it checks for non-finite values.
  - Nothing calls `getJ_height` yet: invert_tem does not invert for height. The stitched class has the hooks for it: `hMap`, `h_vector` (the survey's heights, or the model's when `hMap` is set), and `getJ_height`, which reads `getJ(m)[i]["dh"]`, one `(n_data,)` array of d(data)/d(height) per sounding, and is folded into `Jvec`, `Jtvec` and `getJtJdiag`. Altitude inversion is planned in YmerFlow/ymerflow-business#187. With `hMap` set, simpeg's workers do not take the precomputed Hankel coefficients (`is_invert_h` in `run_simulation_time_domain`), so every sounding rebuilds them at every call and the `FastCoeff` build no longer helps.

  So a simulation that provides `forward(m)` and `getJ(m)`, with `getJ` in the stitched class's list-of-dicts form, gets everything else (`getJ_sigma`, `Jvec`, `Jtvec`, `getJtJdiag`, the caching) from the existing stitched class.
- Each forward and Jacobian opens a `multiprocessing.Pool(n_cpu)` and maps the soundings over it.

### anemone

Read at hydrogeophysicsgroup/anemone `main` 60ad16a (27 November 2026), one fix past the PyPI release `anemone-core` 0.1.1. MIT licensed. Nothing has been run yet: no environment here has torch.

- **1D only.** A layered earth under a horizontal loop or a vertical magnetic dipole, with induced-polarization variants of the layer conductivity. There is no 2D or 3D forward; its SCI is 1D models tied to their neighbors.
- **One setup, then cheap calls.** `Forward(source, receiver, times, waveform, filterfunc, t_end=...)` builds at setup one operator `H2t` (gates x kernel points), which holds the Hankel and Fourier transforms, the waveform, the receiver filter, the gating and the loop geometry. A call then evaluates the reflection coefficient (`rte`) at the kernel points for every model in the batch and contracts it with `H2t`. Adding two forwards (`lm + hm`) makes a dual-moment forward with one combined operator. Batches are `(n_layer, n_model)` resistivities with one set of thicknesses.
- **Flight height is in the operator.** The source and receiver heights enter at setup as `exp(-lambda * (h_tx + h_rx))` on each kernel point (`sfield_dz` in `Forward.setup`), so a forward is built for one flight height. Its multi-receiver and multi-height tests are skipped ("multi-rx needs retooling"). The setup also drops kernel points below a tolerance (1e-6), and the kept set depends on the height.
- **The Jacobian is analytic.** `Forward.jacobian()` runs one recursion over the layers (`drte_dsigma`, ported from AarhusInv's `TEM1DRESP`), contracts it with `H2t` and divides by `-rho²` to return d(data)/d(rho). Both `forward()` and `jacobian()` run under `torch.no_grad()`.
- **Devices.** A forward runs on the device of its `times` tensor; `set_device` moves it. The Jacobian is returned on the CPU.
- **Precision.** float64 throughout by default; the details of what stays 64-bit are in the float32 plan.
- **Primary field.** Computed once with biotsavartlaw, filtered, and added to every response.
- **Normalization.** The response is for 1 A in a single-turn loop.
- **What its tests compare.** Analytic halfspaces, and AarhusInv for a 40 x 40 m ground loop (step-off and piecewise waveforms).

`Forward.from_gex` builds a dual-moment forward from a GEX, but read against the benchmark's GEX it would not model this system as recorded:

| | `Forward.from_gex` | the benchmark's GEX (SkyTEM 304) |
|---|---|---|
| gates | drops each channel's first gate (`gate_times(...)[1:]`) and uses gate centers only | 28 low-moment and 37 high-moment gates, one data column each, with open and close times; the first two low-moment gates open before time zero after the `GateTimeShift` |
| receiver position | the absolute value of each coordinate: (13.25, 0, 2) | (-13.25, 0, 2 m above the loop). The loop is not symmetric in x: its edge is 0.7 m from the receiver on the -x side, 1.9 m on the +x side |
| transmitter height | `TxCoilPosition` | no `TxCoilPosition`; the height is the sounding's altitude |
| receiver filters | one Butterworth, from Channel1's board filter, for both moments; integer orders 1-4 only | a coil filter of order 0.99 at 210 kHz (a Gaussian-RLC filter as simpeg reads it) and a first-order board filter at 300 kHz on each channel |
| primary field | added in full | `PrimaryFieldDampingFactor` 1e-6 (low moment) and 0.01 (high moment) |
| front gate | none | `FrontGateTime` -0.5 µs and 70 µs, `FrontGateDelay` 2.5 µs |

The loop's polygon area is 341.5 m² (the GEX says 342).

### Where anemone, simpeg and Workbench differ

The open simpeg front-gate plan (YmerFlow/simpeg#47) measured simpeg against Workbench's forward of the published model on this line. With the receiver filter order fixed, what remains is: gate centers against Workbench's window averages (most of a 1-1.5% low bias, all of it late), the point dipole against the segmented loop (2.6% less at 8.5 µs), the front gate (1.6% on the first kept high-moment gate, no kept low-moment gate), and the altitude: Workbench forwarded at its inverted altitude, `invalt` in the published model, which also has `invtilt` and `invshift`.

anemone has the polygon loop and gate windows that simpeg lacks, and no front gate. So it should sit closer to Workbench than simpeg does at c56da9e, apart from the front gate. That is what the comparison checks.

The ymerflow-demo-data release `line-v0.1.0` has Workbench's forward response of the published model (`inversion_forward_response_line_300901.xyz` and `.alc`, sha256 `59d0e7c1...` and `156e4429...` in its `manifest.json`), beside the files the benchmark already uses.

### anemone's own inversion

`anemone/inversion/` has a single-sounding `Inversion`, an `LCI` along a line and an `SCI` on a Delaunay triangulation, with `Resistivity`, `ColeCole` and `MPA` models. Against invert_tem at c56da9e:

What it has that invert_tem does not:

- Induced polarization: Cole-Cole and maximum-phase-angle earth models in the forward, with an analytic Jacobian for Cole-Cole.
- Few-layer models with free thicknesses, and bounds on every parameter.
- An AarhusInv-style Gauss-Newton: Marquardt damping per parameter type, a cap on the step (a factor of 3 per iteration in resistivity at the start, adapted as it goes), constraints written as factors between neighbors (1.5 vertically, 1.8 laterally by default), and no regularization weight to estimate or cool.

What invert_tem already has too: distance-weighted lateral constraints (simpeg#38 is in c56da9e), and a Christiansen-Auken DOI (anemone uses one threshold, 0.8; invert_tem two, 1.2 and 0.6).

What it lacks for airborne data:

- One forward for every sounding: `LCI` and `SCI` evaluate all soundings with `inv_list[0].forward`, so the whole line has one flight height, and nothing inverts for height.
- Every sounding must have the same gates (the data are reshaped to soundings x gates). There are no in-use flags; an unused gate needs a huge error instead.
- No airborne GEX and XYZ path (the `from_gex` points above), and no outputs in YmerFlow's form (an XYZ model with DOI and misfit columns).
- No sparse (IRLS) model, target-misfit stop, warm start or clustering. It stops on a small misfit change or an iteration cap (10 by default for `LCI`).
- Parts of `LCI` run in float32 (the model vector and the data weights).
- It solves the whole damped system directly (`spsolve`) at every damping attempt. Fine for a line; untested at SCI blocks of 20,000 soundings x 40 layers.

## Questions

### 1. Where the simulation class lives

| | option | trade-off |
|---|---|---|
| a | the YmerFlow/simpeg fork: a new simulation module, with torch and anemone as an optional extra (`simpeg[anemone]`), imported only when chosen | one repository for the stitched simulation and the switch that picks it; the benchmark gets it by moving its simpeg pin; the fork moves further from upstream simpeg, and its tests need torch (skipped where it is missing) |
| b | a small separate package, which the fork finds by entry point | keeps torch code out of simpeg; its own release cadence; one more repository to maintain, pin in every environment and review, and two pull requests for one feature |
| c | aem-processes, beside invert_tem | no simpeg change; but the benchmark runs simpeg's system without aem-processes, so it would have to import platform glue to get the forward |

Also considered: a directive, like simpeg's other inversion switches. A directive acts on an inversion that is already built, the forward belongs to the simulation, and a forward-only run has no directives. So the switch is a simulation parameter (question 2), the way `simulation__fast_coefficients` already swaps the simulation class.

Decided 2026-12-26: a. The class is about 150 lines on top of the existing stitched simulation. A later forward with a license that cannot go into simpeg (GA-AEM's is GPL, per `docs/plans/em_solvers/em_solver_evaluation.md`) would be a separate package plugged in through the same switch (question 2).

The simpeg branch would start at c56da9e, so the benchmark's simpeg and anemone runs differ only by this change, and its pull request would go to `ymerflow-master` like the other open simpeg pull requests it stacks on.

### 2. How invert_tem picks it

| | option | trade-off |
|---|---|---|
| a | system parameters: `simulation__forward` (`simpeg` or `anemone`), `simulation__device` (`cpu`, `cuda`, `mps`), `simulation__dtype` (`float64`, `float32`, `mixed`) and `simulation__batch_size`; `simulation__n_cpu` sets torch's threads | they appear on the invert_tem form and in the benchmark's `meta.json` like every other parameter; three of them matter only for anemone, and the platform has no GPU yet |
| b | only `simulation__forward` on the form; device, precision and batch size from environment variables | a shorter form; but a run's settings are no longer all in its parameters, so a result cannot be reproduced from its record |
| c | a second system, "Measured TEM (anemone)", as its own entry point | the choice is visible as a system; every parameter and fix of the Measured TEM system has to be kept in two places |
| d | (a), with the defaults of the four parameters set by the environment: its build recipe sets them, its form shows them, and a run can override them | an environment built for anemone runs anemone with nobody choosing, and each run still records what it used; a little code to read the defaults, and the build has to set them before the form's schema is extracted |

Decided 2026-12-26: d.

How the environment sets them: four environment variables, read once when simpeg's system module is imported, give the parameters' defaults: `YMERFLOW_SIMULATION_FORWARD`, `YMERFLOW_SIMULATION_DEVICE`, `YMERFLOW_SIMULATION_DTYPE` and `YMERFLOW_SIMULATION_BATCH_SIZE`. Unset, the defaults are `simpeg`, `cpu`, `float64` and the measured chunk size, so every existing environment behaves as it does now. An environment built for anemone sets them with `ENV` lines in its Dockerfile instructions. The platform extracts each process type's schema inside the image when it is built (`docs/architecture/environment.md`), so that environment's invert_tem form shows those defaults, provided the `ENV` lines come before the extraction step; the implementation checks that order. A job submitted without these parameters takes the environment's defaults, so the simulation also prints the forward, device, precision, chunk size and the torch and anemone versions in the run's log when it is built. An unknown value, or `anemone` where torch or anemone is not installed, stops the run with a message that names what is missing. `simulation__fast_coefficients` belongs to simpeg's own forward and has no effect with anemone, whose backend does the same rescale itself (question 3).

The precision settings: `float32` means a float64 setup with float32 calls, as decided for the precision test. `mixed` keeps the reflection coefficient and its derivative (`rte`, `drte_dsigma`) in float64 and runs the contraction with the operator (the Hankel sum, the frequency-to-time transform, the waveform and the gating) in float32. It is there because of the precision test's first result on simpeg's forward (`docs/plans/float32-precision.md`, "First result"): almost all of float32's error comes from the reflection coefficient. With only the transforms in float32 the published line passes the 0.1-uncertainty bar at every in-use datum (max 0.09), and a 2000 ohm.m halfspace comes to 0.43 (9% of data over the bar) against 2.8 with everything in float32. Whether `mixed` is worth having on a GPU is open: in anemone most of a call's arithmetic is the reflection coefficient (a recursion over 40 layers, with square roots and exponentials, at every kernel point of every model) against about 65 multiply-adds per kernel point for the contraction. On a card that runs float64 at 1/64 of its float32 rate, the split may give back most of float32's speed. The precision plan measures that. In every setting, the Jacobian and the response go back to simpeg as float64, so simpeg's solver stays float64.

### 3. Flight height

Each sounding has its own altitude (24 to 82 m on this line), and anemone builds its operator for one height.

| | option | trade-off |
|---|---|---|
| a | one setup per sounding | exact; costs a dual-moment setup (three operator builds) per sounding, 531 on this line, every run |
| b | one setup per height rounded to 1 m (about 60 here) | fewer setups; a rough image-source estimate puts the early gates' change with height at several percent per meter at these altitudes, so half a meter of rounding errs by about the data's own 3% at the first gates; to stay under a tenth of the noise the bins would have to be a few centimeters, which is close to (a) |
| c | one setup at the line's lowest altitude, then each sounding's kernel scaled by `exp(-2 lambda (h - h0))` before the contraction | one setup per run; exact apart from the kernel points the setup dropped, which matter less at greater heights; simpeg's `FastCoeff` uses the same factorization; the wrapper has to make anemone's last step itself (`rte` and `drte_dsigma` with the operator), so it reads anemone internals, held steady by the commit pin and a test |
| d | (c), with the height factor added to anemone itself and offered to its maintainers | the wrapper calls a public argument; depends on their review and release |

Decided 2026-12-26: c, with the derivative with respect to height built now, and (d) offered upstream once that is cleared.

Every sounding is computed at its own exact height: the factor is per sounding and nothing is rounded. It is the factorization simpeg's `FastCoeff` build uses for simpeg's own forward. With anemone that build is not used, and the backend applies the factor itself.

The same factor gives the derivative with respect to height: the derivative of `exp(-2 lambda (h - h0))` in `h` is `-2 lambda` times itself, so d(data)/d(height) is one more contraction of the same kernel. The backend returns it and the simulation class puts it in the stitched class's `"dh"` slot, so `hMap` works with this forward. That is the forward's half of altitude inversion. The inversion's half (the height in the model vector, its prior and lateral constraints, the delayed start, the settings on the form) is planned in YmerFlow/ymerflow-business#187 for both forwards and is not built here. With anemone a moving height costs nothing extra per iteration; with simpeg's forward, `hMap` makes every worker rebuild its coefficients at every call.

When heights can move, one can come to lie below the reference `h0`, where the factor grows and the kernel points dropped at setup start to matter. So the backend takes the reference height as an argument: the lowest altitude when heights are fixed, lower by a margin when `hMap` is set. If a call asks for a height below the reference, the backend sets up again at a lower one and logs it.

The first implementation step measures what decides it: the time of one setup, and (c) against a fresh setup at the sounding's own height for the line's highest and middle altitudes. If (c) differs by more than 1e-4 of the response at any gate, the fallback is (a) with setups cached by exact height.

### 4. The Jacobian

| | option | trade-off |
|---|---|---|
| a | anemone's analytic derivative (`drte_dsigma` contracted with the operator), giving d(data)/d(sigma) directly, which simpeg's ExpMap turns into d(data)/d(ln sigma) = sigma x d(data)/d(sigma) | one batched recursion over the layers; exact; the same code path anemone's own inversion uses |
| b | torch autograd through `rte` | no derivative code of our own; anemone runs under `no_grad`, so it means re-running its forward outside it; memory grows with layers x soundings x kernel points, and it is slower than (a) |
| c | finite differences of the forward (what anemone's `BaseInversion` does by default) | simple; 41 forwards per Jacobian and an approximation the inversion steers by |

Decided 2026-12-26: a. With 3(c) the wrapper gets d(data)/d(sigma) before anemone's division by `-rho²`, so the equivalent form d(data)/d(ln sigma) = -rho x d(data)/d(rho) is never needed; the tests check the result against finite differences either way. The derivative with respect to height (question 3) comes out of the same contraction.

### 5. What the wrapper matches where the three forwards differ

| | option | trade-off |
|---|---|---|
| a | Workbench: the polygon loop, gate windows, both receiver filters, and the primary field as the comparison finds Workbench treats it | anemone becomes the forward closest to the one the published model was fit with; the benchmark's anemone row then differs from the simpeg row in physics as well as speed, by the few percent simpeg#47 found and the comparison measures |
| b | simpeg at c56da9e: a point dipole (anemone's `VMDForward`) and gate centers | the benchmark compares speed on identical physics; anemone's advantages over simpeg's forward are thrown away |

Decided 2026-12-26: a. The comparison reports both forwards against Workbench, so the benchmark row's misfit can be read against it. Where a feature cannot be matched yet (the front gate), the comparison names the size of the gap.

### 6. anemone's own inversion as a process type

anemone's inversion is built for ground systems: one flight height for a whole line and no in-use flags are the two things airborne data cannot do without. What would draw us to it is induced polarization and few-layer models.

| | option | trade-off |
|---|---|---|
| a | forward only now; anemone's inversion in its own ticket in ymerflow-business, weighed together with GA-AEM's GALEI inversion (YmerFlow/ymerflow-business#76) as a second inversion engine beside simpeg's | this plan keeps its size; IP waits |
| b | also an anemone LCI process type now | IP and few-layer models sooner; needs per-sounding heights and in-use handling added to its LCI, plus all the XYZ and output plumbing invert_tem already has |

Decided 2026-12-26: a. The ticket for anemone's inversion is opened in ymerflow-business once this plan is committed, so it can link here.

### 7. Where the comparison goes

| | option | trade-off |
|---|---|---|
| a | a public page `docs/benchmarks/forward-comparison.md` with the figures, its records in `benchmarks/inversion_line/results/`, linked from the #198 note | public like the benchmark, and it also answers YmerFlow/Ymerflow#94 (simpeg's off-time gap against Workbench) with a third forward; one more page to keep |
| b | the #198 note only | private and quick |

Decided 2026-12-26: a, which is what the precision plan proposes for its own results.

The anemone commit is the precision plan's question 8 (60ad16a pinned through a git URL, proposed); this plan uses the same pin.

## Design

### Shaped for a second external forward

The simulation class knows simpeg (the survey's data order, the model mapping, the `getJ` format, caching, padding gates it cannot compute). A backend knows the forward. A backend is any object with these methods:

- `response(sigma, thicknesses, heights)`: `sigma` `(n_sounding, n_layer)` [S/m], `thicknesses` `(n_layer - 1,)` [m], `heights` `(n_sounding,)` [m], the transmitter's height above the ground; returns `(n_sounding, n_gate)` dB/dt [V/(A m⁴)] in simpeg's sign, float64.
- `dresponse_dsigma(sigma, thicknesses, heights)`: returns `(n_sounding, n_gate, n_layer)` [V/(A m⁴) per S/m], float64.
- `dresponse_dheight(sigma, thicknesses, heights)`: returns `(n_sounding, n_gate)` [V/(A m⁴) per m], float64. A backend may leave it out; it is then refused when `hMap` is set.

The system (loop, receiver, waveforms, gates, filters) is given to the backend when it is built. The heights come with every call, so a height the inversion changes needs no new backend. A GA-AEM backend would compute the same things per sounding from an `.stm` description; nothing of it is built here.

### Files

| file | contents |
|---|---|
| simpeg `simpeg/electromagnetics/time_domain/simulation_1d_stitched_external.py` | `Simulation1DLayeredStitchedExternal`, the simulation class |
| simpeg `simpeg/electromagnetics/time_domain/anemone_backend.py` | `AnemoneBackend`, and `GaussianRLCFilter`, the coil filter in anemone's filter interface |
| simpeg `static_instrument/base.py`, `dual.py` | the four `simulation__*` parameters, their defaults read from the environment; `make_simulation` dispatches; `MeasuredTEMXYZSystem.make_anemone_simulation` builds the backend from the GEX |
| simpeg `tests/em/tdem/test_simulation_1d_stitched_external.py` | the tests below, skipped without torch and anemone |
| simpeg packaging | the `anemone` extra: torch and anemone at the pinned commit |
| Ymerflow `benchmarks/inversion_line/run.py` | the `anemone` entry in `FORWARDS`, `--device` and `--dtype`, torch and anemone in the records |
| Ymerflow `benchmarks/inversion_line/compare_forwards.py` | the comparison |
| Ymerflow `benchmarks/requirements-anemone.txt` | shared with the precision plan |
| Ymerflow `docs/benchmarks/forward-comparison.md` | the comparison's page |

### The simulation class

`Simulation1DLayeredStitchedExternal(Simulation1DLayeredStitched)` takes a backend and overrides two methods:

- `forward(m)`: sets the model, calls `backend.response(self.sigma_matrix, self.thicknesses, self.h_vector)` and returns it flattened sounding-major.
- `getJ(m)`: when `_J` is empty, calls `backend.dresponse_dsigma(...)` and stores it as `[{"ds": J[i]} for each sounding]`, the stitched class's own format. With `hMap` set it also calls `backend.dresponse_dheight(...)` and adds `"dh"`, one `(n_data,)` array per sounding, which is what `getJ_height` reads.

Everything else is inherited, so `getJ_sigma`, `getJ_height`, `Jvec`, `Jtvec`, `getJtJdiag`, the DOI and the cache reset on a model change work as they do now. The heights are the stitched class's own `h_vector`: the survey's altitudes when `hMap` is not set, the model's heights when it is. No `multiprocessing.Pool` is opened.

### The anemone backend

- **System from the GEX**, built by `make_anemone_simulation` from what the Measured TEM system already reads: the loop from `TxLoopPoint` (closed polygon, z = altitude), the receiver at `RxCoilPosition` with its sign kept and `|z|` above the loop, per channel the gate centers, open and close times after `GateTimeShift` and `MeaTimeDelay` (libaarhusxyz `gate_times`, the same table simpeg reads) and the times filter, the moment's waveform, and both receiver filters. The coil filter (order 0.99) becomes a `GaussianRLCFilter`: the frequency response simpeg's `gex_low_pass_response` uses, with the poles `2 pi f_c (-z ± i sqrt(1 - z²))` so anemone's step response for the primary field works too. The board filter is anemone's `ButterworthFilter`. The two moments become one forward with anemone's `+`.
- **Units and sign.** anemone's response is for 1 A in one turn, so it is divided by the polygon's area to give the data's per-unit-moment units. The sign is fixed once from the comparison and checked by a test.
- **Gates it cannot compute.** Gates whose window opens before time zero (the first two low-moment gates here) are not given to anemone and come back as 0. `make_anemone_simulation` stops with an error if any of them is in use, so no inverted datum is ever a placeholder.
- **Height** as question 3 decides: one setup at the reference height `h0`, then per call `rte(sigma, thicknesses, omega, lambda)` for a chunk of soundings, times `exp(-2 lambda (h - h0))` per sounding, contracted with `H2t`, plus the primary field. The derivative in conductivity is the same with `drte_dsigma`. The derivative in height is the response's contraction with the kernel also multiplied by `-2 lambda`, and without the primary field, which does not depend on height.
- **Chunks.** Soundings go to anemone `simulation__batch_size` at a time. The derivative's working arrays are `(n_layer + 1) x batch x kernel points` complex, so memory, more than speed, sets the size; the first step measures the kernel size and sets the default.
- **Device and precision.** The setup always runs in float64 on the CPU, then moves to the device. For float32 the operator, the kernel points and the primary field are cast to complex64 and float32, and the calls run with torch's default dtype set to float32 and restored after. A check walks the backend's tensors and refuses to run if a 64-bit one is left. `mps` with float64 is refused (Metal has no float64). For `mixed` the operator is cast the same way, the reflection coefficient and its derivative are computed in float64 from float64 conductivities and kernel points, and cast to complex64 just before the contraction. Results come back to the CPU as float64 numpy.
- **Threads.** On the CPU, `torch.set_num_threads(simulation__n_cpu)`.

### The system hook

`make_simulation` in `base.py` keeps its simpeg branch as it is and, for `simulation__forward == "anemone"`, calls `self.make_anemone_simulation(survey, thicknesses)`, which the Measured TEM system provides because it needs the GEX. The anemone import happens inside that method, with a clear error if torch or anemone is missing. The four parameters' class defaults come from one small function that reads the environment variables of question 2.

### Tests

On synthetic data, in the simpeg fork, skipped where torch or anemone is not installed:

1. **Data order and padding.** Three soundings at different heights and models: the simulation's output equals three single-sounding backend calls, low moment before high moment; gates opening before time zero are 0; an in-use one raises.
2. **Height.** The scaled operator against a fresh anemone setup at the sounding's own height, at the lowest, a middle and the highest altitude, within 1e-4 relative at every gate (the bar question 3 sets). `dresponse_dheight` against central finite differences of the response in height. A call below the reference height sets up again and gives the same answer as a fresh setup.
3. **Jacobian.** `getJ` against central finite differences of `forward` in each layer's conductivity; simpeg's own derivative test (second-order Taylor convergence) through the ExpMap; the adjoint test `w · J v = v · Jᵀ w`. The derivative and adjoint tests again with `hMap` set, on a model of conductivities and heights split by a wires map.
4. **A known answer.** A circular loop with the receiver at its center over a halfspace and a three-layer model, anemone through the class against simpeg's own stitched forward of the same system (`CircularLoop` source, gate centers), within 2% from 10 µs.
5. **Precision.** `float32` and `mixed` calls return float64 arrays within 1e-3 of float64, `mixed` no further from float64 than `float32` on a resistive halfspace, and the 64-bit check fires on a deliberately half-cast backend. The real precision bar is the precision plan's.
6. **GPU.** The same results on `cuda` and `mps` (float32 only on `mps`), skipped without the device.
7. **Defaults from the environment.** The function that reads the variables: unset gives `simpeg`, `cpu`, `float64`; set values become the class defaults and appear in the system's schema; a parameter given explicitly wins; an unknown value, or `anemone` without torch, raises the named error.

### The comparison (#198 step 1)

`compare_forwards.py` fetches the line, its GEX, the published model and Workbench's forward response from the same release (`fetch` from `run.py`, with the two forward-response files added). It forwards the published model at `invalt`, the altitude Workbench used, with simpeg (c56da9e, as production builds it) and with anemone through the new class, and reads Workbench's response. It writes, per gate and moment, the ratio of each forward to Workbench over the 531 soundings (median and spread), with the in-use gates marked.

Then one change at a time on the anemone side, to put a size on each difference: gate centers instead of windows, the receiver on the +x side (as `from_gex` puts it), the coil filter left out or read as first order, the primary field off and on, and the measured altitude instead of `invalt`. The page says what is left at each kept gate and why, including the front gate neither forward has, and what `invtilt` and `invshift` are on this line.

### The benchmark entry (#198 step 2, #204)

- `FORWARDS["anemone"]` sets `simulation__forward = "anemone"` and calls the system's own `make_simulation`; `--device` and `--dtype` set the other two parameters. `--n-cpu` becomes torch's threads. The benchmark always sets all four parameters itself, so an environment variable cannot change a benchmark run unseen.
- `watch_simulation` already spans `forward` and `getJ` (a build when `_J` is empty), which the new class keeps. The anemone setup gets a span too, drawn with the coefficient builds, which are simpeg's equivalent.
- `meta.json` adds torch's version and build, anemone's commit, the device and the precision.
- This plan's pull request includes a quick run (every tenth sounding, two iterations) on each forward to check the hooks. The full runs, in both precisions on each machine, are the benchmark session's, under the precision plan.

## Environment

One new virtual environment per machine, set up by hand, shared with the precision plan:

- Python 3.12.
- torch: on the M4 Max the default macOS wheel (it includes Metal); on the Intel laptop, inside WSL2, PyTorch's CUDA build from PyTorch's own package index for the CUDA version the driver supports, installed first so nothing pulls the CPU build in.
- `pip install -r benchmarks/requirements-anemone.txt`: the benchmark's `requirements.txt` (simpeg c56da9e, libaarhusxyz 69057ba, meerkat-monitor, matplotlib), anemone as `anemone-core @ git+https://github.com/hydrogeophysicsgroup/anemone.git@60ad16ad67ad625174f404c42671da8f54cdddb6` (which brings nosj and biotsavartlaw), and pytest.
- Once the simpeg pull request exists, simpeg moves to its commit in that file and is reinstalled with `pip install --no-deps`. Until then, development runs put the simpeg worktree first on the path, and the records say which simpeg ran.

The check that it is right: `python -c "import torch, anemone; print(torch.__version__, torch.cuda.is_available(), torch.backends.mps.is_available())"`.

## Steps

1. This plan, with the questions decided (2026-12-26), committed. Implementation in a separate session.
2. In a worktree of the simpeg fork, branched from c56da9e: `AnemoneBackend` built from the benchmark GEX. Measure the setup time, the kernel size and the height scaling against fresh setups (question 3's gate), and the height derivative against finite differences; set the chunk default.
3. The comparison, on the Mac's CPU, and its page or note.
4. The simulation class, the system hook and the tests; then the benchmark entry and a quick run on each machine's CPU, and on the Intel laptop's GPU.
5. Pull requests: the simpeg one (class, backend, hook, tests) and the Ymerflow one (benchmark entry, comparison, page, this plan moved to `done/`), each beginning `Part of YmerFlow/ymerflow-business#198`. The #198 note gets steps 1-3: the comparison's result, the timing of the quick runs, and what using anemone in invert_tem now takes.

## Coordination

- The precision plan builds `as_float32` in its harness. The backend's float32 path does the same cast, and its `mixed` path is the split the precision test's first result points to (the reflection coefficient in float64, the transforms in float32). Once the backend exists, `precision.py` can build its forwards through it, so the precision test checks the code the inversion runs; until then it keeps its own.
- `benchmarks/requirements-anemone.txt` and the environment are shared: one file, one environment per machine.
- The benchmark session is told when this plan is committed and when the simpeg pull request has a commit to pin.
- Altitude inversion (YmerFlow/ymerflow-business#187) gets its height derivative for this forward from the class built here. Everything on the inversion side stays with that plan.

## Done when

- invert_tem and the benchmark run the line with `simulation__forward = "anemone"` on a CPU and on a GPU, and the inversion reaches its target misfit.
- The tests pass where torch and anemone are installed and are skipped elsewhere.
- With `hMap` set, the class passes simpeg's derivative and adjoint tests in conductivity and in height. Nothing inverts for height yet.
- The parameters' defaults follow the environment variables, and with none set every run is as it is today.
- The comparison says, gate by gate, how anemone and simpeg each sit against Workbench on the line, and why.
- The #198 note has steps 1-3.

## Later, not decided here

- anemone's inversion, with IP and few-layer models, alongside GALEI (question 6), in its own ymerflow-business ticket.
- Altitude inversion itself (YmerFlow/ymerflow-business#187): this plan only gives it the height derivative for this forward.
- IP through this class: anemone's Cole-Cole forward behind simpeg's mapping (`Wires` for resistivity, chargeability, time constant and exponent). The backend interface would grow a parameter set; nothing here stops it.
- The front gate, in anemone or around it, once simpeg#47 settles how Workbench applies it.
- Running anemone on the platform: an environment with torch (the CPU wheel keeps it small), anemone and the `ENV` lines of question 2 in its recipe and, for GPUs, a node pool; each with its own decision.
- Offering the `from_gex` points and the height argument to anemone's maintainers, once cleared.
