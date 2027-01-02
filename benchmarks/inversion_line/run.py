"""Invert one public AEM line with meerkat-monitor recording where the time goes.

The run behind the "Inverting one line" benchmark (docs/benchmarks/inversion-line.md). It
downloads the processed LPNNRD line 300901 from the ymerflow-demo-data release, prepares it
the way the platform's import and processing steps do, builds the Measured TEM system the
way the platform's invert_tem process does, and runs ``invert()`` inside a
``meerkat_monitor.ResourceMonitor``. On top of the monitor's samples (CPU per core, memory
of this process and of the simulation pool's workers), it records:

- a span for each setup step, the beta estimate, each Gauss-Newton iteration and the
  outputs;
- a span for each forward computation, Jacobian build and forward-coefficient build;
- for each iteration: beta, the data misfit and its target, the model norm, line-search
  steps and the number of J v / J^T v products.

One invocation is one run. ``run_all.sh`` runs the whole set for one machine and
``plot.py`` turns the records into the page's figures and numbers.

Usage
-----
    python -u run.py --n-cpu 12
    python -u run.py --n-cpu 4 --every 10 --max-iter 2     # a quick check, not a result
"""
import argparse
import hashlib
import importlib.metadata
import json
import multiprocessing
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import warnings
from pathlib import Path

HERE = Path(__file__).resolve().parent

# ---- the data ---------------------------------------------------------------------------
# The processed line from the ymerflow-demo-data release, with the sha256 values from that
# repository's manifest.json. The tag is pinned so the benchmark always reads the same bytes.
RELEASE = "https://github.com/YmerFlow/ymerflow-demo-data/releases/download/line-v0.1.0/"
FILES = {
    "data": ("inversion_input_data_line_300901.xyz",
             "ee4fc3daf4d6df0dcabce830434d81489f38a90d3aacbe8146e2d86bed5e6106"),
    "alc": ("inversion_input_data_line_300901.alc",
            "dcb19f475363beba5f0554cc7392a1198e0e2e0fd06c2865783a621db1fc2ad8"),
    "gex": ("system_skytem304_for_delivered_data.gex",
            "9521452e93432665d99c09e0ed041592441df1bffde8e9ae01f8bd3e02fb0d3a"),
    # The published model of the same soundings; plot.py draws ours beside it
    "model": ("inversion_resistivity_model_line_300901.xyz",
              "b93bc5b9fe4995150aecd6abf6a09e90ca88b4d833f2795f4640bef78e795dce"),
}
EPSG = 32614              # WGS 84 / UTM zone 14N, the data's coordinate system
SCALEFACTOR = 1e-12       # the file holds dB/dt in pV/(A m^4); the system works in V/(A m^4)

# ---- the inversion parameters -----------------------------------------------------------
# simpeg's defaults, except for these. Everything else a platform submission gets by leaving
# the form alone. meta.json lists every parameter and whether it was set here or defaulted.
PARAMS = {
    # The published model's layering: 40 layers (its 39 plus the halfspace it strips before
    # release), log spaced, 1 m first layer, top of the last layer at 350 m depth
    "startmodel__n_layer": 40,
    "startmodel__thicknesses_type": "logspaced",
    "startmodel__thicknesses_minimum_dz": 1,             # [m]
    "startmodel__top_depth_last_layer": 350,              # [m]
    # The file's own per-gate uncertainties (simpeg's default; stated because it matters)
    "uncertainties__std_data_override": False,
}

# simpeg and libaarhusxyz commits production builds the inversion with
PRODUCTION_PINS = {"simpeg": "c56da9e961b7f1d6559a50cf4833970e7edf50c5",
                   "libaarhusxyz": "69057baeecc68e023c9831a6e4f21c45aec51cf2"}


# ---- the forwards -----------------------------------------------------------------------
def simpeg_forward(system, survey, thicknesses):
    """Build the simulation exactly as the production system does.

    Parameters
    ----------
    system : MeasuredTEMXYZSystem
        The system being inverted; its ``simulation__*`` parameters choose the class,
        solver and pool size.
    survey : simpeg.electromagnetics.time_domain.Survey
        One source per sounding and channel.
    thicknesses : ndarray
        Layer thicknesses [m], top down, without the halfspace.

    Returns
    -------
    simpeg.electromagnetics.time_domain.Simulation1DLayeredStitched
        simpeg's stitched 1D simulation, which runs each forward and Jacobian in a
        ``multiprocessing.Pool`` of ``simulation__n_cpu`` workers.
    """
    from simpeg.electromagnetics.utils.static_instrument import MeasuredTEMXYZSystem
    return MeasuredTEMXYZSystem.make_simulation(system, survey, thicknesses)


# Forward name -> function(system, survey, thicknesses) returning a simulation with simpeg's
# interface. anemone's CPU and GPU forwards join this table when they are built.
FORWARDS = {"simpeg": simpeg_forward}


# ---- data -------------------------------------------------------------------------------
def sha256(path):
    """Hex sha256 of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fetch(data_dir):
    """Download the benchmark files from the release, once, and check every checksum.

    Parameters
    ----------
    data_dir : Path
        Folder to keep the files in. A file already there with the right checksum is not
        downloaded again.

    Returns
    -------
    dict
        ``FILES`` key -> local Path.

    Raises
    ------
    RuntimeError
        If a downloaded file does not match its checksum.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    paths = {}
    for key, (name, expected) in FILES.items():
        path = data_dir / name
        # Download when missing or different from the release (a partial earlier download)
        if not path.exists() or sha256(path) != expected:
            print(f"downloading {name}", flush=True)
            tmp = path.with_suffix(path.suffix + ".part")
            with urllib.request.urlopen(RELEASE + name) as response, open(tmp, "wb") as out:
                shutil.copyfileobj(response, out)
            tmp.replace(path)
        if sha256(path) != expected:
            raise RuntimeError(f"{name} does not match its checksum in the release manifest")
        paths[key] = path
    return paths


def prepare(paths, every=1):
    """Read the line and apply the platform's three steps before an inversion.

    The demo data's Tutorial 2 runs these on the platform: import (scale factor and
    projection), *Apply gex* and *Assume horizontal transmitter*. None of them changes a
    data value.

    Parameters
    ----------
    paths : dict
        Local paths from ``fetch``.
    every : int
        Keep every ``every``-th sounding, for quick checks; 1 keeps all 531.

    Returns
    -------
    xyz : libaarhusxyz.XYZ
        The prepared soundings, libaarhusxyz column names.
    gex : libaarhusxyz.GEX
        The system description.
    """
    import libaarhusxyz

    xyz = libaarhusxyz.XYZ(str(paths["data"]), alcfile=str(paths["alc"]))
    xyz.normalize(naming_standard="libaarhusxyz")
    gex = libaarhusxyz.GEX(str(paths["gex"]))

    # Import: the data's units and coordinate system
    xyz.model_info["scalefactor"] = SCALEFACTOR
    xyz.model_info["projection"] = EPSG

    # Apply gex: switch off the first RemoveInitialGates gates of each channel, which fall in
    # the transmitter's turn-off. The GEX counts gates from 0, one-to-one with the data columns.
    for key in list(xyz.layer_data):
        match = re.fullmatch(r"dbdt_inuse_ch(\d+)gt", key)
        if match is None:
            continue
        n_initial = int(gex.gex_dict[f"Channel{match.group(1)}"]["RemoveInitialGates"])
        inuse = xyz.layer_data[key].copy()
        inuse.iloc[:, :n_initial] = 0
        xyz.layer_data[key] = inuse

    # Assume horizontal transmitter: the export is tilt-corrected already and has no pitch or
    # roll columns, so both are zero [degrees]
    xyz.flightlines["tilt_x"] = 0.0
    xyz.flightlines["tilt_y"] = 0.0

    # A subset of the soundings, for quick checks only
    if every > 1:
        keep = slice(None, None, every)
        xyz = libaarhusxyz.XYZ({
            "flightlines": xyz.flightlines.iloc[keep].reset_index(drop=True),
            "layer_data": {k: v.iloc[keep].reset_index(drop=True) for k, v in xyz.layer_data.items()},
            "model_info": xyz.model_info})
    return xyz, gex


# ---- monitoring -------------------------------------------------------------------------
def watch_simulation(sim, mon, counts):
    """Record the simulation's expensive calls as monitor spans, on this instance only.

    The wrappers go on the simulation object the system built rather than on simpeg's
    classes, so any forward that exposes the same method names gets the same spans.
    A call that only returns a cached result is not a span.

    Parameters
    ----------
    sim : simpeg simulation
        The simulation ``make_simulation`` returned.
    mon : meerkat_monitor.ResourceMonitor
        Where the spans go.
    counts : dict
        ``Jvec`` / ``Jtvec`` -> number of calls so far; incremented here.
    """
    def span(method, name, builds):
        # builds(): whether this call will compute rather than return a cached result
        if not hasattr(sim, method):
            return
        original = getattr(sim, method)

        def wrapper(*args, **kwargs):
            computing = builds()
            t0 = time.time()
            try:
                return original(*args, **kwargs)
            finally:
                if computing:
                    mon.mark(name, t0, time.time())
        setattr(sim, method, wrapper)

    def count(method):
        if not hasattr(sim, method):
            return
        original = getattr(sim, method)

        def wrapper(*args, **kwargs):
            counts[method] += 1
            return original(*args, **kwargs)
        setattr(sim, method, wrapper)

    # Every forward call computes; the coefficients and the Jacobian are kept until the
    # model changes, so only a call that finds no cached copy is a build
    span("forward", "forward", lambda: True)
    span("getJ", "jacobian", lambda: getattr(sim, "_J", None) is None)
    span("get_hankel_coefficients", "coefficients",
         lambda: getattr(sim, "_hankel_coefficients", None) is None)
    # The frequency-to-time matrices: built once, before the first forward, on one core
    span("get_freq_to_time_matricies", "time_transform", lambda: True)
    # The conjugate-gradient products: thousands of sparse products, counted, not spanned
    count("Jvec")
    count("Jtvec")


def make_system_class(gex, forward, mon, counts, iterations, state):
    """The Measured TEM system as invert_tem builds it, with the benchmark's hooks.

    invert_tem takes the class from its entry point, sets every parameter as a class
    attribute, subclasses it to add a directive, attaches the GEX with ``load_gex`` and
    instantiates it on the data. This does the same, and its subclass also picks the
    forward and marks each setup step.

    Parameters
    ----------
    gex : libaarhusxyz.GEX
        The system description.
    forward : str
        Key of ``FORWARDS``.
    mon : meerkat_monitor.ResourceMonitor
        Where spans go.
    counts : dict
        J v / J^T v call counters shared with ``watch_simulation``.
    iterations : list
        One dict per Gauss-Newton iteration is appended here.
    state : dict
        Shared times [s since 1970]; ``run_start`` is set when the inversion loop starts.

    Returns
    -------
    type
        The system class, ready to instantiate on the prepared XYZ.
    """
    import simpeg.directives
    from simpeg.electromagnetics.utils.static_instrument import MeasuredTEMXYZSystem

    class IterationRecorder(simpeg.directives.InversionDirective):
        """Mark the beta estimate and every Gauss-Newton iteration, and record its numbers."""

        def initialize(self):
            # The last directive to initialize, so the beta estimate is done by now
            self.t_prev = time.time()
            mon.mark("beta estimate", state["run_start"], self.t_prev)
            counts.update(Jvec=0, Jtvec=0)

        def endIter(self):
            now = time.time()
            it = int(self.opt.iter)
            mon.mark(f"iteration {it}", self.t_prev, now)
            # The target-misfit directive holds the target and the number of data in use
            target = next(d for d in self.inversion.directiveList.dList if hasattr(d, "phi_d_star"))
            phi_d = float(self.invProb.phi_d)
            iterations.append(dict(
                iteration=it, start=self.t_prev, end=now,
                beta=float(self.invProb.beta), phi_d=phi_d, phi_d_target=float(target.target),
                misfit_ratio=phi_d / float(target.target),
                rms=float((phi_d / target.phi_d_star) ** 0.5),   # RMS of the weighted residuals
                phi_m=float(self.invProb.phi_m), f=float(self.opt.f),
                line_search_steps=int(self.opt.iterLS),
                jvec=counts["Jvec"], jtvec=counts["Jtvec"]))
            r = iterations[-1]
            print(f"## iteration {it}: {now - self.t_prev:.1f} s, misfit {r['misfit_ratio']:.3g} x target, "
                  f"{r['jvec']} J v products", flush=True)
            counts.update(Jvec=0, Jtvec=0)
            self.t_prev = now

    class Benchmark(MeasuredTEMXYZSystem):
        def make_simulation(self, survey, thicknesses):
            sim = FORWARDS[forward](self, survey, thicknesses)
            watch_simulation(sim, mon, counts)
            return sim

        def make_directives(self):
            # invert_tem appends its own reporting directive here; this one records more
            return MeasuredTEMXYZSystem.make_directives(self) + [IterationRecorder()]

        # The setup steps invert() runs before the Gauss-Newton loop, each as a span
        def make_thicknesses(self):
            with mon.section("make_thicknesses", verbose=False):
                return MeasuredTEMXYZSystem.make_thicknesses(self)

        def make_misfit(self, thicknesses):
            with mon.section("make_misfit", verbose=False):
                return MeasuredTEMXYZSystem.make_misfit(self, thicknesses)

        def make_regularization(self, thicknesses):
            with mon.section("make_regularization", verbose=False):
                return MeasuredTEMXYZSystem.make_regularization(self, thicknesses)

        def make_startmodel(self, thicknesses):
            with mon.section("make_startmodel", verbose=False):
                model = MeasuredTEMXYZSystem.make_startmodel(self, thicknesses)
            state["run_start"] = time.time()      # the inversion loop starts next
            return model

        def make_inversion_outputs(self):
            with mon.section("outputs", verbose=False):
                return MeasuredTEMXYZSystem.make_inversion_outputs(self)

    # Parameters as class attributes, as invert_tem's load_system_from_base sets them
    for key, value in PARAMS.items():
        if not hasattr(MeasuredTEMXYZSystem, key):
            raise AttributeError(f"this simpeg has no parameter {key}")
        setattr(Benchmark, key, value)
    return Benchmark.load_gex(gex)


# ---- what the run records about itself --------------------------------------------------
def git_commit(package):
    """Commit a package was installed from, when pip installed it from git, else None."""
    text = importlib.metadata.distribution(package).read_text("direct_url.json")
    if not text:
        return None
    return json.loads(text).get("vcs_info", {}).get("commit_id")


def cpu_model():
    """The CPU's model name, from the operating system."""
    if sys.platform == "darwin":
        return subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"],
                              capture_output=True, text=True, check=True).stdout.strip()
    with open("/proc/cpuinfo") as f:
        for line in f:
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    return platform.processor()


def machine_info():
    """Hardware and operating system, described by type (no host name, no paths)."""
    import psutil
    info = dict(
        cpu=cpu_model(),
        logical_cpus=os.cpu_count(),
        # Under WSL2 this is the virtual machine's topology (22 threads shown as 11 cores of
        # two), not the chip's
        physical_cores=psutil.cpu_count(logical=False),
        memory_gib=round(psutil.virtual_memory().total / 1024**3, 1),
        os=platform.system(),
        os_release=platform.release(),      # "...microsoft-standard-WSL2" under WSL2
        arch=platform.machine(),
    )
    if sys.platform == "darwin":
        # Apple silicon has two kinds of core; perflevel0 is the performance cores
        out = subprocess.run(["sysctl", "-n", "hw.perflevel0.physicalcpu"],
                             capture_output=True, text=True)
        if out.returncode == 0:
            info["performance_cores"] = int(out.stdout)
    if shutil.which("nvidia-smi"):
        info["gpu"] = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                                     capture_output=True, text=True, check=True).stdout.strip()
    info["on_mains_power"] = on_mains_power()
    return info


def on_mains_power():
    """True on mains power, False on battery, None where it cannot be told.

    On Linux every supply of type Mains is read: psutil looks only at supplies named AC or
    AC0, and WSL2 (like many laptops) names it otherwise, e.g. AC1, so psutil reported a
    plugged-in laptop as on battery.
    """
    mains = [p.parent for p in Path("/sys/class/power_supply").glob("*/type")
             if p.read_text().strip() == "Mains"]
    if mains:
        return any((p / "online").read_text().strip() == "1" for p in mains)
    import psutil
    battery = psutil.sensors_battery()
    return None if battery is None else bool(battery.power_plugged)


def software_info():
    """Versions of everything that decides the numbers, and the BLAS numpy uses."""
    import numpy as np
    packages = ["simpeg", "libaarhusxyz", "meerkat-monitor", "numpy", "scipy", "pandas",
                "discretize", "empymod", "psutil"]
    info = dict(python=platform.python_version(),
                packages={p: importlib.metadata.version(p) for p in packages},
                commits={p: git_commit(p) for p in PRODUCTION_PINS})
    blas = np.show_config(mode="dicts")["Build Dependencies"]["blas"]
    info["numpy_blas"] = f"{blas.get('name')} {blas.get('version')}"
    # Thread settings the environment passes to the numerical libraries, None if unset
    info["thread_env"] = {k: os.environ.get(k) for k in
                          ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                           "VECLIB_MAXIMUM_THREADS")}
    info["start_method"] = multiprocessing.get_start_method()
    return info


def all_parameters(system):
    """Every system parameter with its value and whether the benchmark set it."""
    out = {}
    for key in sorted(k for k in dir(type(system)) if "__" in k and not k.startswith("_")):
        value = getattr(system, key)
        if callable(value):
            continue
        if not isinstance(value, (bool, int, float, str, type(None), list)):
            value = str(value)          # e.g. a range
        out[key] = dict(value=value, source="benchmark" if key in PARAMS else "simpeg default")
    return out


def slug(text):
    """Lowercase, hyphen-separated, for folder names: 'Apple M4 Max' -> 'apple-m4-max'."""
    text = re.sub(r"\((r|tm)\)|cpu @.*|\bcpu\b|\bprocessor\b", "", text.lower())
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


# ---- the run ----------------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--n-cpu", type=int, required=True, help="workers in the simulation pool")
    p.add_argument("--forward", choices=sorted(FORWARDS), default="simpeg")
    p.add_argument("--data", type=Path, default=HERE / "data", help="where the release files are kept")
    p.add_argument("--out", type=Path, help="run folder (default: results/<cpu>/<forward>_<n>w_<time>)")
    p.add_argument("--interval", type=float, default=0.5, help="seconds between monitor samples")
    p.add_argument("--every", type=int, default=1, help="quick check: every Nth sounding")
    p.add_argument("--max-iter", type=int, help="quick check: at most this many iterations")
    a = p.parse_args()

    # Production runs on Linux, where the pool forks its workers: each worker starts as a
    # copy of this process with simpeg already imported. Elsewhere workers start a new Python
    # and import simpeg again, in every worker of every pool, a cost production never pays.
    if "fork" not in multiprocessing.get_all_start_methods():
        sys.exit("This platform cannot fork processes (Windows). Run the benchmark under WSL2.")
    multiprocessing.set_start_method("fork")
    # Python warns about forking with the monitor's sampling thread running; production forks
    # with its monitor thread running too, so the warning says nothing about this benchmark
    warnings.filterwarnings("ignore", message=r".*use of fork\(\) may lead to deadlocks.*",
                            category=DeprecationWarning)

    import matplotlib
    matplotlib.use("Agg")       # the monitor imports pyplot; no windows
    import numpy as np
    import meerkat_monitor

    quick = a.every > 1 or a.max_iter is not None
    machine = machine_info()
    software = software_info()
    for package, pin in PRODUCTION_PINS.items():
        if software["commits"][package] != pin:
            print(f"NOTE: {package} is not production's commit {pin[:9]} "
                  f"(installed: {software['commits'][package]}); see requirements.txt", flush=True)
    if machine["on_mains_power"] is False:
        print("NOTE: running on battery; laptops slow down on battery", flush=True)

    # The run's folder: quick checks go under results/_quick, which is not committed
    stamp = time.strftime("%Y%m%dT%H%M%S")
    out = a.out or (HERE / "results" / ("_quick" if quick else slug(machine["cpu"]))
                    / f"{a.forward}_{a.n_cpu:02d}w_{stamp}")
    out.mkdir(parents=True, exist_ok=False)

    paths = fetch(a.data)
    xyz, gex = prepare(paths, a.every)

    mon = meerkat_monitor.ResourceMonitor(logging_interval=a.interval, gpu=True,
                                          children=True, per_core=True)
    counts = dict(Jvec=0, Jtvec=0)
    iterations, state = [], {}
    System = make_system_class(gex, a.forward, mon, counts, iterations, state)
    System.simulation__n_cpu = a.n_cpu
    if a.max_iter is not None:
        System.optimizer__max_iter = a.max_iter
    system = System(xyz)

    # Every sounding has its own position. A regression of ymerflow-business#206 turns every
    # sounding into a copy of the first, which would make a fast and meaningless benchmark.
    fl = system.xyz.flightlines
    n_positions = len(fl[[system.xyz.x_column, system.xyz.y_column]].drop_duplicates())
    if n_positions != len(fl):
        raise RuntimeError(f"{len(fl)} soundings but {n_positions} distinct positions: "
                           "the sounding filter is duplicating soundings")
    print(f"{len(fl)} soundings, {a.n_cpu} workers, forward {a.forward}, writing to {out}", flush=True)

    # The inversion, inside the monitor
    t0 = time.time()
    mon.start_logging()
    try:
        with mon.section("invert()"):
            system.invert()
    finally:
        mon.stop_logging()

    # ---- records, every time relative to t0 [s] ----
    logs = mon.get_logs()
    logs.insert(0, "t", logs.epoch_time - t0)
    logs = logs.drop(columns=[c for c in logs.columns if c == "epoch_time" or c.startswith("gm_")])
    logs.to_csv(out / "monitor.csv", index=False, float_format="%.6g")

    import pandas as pd
    spans = pd.DataFrame(mon.marks).rename(columns={"section": "name"})
    spans[["start", "end"]] -= t0
    spans.to_csv(out / "spans.csv", index=False, float_format="%.6g")

    its = pd.DataFrame(iterations)
    its[["start", "end"]] -= t0
    its.to_csv(out / "iterations.csv", index=False, float_format="%.6g")

    # The smooth model and its depth of investigation, for plot.py's comparison with the
    # published model; not committed
    l2 = system.l2
    # DOI [m below the surface]; NaN where simpeg could not compute it
    doi = {k: (l2.flightlines[k].to_numpy(float) if k in l2.flightlines
               else np.full(len(l2.flightlines), np.nan))
           for k in ("doi_upper", "doi_lower")}
    np.savez_compressed(out / "model_l2.npz",
                        x=l2.flightlines[l2.x_column].to_numpy(float),
                        y=l2.flightlines[l2.y_column].to_numpy(float),
                        resistivity=l2.layer_data["resistivity"].to_numpy(float),   # [ohm.m]
                        dep_top=np.r_[0.0, np.cumsum(system.make_thicknesses())],   # [m]
                        **doi)

    meta = dict(
        benchmark="inversion-line", forward=a.forward, n_cpu=a.n_cpu, quick=quick,
        every=a.every, max_iter=a.max_iter, n_soundings=len(fl), interval_s=a.interval,
        started=time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t0)),
        data={k: dict(file=name, sha256=digest, release=RELEASE) for k, (name, digest) in FILES.items()},
        machine=machine, software=software, parameters=all_parameters(system))
    (out / "meta.json").write_text(json.dumps(meta, indent=1))

    wall = time.time() - t0
    last = iterations[-1] if iterations else {}
    print(f"done: {wall:.1f} s, {len(iterations)} iterations, final misfit "
          f"{last.get('misfit_ratio', float('nan')):.3g} x target; records in {out}", flush=True)


if __name__ == "__main__":
    main()
