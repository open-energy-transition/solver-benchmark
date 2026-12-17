"""Check saved LP/MILP solutions against the original problem without solving it.

Run in the current HiGHS environment, separately from benchmark measurements.
The checks are independent of the solver that produced the solution.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

import highspy
import numpy as np
from scipy.sparse import csc_matrix, csr_matrix

from . import config
from .metadata import load_problems


def read_primal(path: Path, solver: str, names: list[str]) -> np.ndarray:
    """Read the primal values from one native solver solution file.

    SCIP's sparse solution format omits zero values. All other supported
    formats must contain every variable; CBC also includes constraint rows.
    """
    indices = {name: index for index, name in enumerate(names)}
    if len(indices) != len(names):
        raise ValueError("Duplicate variable names in the problem")
    values = np.zeros(len(names)) if solver == "scip" else np.full(len(names), np.nan)
    seen = np.zeros(len(names), dtype=bool)
    in_columns = False
    has_objective = False
    with path.open() as stream:
        for raw_line in stream:
            line = raw_line.strip()
            if not line:
                continue
            lower = line.lower()
            if "no integer solution" in lower or lower.startswith("infeasible"):
                raise ValueError("Solution file does not contain a feasible incumbent")
            if solver == "highs":
                if line.startswith("# Dual solution values"):
                    break
                if line.startswith("# Columns"):
                    in_columns = True
                    continue
                if in_columns and line.startswith("#"):
                    break
                if not in_columns:
                    continue
                tokens = line.split()
            elif solver == "cbc":
                tokens = line.removeprefix("**").split()
                if len(tokens) < 3 or not tokens[0].isdigit():
                    continue
                tokens = tokens[1:]
            elif solver in {"gurobi", "scip"}:
                if lower.startswith("objective value:"):
                    has_objective = True
                    continue
                if line.startswith("#") or lower.startswith("solution status:"):
                    continue
                tokens = line.split()
            else:
                raise ValueError(f"Unsupported solution format: {solver}")
            if len(tokens) < 2:
                continue
            if tokens[0] not in indices:
                if solver == "cbc":
                    continue
                raise ValueError(f"Unknown variable: {tokens[0]}")
            index = indices[tokens[0]]
            if seen[index]:
                raise ValueError(f"Duplicate solution entry: {tokens[0]}")
            values[index] = float(tokens[1])
            seen[index] = True
    if solver == "scip" and not has_objective:
        raise ValueError("Missing SCIP objective header")
    if not np.isfinite(values).all():
        raise ValueError("Incomplete or non-finite primal solution")
    return values


def _max_violation(values: np.ndarray, lower: np.ndarray, upper: np.ndarray) -> float:
    """Return the largest absolute violation of a two-sided bound."""
    return float(
        max(0.0, np.max(lower - values, initial=0), np.max(values - upper, initial=0))
    )


def check_primal(lp: highspy.HighsLp, values: np.ndarray) -> dict[str, float]:
    """Evaluate bounds, linear constraints, integrality and objective."""
    matrix = lp.a_matrix_
    shape = (lp.num_row_, lp.num_col_)
    sparse_type = (
        csc_matrix if matrix.format_ == highspy.MatrixFormat.kColwise else csr_matrix
    )
    a = sparse_type((matrix.value_, matrix.index_, matrix.start_), shape=shape)
    lower = np.asarray(lp.col_lower_)
    upper = np.asarray(lp.col_upper_)
    integer = np.zeros(lp.num_col_, dtype=bool)
    if lp.integrality_:
        types = np.asarray([int(kind) for kind in lp.integrality_])
        integer = np.isin(
            types,
            [
                int(highspy.HighsVarType.kInteger),
                int(highspy.HighsVarType.kSemiInteger),
                int(highspy.HighsVarType.kImplicitInteger),
            ],
        )
        semi = np.isin(
            types,
            [
                int(highspy.HighsVarType.kSemiContinuous),
                int(highspy.HighsVarType.kSemiInteger),
            ],
        )
        # Semi-continuous and semi-integer variables may be zero outside their interval.
        zero = semi & (values == 0)
        lower[zero] = upper[zero] = 0
    return {
        "max_bound_violation": _max_violation(values, lower, upper),
        "max_constraint_violation": _max_violation(
            a @ values, np.asarray(lp.row_lower_), np.asarray(lp.row_upper_)
        ),
        "max_integrality_violation": float(
            np.max(np.abs(values[integer] - np.rint(values[integer])), initial=0)
        ),
        "recomputed_objective": float(np.dot(lp.col_cost_, values) + lp.offset_),
    }


def load_linear_problem(path: Path) -> highspy.HighsLp:
    """Load the original LP/MILP without running a solver."""
    model = highspy.Highs()
    model.silent()
    if model.readModel(str(path)) == highspy.HighsStatus.kError:
        raise ValueError(f"Could not read {path}")
    if model.getHessianNumNz():
        raise ValueError("Quadratic problems are not supported by this checker")
    return model.getLp()


def check_campaign(
    problems_yaml: Path,
    results_csv: Path,
    solutions_dir: Path,
    output: Path,
) -> None:
    """Write one independent quality record per run with a reported primal objective."""
    problems = {
        p["problem_id"]: p
        for p in load_problems(problems_yaml, Path("runner/benchmarks"))
    }
    with results_csv.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    fields = [
        "Problem",
        "Solver",
        "Solver Version",
        "Solver Release Year",
        "Seed",
        "Run ID",
        "Status",
        "Objective Value",
    ]
    quality_fields = [
        "max_bound_violation",
        "max_constraint_violation",
        "max_integrality_violation",
        "recomputed_objective",
        "relative_objective_error",
        "quality_status",
        "quality_error",
    ]
    with output.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields + quality_fields)
        writer.writeheader()
        for problem_id, problem in problems.items():
            path = problem["path"]
            objective_tolerance = 1e-6 if problem["problem_class"] == "LP" else 1e-4
            problem_rows = [row for row in rows if row["Problem"] == problem_id]
            lp = None
            for row in problem_rows:
                record = {field: row.get(field) for field in fields}
                try:
                    objective = float(row["Objective Value"])
                    if not np.isfinite(objective):
                        raise ValueError
                except (TypeError, ValueError):
                    writer.writerow(
                        {
                            **record,
                            "quality_status": (
                                "unavailable"
                                if row["Status"] == "ok"
                                else "no_reported_primal"
                            ),
                        }
                    )
                    continue
                try:
                    if lp is None:
                        lp = load_linear_problem(path)
                    solver = config.resolve_solver_name(row["Solver"])
                    seed = int(row["Seed"]) if row.get("Seed") else None
                    stem = config.get_output_stem(
                        path, row["Solver"], row["Solver Version"], seed
                    )
                    values = read_primal(
                        solutions_dir / f"{stem}.sol", solver, lp.col_names_
                    )
                    metrics = check_primal(lp, values)
                    metrics["relative_objective_error"] = abs(
                        metrics["recomputed_objective"] - objective
                    ) / max(1.0, abs(objective))
                    quality_status = (
                        "objective_mismatch"
                        if metrics["relative_objective_error"] > objective_tolerance
                        else "checked"
                    )
                    writer.writerow(
                        {**record, **metrics, "quality_status": quality_status}
                    )
                except (OSError, ValueError) as exc:
                    writer.writerow(
                        {
                            **record,
                            "quality_status": "unavailable",
                            "quality_error": str(exc),
                        }
                    )


def main() -> None:
    """Check a single solution or all per-run solutions from a campaign CSV."""
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    single = modes.add_parser("single")
    single.add_argument("problem", type=Path)
    single.add_argument("solution", type=Path)
    single.add_argument("solver", choices=["highs", "gurobi", "scip", "cbc"])
    campaign = modes.add_parser("campaign")
    campaign.add_argument("problems_yaml", type=Path)
    campaign.add_argument(
        "results_csv", type=Path, help="Use the per-seed CSV for multi-seed runs"
    )
    campaign.add_argument("solutions_dir", type=Path)
    campaign.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.mode == "single":
        lp = load_linear_problem(args.problem)
        print(
            json.dumps(
                check_primal(
                    lp, read_primal(args.solution, args.solver, lp.col_names_)
                ),
                indent=2,
            )
        )
    else:
        check_campaign(
            args.problems_yaml, args.results_csv, args.solutions_dir, args.output
        )


if __name__ == "__main__":
    main()
