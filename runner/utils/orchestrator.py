"""The per-problem run loop of a benchmark run.

Ties `metadata`, `config`, `env`, `execution`, and `results` together into
an actual benchmark run.

Imported by `runner/benchmark.py`'s Typer CLI. Kept importable (not inlined
in the CLI) so it's testable without going through Typer's CLI-parsing layer.
"""

from __future__ import annotations

import datetime
import random
import statistics
import subprocess
import time
from pathlib import Path
from socket import gethostname
from typing import Any

import requests

from . import alerts, config, env
from .execution import get_highs_binary_version, run_reference_highs_binary, run_solver
from .metadata import load_problems
from .results import ensure_csv_schema, write_csv_row, write_csv_summary_row

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_PROBLEMS_FOLDER = Path(__file__).resolve().parent.parent / "benchmarks"


_GCE_METADATA_URL = "http://metadata.google.internal/computeMetadata/v1/instance/"


def _get_gce_metadata(attribute: str) -> str:
    """Read one attribute of this VM from the GCE metadata server.

    Parameters
    ----------
    attribute : str
        The metadata path under `instance/`, e.g. ``"machine-type"`` or
        ``"zone"``.

    Returns
    -------
    str
        The last path segment of the value (e.g. ``"c4-highmem-8"`` for
        ``"projects/319823961160/machineTypes/c4-highmem-8"``), or
        ``"unknown"`` if this isn't a GCE VM.

    Notes
    -----
    Off GCE the request can still get an answer, e.g. an HTML error page
    from a network proxy, which used to end up in the results CSV. Only the
    real metadata server sends back the ``Metadata-Flavor: Google`` header,
    so any other response is treated as "not a GCE VM".
    """
    try:
        response = requests.get(
            _GCE_METADATA_URL + attribute,
            headers={"Metadata-Flavor": "Google"},
            timeout=2,
        )
    except requests.RequestException as e:
        print(f"Couldn't reach the GCE metadata server for {attribute}: {e}")
        return "unknown"

    if (
        response.status_code != 200
        or response.headers.get("Metadata-Flavor") != "Google"
    ):
        print(f"No GCE metadata for {attribute}; not running on a GCE VM?")
        return "unknown"
    return response.text.strip().split("/")[-1]


def _gather_environment_metadata() -> dict[str, str]:
    """Collect this machine's identity for the results CSV's environment columns.

    Returns
    -------
    dict[str, str]
        `hostname`, `vm_instance_type`, `vm_zone` (each `"unknown"` if this
        isn't a GCE VM, see `_get_gce_metadata`), and
        `solver_benchmark_version` (this repo's short git commit hash, or
        `"unknown"` if it can't be determined).
    """
    environment_metadata = {
        "hostname": gethostname(),
        "vm_instance_type": _get_gce_metadata("machine-type"),
        "vm_zone": _get_gce_metadata("zone"),
    }

    try:
        environment_metadata["solver_benchmark_version"] = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=True,  # a failure is recorded as "unknown" below
        ).stdout.strip()
    except Exception as e:
        print(f"Error getting git commit hash: {e}")
        environment_metadata["solver_benchmark_version"] = "unknown"

    return environment_metadata


def _mean_and_stddev(values: list[Any]) -> tuple[float | None, float | None]:
    """Mean and standard deviation of the numeric entries in `values`.

    Non-numeric observations -- e.g. an OOM run's `"N/A"` runtime, or a
    `None` memory reading -- are ignored rather than crashing `statistics`.

    Returns
    -------
    tuple[float | None, float | None]
        `(mean, stddev)`; stddev is 0 for a single observation, and both are
        None if there are no numeric observations at all.
    """
    numeric = [
        v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    if not numeric:
        return None, None
    if len(numeric) == 1:
        return numeric[0], 0
    return statistics.mean(numeric), statistics.stdev(numeric)


def _combine_seed_metrics(
    seed_metrics: list[dict[str, Any]], v3: bool = False
) -> dict[str, Any]:
    """Build a combined row, retaining a real seed's artifact identity.

    In v3, report median runtime only when every seed succeeded. Otherwise
    retain a failing run's metrics and status; the per-seed CSV is authoritative.
    Ordinary runs retain the existing mean aggregation and last seed status.
    """
    combined = dict(seed_metrics[-1])
    if v3:
        failed = next((m for m in seed_metrics if m["status"] != "ok"), None)
        if failed is not None:
            return dict(failed)
        median = statistics.median(m["runtime"] for m in seed_metrics)
        combined = dict(min(seed_metrics, key=lambda m: abs(m["runtime"] - median)))
        combined["runtime"] = median
    else:
        combined["runtime"] = _mean_and_stddev([m["runtime"] for m in seed_metrics])[0]
    combined["memory"] = _mean_and_stddev([m["memory"] for m in seed_metrics])[0]
    return combined


def _run_reference_benchmark(
    results_csv: Path,
    run_id: str,
    reference_solver_version: str,
    environment_metadata: dict[str, str],
) -> None:
    """Run the reference benchmark and append its row to `results_csv`.

    See `execution.run_reference_highs_binary`.
    """
    print("Running reference benchmark with HiGHS binary...", flush=True)
    reference_metrics = run_reference_highs_binary()

    # Add required fields to reference metrics
    reference_metrics["solver"] = "highs-binary"
    reference_metrics["solver_version"] = reference_solver_version
    reference_metrics["solver_release_year"] = "N/A"
    reference_metrics["reported_runtime"] = None
    reference_metrics["timeout"] = None

    reference_timestamp = datetime.datetime.now(datetime.UTC).strftime(
        "%Y-%m-%d %H:%M:%S.%f"
    )
    write_csv_row(
        results_csv,
        "reference-benchmark",
        reference_metrics,
        run_id,
        reference_timestamp,
        **environment_metadata,
    )


class BenchmarkRunError(Exception):
    """Raised by `run_benchmark` after the run if any solver run crashed."""


def run_benchmark(
    problems_yaml_path: str | Path,
    solver_configurations: list[str],
    years: list[str],
    num_seeds: int = 1,
    reference_interval: int = 0,  # Default: disabled
    append: bool = False,
    run_id: str | None = None,
    v3: bool = False,
) -> dict[tuple[str, str, str, str], dict[str, Any]]:
    """Run a list of solver configurations and years against a set of problems.

    Each problem gets every (year, solver configuration) pair in a random
    order before moving on to the next problem, so slow drifts in the
    machine's speed over a run don't systematically favor the solvers or
    years that would otherwise always run first.

    Parameters
    ----------
    problems_yaml_path : str | Path
        Path to the benchmark run config YAML (see `metadata.load_problems`).
    solver_configurations : list[str]
        Solver configuration names to run against every problem (e.g.
        `["highs-default", "highs-hipo", "gurobi-default"]`), skipping any not eligible for
        a year and a given problem (see `config.is_solver_eligible`) or not
        registered for a year at all (see `env.get_registered_solver_versions`).
    years : list[str]
        The solver-version years to run, e.g. `["2024", "2025"]`.
    num_seeds : int, optional
        Number of seeds to try per (problem, solver configuration) pair;
        must be at least 1.
        When greater than 1, each repetition overrides the configuration's
        own fixed seed with consecutive seeds starting at 1, or at the
        configured seed in v3 (0 for most solvers, 1 for CBC). Outside v3,
        a failed repetition skips subsequent seeds. Each repetition is saved
        to `benchmark_results_seeds.csv` when num_seeds > 1, and
        `benchmark_results.csv` gets one combined row per pair (see
        `_combine_seed_metrics`), so it keeps one row per problem, solver
        configuration and version. When 1, no seed override is passed (the
        configuration's own fixed seed applies), and the single row goes to
        `benchmark_results.csv` as before.
    reference_interval : int, optional
        Minimum seconds between reference-benchmark runs (see
        `execution.run_reference_highs_binary`), interleaved between real
        problems to gauge cross-VM hardware speed variability. It also runs
        before the first solve and after the last one. 0 disables it.
    append : bool, optional
        If True and the result CSVs already exist, append to them instead
        of overwriting.
    run_id : str, optional
        Identifier shared by every row from this run. Auto-generated from
        the current time and hostname if not given.
    v3 : bool, optional
        Apply official v3 thread limits, grace periods and seed aggregation.

    Returns
    -------
    dict[tuple[str, str, str, str], dict[str, Any]]
        Every solver run's metrics, keyed by `(problem_id, solver_configuration,
        solver_version, year)`. The year is needed because two years can
        register the same solver version.

    Raises
    ------
    BenchmarkRunError
        If any solver run raised an exception. It is logged and the
        remaining runs still go ahead; this is raised once they're done.
    """
    if num_seeds < 1:
        raise ValueError(f"num_seeds must be at least 1, got {num_seeds}")

    environment_metadata = _gather_environment_metadata()
    hostname = environment_metadata["hostname"]

    if run_id is None:
        run_id = f"{time.strftime('%Y%m%d_%H%M%S', time.gmtime())}_{hostname}"
        print(f"Generated run_id: {run_id}")
    else:
        print(f"Using provided run_id: {run_id}")

    size_categories = None  # TODO add this to CLI args

    # Track the last time we ran the reference benchmark, and whether any
    # problem was solved since
    last_reference_run = 0.0
    solved_since_reference = False

    results_folder = _REPO_ROOT / "results"
    results_folder.mkdir(parents=True, exist_ok=True)

    results_csv = results_folder / "benchmark_results.csv"
    mean_stddev_csv = results_folder / "benchmark_results_mean_stddev.csv"
    # Per-seed rows of multi-seed runs, kept out of the main results file
    seeds_csv = results_folder / "benchmark_results_seeds.csv"
    seed_rows_csv = seeds_csv if num_seeds > 1 else results_csv

    # Write headers if overriding or a file doesn't exist yet; otherwise
    # widen an existing file to the current schema in place if it predates a
    # column added since (see `ensure_csv_schema`'s own docstring).
    ensure_csv_schema(
        results_csv,
        mean_stddev_csv,
        append,
        seeds_csv=seeds_csv if num_seeds > 1 else None,
    )
    _PROBLEMS_FOLDER.mkdir(parents=True, exist_ok=True)

    registered_solver_versions = {
        year: env.get_registered_solver_versions(solver_configurations, year)
        for year in years
    }

    problems = load_problems(problems_yaml_path, _PROBLEMS_FOLDER, size_categories)

    print(
        f"Found {len(problems)} problems"
        + ("" if size_categories is None else f" matching {size_categories}")
    )

    reference_solver_version = ""
    if reference_interval > 0:
        reference_solver_version = get_highs_binary_version()

    run_results: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    failed_runs: list[str] = []

    for problem in problems:
        # Set timeout from YAML if provided, otherwise use size-category defaults (1h for S/M, 24h for L)
        timeout = problem.get("timeout_seconds") or (
            24 * 60 * 60 if problem["size_category"] == "L" else 60 * 60
        )

        solver_runs = [
            (year, solver_configuration)
            for year in years
            for solver_configuration in solver_configurations
        ]
        random.shuffle(solver_runs)
        print(
            f"Running on {problem['problem_id']} in this order: "
            + ", ".join(f"{name} ({year})" for year, name in solver_runs),
            flush=True,
        )

        for year, solver_configuration in solver_runs:
            if not config.is_solver_eligible(
                solver_configuration,
                year,
                size_category=problem["size_category"],
                problem_class=problem["problem_class"],
            ):
                print(
                    f"Solver {solver_configuration} is not eligible for year {year}, "
                    f"size {problem['size_category']}, class {problem['problem_class']}. Skipping."
                )
                continue

            version_info = registered_solver_versions[year].get(solver_configuration)
            if not version_info:
                print(
                    f"Solver {solver_configuration} is not available for year "
                    f"{year}. Skipping."
                )
                continue
            solver_version = version_info["version"]
            env_name = version_info["env"]

            # Run the reference benchmark before the first solve, then at
            # most once per interval
            if reference_interval > 0:
                time_since_last_run = time.time() - last_reference_run
                if time_since_last_run >= reference_interval:
                    last_reference_run = time.time()
                    _run_reference_benchmark(
                        results_csv,
                        run_id,
                        reference_solver_version,
                        environment_metadata,
                    )
                    solved_since_reference = False
                else:
                    print(
                        f"Skipping reference benchmark (last run {time_since_last_run:.1f}s ago, interval: {reference_interval}s)",
                        flush=True,
                    )

            try:
                metrics: dict[str, Any] = {}
                runtimes = []
                memory_usages = []
                seed_metrics = []
                timestamp = ""
                first_timestamp = ""

                # CBC's configured seed is 1 because zero uses the time of day.
                first_seed = (
                    (config.get_configured_seed(solver_configuration) or 0) if v3 else 1
                )
                resource_options = {}
                if v3:
                    large = problem["size_category"] == "L"
                    resource_options = {
                        "threads": 8 if large else 2,
                        "grace_seconds": 300 if large else 60,
                        "v3": True,
                    }
                for seed_index in range(1, num_seeds + 1):
                    seed = first_seed + seed_index - 1 if num_seeds > 1 else None

                    print(
                        f"Running solver {solver_configuration} (version {solver_version}) "
                        f"on {problem['path']} ({seed_index})"
                        + (f" with seed {seed}" if seed is not None else "")
                        + "...",
                        flush=True,
                    )

                    # Record timestamp (UTC) before running the solver
                    timestamp = datetime.datetime.now(datetime.UTC).strftime(
                        "%Y-%m-%d %H:%M:%S.%f"
                    )
                    first_timestamp = first_timestamp or timestamp

                    print(
                        f"BENCHMARK_START run_id={run_id} host={hostname} "
                        f"problem={problem['problem_id']} solver={solver_configuration} "
                        f"version={solver_version} year={year} "
                        f"seed={seed if seed is not None else config.get_configured_seed(solver_configuration)} "
                        f"timeout={timeout}",
                        flush=True,
                    )
                    metrics = run_solver(
                        problem["path"],
                        solver_configuration,
                        timeout,
                        solver_version,
                        env_name=env_name,
                        seed=seed,
                        **resource_options,
                    )

                    # NOTE: results.csv_record expects the kwarg "solver" (its CSV
                    # column is "Solver"), so the dict key stays "solver" even
                    # though the value is a solver *configuration* name.
                    metrics["solver"] = solver_configuration
                    metrics["solver_version"] = solver_version
                    metrics["solver_release_year"] = year
                    # Record the seed actually used: the override if there is
                    # one, otherwise the one fixed in the configuration itself.
                    metrics["seed"] = (
                        seed
                        if seed is not None
                        else config.get_configured_seed(solver_configuration)
                    )

                    runtimes.append(metrics["runtime"])
                    memory_usages.append(metrics["memory"])
                    seed_metrics.append(dict(metrics))

                    # Write each result immediately after the measurement
                    write_csv_row(
                        seed_rows_csv,
                        problem["problem_id"],
                        metrics,
                        run_id,
                        timestamp,
                        **environment_metadata,
                    )

                    print(
                        f"BENCHMARK_RESULT run_id={run_id} host={hostname} "
                        f"problem={problem['problem_id']} solver={solver_configuration} "
                        f"version={solver_version} year={year} seed={metrics['seed']} "
                        f"status={metrics['status']} runtime={metrics['runtime']} "
                        f"reported_runtime={metrics.get('reported_runtime')} "
                        f"memory={metrics['memory']} objective={metrics.get('objective')} "
                        f"mip_gap={metrics.get('mip_gap')}",
                        flush=True,
                    )

                    if metrics["status"] in alerts.ALERT_STATUSES:
                        alerts.print_alert(
                            metrics["status"],
                            problem=problem["problem_id"],
                            solver=solver_configuration,
                            version=solver_version,
                            year=year,
                            run_id=run_id,
                            host=hostname,
                            **({"seed": metrics["seed"]} if v3 else {}),
                        )

                    if not v3 and metrics["status"] in {"ER", "TO", "OOM"}:
                        break

                combined = (
                    _combine_seed_metrics(seed_metrics, v3=v3)
                    if num_seeds > 1
                    else metrics
                )
                if v3:
                    metrics = combined
                metrics["runtime_mean"], metrics["runtime_stddev"] = _mean_and_stddev(
                    runtimes
                )
                metrics["memory_mean"], metrics["memory_stddev"] = _mean_and_stddev(
                    memory_usages
                )

                if num_seeds > 1:
                    write_csv_row(
                        results_csv,
                        problem["problem_id"],
                        combined,
                        run_id,
                        first_timestamp,
                        **environment_metadata,
                    )

                # Write mean and standard deviation to CSV
                # The combined row and summary use the same representative seed.
                write_csv_summary_row(
                    mean_stddev_csv, problem["problem_id"], metrics, run_id, timestamp
                )

                run_results[
                    (problem["problem_id"], solver_configuration, solver_version, year)
                ] = metrics

                solved_since_reference = True
            except Exception as e:
                # Log and carry on with the other runs, rather than losing
                # the rest of the benchmark to one crash
                run_name = f"{solver_configuration} ({year}) on {problem['problem_id']}"
                print(f"ERROR running {run_name}: {e}", flush=True)
                alerts.print_alert(
                    "ER",
                    problem=problem["problem_id"],
                    solver=solver_configuration,
                    year=year,
                    run_id=run_id,
                    **({"version": solver_version} if v3 else {}),
                    host=hostname,
                )
                failed_runs.append(run_name)

    # Run the reference benchmark once more after the last solve, so the
    # hardware speed is also measured at the end of the run
    if reference_interval > 0 and solved_since_reference:
        _run_reference_benchmark(
            results_csv, run_id, reference_solver_version, environment_metadata
        )

    if failed_runs:
        raise BenchmarkRunError(
            f"{len(failed_runs)} solver run(s) failed: {', '.join(failed_runs)}"
        )
    return run_results
