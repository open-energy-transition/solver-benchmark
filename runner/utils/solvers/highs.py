"""HiGHS solver adapter: result-metric accessors.

HiGHS's HiPO/IPX algorithm configurations are handled generically -- see
``runner/config/solver_configurations.yaml`` and
`config.get_solver_configuration` -- not by anything in this module. Every
configuration that runs through HiGHS ("highs-default", "highs-hipo",
"highs-ipm", ...) shares these same result-metric accessors.
"""

from pathlib import Path
from typing import Any

# highspy is only installed in the HiGHS, CBC and tests solver environments
try:
    import highspy as _highspy
except ModuleNotFoundError:
    _highspy = None


def use_old_highspy_compatible_statuses() -> None:
    """Provide missing HiGHS statuses expected by released Linopy versions.

    Notes
    -----
    HiGHS 1.5 lacks kMemoryLimit, kSolutionLimit and kInterrupt.
    HiGHS 1.6 lacks kMemoryLimit.

    Linopy looks up these statuses when solving. Missing statuses are
    represented by unique objects that cannot match native termination
    statuses. Modern HiGHS versions are unaffected.

    See https://github.com/open-energy-transition/solver-benchmark/issues/638.
    """
    import highspy

    native_statuses = highspy.HighsModelStatus
    missing = [
        name
        for name in ("kMemoryLimit", "kSolutionLimit", "kInterrupt")
        if not hasattr(native_statuses, name)
    ]

    if not missing:
        return

    class CompatibleHighsModelStatus:
        def __getattr__(self, name: str) -> Any:
            return getattr(native_statuses, name)

    compatible_statuses = CompatibleHighsModelStatus()

    for name in missing:
        setattr(compatible_statuses, name, object())

    # Linopy accesses highspy.HighsModelStatus during solving.
    highspy.HighsModelStatus = compatible_statuses


def solver_version() -> str:
    """Return the version of the HiGHS library this env loads."""
    try:
        return _highspy.Highs().version()
    except AttributeError:
        # highspy before 1.6 has no `version()`, only these constants
        return ".".join(
            str(getattr(_highspy, f"HIGHS_VERSION_{part}"))
            for part in ("MAJOR", "MINOR", "PATCH")
        )


def is_mip(model: Any) -> bool:
    """Whether HiGHS solved the model as a MIP.

    `mip_node_count` is -1 for a pure LP solve and >= 0 for a MIP solve.
    """
    return model.getInfo().mip_node_count >= 0


def mip_gap(model: Any, log_fn: Path) -> float | None:
    """HiGHS's reported MIP gap when a feasible incumbent exists."""
    if not has_feasible_solution(model):
        return None
    return getattr(model.getInfo(), "mip_gap", None)


def reported_runtime(model: Any) -> float:
    """HiGHS's own reported solve time."""
    return model.getRunTime()


def has_feasible_solution(model: Any) -> bool:
    """Return whether HiGHS has a feasible primal solution.

    Notes
    -----
    HiGHS may expose primal values with value_valid=True even when
    the current solution is infeasible, for example after a time limit.
    The native primal solution status must also indicate feasibility.
    """
    return (
        model.getSolution().value_valid
        and model.getInfo().primal_solution_status
        == _highspy.SolutionStatus.kSolutionStatusFeasible
    )


def integer_values(
    model: Any, problem_fn: Path, solution_fn: Path
) -> dict[str, float] | None:
    """Values of the integer and binary variables in HiGHS's solution.

    HiGHS has no separate binary type, so binaries are ``kInteger`` too.
    Returns None if HiGHS has no valid primal solution.
    """
    if not has_feasible_solution(model):
        return None
    solution = model.getSolution()
    lp = model.getLp()
    # Not strict: HiGHS leaves `integrality_` empty for an LP, so zip() stops
    # right away and the result is {} (no integer variables), as intended.
    return {
        name: value
        for name, value, var_type in zip(
            lp.col_names_, solution.col_value, lp.integrality_, strict=False
        )
        if var_type == _highspy.HighsVarType.kInteger
    }
