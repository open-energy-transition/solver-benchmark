"""Solver dispatch: build a tuned linopy solver and read metrics off its result.

The metrics are MIP status, duality gap, integrality violation and runtime.

Each solver's behavior lives in its own module under `runner/utils/solvers/`
(see that package's docstring). Each named way of running a solver --
including algorithm-specific configurations like HiGHS's HiPO/IPX -- is
config-driven via ``runner/config/solver_configurations.yaml`` (see
`config.get_solver_configuration`). Nothing here is specific to any one
solver.

Keeps the `if __name__ == "__main__"` entrypoint so a single solver run can
still be driven directly, e.g. for debugging:
    python -m runner.utils.solver <solver_configuration> <input_file> <solver_version> [--seed N]
"""

import json
import math
import sys
from inspect import signature
from pathlib import Path
from time import perf_counter
from traceback import format_exc
from typing import Any

from linopy import solvers
from linopy.solvers import SolverName

from . import config
from .solvers import SOLVER_ADAPTERS
from .solvers.highs import use_old_highspy_compatible_statuses
from .solvers.scip import use_pyscipopt_4_compatible_model


def get_solver(
    solver_configuration: str,
    seed: int | None = None,
    timeout: float | None = None,
    threads: int | None = None,
    v3: bool = False,
) -> tuple[Any, str]:
    """Build a linopy solver instance with this project's tuning options.

    Parameters
    ----------
    solver_configuration : str
        The configuration to run, as requested by a caller (e.g. ``"highs-hipo"``).
    seed : int, optional
        If given, overrides the configuration's own fixed seed (e.g. for
        running the same configuration under several different seeds to
        gauge a solver's sensitivity to it -- see `solvers.yaml`'s
        `seed_options` map for which options key holds a solver package's
        seed). Ignored (with a warning) if `solver_package` has no entry in
        `seed_options`.
    timeout : float, optional
        Native solver time limit in seconds.
    threads : int, optional
        Thread limit for HiGHS and Gurobi.
    v3 : bool, optional
        Use the official v3 native LP tolerances.

    Returns
    -------
    tuple[Any, str]
        `(solver_instance, solver_package)`. `solver_package` is the real
        solver package to use for reading result metrics afterward (e.g.
        ``"highs"`` for the configuration ``"highs-hipo"``), since a named
        configuration shares its solver's model API.
    """
    configuration = config.get_solver_configuration(solver_configuration)
    if configuration is not None:
        solver_package, kwargs = (
            configuration["solver_package"],
            configuration["options"],
        )
    else:
        solver_package = solver_configuration.lower()
        kwargs = {}

    if seed is not None:
        seed_key = config.get_seed_option(solver_package)
        if seed_key is None:
            print(
                f"WARNING: '{solver_package}' has no seed_options entry in "
                "solvers.yaml; --seed ignored",
                file=sys.stderr,
            )
        else:
            kwargs[seed_key] = seed

    if timeout is not None:
        timeout_key = config.get_timeout_option(solver_package)
        if timeout_key is not None:
            kwargs[timeout_key] = timeout

    if v3:
        for option in {
            "highs": ("primal_feasibility_tolerance", "dual_feasibility_tolerance"),
            "gurobi": ("FeasibilityTol", "OptimalityTol"),
        }.get(solver_package, ()):
            kwargs.pop(option, None)

    if threads is not None and solver_package in {"highs", "gurobi"}:
        kwargs["threads" if solver_package == "highs" else "Threads"] = threads

    solver_enum = SolverName(solver_package)
    solver_class = getattr(solvers, solver_enum.name)

    if "options" in signature(solvers.Solver).parameters:
        solver = solver_class(options=kwargs)
    else:
        solver = solver_class(**kwargs)

    return solver, solver_package


def is_mip_problem(solver_model: Any, solver_package: str) -> bool | None:
    """Determine whether a solved model was a Mixed Integer Programming problem.

    Parameters
    ----------
    solver_model : Any
        The solver's native model object (`solver_result.solver_model`), or
        None if unavailable.
    solver_package : str
        The underlying solver package, e.g. ``"highs"``.

    Returns
    -------
    bool | None
        True if the problem had integer/binary variables, per the solver's
        own reporting, or None if that can't be told from the model (no
        model, or a command-line solver such as CBC or GLPK).

    Raises
    ------
    NotImplementedError
        If `solver_package` has no registered adapter.
    """
    if solver_model is None:
        return None
    adapter = SOLVER_ADAPTERS.get(solver_package)
    if adapter is None:
        raise NotImplementedError(f"The solver '{solver_package}' is not supported.")
    return adapter.is_mip(solver_model)


def calculate_integrality_violation(integer_values: dict[str, float]) -> float:
    """Calculate the maximum integrality violation from primal values.

    Only Integer (and binary) vars are considered, not SemiContinuous or
    SemiInteger, following the code in
    https://github.com/ERGO-Code/HiGHS/blob/fd8665394edfd096c4f847c4a6fbc187364ef474/src/mip/HighsMipSolver.cpp#L888

    Parameters
    ----------
    integer_values : dict[str, float]
        Solved value of every integer variable, keyed by name, as returned
        by the solver adapter's `integer_values`.

    Returns
    -------
    float
        The largest absolute distance from an integer variable's value to
        its nearest integer.

    Notes
    -----
    Not using `solver_result.solver_model.getInfo()` because it works for
    HiGHS but not for other solvers.
    """
    return max(abs(value - round(value)) for value in integer_values.values())


def get_mip_gap(solver_model: Any, solver_package: str, log_fn: Path) -> float | None:
    """Retrieve the MIP gap reported by the solver, if available.

    Parameters
    ----------
    solver_model : Any
        The solver's native model object, or None if unavailable.
    solver_package : str
        The underlying solver package, e.g. ``"highs"``.
    log_fn : Path
        The log file linopy asked the solver to write (some adapters, e.g.
        CBC's, read the gap from it).

    Returns
    -------
    float | None
        The relative MIP gap, or None if the solver doesn't expose one.

    Raises
    ------
    NotImplementedError
        If `solver_package` has no registered adapter.
    """
    if solver_model is None:
        return None
    adapter = SOLVER_ADAPTERS.get(solver_package)
    if adapter is None:
        raise NotImplementedError(f"The solver '{solver_package}' is not supported.")
    return adapter.mip_gap(solver_model, log_fn)


def get_milp_metrics(
    solver_model: Any,
    solver_package: str,
    problem_fn: Path,
    solution_fn: Path,
    log_fn: Path,
    is_mip: bool | None,
) -> tuple[float | None, float | None]:
    """Compute the MIP gap and max integrality violation of a MILP solve.

    Variable values come from the solver's own adapter (native model or
    solution file, see `runner/utils/solvers/`), not from linopy's
    `Solution.primal`, whose layout changes between linopy versions.

    Parameters
    ----------
    solver_model : Any
        The solver's native model object, or None if unavailable.
    solver_package : str
        The underlying solver package, used to look up its adapter.
    problem_fn : Path
        The problem file that was solved.
    solution_fn : Path
        The solution file linopy asked the solver to write.
    log_fn : Path
        The log file linopy asked the solver to write.
    is_mip : bool | None
        `is_mip_problem`'s answer; None means the adapter's
        `integer_values` decides.

    Returns
    -------
    tuple[float | None, float | None]
        `(mip_gap, max_integrality_violation)`, or `(None, None)` if the
        problem has no integer variables. The integrality violation is None
        unless the value of every integer variable could be read.
    """
    adapter = SOLVER_ADAPTERS.get(solver_package)
    if adapter is None:
        raise NotImplementedError(f"The solver '{solver_package}' is not supported.")

    try:
        integer_values = adapter.integer_values(solver_model, problem_fn, solution_fn)
    except Exception:
        print(
            f"ERROR obtaining integer variable values for {problem_fn}: {format_exc()}",
            file=sys.stderr,
        )
        integer_values = None

    if integer_values == {} or (is_mip is None and integer_values is None):
        return None, None

    try:
        mip_gap = get_mip_gap(solver_model, solver_package, log_fn)
    except Exception:
        print(f"ERROR obtaining MIP gap: {format_exc()}", file=sys.stderr)
        mip_gap = None

    max_integrality_violation = (
        calculate_integrality_violation(integer_values) if integer_values else None
    )
    return mip_gap, max_integrality_violation


def recover_result(
    solver_package: str, problem_fn: Path, solution_fn: Path
) -> dict[str, Any] | None:
    """Read a solve's status and objective from the solver's own files.

    For when linopy fails to parse a solver's output. Delegates to the
    adapter's optional `recover_result` (see `runner/utils/solvers/`).

    Returns
    -------
    dict[str, Any] | None
        ``status``, ``condition`` and ``objective``, or None if the adapter
        has no such fallback or can't read them either.
    """
    adapter = SOLVER_ADAPTERS.get(solver_package)
    if adapter is None or adapter.recover_result is None:
        return None
    try:
        return adapter.recover_result(problem_fn, solution_fn)
    except Exception:
        print(f"ERROR recovering the solver result: {format_exc()}", file=sys.stderr)
        return None


def get_reported_runtime(solver_package: str, solver_model: Any) -> float | None:
    """Get the solving runtime as reported by the solver's own Python object.

    Parameters
    ----------
    solver_package : str
        The underlying solver package, e.g. ``"highs"``.
    solver_model : Any
        The solver's native model object, or None if unavailable.

    Returns
    -------
    float | None
        The solver-reported runtime in seconds, or None if unavailable or if
        retrieving it raised an exception.
    """
    if solver_model is None:
        return None
    adapter = SOLVER_ADAPTERS.get(solver_package)
    if adapter is None:
        print(f"WARNING: cannot obtain reported runtime for {solver_package}")
        return None
    try:
        return adapter.reported_runtime(solver_model)
    except Exception:
        print(f"ERROR obtaining reported runtime: {format_exc()}", file=sys.stderr)
        return None


_FAILED_TERMINATION_CONDITIONS = {"unknown", "error", "failed", "aborted"}


def _normalize_condition(condition: Any) -> str:
    """Normalize solver status text for robust comparisons."""
    return str(condition).strip().lower().replace("-", "_").replace(" ", "_")


def _is_timeout_condition(
    condition: Any,
    legacy_status: Any = "",
    runtime: float | None = None,
    timeout: float | None = None,
) -> bool:
    """Whether a solve should be classified as exceeding the time budget.

    Prefer Linopy's structured termination condition. Some solver interfaces
    lose the distinction while mapping their native status (e.g. CPLEX and
    Xpress), so also inspect Linopy's native legacy status. Finally enforce
    the benchmark's wall-clock budget consistently for every solver.
    """
    normalized = _normalize_condition(condition)
    normalized_legacy = _normalize_condition(legacy_status)

    return (
        normalized in {"time_limit", "timelimit", "timeout"}
        or normalized_legacy.startswith("time_limit")
        or (timeout is not None and runtime is not None and runtime > timeout)
    )


def _normalize_objective(objective: Any) -> Any:
    """Represent an unavailable NaN objective as None."""
    try:
        return None if math.isnan(objective) else objective
    except TypeError:
        return objective


def _solver_timed_out(solver_model: Any, solver_package: str) -> bool:
    """Ask a solver adapter whether its native stop reason was a time limit."""
    if solver_model is None:
        return False

    adapter = SOLVER_ADAPTERS.get(solver_package)
    if adapter is None or adapter.timed_out is None:
        return False

    try:
        return bool(adapter.timed_out(solver_model))
    except Exception:
        print(
            f"ERROR checking native timeout status: {format_exc()}",
            file=sys.stderr,
        )
        return False


def main(
    solver_configuration: str,
    input_file: str,
    solver_version: str,
    seed: int | None = None,
    timeout: float | None = None,
    threads: int | None = None,
    v3: bool = False,
) -> None:
    """Run one solver on one problem file and print the resulting metrics as JSON.

    Parameters
    ----------
    solver_configuration : str
        The solver (or named algorithm) to run, e.g. ``"highs-default"`` or
        ``"highs-hipo"``.
    input_file : str
        Path to the problem file to solve.
    solver_version : str
        The solver version, included in output filenames and the printed
        metrics (not otherwise used to select behavior).
    seed : int, optional
        If given, overrides the configuration's own fixed seed (see
        `get_solver`).
    timeout : float, optional
        Native solver time limit in seconds.
    threads : int, optional
        Thread limit for HiGHS and Gurobi.
    v3 : bool, optional
        Use the official v3 native LP tolerances.
    """
    problem_file = Path(input_file)

    solver, solver_package = get_solver(
        solver_configuration, seed=seed, timeout=timeout, threads=threads, v3=v3
    )
    if solver_package == "highs":
        # highspy 1.5 and 1.6 lack statuses required by released Linopy.
        use_old_highspy_compatible_statuses()
    elif solver_package == "scip":
        # Temporary, see issue #622
        use_pyscipopt_4_compatible_model()

    solution_dir = Path(__file__).resolve().parent.parent / "solutions"
    solution_dir.mkdir(parents=True, exist_ok=True)

    logs_dir = Path(__file__).resolve().parent.parent / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    # keeps the requested configuration name (e.g. "highs-hipo") and the seed
    output_filename = config.get_output_stem(
        input_file, solver_configuration, solver_version, seed
    )

    solution_fn = solution_dir / f"{output_filename}.sol"
    log_fn = logs_dir / f"{output_filename}.log"

    try:
        # Measure only solver execution time, excluding import overhead
        start_time = perf_counter()
        try:
            solver_result = solver.solve_problem(
                problem_fn=problem_file,
                solution_fn=solution_fn,
                log_fn=log_fn,
            )
        except Exception as e:
            runtime = perf_counter() - start_time
            # linopy can fail to parse a solver's output even when the solve
            # itself succeeded (e.g. GLPK with long variable names); let the
            # solver's adapter read the result from its own files instead.
            recovered = recover_result(solver_package, problem_file, solution_fn)
            if recovered is None:
                raise
            # An expected fallback, so one line rather than a full traceback
            # (which is still printed below if recovery fails).
            print(
                f"WARNING: linopy couldn't parse {solver_package}'s output "
                f"({type(e).__name__}: {e}); using the result from "
                f"{solver_package}'s own files instead.",
                file=sys.stderr,
            )
            solver_model = None
            raw_status = recovered["status"]
            termination_condition = recovered["condition"]
            legacy_status = ""
            objective = recovered["objective"]
        else:
            runtime = perf_counter() - start_time
            solver_model = solver_result.solver_model
            raw_status = solver_result.status.status.value
            termination_condition = solver_result.status.termination_condition.value
            legacy_status = solver_result.status.legacy_status
            objective = solver_result.solution.objective

        # Some command-line solvers can write a valid result even when
        # linopy cannot classify their termination condition. Let the
        # solver-specific adapter recover status/objective from the
        # solver's own output before treating the run as an error.
        if termination_condition in _FAILED_TERMINATION_CONDITIONS:
            recovered = recover_result(solver_package, problem_file, solution_fn)
            if recovered is not None:
                raw_status = recovered["status"]
                termination_condition = recovered["condition"]
                objective = recovered["objective"]

        objective = _normalize_objective(objective)

        # Only report objectives backed by a feasible primal solution.
        adapter = SOLVER_ADAPTERS.get(solver_package)
        if (
            solver_model is not None
            and adapter is not None
            and adapter.has_feasible_solution is not None
            and not adapter.has_feasible_solution(solver_model)
        ):
            objective = None

        status_value = raw_status
        solver_timed_out = _solver_timed_out(solver_model, solver_package)

        # A time limit is a valid benchmark outcome. Preserve an incumbent
        # and its quality metrics if one exists, while consistently enforcing
        # the benchmark's wall-clock budget across all solvers.
        if solver_timed_out or _is_timeout_condition(
            termination_condition,
            legacy_status=legacy_status,
            runtime=runtime,
            timeout=timeout,
        ):
            status_value = "TO"
            termination_condition = "Timeout"
        elif termination_condition in _FAILED_TERMINATION_CONDITIONS:
            status_value = "ER"
            objective = None
        elif raw_status == "warning" and objective is None:
            status_value = "ER"

        try:
            is_mip = is_mip_problem(solver_model, solver_package)
        except Exception:
            print(f"ERROR checking MIP status: {format_exc()}", file=sys.stderr)
            is_mip = False

        if is_mip is not False:
            mip_gap, max_integrality_violation = get_milp_metrics(
                solver_model, solver_package, problem_file, solution_fn, log_fn, is_mip
            )
        else:
            mip_gap = None
            max_integrality_violation = None

        results = {
            "runtime": runtime,
            "reported_runtime": get_reported_runtime(solver_package, solver_model),
            "status": status_value,
            "condition": termination_condition,
            "objective": objective,
            "mip_gap": mip_gap,
            "max_integrality_violation": max_integrality_violation,
        }
    except Exception:
        print(f"ERROR running solver: {format_exc()}", file=sys.stderr)
        results = {
            "runtime": None,
            "reported_runtime": None,
            "status": "ER",
            "condition": None,
            "objective": None,
            "mip_gap": None,
            "max_integrality_violation": None,
        }
    print(json.dumps(results))


if __name__ == "__main__":
    argv = sys.argv[1:]
    cli_seed = None
    if "--seed" in argv:
        seed_index = argv.index("--seed")
        cli_seed = int(argv[seed_index + 1])
        del argv[seed_index : seed_index + 2]

    cli_timeout = None
    if "--timeout" in argv:
        timeout_index = argv.index("--timeout")
        cli_timeout = float(argv[timeout_index + 1])
        del argv[timeout_index : timeout_index + 2]

    cli_v3 = "--v3" in argv
    if cli_v3:
        argv.remove("--v3")

    cli_threads = None
    if "--threads" in argv:
        threads_index = argv.index("--threads")
        cli_threads = int(argv[threads_index + 1])
        del argv[threads_index : threads_index + 2]

    if len(argv) != 3:
        print(
            "Usage: python -m runner.utils.solver <solver_configuration> "
            "<input_file> <solver_version> [--seed N] [--timeout SECONDS] [--threads N] [--v3]"
        )
        sys.exit(1)

    main(
        argv[0],
        argv[1],
        argv[2],
        seed=cli_seed,
        timeout=cli_timeout,
        threads=cli_threads,
        v3=cli_v3,
    )
