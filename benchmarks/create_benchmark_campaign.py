#!/usr/bin/env python3
"""Create benchmark campaigns from benchmark metadata.

This command prepares benchmark metadata, selects problems, and creates
either:

- a cloud OpenTofu campaign under infrastructure/benchmarks/<run-id>/;
- a local benchmark campaign under infrastructure/local/benchmarks/<run-id>/.

Cloud campaigns print an estimate of their cost (see `runner.utils.cost`) and
ask for confirmation before writing their files, and stop before running
`tofu apply`. Local campaigns generate a local run script and ask for
confirmation before executing it.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_DIR = REPO_ROOT / "runner"
METADATA_FILE = REPO_ROOT / "results" / "metadata.yaml"
INFRASTRUCTURE_DIR = REPO_ROOT / "infrastructure"
LOCAL_BENCHMARKS_DIR = INFRASTRUCTURE_DIR / "local" / "benchmarks"

# The same check as notification_emails in infrastructure/main.tf
EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z0-9-]+")

NOTIFY_CHANNELS = ("email", "discord", "both")

DISCORD_WEBHOOK_ENV = "TF_VAR_discord_webhook_url"

MACHINE_PROFILES = {
    "short": {
        "machine_type": "c4-standard-2",
        "timeout_seconds": 60 * 60,
    },
    "long": {
        "machine_type": "c4-highmem-16",
        "timeout_seconds": 24 * 60 * 60,
    },
}


def slugify_campaign_name(value: str) -> str:
    """Return a conservative campaign slug for run IDs and file paths.

    Parameters
    ----------
    value : str
        The raw campaign name, e.g. as given to ``--campaign``.

    Returns
    -------
    str
        `value` lowercased with runs of non-``[a-z0-9._-]`` characters
        collapsed to a single ``-`` and stripped from both ends.

    Raises
    ------
    ValueError
        If `value` normalizes to an empty string.
    """
    slug = value.strip().lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", slug)
    slug = re.sub(r"-+", "-", slug).strip("-")
    if not slug:
        raise ValueError("Campaign name is empty after normalization.")
    return slug


def run_command(command: list[str], cwd: Path) -> None:
    """Run a command and fail loudly if it exits with a non-zero status.

    Parameters
    ----------
    command : list[str]
        The command and its arguments, as passed to `subprocess.run`.
    cwd : pathlib.Path
        Working directory to run `command` in.

    Raises
    ------
    subprocess.CalledProcessError
        If `command` exits with a non-zero status.
    """
    print(f"\n$ {' '.join(command)}")
    subprocess.run(command, cwd=cwd, check=True)


def prepare_metadata() -> None:
    """Regenerate merged and categorized benchmark metadata."""
    run_command([sys.executable, "benchmarks/merge_metadata.py"], cwd=REPO_ROOT)
    run_command([sys.executable, "benchmarks/categorize_benchmarks.py"], cwd=REPO_ROOT)


def import_runner_utils() -> tuple[Callable, Callable, Callable]:
    """Import runner utilities used for problem allocation and campaign creation.

    Returns
    -------
    tuple[Callable, Callable, Callable]
        `(allocate_problems, create_benchmark_campaign, load_problem_metadata)`.
    """
    sys.path.insert(0, str(REPO_ROOT))
    from runner.utils.campaign import (  # pylint: disable=import-outside-toplevel
        allocate_problems,
        create_benchmark_campaign,
    )
    from runner.utils.metadata import (  # pylint: disable=import-outside-toplevel
        load_problem_metadata,
    )

    return allocate_problems, create_benchmark_campaign, load_problem_metadata


def validate_selection_args(args: argparse.Namespace) -> None:
    """Validate mutually exclusive problem selection modes.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed command-line arguments; only `all` and `problem` are checked.

    Raises
    ------
    ValueError
        If neither or both of `--all`/`--problem` were given.
    """
    selection_modes = sum(
        [
            bool(args.all),
            bool(args.problem),
        ]
    )

    if selection_modes != 1:
        raise ValueError("Select exactly one mode: --all or --problem.")


def format_available_problems(df: pd.DataFrame) -> str:
    """Format available problem IDs for error messages.

    Parameters
    ----------
    df : pandas.DataFrame
        Problem metadata with a ``Problem`` column.

    Returns
    -------
    str
        One problem ID per line, or a "no problems found" message if `df`
        is empty.
    """
    available = sorted(df["Problem"].unique())
    if not available:
        return "No available problems found."
    return "\n".join(f"  {problem_id}" for problem_id in available)


def select_problems(df: pd.DataFrame, args: argparse.Namespace) -> pd.DataFrame:
    """Select problems from the metadata dataframe.

    Parameters
    ----------
    df : pandas.DataFrame
        All available problem metadata.
    args : argparse.Namespace
        Parsed command-line arguments: `all`, `problem`, `size`, and
        `do_not_skip` drive the selection.

    Returns
    -------
    pandas.DataFrame
        The subset of `df` matching the requested selection.

    Raises
    ------
    ValueError
        If no problems match the requested selection, or if every matched
        problem is marked "Skip because" and `--do-not-skip` wasn't given.
    """
    validate_selection_args(args)

    selected = df.copy()

    if args.problem:
        selected = selected.loc[selected["Problem"].isin(args.problem)].copy()

    if args.size:
        selected = selected.loc[selected["Size"].isin(args.size)].copy()

    if selected.empty:
        msg = "No problems matched the requested selection."
        msg += "\n\nAvailable problems:\n"
        msg += format_available_problems(df)
        raise ValueError(msg)

    if not args.do_not_skip and "Skip because" in selected.columns:
        before_skip_filter = len(selected)
        selected = selected.loc[selected["Skip because"].fillna("").eq("")].copy()

        if selected.empty and before_skip_filter > 0:
            raise ValueError(
                "All selected problems are marked in the "
                "'Skip because' field. Re-run with --do-not-skip if this is intentional."
            )

    return selected


def allocate_campaign_vms(
    selected: pd.DataFrame,
    allocate_problems: Callable[..., list[dict]],
    *,
    num_vms: int | None,
    weight_col: str,
    machine_profile: str | None,
    zone: str,
    timeout_seconds: int | None,
    years: list[int],
    solver: str | None,
) -> list[dict]:
    """
    Allocate selected problems to VM campaign definitions.

    Parameters
    ----------
    selected : pandas.DataFrame
        Selected problems after applying all campaign filters.
    allocate_problems : callable
        Allocation function imported from ``runner.utils``.
    num_vms : int | None
        Number of VMs to allocate. If ``None``, one VM is created per
        selected problem.
    weight_col : str
        Metadata column used for greedy workload balancing across VMs.
    machine_profile : str | None
        Machine profile override (``short`` or ``long``). If ``None``,
        problems are split automatically according to their metadata size
        class.
    zone : str
        GCP zone assigned to generated VM definitions.
    timeout_seconds : int | None
        Solver timeout applied to generated benchmark runs. If ``None``,
        size-based defaults are used.
    years : list[int]
        Benchmark environment years to execute.
    solver : str | None
        Space-separated solver list stored in generated VM YAML files.

    Returns
    -------
    list[dict]
        VM configuration dictionaries ready to be passed to
        ``create_benchmark_campaign``.

    Raises
    ------
    ValueError
        If the requested weight column does not exist, contains missing
        values, or if problems contain unsupported size classes.
    """
    if weight_col not in selected.columns:
        raise ValueError(
            f"Weight column {weight_col!r} not found. "
            f"Available columns: {sorted(selected.columns)}"
        )

    if selected[weight_col].isna().any():
        missing = selected.loc[selected[weight_col].isna(), ["Problem"]]
        raise ValueError(
            f"Weight column {weight_col!r} contains missing values for:\n"
            f"{missing.to_string(index=False)}"
        )

    def allocate_group(
        group: pd.DataFrame,
        profile: str,
        group_timeout_seconds: int,
    ) -> list[dict]:
        vm_count = num_vms or len(group)

        if vm_count < 1:
            raise ValueError("--num-vms must be at least 1.")

        return allocate_problems(
            group,
            weight_col,
            vm_count,
            machine_type=MACHINE_PROFILES[profile]["machine_type"],
            zone=zone,
            solvers=solver,
            timeout_seconds=group_timeout_seconds,
            years=years,
        )

    if machine_profile is not None:
        profile_timeout_seconds = (
            timeout_seconds or MACHINE_PROFILES[machine_profile]["timeout_seconds"]
        )
        return allocate_group(selected, machine_profile, profile_timeout_seconds)

    vm_yamls = []

    small_medium = selected.loc[selected["Size"].isin(["S", "M"])].copy()
    large = selected.loc[selected["Size"] == "L"].copy()
    other = selected.loc[~selected["Size"].isin(["S", "M", "L"])].copy()

    if not small_medium.empty:
        sm_timeout_seconds = (
            timeout_seconds or MACHINE_PROFILES["short"]["timeout_seconds"]
        )
        vm_yamls.extend(allocate_group(small_medium, "short", sm_timeout_seconds))

    if not large.empty:
        large_timeout_seconds = (
            timeout_seconds or MACHINE_PROFILES["long"]["timeout_seconds"]
        )
        vm_yamls.extend(allocate_group(large, "long", large_timeout_seconds))

    if not other.empty:
        raise ValueError(
            "Found problems with unknown Size values:\n"
            f"{other[['Problem', 'Size']].to_string(index=False)}"
        )

    return vm_yamls


def print_campaign_summary(
    *,
    run_id: str,
    vm_prefix: str,
    git_ref: str,
    selected: pd.DataFrame,
    vm_yamls: list[dict],
    years: list[int],
    timeout_seconds: int | None,
    machine_profile: str | None,
    notification_emails: list[str] | None = None,
    notify_discord: bool = False,
) -> None:
    """Print a concise summary of the generated campaign.

    Parameters
    ----------
    run_id : str
        Campaign run identifier.
    vm_prefix : str
        Prefix used to name generated VMs.
    git_ref : str
        Branch or tag of this repository that the VMs clone and run.
    selected : pandas.DataFrame
        Selected problems after applying all campaign filters.
    vm_yamls : list[dict]
        Generated VM configuration dictionaries, one per VM.
    years : list[int]
        Benchmark environment years to execute.
    timeout_seconds : int | None
        Solver timeout override in seconds. If ``None``, the automatic
        size-based timeout policy is reported instead.
    machine_profile : str | None
        Machine profile override. If ``None``, the automatic size-based
        machine policy is reported instead.
    notification_emails : list[str] | None, optional
        Email addresses notified when a run ends in ER or OOM.
    notify_discord : bool, optional
        Whether failed runs are also posted to Discord.
    """
    campaign_dir = INFRASTRUCTURE_DIR / "benchmarks" / run_id

    by_size = selected["Size"].value_counts(dropna=False).sort_index()
    by_problem_class = selected["Problem class"].value_counts(dropna=False).sort_index()

    print("\nCampaign summary")
    print("================")
    print(f"Run ID:              {run_id}")
    print(f"VM prefix:           {vm_prefix}")
    print(f"Git ref:             {git_ref}")
    recipients = list(notification_emails or []) + (
        ["Discord"] if notify_discord else []
    )
    print(f"Notifications:       {', '.join(recipients or ['none'])}")
    print(f"Years:               {', '.join(map(str, years))}")
    if machine_profile is None:
        print("Machine policy:      S/M = short, L = long")
    else:
        print(f"Machine override:    {machine_profile}")
    if timeout_seconds is None:
        print("Timeout policy:      S/M = 1h (3600 s), L = 24h (86400 s)")
    else:
        print(
            f"Timeout override:    {timeout_seconds / 3600:.0f}h ({timeout_seconds} s)"
        )
    print(f"Selected problems:   {len(selected)}")
    print(f"Generated VMs:       {len(vm_yamls)}")
    print(f"Output directory:    {campaign_dir.relative_to(REPO_ROOT)}")

    print("\nSelected problems:")
    for problem_id in sorted(selected["Problem"]):
        print(f"  {problem_id}")

    print("\nProblems by size class:")
    for size_class, count in by_size.items():
        print(f"  {size_class}: {count}")

    print("\nProblems by problem class:")
    for problem_class, count in by_problem_class.items():
        print(f"  {problem_class}: {count}")

    print("\nGenerated files:")
    print(f"  {campaign_dir.relative_to(REPO_ROOT)}/run.tfvars")
    for idx in range(len(vm_yamls)):
        print(f"  {campaign_dir.relative_to(REPO_ROOT)}/{vm_prefix}-{idx:02d}.yaml")


def print_next_steps(
    run_id: str,
    notification_emails: list[str] | None = None,
    notify_discord: bool = False,
) -> None:
    """Print the checklist and OpenTofu commands for launching a campaign.

    Parameters
    ----------
    run_id : str
        Campaign run identifier.
    notification_emails : list[str] | None, optional
        Email addresses notified of failed runs. With any, the campaign has an
        alert policy, which ``tofu destroy`` deletes once the campaign is over.
    notify_discord : bool, optional
        Whether failed runs are posted to Discord, which needs the webhook URL
        in the environment of ``tofu apply``.
    """
    print("\nNext steps:")
    print("  cd infrastructure")
    if notify_discord:
        print(f"  export {DISCORD_WEBHOOK_ENV}=<Discord webhook URL>")
    print(
        "  tofu apply "
        f"-var-file benchmarks/{run_id}/run.tfvars "
        f"-state=states/{run_id}.tfstate"
    )

    print("\nBefore launching:")
    print(
        "  1. Check that the run is parallelized as much as reasonably "
        "possible: the longest VM in the cost estimate sets how long it takes."
    )
    print(
        "  2. Check whether anyone else is already running benchmarks, "
        "and whether enough Gurobi licenses are available for the number "
        "of VMs you want to launch. The current limit is 40."
    )
    print(
        "  3. Inspect the generated YAML files in "
        f"infrastructure/benchmarks/{run_id}/ "
        "and verify that they contain the expected problems."
    )

    if notification_emails:
        print("\nWhen the campaign is over, delete its alert:")
        print("  cd infrastructure")
        print(
            "  tofu destroy "
            f"-var-file benchmarks/{run_id}/run.tfvars "
            f"-state=states/{run_id}.tfstate"
        )


def build_parser(defaults: dict | None = None) -> argparse.ArgumentParser:
    """
    Build the command-line argument parser.

    Parameters
    ----------
    defaults : dict | None, optional
        Default argument values, typically loaded from a campaign config file.
        Explicit CLI arguments override these values.

    Returns
    -------
    argparse.ArgumentParser
        Configured argument parser.
    """
    defaults = defaults or {}
    parser = argparse.ArgumentParser(
        description="Create an OpenTofu benchmark campaign from metadata."
    )

    parser.add_argument(
        "--configfile",
        help=(
            "YAML campaign configuration file. "
            "Explicit CLI arguments override values from the config file."
        ),
    )

    parser.add_argument(
        "--target",
        choices=["cloud", "local"],
        default=argparse.SUPPRESS,
        help="Execution target.",
    )

    parser.add_argument(
        "--yes",
        action="store_true",
        default=argparse.SUPPRESS,
        help=(
            "Skip the confirmation prompt: of the cost estimate for a cloud "
            "campaign, or of running a local campaign."
        ),
    )

    parser.add_argument(
        "--campaign",
        default=argparse.SUPPRESS,
        help="Short campaign name. The run ID is generated as YYYYMMDD-<campaign>.",
    )

    parser.add_argument(
        "--notify",
        nargs="+",
        metavar="EMAIL",
        default=argparse.SUPPRESS,
        help=(
            "Email addresses to notify when a run of a cloud campaign ends in "
            "ER or OOM."
        ),
    )

    parser.add_argument(
        "--notify-via",
        choices=NOTIFY_CHANNELS,
        default=argparse.SUPPRESS,
        help=(
            "Where to send these notifications: email (the --notify addresses), "
            "discord (the webhook in the TF_VAR_discord_webhook_url environment "
            "variable of tofu apply) or both. Default: email if --notify is given."
        ),
    )
    parser.add_argument(
        "--discord-thread-id",
        metavar="ID",
        default=argparse.SUPPRESS,
        help="ID of the Discord thread to post to, instead of the webhook's channel.",
    )

    selection = parser.add_argument_group("selection")
    selection.add_argument(
        "--all",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Select all problems.",
    )
    selection.add_argument(
        "--problem",
        nargs="+",
        default=argparse.SUPPRESS,
        help=(
            "Select one or more problems by their exact metadata.yaml ID "
            "(e.g. pypsa-eur-elec-op-2-1h). Can be combined with --size."
        ),
    )
    selection.add_argument(
        "--size",
        nargs="+",
        default=argparse.SUPPRESS,
        help="Filter problems by metadata Size field, e.g. S M L.",
    )
    selection.add_argument(
        "--do-not-skip",
        dest="do_not_skip",
        default=argparse.SUPPRESS,
        action="store_true",
        help="Include problems marked with 'Skip because:' in the metadata.",
    )

    allocation = parser.add_argument_group("allocation")
    allocation.add_argument(
        "--num-vms",
        type=int,
        default=argparse.SUPPRESS,
        help=(
            "Number of VMs to allocate. "
            "If omitted, one VM is created per selected problem."
        ),
    )
    allocation.add_argument(
        "--weight-col",
        default=argparse.SUPPRESS,
        help="Metadata column used for greedy VM allocation.",
    )
    allocation.add_argument(
        "--machine-type",
        choices=sorted(MACHINE_PROFILES),
        default=argparse.SUPPRESS,
        help=(
            "Override the automatic machine profile selection. "
            "Use 'short' for c4-standard-2 with 1h timeout, or "
            "'long' for c4-highmem-16 with 24h timeout. "
            "If omitted, S/M problems use short and L problems use long."
        ),
    )
    allocation.add_argument(
        "--zone",
        default=argparse.SUPPRESS,
        help="GCP zone for generated VM YAML files.",
    )
    allocation.add_argument(
        "--timeout-hours",
        type=float,
        default=argparse.SUPPRESS,
        help=(
            "Override solver timeout in hours for all generated VMs. "
            "If omitted, S/M problems use 1h and L problems use 24h."
        ),
    )
    allocation.add_argument(
        "--years",
        nargs="+",
        type=int,
        default=argparse.SUPPRESS,
        help="Solver environment years to benchmark (default: 2025).",
    )
    allocation.add_argument(
        "--solver-configurations",
        nargs="+",
        default=argparse.SUPPRESS,
        help=(
            "Solver configurations to benchmark. Default: gurobi-default "
            "highs-default scip-default cbc-default glpk-default."
        ),
    )
    parser.add_argument(
        "--force",
        default=argparse.SUPPRESS,
        action="store_true",
        help="Overwrite an existing campaign directory if it already exists.",
    )
    parser.add_argument(
        "--vm-prefix",
        default=argparse.SUPPRESS,
        help=(
            "Prefix for generated VM YAML files. "
            "Defaults to 'benchmark-instance-<campaign>'."
        ),
    )
    parser.add_argument(
        "--skip-prepare",
        default=argparse.SUPPRESS,
        action="store_true",
        help="Skip merge_metadata.py and categorize_benchmarks.py.",
    )

    return parser


def validate_campaign_directory(campaign_dir: Path, force: bool) -> None:
    """
    Validate that the campaign output directory can be created.

    Parameters
    ----------
    campaign_dir : pathlib.Path
        Campaign output directory.
    force : bool
        Whether to allow overwriting an existing campaign directory.

    Raises
    ------
    FileExistsError
        If the campaign directory already exists and ``force`` is ``False``.
    """
    if not campaign_dir.exists():
        return

    if force:
        return

    raise FileExistsError(
        f"Campaign directory already exists:\n"
        f"  {campaign_dir.relative_to(REPO_ROOT)}\n\n"
        f"Options:\n"
        f"  1. Use a different campaign name:\n"
        f"     --campaign my-new-campaign\n\n"
        f"  2. Remove the existing campaign directory and rerun:\n"
        f"     rm -rf {campaign_dir.relative_to(REPO_ROOT)}\n\n"
        f"  3. Force overwrite:\n"
        f"     --force"
    )


def load_configfile(path: str | None) -> dict:
    """
    Load campaign configuration from a YAML file.

    Parameters
    ----------
    path : str | None
        Path to the YAML configuration file. If ``None``, an empty
        configuration dictionary is returned.

    Returns
    -------
    dict
        Parsed configuration dictionary.

    Raises
    ------
    ValueError
        If the YAML root object is not a mapping.
    """
    if path is None:
        return {}

    config_path = Path(path)

    with config_path.open("r", encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}

    if not isinstance(config, dict):
        raise ValueError(f"Config file must contain a YAML mapping: {config_path}")

    return config


def flatten_config(config: dict) -> dict:
    """
    Convert nested campaign configuration into argparse defaults.

    Parameters
    ----------
    config : dict
        Campaign configuration loaded from YAML. Supported top-level sections
        are ``campaign``, ``selection``, and ``allocation``.

    Returns
    -------
    dict
        Flat dictionary suitable for ``argparse.ArgumentParser.set_defaults``.

    Raises
    ------
    ValueError
        If the configuration contains a key this script doesn't know, e.g.
        a selector left over from an older schema, which would otherwise be
        silently ignored.
    """
    top_level_keys = [
        "target",
        "campaign",
        "notify",
        "notify_via",
        "discord_thread_id",
        "selection",
        "allocation",
    ]
    selection_keys = ["all", "problem", "size", "do_not_skip"]
    allocation_keys = [
        "num_vms",
        "weight_col",
        "machine_type",
        "zone",
        "timeout_hours",
        "years",
        "solver_configurations",
    ]

    selection = config.get("selection", {}) or {}
    allocation = config.get("allocation", {}) or {}

    unknown_keys = (
        [key for key in config if key not in top_level_keys]
        + [f"selection.{key}" for key in selection if key not in selection_keys]
        + [f"allocation.{key}" for key in allocation if key not in allocation_keys]
    )
    if unknown_keys:
        raise ValueError(f"Unknown campaign config key(s): {', '.join(unknown_keys)}")

    flat = {
        key: config[key]
        for key in ["target", "campaign", "notify", "notify_via", "discord_thread_id"]
        if key in config
    }
    flat.update({key: selection[key] for key in selection_keys if key in selection})
    flat.update({key: allocation[key] for key in allocation_keys if key in allocation})
    return flat


def merge_cli_with_defaults(
    cli_args: argparse.Namespace,
    defaults: dict,
) -> argparse.Namespace:
    """Merge hardcoded defaults, config defaults, and explicit CLI arguments.

    Parameters
    ----------
    cli_args : argparse.Namespace
        Arguments as parsed directly from the command line.
    defaults : dict
        Defaults loaded from ``--configfile``, if any.

    Returns
    -------
    argparse.Namespace
        `cli_args` merged over `defaults` merged over this function's own
        hardcoded defaults, with the selection-mode fields (`all`/`problem`)
        resolved so only one mode is set.
    """
    hardcoded = {
        "target": "cloud",
        "campaign": None,
        "notify": None,
        "notify_via": None,
        "discord_thread_id": None,
        "all": False,
        "problem": None,
        "size": None,
        "do_not_skip": False,
        "num_vms": None,
        "weight_col": "Num. variables",
        "machine_type": None,
        "zone": "us-central1-a",
        "timeout_hours": None,
        "years": [2025],
        "solver_configurations": [
            "gurobi-default",
            "highs-default",
            "scip-default",
            "cbc-default",
            "glpk-default",
        ],
        "force": False,
        "vm_prefix": None,
        "skip_prepare": False,
        "yes": False,
        "configfile": None,
    }

    merged = hardcoded | defaults | vars(cli_args)

    cli_dict = vars(cli_args)

    # Selection mode CLI arguments override selection mode from config.
    if "all" in cli_dict:
        merged["problem"] = None
    elif "problem" in cli_dict:
        merged["all"] = False

    return argparse.Namespace(**merged)


def write_campaign_summary_csv(
    *,
    campaign_dir: Path,
    run_id: str,
    selected: pd.DataFrame,
    args: argparse.Namespace,
    timeout_seconds: int | None,
    machine_profile: str | None,
) -> None:
    """
    Write a CSV summary of the generated benchmark campaign.

    Parameters
    ----------
    campaign_dir : pathlib.Path
        Campaign output directory; the CSV is written here.
    run_id : str
        Campaign run identifier.
    selected : pandas.DataFrame
        Selected problems after applying all filters.
    args : argparse.Namespace
        Parsed command-line arguments after config file defaults and CLI
        overrides have been merged.
    timeout_seconds : int | None
        Solver timeout in seconds. If ``None``, the automatic timeout policy is
        used.
    machine_profile : str | None
        Machine profile override. If ``None``, the automatic size-based policy
        is used.
    """
    created_at = datetime.now(UTC).isoformat(timespec="seconds")
    created_by = getpass.getuser()

    rows = selected.copy().reset_index(drop=True)

    def effective_machine_profile(size: str) -> str:
        if args.target == "local":
            return "not applicable"
        if machine_profile is not None:
            return machine_profile
        if size in ["S", "M"]:
            return "short"
        if size == "L":
            return "long"
        return "unknown"

    def effective_machine_type(size: str) -> str:
        if args.target == "local":
            return "not applicable"
        profile = effective_machine_profile(size)
        if profile in MACHINE_PROFILES:
            return MACHINE_PROFILES[profile]["machine_type"]
        return "unknown"

    def effective_timeout_seconds(size: str) -> int | None:
        if timeout_seconds is not None:
            return timeout_seconds
        profile = effective_machine_profile(size)
        if profile in MACHINE_PROFILES:
            return MACHINE_PROFILES[profile]["timeout_seconds"]
        return None

    summary = pd.DataFrame(
        {
            "Run ID": run_id,
            "Target": args.target,
            "Created at": created_at,
            "Created by": created_by,
            "Config file": args.configfile,
            "Problem": rows["Problem"],
            "Size": rows["Size"],
            "Problem class": rows["Problem class"],
            "Num. variables": rows.get("Num. variables"),
            "Num. constraints": rows.get("Num. constraints"),
            "Num. nonzeros": rows.get("Num. nonzeros"),
            "URL": rows.get("URL"),
            "Solvers": " ".join(args.solver_configurations),
            "Years": " ".join(map(str, args.years)),
            "Num VMs": (
                args.num_vms
                if args.target == "cloud" and args.num_vms is not None
                else len(selected)
                if args.target == "cloud"
                else "not applicable"
            ),
            "Weight column": args.weight_col,
            "Machine profile": rows["Size"].apply(effective_machine_profile),
            "Machine type": rows["Size"].apply(effective_machine_type),
            "Zone": args.zone if args.target == "cloud" else "not applicable",
            "Timeout seconds": rows["Size"].apply(effective_timeout_seconds),
            "Skipped problems included": args.do_not_skip,
        }
    )

    summary.to_csv(campaign_dir / "campaign_summary.csv", index=False)


def create_local_benchmark_yaml(
    selected: pd.DataFrame,
    *,
    years: list[int],
    solvers: list[str],
    timeout_seconds: int | None,
) -> dict:
    """
    Create benchmark YAML data for local execution.

    Parameters
    ----------
    selected : pandas.DataFrame
        Selected problems.
    years : list[int]
        Benchmark environment years.
    solvers : list[str]
        Solvers selected for the benchmark campaign.
    timeout_seconds : int | None
        Solver timeout in seconds.

    Returns
    -------
    dict
        YAML-compatible benchmark campaign data, in the same flat "problems"
        schema as `results/metadata.yaml` (see `runner.utils.metadata.
        load_problems`).
    """
    problems = {
        row["Problem"]: {
            "Problem class": row["Problem class"],
            "Size": row["Size"],
            "URL": row["URL"],
        }
        for _, row in selected.iterrows()
    }

    data = {
        "years": years,
        "solvers": solvers,
        "problems": problems,
    }

    if timeout_seconds is not None:
        data["timeout_seconds"] = timeout_seconds

    return data


def create_local_campaign(
    *,
    campaign_dir: Path,
    run_id: str,
    selected: pd.DataFrame,
    args: argparse.Namespace,
    timeout_seconds: int | None,
) -> Path:
    """
    Create local benchmark campaign files.

    Parameters
    ----------
    campaign_dir : pathlib.Path
        Local campaign output directory.
    run_id : str
        Campaign run identifier.
    selected : pandas.DataFrame
        Selected problems.
    args : argparse.Namespace
        Parsed command-line arguments.
    timeout_seconds : int | None
        Solver timeout in seconds.

    Returns
    -------
    pathlib.Path
        Path to the generated local run script.
    """
    campaign_dir.mkdir(parents=True, exist_ok=True)

    local_yaml = create_local_benchmark_yaml(
        selected,
        years=args.years,
        solvers=args.solver_configurations,
        timeout_seconds=timeout_seconds,
    )

    local_yaml_path = campaign_dir / "local_benchmarks.yaml"
    with local_yaml_path.open("w", encoding="utf-8") as f:
        yaml.dump(local_yaml, f, default_flow_style=False, sort_keys=False)

    # runner.benchmark's --years/--solver-configurations are repeatable
    # flags, not a single space-separated string, so each value gets its
    # own flag occurrence.
    command_parts = [
        "pixi",
        "run",
        "-e",
        "runner",
        "python",
        "-m",
        "runner.benchmark",
        str(local_yaml_path.relative_to(REPO_ROOT)),
        *[part for year in args.years for part in ("--years", str(year))],
        *[
            part
            for solver in args.solver_configurations
            for part in ("--solver-configurations", solver)
        ],
        "--run-id",
        run_id,
    ]

    run_script = campaign_dir / "run_local.sh"
    with run_script.open("w", encoding="utf-8") as f:
        f.write("#!/usr/bin/env bash\n")
        f.write("set -euo pipefail\n\n")
        f.write(f'cd "{REPO_ROOT}"\n\n')
        f.write(" ".join(f'"{part}"' for part in command_parts) + "\n")

    run_script.chmod(0o755)

    return run_script


def confirm(question: str) -> bool:
    """Ask a yes/no question, returning whether the answer was yes.

    Parameters
    ----------
    question : str
        The question, ending with its "[y/N]" choices.

    Returns
    -------
    bool
        True only if the answer is "y", in any case; False without an
        interactive stdin, e.g. in CI.
    """
    try:
        return input(question).strip().lower() == "y"
    except EOFError:
        return False


def maybe_run_local_campaign(run_script: Path, *, yes: bool) -> None:
    """
    Ask whether to run the generated local benchmark campaign.

    Parameters
    ----------
    run_script : pathlib.Path
        Path to the generated local run script.
    yes : bool
        If ``True``, skip confirmation and run immediately.
    """
    if not yes and not confirm("\nProceed with local execution? [y/N] "):
        print("\nLocal campaign generated, execution skipped.")
        return

    subprocess.run(["bash", str(run_script)], cwd=REPO_ROOT, check=True)


def main() -> None:
    """Parse CLI arguments and create the requested benchmark campaign."""
    config_parser = argparse.ArgumentParser(add_help=False)
    config_parser.add_argument("--configfile")
    config_args, _ = config_parser.parse_known_args()

    config = load_configfile(config_args.configfile)
    defaults = flatten_config(config)

    parser = build_parser(defaults)
    cli_args = parser.parse_args()
    args = merge_cli_with_defaults(cli_args, defaults)

    if not args.campaign:
        parser.error("--campaign is required unless provided in --configfile")

    if args.notify is not None and (
        not isinstance(args.notify, list)
        or not all(isinstance(email, str) for email in args.notify)
    ):
        parser.error("--notify must be a list of email addresses")

    if args.notify:
        invalid = [email for email in args.notify if not EMAIL_PATTERN.fullmatch(email)]
        if invalid:
            parser.error(f"--notify takes email addresses, not: {', '.join(invalid)}")
    if args.notify_via is None:
        args.notify_via = "email" if args.notify else None
    if args.notify_via in ("email", "both") and not args.notify:
        parser.error(f"--notify-via {args.notify_via} needs --notify email addresses")
    if args.discord_thread_id is not None:
        args.discord_thread_id = str(args.discord_thread_id)
        if not args.discord_thread_id.isdigit():
            parser.error("--discord-thread-id must be a number")
        if args.notify_via not in ("discord", "both"):
            parser.error("--discord-thread-id needs --notify-via discord or both")
    if args.notify_via == "discord" and args.notify:
        print("Ignoring --notify: --notify-via discord sends no emails.")
    if args.notify_via and args.target == "local":
        print("Ignoring the notification options: local campaigns send none.")
        args.notify_via = None
    notify_emails = args.notify if args.notify_via in ("email", "both") else None
    notify_discord = args.notify_via in ("discord", "both")
    if notify_discord and not os.environ.get(DISCORD_WEBHOOK_ENV):
        print(
            f"Note: set {DISCORD_WEBHOOK_ENV} to the Discord webhook URL "
            "before running tofu apply."
        )

    campaign_slug = slugify_campaign_name(args.campaign)
    run_id = f"{datetime.now(UTC):%Y%m%d}-{campaign_slug}"
    vm_prefix = args.vm_prefix or f"benchmark-instance-{campaign_slug}"

    if args.target == "cloud":
        campaign_dir = INFRASTRUCTURE_DIR / "benchmarks" / run_id
    else:
        campaign_dir = LOCAL_BENCHMARKS_DIR / run_id

    validate_campaign_directory(campaign_dir, args.force)

    if not args.skip_prepare:
        prepare_metadata()

    allocate_problems, create_benchmark_campaign, load_problem_metadata = (
        import_runner_utils()
    )

    problems_df = load_problem_metadata(str(METADATA_FILE))
    selected = select_problems(problems_df, args)

    timeout_seconds = None

    if args.timeout_hours is not None:
        timeout_seconds = int(args.timeout_hours * 3600)

    if args.target == "local" and timeout_seconds is None:
        selected_profiles = selected["Size"].map(
            lambda size: "long" if size == "L" else "short"
        )
        timeout_seconds = max(
            MACHINE_PROFILES[profile]["timeout_seconds"]
            for profile in selected_profiles
        )

    if args.target == "cloud":
        vm_yamls = allocate_campaign_vms(
            selected,
            allocate_problems,
            num_vms=args.num_vms,
            weight_col=args.weight_col,
            machine_profile=args.machine_type,
            zone=args.zone,
            timeout_seconds=timeout_seconds,
            years=args.years,
            solver=" ".join(args.solver_configurations),
        )

        from runner.utils.campaign import (  # pylint: disable=import-outside-toplevel
            current_git_branch,
            print_validation,
            validate_campaign,
        )
        from runner.utils.cost import (  # pylint: disable=import-outside-toplevel
            estimate_campaign_cost,
            format_estimate,
        )

        try:
            estimate = estimate_campaign_cost(vm_yamls, problems_df)
        except ValueError as e:
            sys.exit(f"ERROR: {e}")
        print(format_estimate(estimate))
        if not args.yes and not confirm("\nCreate the campaign? [y/N] "):
            print("\nCampaign not created.")
            return

        # The VMs run the checked-out branch, or main if HEAD is detached
        git_ref = current_git_branch(REPO_ROOT) or "main"

        # create_benchmark_campaign uses relative paths like ../infrastructure.
        # Run it from runner/ to preserve the existing path convention.
        old_cwd = Path.cwd()
        try:
            os.chdir(RUNNER_DIR)
            create_benchmark_campaign(
                run_id,
                vm_prefix,
                vm_yamls,
                git_ref,
                notification_emails=notify_emails,
                notify_discord=notify_discord,
                discord_thread_id=args.discord_thread_id,
            )
        finally:
            os.chdir(old_cwd)

        write_campaign_summary_csv(
            campaign_dir=campaign_dir,
            run_id=run_id,
            selected=selected,
            args=args,
            timeout_seconds=timeout_seconds,
            machine_profile=args.machine_type,
        )

        print_campaign_summary(
            run_id=run_id,
            vm_prefix=vm_prefix,
            git_ref=git_ref,
            selected=selected,
            vm_yamls=vm_yamls,
            years=args.years,
            timeout_seconds=timeout_seconds,
            machine_profile=args.machine_type,
            notification_emails=notify_emails,
            notify_discord=notify_discord,
        )

        print("\nCampaign check")
        print("==============")
        if not print_validation(*validate_campaign(campaign_dir)):
            print(
                "\nThe campaign files were written but would fail as they are. "
                "Fix the errors and regenerate with --force, or edit the files "
                "and check them again with:\n"
                "  pixi run -e runner python -m runner.utils.campaign "
                f"{campaign_dir.relative_to(REPO_ROOT)}"
            )
            sys.exit(1)
        print_next_steps(
            run_id, notification_emails=notify_emails, notify_discord=notify_discord
        )

    else:
        run_script = create_local_campaign(
            campaign_dir=campaign_dir,
            run_id=run_id,
            selected=selected,
            args=args,
            timeout_seconds=timeout_seconds,
        )

        write_campaign_summary_csv(
            campaign_dir=campaign_dir,
            run_id=run_id,
            selected=selected,
            args=args,
            timeout_seconds=timeout_seconds,
            machine_profile=args.machine_type,
        )

        print("\nLocal campaign generated")
        print("========================")
        print(f"Run ID:              {run_id}")
        print(f"Output directory:    {campaign_dir.relative_to(REPO_ROOT)}")
        print(
            f"Benchmark YAML:      {run_script.with_name('local_benchmarks.yaml').relative_to(REPO_ROOT)}"
        )
        print(f"Run script:          {run_script.relative_to(REPO_ROOT)}")
        print(
            f"Summary CSV:         {(campaign_dir / 'campaign_summary.csv').relative_to(REPO_ROOT)}"
        )
        print("\nRun locally with:")
        print(f"  bash {run_script.relative_to(REPO_ROOT)}")

        maybe_run_local_campaign(run_script, yes=args.yes)


if __name__ == "__main__":
    main()
