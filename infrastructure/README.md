# Reproducible Solver Benchmark Infrastructure

This module automates the deployment of VMs on Google Cloud Platform to run energy system model benchmarks. Each VM is provisioned based on YAML configuration files that specify the benchmarks to run.

## Prerequisites

- [OpenTofu](https://opentofu.org/docs/intro/install/) installed on your machine
- A Google Cloud Platform account with a project set up
- [gcloud CLI](https://cloud.google.com/sdk/docs/install) installed on your machine
- SSH key pair (optional, for VM access).

## Quick Start

### 1. Set up GCP Application Default Credentials

To set up Google Cloud Application Default Credentials (ADC) for local development and scripts, you can use either your own user account or a service account.

This method stores credentials in ~/.config/gcloud/application_default_credentials.json for use by Google Cloud client libraries. Opentofu will use these credentials to authenticate with GCP.

```sh
# Use your personal account, open browser to authenticate your Google account
gcloud auth application-default login

# Use a service account
gcloud auth login --quiet --force --update-adc --cred-file "$GOOGLE_APPLICATION_CREDENTIALS"
```

### 2. Create Your Benchmark Files

2.1. Create a directory for your benchmarking session in `infrastructure/benchmarks` directory

```sh
cd infrastructure
mkdir benchmarks/sample_run
```

2.2 Place your benchmark YAML files in the `benchmarks` directory. Example:

```yaml
machine-type: c4-standard-2
years:
- 2025
solver_configuration: highs-default scip-default # configurations to run; runs runner.benchmark's own defaults if omitted
problems:
  genx-3_three_zones_w_co2_capture-no_uc-3-1h:
    Problem class: LP
    Size: M
    URL: https://storage.googleapis.com/solver-benchmarks/instances/genx-3_three_zones_w_co2_capture-no_uc-3-1h.lp.gz
  Sienna_modified_RTS_GMLC_DA_sys_NetTransport_Horizon24_Day314-73-1h:
    Problem class: MILP
    Size: M
    URL: https://raw.githubusercontent.com/jump-dev/open-energy-modeling-benchmarks/main/instances/Sienna_modified_RTS_GMLC_DA_sys_NetTransport_Horizon24_Day314-868ad371df2ae99f1427c0d6f5d6af4f1c520d51224598e1dc085b0736df5955.mps.gz
```

Each entry under `problems:` is a single, specific problem instance (see `runner/utils/metadata.py`'s `load_problems`) -- there's no separate nested list for multiple sizes of the same model; each size gets its own top-level entry with a distinct ID.

### Cost tracking labels

Each benchmark VM and its boot disk get four [GCP labels](https://docs.cloud.google.com/compute/docs/labeling-resources) for filtering and grouping costs in Cloud Billing:

| Label | Value |
|-------|-------|
| `run_id` | Shared campaign run ID, provided through `run_id` or generated automatically |
| `benchmark` | Benchmark YAML key (the filename without `.yaml`), identifying the VM's assigned workload |
| `machine_type` | Machine type from the YAML, or `c4-standard-2` by default |
| `zone` | Zone from the YAML, or the `zone` variable by default |

Label values are lowercased, characters outside `a-z`, `0-9`, `_`, and `-` are replaced with `-`, and values are truncated to 63 characters. The VM's metadata and settings keep the original values.

### 3. Set Up Opentofu Variables

### OpenTofu Variables

| Variable                       | Description                                                                     | Default                                                   |
|--------------------------------|---------------------------------------------------------------------------------|-----------------------------------------------------------|
| `project_id`                   | GCP Project ID                                                                  | *Required*                                                |
| `zone`                         | GCP Zone (Will be overridden if a value is specified in the input metadata file) | europe-west4-a                                            |
| `instance_name`                | Base name for instances                                                         | benchmark-instance                                        |
| `startup_script_path`          | Path to startup script                                                          | startup-script.sh                                         |
| `enable_gcs_upload`            | Enable/disable results upload to GCS bucket                                     | true                                                      |
| `gcs_bucket_name`              | Name of the GCS bucket to upload the results                                    | solver-benchmarks                                         |
| `auto_destroy_vm`              | Enable/disable auto deletion of VM on benchmark completion                      | true                                                      |
| `reference_benchmark_interval` | Time interval in seconds to run the reference benchmark                         | 3600                                                      |
| `ssh_user`                     | SSH username                                                                    | ""                                                        |
| `ssh_key_path`                 | Path to SSH public key                                                          | ""                                                        |
| `run_id`                       | Run ID for the benchmarking session                                             | 20251106_153156_batch (calculated from current date-time) |
| `git_ref`                      | Branch or tag of this repository that the VMs clone and run                     | main                                                      |


Create a `run.tfvars` file with your GCP configuration:

```hcl
project_id = "your-gcp-project"
# This will be overridden if a value is specified in the input metadata file
zone = "europe-west4-a"

# Optional
run_id = "my_benchmark_run" # calculated from current time if not provided

# Setting enable_gcs_uploads to true results and log artifacts to `gcs`
# results are available at gs://<gcs_bucket_name>/results/<run_id>
# logs are available at 'gs://<gcs_bucket_name>/logs/<run_id>
enable_gcs_upload = true
auto_destroy_vm = false # destroys the VM after running benchmarks and uploading artifacts
benchmarks_dir = "benchmarks/sample_run"
```

### 4. Initialize OpenTofu

```bash
tofu init
```
### 5. Provision and submit your benchmarking session

```bash
tofu apply -var-file benchmarks/sample_run/run.tfvars

google_compute_instance.benchmark_instances["standard-00"]: Creating...
google_compute_instance.benchmark_instances["standard-01"]: Creating...
google_compute_instance.benchmark_instances["standard-01"]: Still creating... [10s elapsed]
google_compute_instance.benchmark_instances["standard-00"]: Still creating... [10s elapsed]
google_compute_instance.benchmark_instances["standard-01"]: Still creating... [20s elapsed]
google_compute_instance.benchmark_instances["standard-00"]: Still creating... [20s elapsed]
google_compute_instance.benchmark_instances["standard-00"]: Creation complete after 21s [id=projects/your-gcp-project/zones/europe-west4-a/instances/benchmark-instance-standard-00]
google_compute_instance.benchmark_instances["standard-01"]: Creation complete after 21s [id=projects/your-gcp-project/zones/europe-west4-a/instances/benchmark-instance-standard-01]

Apply complete! Resources: 2 added, 0 changed, 0 destroyed.

Outputs:

instance_ips = {
  "standard-00" = "34.xxx.xxx.xxx"
  "standard-01" = "34.xxx.xxx.xxx"
}
run_id = "20251106_153156_batch"
```

### 7. Monitor Your Instances

Once deployed, you'll see the IP addresses/instance FQDN of your VMs and the `run_id`
You can use this to ssh into your machines to examine the benchmark process

### 8. Destroy Infrastructure When Done

Once the benchmarks finish, by default the VM will auto delete its self. If you change `auto_destroy_vm`
to `false` in the configuration option, you can delete the whole infrastructure with:

```bash
tofu destroy -var-file benchmarks/sample_run/run.tfvars
```

## Official v3 campaign monitoring

See [the scheduled campaign monitor](monitor/README.md) for read-only GCP monitoring,
email notices, a 30-VM concurrency recommendation and manual batch launches.

## Failure Notifications

To get an email when a benchmark run on a VM ends in ER (error) or OOM (out of memory), set up the alert in [`alerts/`](alerts/main.tf) once per GCP project. It isn't part of a campaign, so it isn't created or destroyed with the VMs.

For each such run, the runner prints a line starting with `BENCHMARK_ALERT`, naming the problem, solver configuration, year, run ID and VM. The runner runs inside the VM's startup script, and the Compute Engine guest agent sends the startup script's output to Cloud Logging (the VMs have the `logging-write` scope for this; no serial port logging is needed). A log-based alert policy emails the recipients when it sees that line: at most one email every 5 minutes, however many runs fail.

Setting it up needs permission to create Cloud Monitoring alert policies and notification channels in the project (e.g. the Monitoring Editor role). If you have no application-default credentials, OpenTofu can use your gcloud login's token:

```bash
gcloud auth login
cd alerts
export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token)
tofu init
tofu apply -var project_id=<your-gcp-project> -var 'notification_emails=["you@example.org"]'
```

### Testing the alert

To check the whole path, from a VM's output to the email:

1. Set up the alert as above. It doesn't fire for log lines written before it existed.
2. Start a small VM with the same image and logging scope as the benchmark VMs, whose startup script prints an alert line:

   ```bash
   gcloud compute instances create benchmark-alert-test --project <your-gcp-project> \
     --zone europe-west4-a --machine-type e2-micro \
     --image-family debian-13 --image-project debian-cloud --scopes logging-write \
     --metadata startup-script='echo "BENCHMARK_ALERT status=ER test=vm"'
   ```

3. After a minute or two, check that the line reached Cloud Logging, under the `google_metadata_script_runner` log:

   ```bash
   gcloud logging read '"BENCHMARK_ALERT" AND resource.type="gce_instance"' \
     --project <your-gcp-project> --freshness 15m --limit 5
   ```

4. Wait a few minutes for the email.
5. Delete the VM:

   ```bash
   gcloud compute instances delete benchmark-alert-test --project <your-gcp-project> \
     --zone europe-west4-a --quiet
   ```

To try again, create a new VM rather than rebooting this one: after a reboot, the startup script reruns, but its output isn't logged again. Benchmark VMs boot only once, so this doesn't affect them.

To check only the alert policy and the email, without a VM, write a test entry to Cloud Logging:

```bash
gcloud logging write solver-benchmark-alert-test "BENCHMARK_ALERT status=ER test=policy" --project <your-gcp-project>
```

## Configuration Options

### Benchmark YAML Format

Each YAML file defines a benchmark with specific configuration:

- `machine-type`: GCP machine type to use
- `years`: Solver-version years to run
- `solver_configuration`: Space-separated solver configurations to run (optional; defaults to `default_configurations` in `runner/config/solver_configurations.yaml`)
- `problems`: Map of problem ID to `{Problem class, Size, URL}` (or `Path` instead of `URL` for a local file) -- the same flat schema as `results/metadata.yaml`

## Troubleshooting

```bash
gcloud compute ssh projects/your-gcp-project/zones/europe-west4-a/instances/benchmark-instance-standard-01
tail -f /var/log/startup-script.log # overall progress
tail -f /solver-benchmark/runner/logs/* # solver logs
tail -f /solver-benchmark/results/benchmark_results.csv # benchmark results for the VM
```
