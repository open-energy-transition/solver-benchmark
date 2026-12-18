"""Tests for benchmarks/create_benchmark_campaign.py's config handling and
confirmation prompts: the shipped benchmarks/config.campaign.default.yaml must
keep matching the script's current selection schema and the repo's
metadata/solver config.
"""

import argparse
import importlib.util
from pathlib import Path

import pytest
import yaml

from runner.utils import config
from runner.utils.cost import load_vm_costs

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_DEFAULT_CONFIG = _REPO_ROOT / "benchmarks" / "config.campaign.default.yaml"

_spec = importlib.util.spec_from_file_location(
    "create_benchmark_campaign",
    _REPO_ROOT / "benchmarks" / "create_benchmark_campaign.py",
)
create_benchmark_campaign = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(create_benchmark_campaign)


@pytest.fixture
def default_args():
    defaults = create_benchmark_campaign.flatten_config(
        create_benchmark_campaign.load_configfile(str(_DEFAULT_CONFIG))
    )
    return create_benchmark_campaign.merge_cli_with_defaults(
        argparse.Namespace(), defaults
    )


def test_shipped_config_has_a_valid_selection(default_args):
    create_benchmark_campaign.validate_selection_args(default_args)


def test_shipped_config_selects_existing_problems(default_args):
    with (_REPO_ROOT / "results" / "metadata.yaml").open() as f:
        problems = yaml.safe_load(f)["problems"]
    assert set(default_args.problem) <= problems.keys()


def test_shipped_config_uses_registered_solver_configurations(default_args):
    registered = config.load_solver_configurations()["configurations"]
    assert set(default_args.solver_configurations) <= registered.keys()


def test_shipped_config_uses_registered_years(default_args):
    registered_years = {
        str(entry["year"])
        for versions in config.load_solver_registry()["solvers"].values()
        for entry in versions.values()
    }
    assert {str(year) for year in default_args.years} <= registered_years


@pytest.mark.parametrize(
    "stale_config",
    [
        {"selection": {"benchmark": ["pypsa-de-elec"]}},
        {"allocation": {"solvers": ["highs"]}},
        {"target": "local", "unknown": 1},
    ],
)
def test_unknown_keys_are_rejected(stale_config):
    with pytest.raises(ValueError, match="Unknown campaign config key"):
        create_benchmark_campaign.flatten_config(stale_config)


@pytest.mark.parametrize(
    ("answer", "expected"), [("y", True), ("Y ", True), ("", False), ("n", False)]
)
def test_confirm_is_yes_only_for_y(monkeypatch, answer, expected):
    """Only "y", in any case, confirms."""
    monkeypatch.setattr("builtins.input", lambda _question: answer)
    assert create_benchmark_campaign.confirm("Continue? [y/N] ") is expected


def test_confirm_is_no_without_an_interactive_stdin(monkeypatch):
    """Without stdin to read an answer from, nothing is confirmed."""

    def no_stdin(_question):
        raise EOFError

    monkeypatch.setattr("builtins.input", no_stdin)
    assert create_benchmark_campaign.confirm("Continue? [y/N] ") is False


def test_every_machine_profile_has_a_price():
    """The cost estimate needs a price for each machine type a campaign uses."""
    prices = load_vm_costs()["machine_types"]
    for profile in create_benchmark_campaign.MACHINE_PROFILES.values():
        assert profile["machine_type"] in prices


def test_notify_is_read_from_the_config_file():
    """A config file's `notify` list becomes the --notify default."""
    defaults = create_benchmark_campaign.flatten_config(
        {"campaign": "x", "notify": ["a@example.org"]}
    )
    args = create_benchmark_campaign.merge_cli_with_defaults(
        argparse.Namespace(), defaults
    )
    assert args.notify == ["a@example.org"]


@pytest.mark.parametrize(
    ("email", "valid"),
    [
        ("a@example.org", True),
        ("first.last@sub.example.org", True),
        ("a@example", False),
        ("example.org", False),
        ("a b@example.org", False),
    ],
)
def test_email_pattern(email, valid):
    """--notify takes only email addresses, as main.tf checks them too."""
    assert bool(create_benchmark_campaign.EMAIL_PATTERN.fullmatch(email)) is valid


@pytest.mark.parametrize(
    ("emails", "destroy"), [(["a@example.org"], True), (None, False)]
)
def test_next_steps_ask_to_delete_the_alert(capsys, emails, destroy):
    """A campaign with an alert must be destroyed once it is over."""
    create_benchmark_campaign.print_next_steps("20261124-x", notification_emails=emails)
    assert ("tofu destroy" in capsys.readouterr().out) is destroy


def test_notify_via_and_thread_are_read_from_the_config_file():
    """A config file's `notify_via` and `discord_thread_id` become defaults."""
    defaults = create_benchmark_campaign.flatten_config(
        {"campaign": "x", "notify_via": "both", "discord_thread_id": 42}
    )
    args = create_benchmark_campaign.merge_cli_with_defaults(
        argparse.Namespace(), defaults
    )
    assert (args.notify_via, args.discord_thread_id) == ("both", 42)


def test_next_steps_ask_for_the_webhook(capsys):
    """Discord notifications need the webhook in the environment of tofu apply."""
    create_benchmark_campaign.print_next_steps("20261124-x", notify_discord=True)
    out = capsys.readouterr().out
    assert "TF_VAR_discord_webhook_url" in out
    assert "tofu destroy" not in out
