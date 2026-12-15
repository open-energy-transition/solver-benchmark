"""Solver adapter registry: one plain Python module per solver.

The modules are discovered automatically from this package's own directory.

Each sibling module exports `is_mip(model)`, `mip_gap(model, log_fn)`,
`reported_runtime(model)`,
`integer_values(model, problem_fn, solution_fn)`, and `solver_version()` for one solver (any existing module is a template).
`SOLVER_ADAPTERS` is built by scanning this package's directory with
`pkgutil.iter_modules` and importing each submodule -- a well-established
stdlib idiom for exactly this "one adapter per plugin file" shape (the same
one Django/pytest use for command/plugin discovery), scoped to just this
directory, not an arbitrary path. Adding a solver with linopy support already
means: write a new module here, and add its tuning options to
``runner/config/solver_configurations.yaml`` -- nothing here, and nothing in
`runner/utils/solver.py`'s `get_solver`/`is_mip_problem`/`get_mip_gap`/
`get_reported_runtime`, needs to change.
"""

import importlib
import pkgutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _relative_mip_gap(objective: float, bound: float) -> float | None:
    """Compute the relative gap between an incumbent and its best bound."""
    if objective == 0:
        return 0.0 if bound == 0 else None
    return abs(objective - bound) / abs(objective)


_REQUIRED_ATTRS = (
    "is_mip",
    "mip_gap",
    "reported_runtime",
    "integer_values",
    "solver_version",
)
# Optional solver-specific hooks.
_OPTIONAL_ATTRS = ("recover_result", "timed_out", "has_feasible_solution")


@dataclass(frozen=True)
class SolverAdapter:
    """A solver's behavior beyond linopy's own `Solver` class.

    Attributes
    ----------
    is_mip : Callable[[Any], bool | None]
        Given the solver's native model object, return whether the problem
        it solved was a MIP, or None if the model can't tell (see
        `integer_values`).
    mip_gap : Callable[[Any, Path], float | None]
        Given the native model object and the log file linopy asked the
        solver to write, return the relative MIP gap, or None if
        unavailable.
    reported_runtime : Callable[[Any], float | None]
        Given the native model object, return the solver's own reported
        solving time in seconds, or None if unavailable.
    integer_values : Callable[[Any, Path, Path], dict[str, float] | None]
        Given the native model object, the problem file, and the solution
        file linopy wrote, return the solved value of every integer and
        binary variable, keyed by variable name: ``{}`` if the problem has
        none, None if the values can't be read (e.g. no feasible solution).
    solver_version : Callable[[], str]
        Return the version of the solver library (or program) the current
        env actually loads, as the solver itself reports it, rather than the
        version of an installed package (see `env.check_solver_versions`).
    has_feasible_solution : Callable[[Any], bool] | None
        Optional check for a feasible primal solution. Used to prevent
        reporting an objective when no feasible solution exists.
    recover_result : Callable[[Path, Path], dict[str, Any] | None] | None
        Optional. Given the problem and solution files, return the
        solve's ``status``, ``condition`` and ``objective`` read straight
        from the solver's own output, for when linopy fails to parse it;
        None if they can't be read either. None if the solver has no such
        fallback.
    """

    is_mip: Callable[[Any], bool | None]
    mip_gap: Callable[[Any, Path], float | None]
    reported_runtime: Callable[[Any], float | None]
    integer_values: Callable[[Any, Path, Path], dict[str, float] | None]
    solver_version: Callable[[], str]
    recover_result: Callable[[Path, Path], dict[str, Any] | None] | None = None
    timed_out: Callable[[Any], bool] | None = None
    has_feasible_solution: Callable[[Any], bool] | None = None


def _discover_adapters() -> dict[str, SolverAdapter]:
    """Import every sibling module in this package and wrap it as a SolverAdapter.

    Returns
    -------
    dict[str, SolverAdapter]
        Solver name (the module's own name) to its adapter.

    Raises
    ------
    AttributeError
        If a discovered module is missing one of `is_mip`, `mip_gap`,
        `reported_runtime`, `integer_values`, or `solver_version` -- fails at import time with a clear message,
        rather than a cryptic error deep in a benchmark run.
    """
    adapters = {}
    for module_info in pkgutil.iter_modules(__path__):
        if module_info.name.startswith("_"):
            continue  # not an adapter, e.g. `__main__`
        module = importlib.import_module(f".{module_info.name}", __name__)
        missing = [a for a in _REQUIRED_ATTRS if not hasattr(module, a)]
        if missing:
            raise AttributeError(
                f"Solver adapter module '{module_info.name}' is missing "
                f"required function(s): {', '.join(missing)}"
            )
        adapters[module_info.name] = SolverAdapter(
            *(getattr(module, a) for a in _REQUIRED_ATTRS),
            *(getattr(module, a, None) for a in _OPTIONAL_ATTRS),
        )
    return adapters


SOLVER_ADAPTERS: dict[str, SolverAdapter] = _discover_adapters()
