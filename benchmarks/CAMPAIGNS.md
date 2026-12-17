# Benchmark Campaign Creation

This repository contains tooling to create benchmark campaigns from the problem metadata.

Campaigns can target either:

- cloud execution using Google Cloud Platform VMs (currently allowed to maintainers only);
- local execution using the existing benchmark runner workflow.

The main entry point is:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py
```

The script prepares problem metadata, selects problems, and creates
either:

- a cloud campaign under `infrastructure/benchmarks/<run-id>/`; or
- a local campaign under `infrastructure/local/benchmarks/<run-id>/`.

## Execution targets

The campaign generator supports two execution targets:

| Target | Description |
|----------|-------------|
| `cloud` | Generates OpenTofu VM configuration files under `infrastructure/benchmarks/<run-id>/`. |
| `local` | Generates local run files under `infrastructure/local/benchmarks/<run-id>/`. |

The default target is:

```text
cloud
```

Override it with:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --target local
```

to launch a benchmark campaign on your local machine.

## Basic usage

Create a campaign for all problems (please do this very carefully, especially if running on the cloud):

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --campaign my-test \
  --all
```

This creates a run ID of the form:

```text
YYYYMMDD-my-test
```

## Configuration files

Campaigns can also be defined through a YAML configuration file.

A complete template is provided in:

```text
benchmarks/config.campaign.default.yaml
```

Run a campaign directly from a configuration file:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --configfile benchmarks/config.campaign.default.yaml
```

Command-line arguments always override values defined in the configuration file.

For example:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --configfile benchmarks/config.campaign.default.yaml \
  --campaign my-test \
  --timeout-hours 6
```

## Select problems

Select one or more problems by their exact `results/metadata.yaml` ID:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --campaign pypsa-eur-test \
  --problem pypsa-de-elec-2-1h pypsa-de-elec-4-1h
```

Select problems by size class:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --campaign pypsa-eur-small-medium \
  --all \
  --size S M
```

Combine a problem list with a size filter:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --campaign pypsa-eur-filtered \
  --problem pypsa-de-elec-2-1h pypsa-de-elec-4-1h \
  --size S M
```

Include metadata entries marked as skipped (due to known timeout or memory issues):

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --campaign clean-test \
  --all \
  --do-not-skip
```

## Cloud VM allocation

This section only applies to cloud campaigns.

By default, the script creates one VM per selected problem.

Use a custom number of VMs with:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --campaign packed-test \
  --all \
  --num-vms 5
```

## Cloud machine settings

By default, problems are assigned to VM profiles automatically based on their metadata size class:

| Size class | Machine profile | GCP machine type | Timeout |
| ---------- | --------------- | ---------------- | -------- |
| S, M | short | c4-standard-2 | 1 hour |
| S, M (v3) | short-v3 | c4-standard-4 | 1 hour |
| L | long | c4-highmem-16 | 24 hours |

Default zone:

```text
us-central1-a
```

When `--machine-type` is specified, all selected problems use the chosen profile regardless of their size classification.

## Timeout policy

If no timeout is provided, the script applies the default timeout policy:

```text
S/M problems: 1 hour
L problems:   24 hours
```

Override the timeout:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --campaign timeout-test \
  --all \
  --timeout-hours 6
```

## Solver and year selection

By default, the generated VM YAML files run all the following solver configurations:

```text
gurobi-default highs-default scip-default cbc-default glpk-default
```

The default solver year is:

```text
2025
```

Each solver configuration runs in its own per-solver-year pixi env, e.g. for `highs-default` in 2025:

```text
benchmark-highs-2025
```

See `runner/config/solvers.yaml` for the full registry, and `runner/config/solver_configurations.yaml`
for the available named configurations (e.g. `highs-hipo`).

Run specific solvers for one or more years:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --campaign year-test \
  --all \
  --solver-configurations cbc-default highs-default \
  --years 2024 2025
```

## Random seeds

Use `--num-seeds 3` for the official S/M campaign and `--num-seeds 1`
for L. The default is one seed. Every repetition is recorded separately
when multiple seeds are requested. The main results CSV reports median
runtime; the per-seed CSV preserves the runtime range and individual statuses.

## Campaign summary

Every generated campaign includes a:

```text
campaign_summary.csv
```

containing the problem selection, campaign configuration, solver selection,
timeout settings, allocation decisions, and metadata used to create the campaign.

## Cost estimate

Before writing the files of a cloud campaign, the script prints an estimate of its cost and asks for confirmation. For example, for two S/M problems with the default solvers and year:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --campaign example \
  --problem pypsa-de-elec-2-1h genx-3_three_zones_w_co2_capture-no_uc-3-1h
```

```text
Allocated 2 problems to 2 VMs by Num. variables:
  VM 00: 1 problem, Num. variables 569,341
  VM 01: 1 problem, Num. variables 103,506

Cost estimate
=============
Runs:                6 (3 with a past run of the same problem and solver version)
VM-hours:            1.9 expected, 6.9 if every run times out
Cost:                $0.20 expected, $0.70 if every run times out
Longest VM:          1.6 h expected, 3.4 h if every run times out
Prices:              on-demand in us-central1, checked on 2026-11-04

By machine type:
  c4-standard-2: 2 VMs, 6 runs, $0.20 expected, $0.70 if every run times out

Create the campaign? [y/N]
```

The estimate counts the runs of each VM: every solver configuration and year that is registered in `runner/config/solvers.yaml` and eligible under `runner/config/eligibility_rules.yaml` for each of its problems. A run's expected time is that of the latest past run of the same problem and solver version in `results/benchmark_results.csv`, or else the average share of the timeout the solver used on similar problems, or else its whole timeout. The worst case is every run hitting its timeout.

Each VM's hours also include its setup (booting, installing the solver environments, downloading the problems and uploading the results) and the reference benchmarks the runner runs once an hour (`reference_benchmark_interval` in `infrastructure/main.tf`). VM prices, disk cost, setup time and the time of a reference benchmark are in `runner/config/vm_costs.yaml`. Update them when Google Cloud prices change, and add the price of any new machine type: the script stops with an error for a machine type without a price. The setup and reference benchmark times are typical values measured on the campaigns of 2026, so the case in which every run times out is not a strict upper bound.

Answer `y` to create the campaign; any other answer creates nothing. Skip the question with:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --campaign my-test \
  --all \
  --yes
```

## Existing campaign directories

The script fails if the target campaign directory already exists.

Use a different campaign name, remove the existing directory, or overwrite it:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --campaign my-test \
  --all \
  --force
```

## Launching a cloud campaign

The VMs clone the repository from GitHub at the branch or tag in `run.tfvars`'s `git_ref`, which is the branch checked out when the campaign was generated (or `main` if HEAD was detached). Push that branch before launching.

After generating a cloud campaign, the script checks it and exits with an error if it would fail: VM names that GCE rejects, VM YAML files missing problems, problem fields or years, unknown solver configurations, or a `git_ref` that isn't on GitHub. It warns if the local checkout differs from what the VMs will run: uncommitted or untracked changes, a different branch, or unpushed commits.

Run the same check again before launching, e.g. after editing the generated files:

```bash
pixi run -e runner python -m runner.utils.campaign infrastructure/benchmarks/<run-id>
```

After reviewing the generated files, launch the campaign from the infrastructure directory:

```bash
cd infrastructure

tofu apply \
  -var-file benchmarks/<run-id>/run.tfvars \
  -state=states/<run-id>.tfstate
```

## Launching a local campaign

Generate a local campaign:

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --target local \
  --campaign my-local-run \
  --problem pypsa-de-elec-2-1h
```

This creates:

```text
infrastructure/local/benchmarks/<run-id>/
├── campaign_summary.csv
├── local_benchmarks.yaml
└── run_local.sh
```

By default, local campaigns ask for confirmation before execution.

The generated run script can also be executed manually:

```bash
bash infrastructure/local/benchmarks/<run-id>/run_local.sh
```

Local campaigns use the existing `runner.benchmark` CLI and execute problems sequentially.

## Example workflows

### Cloud campaign

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --configfile benchmarks/config.campaign.default.yaml \
  --campaign pypsa-de-scaling

cd infrastructure

tofu apply \
  -var-file benchmarks/<run-id>/run.tfvars \
  -state=states/<run-id>.tfstate
```

### Local campaign

```bash
pixi run -e benchmarks python benchmarks/create_benchmark_campaign.py \
  --configfile benchmarks/config.campaign.default.yaml \
  --target local \
  --campaign pypsa-de-local
```

The campaign generator creates the local benchmark files and asks whether the benchmark run should be started immediately.

### Running your own problems

To run your own problems, either locally or on the cloud, follow the steps in the appropriate section above but using a `problems.yaml` file of your own that gives the details (metadata) and URL/path of each problem.
Here is a small example:

```yaml
problems:
  genx-3_three_zones_w_co2_capture-no_uc-3-1h:
    # Size classification
    Size: M
    # URL of the problem (needed for cloud runs)
    URL: https://storage.googleapis.com/solver-benchmarks/instances/genx-3_three_zones_w_co2_capture-no_uc-3-1h.lp.gz
    # ALTERNATIVELY, for local runs, you can also give a local path
    Path: tests/sample_benchmarks/sample_lp.lp
```

You can quickly try running your own problem locally on our supported set of solvers by following the [instructions in the root README](../README.md#running-supported-solvers-on-problems).

### Running other solvers

To run either our problems, or your own (see the previous section), on a solver that we do not yet support, see [Adding a New Solver](../runner/SOLVERS.md#adding-a-new-solver). Please reach out to us (or open an issue) if you would like more details, or any help with this.

## Checking the objective values

After a campaign, check that the solvers agree on the objective value of each problem:

```sh
pixi run -e benchmarks python tests/check_objectives.py --output objective_check.csv
```

It reads `results/benchmark_results.csv` and the problem classes in `results/metadata.yaml`, and flags the "ok" runs whose objective differs from the other solvers' by more than a relative tolerance (`--lp-tol`, default 1e-5, and `--milp-tol`, default 1e-3). Problems that only one solver solved are reported but not flagged; if two solvers disagree, both are flagged. `--fail-on-flag` makes it exit with 1 when a run is flagged. See the docstring of the script for the voting rules.

## Official v3 campaign

Use `config.campaign.v3-sm.yaml` for S/M and `config.campaign.v3-l.yaml`
for L. Both enable `v3: true`, strict solver-environment setup and independent
quality checks (LP objective tolerance 1e-6, MILP 1e-4). The v3 seed and resource
settings do not affect ordinary runs. All seed results are preserved; the
combined row reports the median runtime only when all seeds succeed, otherwise
it retains a failing seed. Use `--git-ref` with the frozen remote tag, `--skip-prepare` with
the frozen metadata, and the exact selected problems from the
[scheduled campaign monitor](../infrastructure/monitor/README.md).
Launch a five-VM S/M pilot, then replenish available slots up to 30 active
VMs across all batches. Complete S/M before L.
