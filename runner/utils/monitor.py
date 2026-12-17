"""Monitor benchmark VMs and campaign progress using Google Cloud logs.

The scheduled campaign monitor only reads cloud resources and emits notices.
"""

import argparse
import json
import math
import re
import shlex
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from pathlib import Path


def get_running_instances() -> list[str]:
    """List currently running GCE VM instances.

    Returns
    -------
    list[str]
        One `"<name> <zone>"` string per running instance, as reported by
        `gcloud compute instances list`. Empty if the `gcloud` call fails.
    """
    try:
        result = subprocess.run(
            [
                "gcloud",
                "compute",
                "instances",
                "list",
                "--filter=status:RUNNING",
                "--format=value(name,zone)",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip().splitlines()
    except subprocess.CalledProcessError as e:
        print(f"Error fetching instances: {e}")
        return []


def check_uptime_of_instance(instance: str) -> str:
    """SSH into one instance and report its uptime.

    Parameters
    ----------
    instance : str
        `"<name> <zone>"`, as returned by `get_running_instances`.

    Returns
    -------
    str
        `"<name>: <uptime output>"`, or `"<name>: Error - ..."` if the SSH
        command failed.
    """
    name, zone = instance.split()
    try:
        result = subprocess.run(
            [
                "gcloud",
                "compute",
                "ssh",
                name,
                "--zone",
                zone,
                "--command",
                "uptime",
                "--quiet",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return f"{name}: {result.stdout.strip()}"
    except subprocess.CalledProcessError as e:
        return f"{name}: Error - {e}"


def check_uptimes() -> None:
    """Print the uptime of every running instance, flagging likely-hung ones.

    Checks all instances from `get_running_instances` in parallel over SSH,
    and prints a summary of instances whose load average (`uptime`'s last
    field) is below 1.0 -- a proxy for "not actively running a benchmark".
    """
    instances = get_running_instances()
    print(f"There are {len(instances)} running instances")

    hung_vms = []

    # Use ThreadPoolExecutor to run uptime checks in parallel
    with ThreadPoolExecutor() as executor:
        future_to_instance = {
            executor.submit(check_uptime_of_instance, instance): instance
            for instance in instances
        }

        for future in as_completed(future_to_instance):
            instance = future_to_instance[future]
            try:
                uptime_info = future.result()
                print(uptime_info)
                if float(uptime_info.split()[-1]) < 1.0:
                    hung_vms.append(uptime_info)
            except Exception as e:
                print(f"{instance}: Exception - {e}")

    msg = "\n".join(hung_vms)
    print(f"\n{len(hung_vms)} potentially hung instances:\n{msg}")


def create_manifest(config_file: Path, git_ref: str) -> dict:
    """Freeze the expected run keys using the runner's solver registry."""
    import yaml

    from . import config, env

    campaign = yaml.safe_load(config_file.read_text())
    problems = yaml.safe_load(Path("results/metadata.yaml").read_text())["problems"]
    sizes = campaign["selection"]["size"]
    allocation = campaign["allocation"]
    solvers = allocation["solver_configurations"]
    versions = {
        str(year): env.get_registered_solver_versions(solvers, str(year))
        for year in allocation["years"]
    }
    if set(solvers) - set(versions["2026"]):
        raise ValueError("The 2026 solver registry is incomplete")
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", f"refs/tags/{git_ref}^{{commit}}"], text=True
    ).strip()
    if (
        commit
        != subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    ):
        raise ValueError("The checkout must match the frozen campaign tag")
    expected = {}
    for name, problem in problems.items():
        if problem["Size"] not in sizes or problem.get("Skip because"):
            continue
        expected[name] = [
            [solver, str(version["version"]), year, str(seed)]
            for year, registered in versions.items()
            for solver, version in registered.items()
            if config.is_solver_eligible(
                solver,
                year,
                size_category=problem["Size"],
                problem_class=problem["Problem class"],
            )
            for seed in range(
                config.get_configured_seed(solver),
                config.get_configured_seed(solver) + allocation["num_seeds"],
            )
        ]
    pilot = []
    if sizes != ["L"]:
        for kind, count in (("LP", 2), ("MILP", 3)):
            pilot.extend(
                sorted(
                    (
                        name
                        for name in expected
                        if problems[name]["Size"] == "S"
                        and problems[name]["Problem class"] == kind
                    ),
                    key=lambda name: (
                        problems[name].get("Num. variables", float("inf")),
                        name,
                    ),
                )[:count]
            )
    return {
        "prefix": "v3-l-" if sizes == ["L"] else "v3-sm-",
        "since": datetime.now(UTC).isoformat(),
        "git_ref": git_ref,
        "config_file": str(config_file),
        "expected": expected,
        "pilot": pilot,
        "pilot_only": bool(pilot),
        "acknowledged_errors": {},
    }


def _campaign_run(run_id: str, prefix: str = "v3-") -> bool:
    """Match date-prefixed campaign IDs."""
    return run_id[:8].isdigit() and run_id[8:].startswith(f"-{prefix}")


def campaign_snapshot(
    manifest: dict, instances: list[dict], entries: list[dict], now: datetime
) -> dict:
    """Reconcile expected runs with VM logs and successful uploads."""
    expected = {p: set(map(tuple, keys)) for p, keys in manifest["expected"].items()}
    active = {
        (vm["labels"]["run_id"], vm["name"]): vm
        for vm in instances
        if _campaign_run(vm.get("labels", {}).get("run_id", ""))
        and vm["status"] != "TERMINATED"
    }
    phase = {vm for vm in active if _campaign_run(vm[0], manifest["prefix"])}
    assigned, results, errors = defaultdict(set), defaultdict(set), defaultdict(set)
    uploaded, quality, successful_solvers = set(), set(), set()
    last, deadlines = {}, {}
    for entry in sorted(entries, key=lambda e: e["timestamp"]):
        message = entry.get("textPayload") or entry.get("jsonPayload", {}).get(
            "message", ""
        )
        match = re.search(r"\b(BENCHMARK_\w+) (.*)", message)
        if not match:
            continue
        marker, payload = match.groups()
        fields = dict(re.findall(r"(\w+)=([^\s]+)", payload))
        run, host = fields.get("run_id", ""), fields.get("host", "")
        if not host or not _campaign_run(run, manifest["prefix"]):
            continue
        vm = (run, host.split(".")[0])
        timestamp = datetime.fromisoformat(entry["timestamp"])
        last[vm] = timestamp
        problem = fields.get("problem")
        if problem in expected:
            assigned[vm].add(problem)
        key = tuple(fields.get(k, "") for k in ("solver", "version", "year", "seed"))
        if marker == "BENCHMARK_START":
            deadlines[vm] = timestamp + timedelta(seconds=int(fields["timeout"]) + 1200)
        elif marker == "BENCHMARK_RESULT":
            deadlines.pop(vm, None)
            if problem in expected and key in expected[problem]:
                results[vm, problem].add(key)
                if fields.get("status") == "ok":
                    successful_solvers.add(key[0])
            try:
                reported = float(fields["reported_runtime"])
                delta = abs(float(fields["runtime"]) - reported)
                if math.isfinite(delta) and delta > 300 and delta > 0.1 * abs(reported):
                    quality.add(f"runtime/{problem}")
            except (KeyError, ValueError):
                pass
        elif marker == "BENCHMARK_VM_COMPLETE":
            uploaded.add(vm)
        elif marker == "BENCHMARK_QUALITY":
            quality.add(f"{run}/{host}")
        elif marker == "BENCHMARK_ALERT" and fields.get("status") == "ER":
            errors["/".join(key[:3]) if key[0] else fields.get("stage", "setup")].add(
                vm
            )
    completed = {
        p for vm in uploaded for p in assigned[vm] if results[vm, p] >= expected[p]
    }
    observed = {p for problems in assigned.values() for p in problems}
    pending = set(expected) - observed
    incomplete = {
        p
        for vm, problems in assigned.items()
        if (
            vm in uploaded
            or (vm not in phase and now - last[vm] > timedelta(minutes=15))
        )
        for p in problems
    } - completed
    counts = {group: len(vms) for group, vms in errors.items()}
    critical = sorted(
        group
        for group, count in counts.items()
        if count - manifest.get("acknowledged_errors", {}).get(group, 0) >= 3
    )
    stalled = sorted(
        vm[1]
        for vm in phase
        if now
        > deadlines.get(
            vm,
            last.get(vm, datetime.fromisoformat(active[vm]["creationTimestamp"]))
            + timedelta(minutes=30 if vm in uploaded else 60),
        )
    )
    pilot_ready = (
        bool(completed)
        and {key[0] for keys in expected.values() for key in keys} <= successful_solvers
    )
    slots = max(0, 30 - len(active))
    candidates = sorted(pending)
    if manifest.get("pilot_only"):
        candidates = [p for p in manifest["pilot"] if p in pending]
        candidates = candidates[: max(0, 5 - len(active))]
    if critical or incomplete or stalled or phase - set(assigned):
        candidates = []
    return {
        "campaign": manifest["prefix"],
        "active": len(active),
        "slots": slots,
        "completed": len(completed),
        "total": len(expected),
        "pending": len(pending),
        "completed_runs": len(
            {(p, k) for (_, p), keys in results.items() for k in keys}
        ),
        "expected_runs": sum(map(len, expected.values())),
        "error_counts": counts,
        "critical": critical,
        "incomplete": sorted(incomplete),
        "stalled": stalled,
        "quality_warnings": sorted(quality),
        "unknown_active": len(phase - set(assigned)),
        "next_problems": candidates[:slots],
        "complete": len(completed) == len(expected),
        "pilot_ready": pilot_ready,
    }


def _gcloud(project: str, *args: str) -> str:
    """Run a read-only cloud query, failing rather than assuming zero resources."""
    return subprocess.check_output(
        ["gcloud", *args, "--project", project], text=True, timeout=120
    )


def watch_campaign(project: str, manifest: dict) -> None:
    """Print campaign state and notices consumed by Cloud Monitoring."""
    entries = json.loads(
        _gcloud(
            project,
            "logging",
            "read",
            f'resource.type="gce_instance" AND timestamp>="{manifest["since"]}" AND ("BENCHMARK_ASSIGNMENT" OR "BENCHMARK_START" OR "BENCHMARK_RESULT" OR "BENCHMARK_ALERT" OR "BENCHMARK_VM_COMPLETE" OR "BENCHMARK_QUALITY")',
            "--format=json",
        )
    )
    instances = json.loads(
        _gcloud(project, "compute", "instances", "list", "--format=json")
    )
    now = datetime.now(UTC)
    state = campaign_snapshot(manifest, instances, entries, now)
    problems = state["next_problems"]
    if problems:
        state["command"] = shlex.join(
            [
                "pixi",
                "run",
                "-e",
                "benchmarks",
                "python",
                "benchmarks/create_benchmark_campaign.py",
                "--configfile",
                manifest["config_file"],
                "--campaign",
                f"{manifest['prefix']}{now:%H%M%S}",
                "--git-ref",
                manifest["git_ref"],
                "--skip-prepare",
                "--problem",
                *problems,
            ]
        )
    print(json.dumps({"event": "BENCHMARK_CAMPAIGN_STATE", **state}), flush=True)
    if state["critical"] or state["incomplete"] or state["stalled"]:
        kind, message = "critical", "Review failures before launching more VMs."
    elif state["complete"]:
        kind, message = "complete", "All expected results and uploads observed."
    elif problems and (
        manifest.get("pilot_only") or len(problems) >= min(5, state["pending"])
    ):
        kind, message = "slots", f"{len(problems)} problems ready to launch."
    elif manifest.get("pilot_only") and (state["pilot_ready"] or not state["active"]):
        kind, message = (
            "slots",
            "Review pilot results before enabling further launches.",
        )
    else:
        kind, message = None, None
    if kind:
        print(
            json.dumps(
                {
                    "event": "BENCHMARK_CAMPAIGN_NOTICE",
                    "kind": kind,
                    "campaign": state["campaign"],
                    "message": f"{message} Active: {state['active']}/30; completed: {state['completed']}/{state['total']}",
                }
            ),
            flush=True,
        )
    if state["quality_warnings"]:
        print(
            json.dumps(
                {
                    "event": "BENCHMARK_CAMPAIGN_NOTICE",
                    "kind": "quality",
                    "campaign": state["campaign"],
                    "message": "Review numerical quality warnings.",
                }
            ),
            flush=True,
        )


def main() -> None:
    """Create a manifest or monitor it without changing cloud resources."""
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    manifest = modes.add_parser("manifest")
    manifest.add_argument("config_file", type=Path)
    manifest.add_argument("--git-ref", required=True)
    manifest.add_argument("--output", type=Path, required=True)
    watch = modes.add_parser("watch")
    watch.add_argument("--project", required=True)
    watch.add_argument("--manifest", required=True)
    args = parser.parse_args()
    if args.mode == "manifest":
        args.output.write_text(
            json.dumps(create_manifest(args.config_file, args.git_ref), indent=2) + "\n"
        )
    else:
        try:
            content = (
                _gcloud(args.project, "storage", "cat", args.manifest)
                if args.manifest.startswith("gs://")
                else Path(args.manifest).read_text()
            )
            watch_campaign(args.project, json.loads(content))
        except Exception:
            print(
                json.dumps(
                    {
                        "event": "BENCHMARK_CAMPAIGN_NOTICE",
                        "kind": "critical",
                        "campaign": args.manifest,
                        "message": "Monitor failed. Check logs.",
                    }
                ),
                flush=True,
            )
            raise


if __name__ == "__main__":
    main()
