"""Regression tests for HiGHS primal feasibility handling."""

import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, main, skipUnless
from unittest.mock import MagicMock, patch

try:
    import highspy
except ModuleNotFoundError:
    highspy = None
import numpy as np

from runner.utils.solver import main as run_benchmark
from runner.utils.solvers.highs import has_feasible_solution, integer_values


class FakeHighs:
    """Minimal native HiGHS interface for deterministic feasibility tests."""

    def __init__(self, value_valid, primal_status, integer=True):
        self.solution = SimpleNamespace(
            value_valid=value_valid,
            col_value=[1.0],
        )
        self.info = SimpleNamespace(
            primal_solution_status=primal_status,
            mip_node_count=-1,
        )
        self.lp = SimpleNamespace(
            col_names_=["x"],
            integrality_=[highspy.HighsVarType.kInteger] if integer else [],
        )

    def getSolution(self):
        return self.solution

    def getInfo(self):
        return self.info

    def getLp(self):
        return self.lp

    def getRunTime(self):
        return 0.1


@skipUnless(highspy is not None, "highspy is not installed")
class TestHighsFeasibility(TestCase):
    def test_primal_statuses(self):
        cases = [
            (True, highspy.SolutionStatus.kSolutionStatusFeasible, True),
            (True, highspy.SolutionStatus.kSolutionStatusInfeasible, False),
            (True, highspy.SolutionStatus.kSolutionStatusNone, False),
            (False, highspy.SolutionStatus.kSolutionStatusFeasible, False),
            (False, highspy.SolutionStatus.kSolutionStatusNone, False),
        ]

        for valid, status, expected in cases:
            with self.subTest(valid=valid, status=status):
                model = FakeHighs(valid, status)
                assert has_feasible_solution(model) == expected

    def test_integer_values(self):
        feasible = highspy.SolutionStatus.kSolutionStatusFeasible
        infeasible = highspy.SolutionStatus.kSolutionStatusInfeasible

        cases = [
            (FakeHighs(True, feasible), {"x": 1.0}),
            (FakeHighs(True, infeasible), None),
            (FakeHighs(False, feasible), None),
            (FakeHighs(True, feasible, integer=False), {}),
        ]

        for model, expected in cases:
            with self.subTest(expected=expected):
                result = integer_values(
                    model,
                    Path("problem.lp"),
                    Path("solution.sol"),
                )
                assert result == expected

    def run_mocked_benchmark(self, feasible, condition, objective):
        model = FakeHighs(
            True,
            (
                highspy.SolutionStatus.kSolutionStatusFeasible
                if feasible
                else highspy.SolutionStatus.kSolutionStatusInfeasible
            ),
        )

        solver_result = SimpleNamespace(
            solver_model=model,
            solution=SimpleNamespace(objective=objective),
            status=SimpleNamespace(
                status=SimpleNamespace(
                    value="ok" if condition == "optimal" else "warning"
                ),
                termination_condition=SimpleNamespace(value=condition),
                legacy_status="",
            ),
        )

        solver = MagicMock()
        solver.solve_problem.return_value = solver_result

        output = StringIO()

        with (
            patch(
                "runner.utils.solver.get_solver",
                return_value=(solver, "highs"),
            ),
            patch("runner.utils.solver.use_old_highspy_compatible_statuses"),
            patch(
                "runner.utils.solver.config.get_output_stem",
                return_value="test-highs-primal-feasibility",
            ),
            redirect_stdout(output),
        ):
            run_benchmark(
                "highs-default",
                "problem.lp",
                "test",
                timeout=60,
            )

        return json.loads(output.getvalue().strip().splitlines()[-1])

    def test_timeout_without_feasible_solution(self):
        result = self.run_mocked_benchmark(False, "time_limit", 123.0)

        assert result["status"] == "TO"
        assert result["condition"] == "Timeout"
        assert result["objective"] is None

    def test_timeout_with_feasible_incumbent(self):
        result = self.run_mocked_benchmark(True, "time_limit", 123.0)

        assert result["status"] == "TO"
        assert result["condition"] == "Timeout"
        assert result["objective"] == 123.0

    def test_optimal_solution(self):
        result = self.run_mocked_benchmark(True, "optimal", 50.0)

        assert result["status"] == "ok"
        assert result["condition"] == "optimal"
        assert result["objective"] == 50.0


@skipUnless(highspy is not None, "highspy is not installed")
class TestNativeHighs(TestCase):
    @staticmethod
    def build_model(integer=False, time_limit=None):
        """Construct an LP/MILP with a nontrivial minimum demand."""

        model = highspy.Highs()
        model.setOptionValue("output_flag", False)
        model.setOptionValue("presolve", "off")

        if time_limit is not None:
            model.setOptionValue("time_limit", time_limit)

        n = 20

        for i in range(n):
            model.addVar(0.0, 1.0)
            model.changeColCost(i, 1.0)

            if integer:
                model.changeColIntegrality(
                    i,
                    highspy.HighsVarType.kInteger,
                )

        model.addRow(
            10.0,
            highspy.kHighsInf,
            n,
            np.arange(n, dtype=np.int32),
            np.ones(n, dtype=np.float64),
        )

        model.run()
        return model

    def test_native_lp_timeout(self):
        model = self.build_model(time_limit=0.0)

        assert not has_feasible_solution(model)

    def test_native_milp_timeout(self):
        model = self.build_model(integer=True, time_limit=0.0)

        assert not has_feasible_solution(model)

    def test_native_lp_optimal(self):
        model = self.build_model()

        assert model.getModelStatus() == highspy.HighsModelStatus.kOptimal
        assert has_feasible_solution(model)
        assert abs(model.getObjectiveValue() - 10.0) < 1e-5

    def test_native_milp_optimal(self):
        model = self.build_model(integer=True)

        assert model.getModelStatus() == highspy.HighsModelStatus.kOptimal
        assert has_feasible_solution(model)
        assert abs(model.getObjectiveValue() - 10.0) < 1e-5


if __name__ == "__main__":
    main(verbosity=2)
