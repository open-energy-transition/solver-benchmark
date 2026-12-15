"""Tests for runner/utils/solver.py: solver dispatch and result-metric
accessors that delegate to `runner/utils/solvers/`'s per-solver adapters.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from runner.utils.solver import (
    calculate_integrality_violation,
    get_milp_metrics,
    get_mip_gap,
    get_reported_runtime,
    get_solver,
    is_mip_problem,
    main,
)
from runner.utils.solvers import SOLVER_ADAPTERS


class TestGetSolver:
    def _patch_solver_class(self, monkeypatch, attr_name):
        captured = {}
        fake_class = MagicMock(
            side_effect=lambda options: captured.setdefault("options", options)
        )
        monkeypatch.setattr(f"runner.utils.solver.solvers.{attr_name}", fake_class)
        return captured

    def test_plain_configuration_uses_its_own_options(self, monkeypatch):
        captured = self._patch_solver_class(monkeypatch, "Highs")
        _, solver_package = get_solver("highs-default")
        assert solver_package == "highs"
        assert captured["options"]["random_seed"] == 0
        assert captured["options"]["mip_rel_gap"] == pytest.approx(1e-4)

    def test_named_configuration_resolves_to_its_solver(self, monkeypatch):
        captured = self._patch_solver_class(monkeypatch, "Highs")
        _, solver_package = get_solver("highs-hipo")
        assert solver_package == "highs"
        assert captured["options"]["solver"] == "hipo"
        assert captured["options"]["hipo_block_size"] == 64

    def test_unregistered_name_falls_back_to_bare_solver_with_no_options(
        self, monkeypatch
    ):
        captured = self._patch_solver_class(monkeypatch, "Mosek")
        _, solver_package = get_solver("mosek-default")
        assert solver_package == "mosek"
        assert captured["options"]["MSK_IPAR_MIO_SEED"] == 0

    def test_unsupported_solver_name_raises(self):
        with pytest.raises(ValueError, match="not a valid SolverName"):
            get_solver("not-a-solver")

    def test_timeout_adds_solver_native_time_limit(self, monkeypatch):
        captured = self._patch_solver_class(monkeypatch, "Highs")
        get_solver("highs-default", timeout=123)
        assert captured["options"]["time_limit"] == 123

    def test_seed_overrides_configurations_own_seed(self, monkeypatch):
        captured = self._patch_solver_class(monkeypatch, "Highs")
        get_solver("highs-default", seed=42)
        assert captured["options"]["random_seed"] == 42
        # Other options are untouched
        assert captured["options"]["mip_rel_gap"] == pytest.approx(1e-4)

    def test_no_seed_keeps_configurations_own_seed(self, monkeypatch):
        captured = self._patch_solver_class(monkeypatch, "Highs")
        get_solver("highs-default", seed=None)
        assert captured["options"]["random_seed"] == 0

    def test_seed_ignored_with_warning_when_no_seed_options_entry(
        self, monkeypatch, capsys
    ):
        monkeypatch.setattr(
            "runner.utils.solver.config.get_seed_option", lambda *_a, **_k: None
        )
        captured = self._patch_solver_class(monkeypatch, "Highs")
        get_solver("highs-default", seed=42)
        assert captured["options"]["random_seed"] == 0
        assert "no seed_options entry" in capsys.readouterr().err

    def test_linopy_with_options_parameter_passes_dict(self, monkeypatch):
        captured = {}

        monkeypatch.setattr(
            "runner.utils.solver.signature",
            lambda _: MagicMock(parameters={"options": object()}),
        )
        monkeypatch.setattr(
            "runner.utils.solver.solvers.Highs",
            MagicMock(
                side_effect=lambda options: captured.setdefault("options", options)
            ),
        )

        get_solver("highs-default")

        assert captured["options"]["random_seed"] == 0
        assert captured["options"]["mip_rel_gap"] == pytest.approx(1e-4)

    def test_linopy_without_options_parameter_expands_kwargs(self, monkeypatch):
        captured = {}

        monkeypatch.setattr(
            "runner.utils.solver.signature",
            lambda _: MagicMock(parameters={}),
        )
        monkeypatch.setattr(
            "runner.utils.solver.solvers.Highs",
            MagicMock(side_effect=lambda **kwargs: captured.update(kwargs)),
        )

        get_solver("highs-default")

        assert captured["random_seed"] == 0
        assert captured["mip_rel_gap"] == pytest.approx(1e-4)


class TestIsMipProblem:
    def test_none_model_is_unknown(self):
        assert is_mip_problem(None, "highs") is None

    def test_delegates_to_the_solvers_adapter(self):
        var = MagicMock()
        var.vtype.return_value = "INTEGER"
        model = MagicMock()
        model.getVars.return_value = [var]
        assert is_mip_problem(model, "scip") is True

    def test_unregistered_solver_raises(self):
        with pytest.raises(NotImplementedError):
            is_mip_problem(MagicMock(), "not-a-solver")


class TestGetMipGap:
    def test_none_model_returns_none(self):
        assert get_mip_gap(None, "highs", Path("p.log")) is None

    def test_delegates_to_the_solvers_adapter(self):
        model = MagicMock()
        model.getGap.return_value = 0.01
        assert get_mip_gap(model, "scip", Path("p.log")) == 0.01

    def test_unregistered_solver_raises(self):
        with pytest.raises(NotImplementedError):
            get_mip_gap(MagicMock(), "not-a-solver", Path("p.log"))


class TestGetReportedRuntime:
    def test_none_model_returns_none(self):
        assert get_reported_runtime("highs", None) is None

    def test_delegates_to_the_solvers_adapter(self):
        model = MagicMock()
        model.getRunTime.return_value = 1.23
        assert get_reported_runtime("highs", model) == 1.23

    def test_unregistered_solver_returns_none_with_warning(self, capsys):
        assert get_reported_runtime("not-a-solver", MagicMock()) is None
        assert "WARNING" in capsys.readouterr().out

    def test_exception_is_caught_and_returns_none(self):
        model = MagicMock()
        model.getRunTime.side_effect = RuntimeError("boom")
        assert get_reported_runtime("highs", model) is None


class TestCalculateIntegralityViolation:
    def test_basic_violation(self):
        # max |v - round(v)|: |1.4 - 1| = 0.4, |2.0 - 2| = 0.0
        assert calculate_integrality_violation({"x": 1.4, "y": 2.0}) == pytest.approx(
            0.4
        )

    def test_zero_when_all_integral(self):
        assert calculate_integrality_violation({"x": 1.0, "y": 2.0}) == 0.0


class TestGetMilpMetrics:
    def _patch_adapter(self, monkeypatch, integer_values, mip_gap=0.01):
        adapter = MagicMock()
        adapter.integer_values.return_value = integer_values
        adapter.mip_gap.return_value = mip_gap
        monkeypatch.setitem(SOLVER_ADAPTERS, "fake", adapter)
        return adapter

    def test_uses_the_adapters_integer_values(self, monkeypatch):
        adapter = self._patch_adapter(monkeypatch, {"x": 1.4, "y": 2.0})
        assert get_milp_metrics(
            MagicMock(), "fake", Path("p.lp"), Path("p.sol"), Path("p.log"), True
        ) == (0.01, pytest.approx(0.4))
        adapter.integer_values.assert_called_once()

    def test_no_integer_vars_returns_none(self, monkeypatch):
        self._patch_adapter(monkeypatch, {})
        assert get_milp_metrics(
            MagicMock(), "fake", Path("p.lp"), Path("p.sol"), Path("p.log"), True
        ) == (None, None)

    def test_unreadable_values_keep_the_gap_but_not_the_violation(self, monkeypatch):
        self._patch_adapter(monkeypatch, None)
        assert get_milp_metrics(
            MagicMock(), "fake", Path("p.lp"), Path("p.sol"), Path("p.log"), True
        ) == (0.01, None)

    def test_unknown_mip_status_and_unreadable_values_returns_none(self, monkeypatch):
        self._patch_adapter(monkeypatch, None)
        assert get_milp_metrics(
            MagicMock(), "fake", Path("p.lp"), Path("p.sol"), Path("p.log"), None
        ) == (None, None)

    def test_adapter_exception_is_caught(self, monkeypatch):
        adapter = self._patch_adapter(monkeypatch, None)
        adapter.integer_values.side_effect = RuntimeError("boom")
        assert get_milp_metrics(
            MagicMock(), "fake", Path("p.lp"), Path("p.sol"), Path("p.log"), True
        ) == (0.01, None)

    def test_unregistered_solver_raises(self):
        with pytest.raises(NotImplementedError):
            get_milp_metrics(
                MagicMock(),
                "not-a-solver",
                Path("p.lp"),
                Path("p.sol"),
                Path("p.log"),
                True,
            )


class TestMainRecoversFromLinopyParseFailures:
    def _run(self, monkeypatch, capsys, recovered):
        solver = MagicMock()
        solver.solve_problem.side_effect = KeyError("Row name")
        monkeypatch.setattr(
            "runner.utils.solver.get_solver", lambda *a, **k: (solver, "fake")
        )
        adapter = MagicMock()
        adapter.timed_out = None
        adapter.recover_result.return_value = recovered
        adapter.is_mip.return_value = None
        adapter.integer_values.return_value = {"x": 1.0}
        adapter.mip_gap.return_value = None
        monkeypatch.setitem(SOLVER_ADAPTERS, "fake", adapter)
        main("fake-default", "problem.lp", "1.0")
        return json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    def test_uses_the_adapters_result_when_linopy_fails(self, monkeypatch, capsys):
        results = self._run(
            monkeypatch,
            capsys,
            {"status": "ok", "condition": "optimal", "objective": 3.7},
        )
        assert results["status"] == "ok"
        assert results["objective"] == 3.7
        assert results["runtime"] is not None
        assert results["max_integrality_violation"] == 0.0

    def test_recovery_warning_is_one_line(self, monkeypatch, capsys):
        solver = MagicMock()
        solver.solve_problem.side_effect = KeyError("Row name")
        monkeypatch.setattr(
            "runner.utils.solver.get_solver", lambda *a, **k: (solver, "fake")
        )
        adapter = MagicMock()
        adapter.recover_result.return_value = {
            "status": "ok",
            "condition": "optimal",
            "objective": 3.7,
        }
        adapter.is_mip.return_value = None
        adapter.integer_values.return_value = {}
        monkeypatch.setitem(SOLVER_ADAPTERS, "fake", adapter)
        main("fake-default", "problem.lp", "1.0")
        err = capsys.readouterr().err
        assert "WARNING: linopy couldn't parse fake's output (KeyError" in err
        assert "Traceback" not in err

    def test_still_errors_without_a_recovered_result(self, monkeypatch, capsys):
        results = self._run(monkeypatch, capsys, None)
        assert results["status"] == "ER"


class TestMainRecoversUnknownTermination:
    def test_recovers_cbc_style_timeout_with_incumbent(self, monkeypatch, capsys):
        solver = MagicMock()
        solver_result = MagicMock()
        solver_result.status.status.value = "warning"
        solver_result.status.termination_condition.value = "unknown"
        solver_result.solution.objective = None
        solver_result.solver_model = MagicMock()
        solver.solve_problem.return_value = solver_result

        monkeypatch.setattr(
            "runner.utils.solver.get_solver",
            lambda *a, **k: (solver, "fake"),
        )

        adapter = MagicMock()
        adapter.timed_out = None
        adapter.recover_result.return_value = {
            "status": "TO",
            "condition": "Timeout",
            "objective": 260754.20348781,
        }
        adapter.is_mip.return_value = True
        adapter.integer_values.return_value = {"x": 1.0}
        adapter.mip_gap.return_value = 0.110451
        adapter.reported_runtime.return_value = 8.52
        monkeypatch.setitem(SOLVER_ADAPTERS, "fake", adapter)

        main("fake-default", "problem.lp", "1.0", timeout=10)

        result = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

        assert result["status"] == "TO"
        assert result["condition"] == "Timeout"
        assert result["objective"] == pytest.approx(260754.20348781)
        assert result["mip_gap"] == pytest.approx(0.110451)
        assert result["max_integrality_violation"] == 0.0
        assert result["reported_runtime"] == pytest.approx(8.52)


class TestMainGracefulTimeout:
    def test_preserves_incumbent_and_quality_metrics(self, monkeypatch, capsys):
        solver = MagicMock()
        solver_result = MagicMock()
        solver_result.status.status.value = "warning"
        solver_result.status.termination_condition.value = "time_limit"
        solver_result.solution.objective = 12.5
        solver.solve_problem.return_value = solver_result

        monkeypatch.setattr(
            "runner.utils.solver.get_solver",
            lambda *a, **k: (solver, "fake"),
        )

        adapter = MagicMock()
        adapter.timed_out = None
        adapter.is_mip.return_value = True
        adapter.integer_values.return_value = {"x": 1.25}
        adapter.mip_gap.return_value = 0.2
        adapter.reported_runtime.return_value = 59.0
        monkeypatch.setitem(SOLVER_ADAPTERS, "fake", adapter)

        main("fake-default", "problem.lp", "1.0", timeout=60)

        result = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert result["status"] == "TO"
        assert result["condition"] == "Timeout"
        assert result["objective"] == 12.5
        assert result["mip_gap"] == pytest.approx(0.2)
        assert result["max_integrality_violation"] == pytest.approx(0.25)


class TestMainTimeoutClassification:
    def _run(
        self,
        monkeypatch,
        capsys,
        *,
        raw_status,
        condition,
        objective,
        legacy_status,
        runtime,
        timeout=10,
    ):
        solver = MagicMock()
        solver_result = MagicMock()
        solver_result.status.status.value = raw_status
        solver_result.status.termination_condition.value = condition
        solver_result.status.legacy_status = legacy_status
        solver_result.solution.objective = objective
        solver_result.solver_model = MagicMock()
        solver.solve_problem.return_value = solver_result

        monkeypatch.setattr(
            "runner.utils.solver.get_solver",
            lambda *a, **k: (solver, "fake"),
        )
        monkeypatch.setattr(
            "runner.utils.solver.perf_counter",
            MagicMock(side_effect=[0.0, runtime]),
        )

        adapter = MagicMock()
        adapter.timed_out = None
        adapter.recover_result.return_value = None
        adapter.is_mip.return_value = False
        adapter.reported_runtime.return_value = runtime
        monkeypatch.setitem(SOLVER_ADAPTERS, "fake", adapter)

        main("fake-default", "problem.lp", "1.0", timeout=timeout)
        return json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    def test_cplex_timeout_without_incumbent(self, monkeypatch, capsys):
        result = self._run(
            monkeypatch,
            capsys,
            raw_status="warning",
            condition="infeasible",
            objective=float("nan"),
            legacy_status="time limit exceeded, no integer solution",
            runtime=9.5,
        )

        assert result["status"] == "TO"
        assert result["condition"] == "Timeout"
        assert result["objective"] is None

    def test_xpress_limit_after_wallclock_budget_preserves_incumbent(
        self, monkeypatch, capsys
    ):
        result = self._run(
            monkeypatch,
            capsys,
            raw_status="ok",
            condition="terminated_by_limit",
            objective=12.5,
            legacy_status="FEASIBLE",
            runtime=10.2,
        )

        assert result["status"] == "TO"
        assert result["condition"] == "Timeout"
        assert result["objective"] == 12.5

    def test_xpress_timeout_without_incumbent(self, monkeypatch, capsys):
        result = self._run(
            monkeypatch,
            capsys,
            raw_status="unknown",
            condition="unknown",
            objective=float("nan"),
            legacy_status="NOTFOUND",
            runtime=10.2,
        )

        assert result["status"] == "TO"
        assert result["condition"] == "Timeout"
        assert result["objective"] is None

    def test_nan_objective_is_treated_as_missing(self, monkeypatch, capsys):
        result = self._run(
            monkeypatch,
            capsys,
            raw_status="warning",
            condition="infeasible",
            objective=float("nan"),
            legacy_status="infeasible",
            runtime=1.0,
        )

        assert result["status"] == "ER"
        assert result["objective"] is None


class TestNativeSolverTimeoutDetection:
    def test_xpress_native_timeout_under_wallclock_budget(self, monkeypatch, capsys):
        solver = MagicMock()
        solver_result = MagicMock()
        solver_result.status.status.value = "ok"
        solver_result.status.termination_condition.value = "terminated_by_limit"
        solver_result.status.legacy_status = "FEASIBLE"
        solver_result.solution.objective = 12.5
        solver_result.solver_model = MagicMock()
        solver.solve_problem.return_value = solver_result

        monkeypatch.setattr(
            "runner.utils.solver.get_solver",
            lambda *a, **k: (solver, "fake"),
        )
        monkeypatch.setattr(
            "runner.utils.solver.perf_counter",
            MagicMock(side_effect=[0.0, 9.8]),
        )

        adapter = MagicMock()
        adapter.timed_out.return_value = True
        adapter.is_mip.return_value = True
        adapter.integer_values.return_value = {"x": 1.0}
        adapter.mip_gap.return_value = 0.05
        adapter.reported_runtime.return_value = 9.7
        monkeypatch.setitem(SOLVER_ADAPTERS, "fake", adapter)

        main("fake-default", "problem.lp", "1.0", timeout=10)

        result = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

        assert result["runtime"] == pytest.approx(9.8)
        assert result["status"] == "TO"
        assert result["condition"] == "Timeout"
        assert result["objective"] == 12.5
        assert result["mip_gap"] == pytest.approx(0.05)


class TestMainHighsCompatibility:
    """Verify that historical HiGHS compatibility is applied before solving."""

    def test_workaround_runs_before_solve(self, monkeypatch, capsys):
        workaround = MagicMock()
        solver = MagicMock()

        def solve_problem(**_kwargs):
            workaround.assert_called_once_with()
            raise RuntimeError("Stop after compatibility check")

        solver.solve_problem.side_effect = solve_problem

        monkeypatch.setattr(
            "runner.utils.solver.get_solver",
            lambda *_args, **_kwargs: (solver, "highs"),
        )
        monkeypatch.setattr(
            "runner.utils.solver.use_old_highspy_compatible_statuses",
            workaround,
        )

        main("highs-default", "problem.lp", "1.5.0")

        result = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

        assert result["status"] == "ER"
        workaround.assert_called_once_with()


class TestMainHighsPrimalFeasibility:
    """Verify objective reporting against native HiGHS primal feasibility."""

    @pytest.mark.parametrize(
        ("primal_status", "condition", "objective", "expected_status", "expected"),
        [
            (1, "time_limit", 123.0, "TO", None),
            (2, "time_limit", 123.0, "TO", 123.0),
            (2, "optimal", 50.0, "ok", 50.0),
        ],
    )
    def test_objective_reporting(
        self,
        monkeypatch,
        capsys,
        primal_status,
        condition,
        objective,
        expected_status,
        expected,
    ):
        """Preserve objectives only when backed by a feasible primal solution."""
        fake_highspy = MagicMock()
        fake_highspy.SolutionStatus.kSolutionStatusFeasible = 2
        monkeypatch.setattr("runner.utils.solvers.highs._highspy", fake_highspy)
        monkeypatch.setattr(
            "runner.utils.solver.use_old_highspy_compatible_statuses",
            MagicMock(),
        )

        model = MagicMock()
        model.getSolution.return_value.value_valid = True
        model.getInfo.return_value.primal_solution_status = primal_status
        model.getInfo.return_value.mip_node_count = -1
        model.getRunTime.return_value = 0.1

        solver_result = MagicMock()
        solver_result.solver_model = model
        solver_result.solution.objective = objective
        solver_result.status.status.value = (
            "ok" if condition == "optimal" else "warning"
        )
        solver_result.status.termination_condition.value = condition
        solver_result.status.legacy_status = ""

        solver = MagicMock()
        solver.solve_problem.return_value = solver_result
        monkeypatch.setattr(
            "runner.utils.solver.get_solver",
            lambda *a, **k: (solver, "highs"),
        )

        main("highs-default", "problem.lp", "1.0", timeout=60)

        result = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert result["status"] == expected_status
        assert result["condition"] == (
            "Timeout" if condition == "time_limit" else condition
        )
        assert result["objective"] == expected
