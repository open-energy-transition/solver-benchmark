"""Native HiGHS primal feasibility regression tests."""

import numpy as np
import pytest

from runner.utils.solvers.highs import has_feasible_solution

highspy = pytest.importorskip("highspy")


class TestNativeHighs:
    """Verify feasibility handling with the native HiGHS library."""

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
        """Reject an LP solution before primal feasibility is reached."""
        model = self.build_model(time_limit=0.0)

        assert not has_feasible_solution(model)

    def test_native_milp_timeout(self):
        """Reject a MILP solution before an incumbent is found."""
        model = self.build_model(integer=True, time_limit=0.0)

        assert not has_feasible_solution(model)

    def test_native_lp_optimal(self):
        """Accept an optimal LP solution."""
        model = self.build_model()

        assert model.getModelStatus() == highspy.HighsModelStatus.kOptimal
        assert has_feasible_solution(model)
        assert abs(model.getObjectiveValue() - 10.0) < 1e-5

    def test_native_milp_optimal(self):
        """Accept an optimal MILP solution."""
        model = self.build_model(integer=True)

        assert model.getModelStatus() == highspy.HighsModelStatus.kOptimal
        assert has_feasible_solution(model)
        assert abs(model.getObjectiveValue() - 10.0) < 1e-5
