# Official v3 campaign monitor

The monitor runs as a Cloud Run job scheduled every ten minutes. It reads
Compute Engine instance state and Cloud Logging events, never creates, stops,
or deletes VMs. Cloud Monitoring uses the email channels in `../alerts/`.
The local computer can be off. VM launches and any recovery actions remain
manual, using separate OpenTofu state files for every batch.

## Before the first batch

Freeze the repository at a reviewed, pushed tag after the solver cutoff and
all benchmark contributions have been merged. Use the same checkout and tag
for every batch, including L. Confirm the solver versions, licenses, GCS access,
project quotas, and cost estimate. Configure billing budget email alerts
separately in Cloud Billing; cost alerts are not a spending cap.

The manifest must be generated before the first VM is launched. The command
refuses to proceed if a 2026 solver is missing or the checkout does not match
its local tag. For S/M, run from the repository root:

```bash
TAG="<frozen-v3-tag>"
PROJECT=compute-app-427709
REGION=us-central1
BUCKET=solver-benchmarks
JOB=solver-benchmark-v3-monitor
MANIFEST="gs://${BUCKET}/monitor/v3-sm.json"

pixi run -e runner python -m runner.utils.monitor manifest \
    benchmarks/config.campaign.v3-sm.yaml --git-ref "$TAG" \
    --output /tmp/v3-sm.json
gcloud storage cp /tmp/v3-sm.json "$MANIFEST" --project "$PROJECT"
```

Do not regenerate the manifest while a phase is in progress: its creation time
is the beginning of the log query. Retain the relevant Cloud Logging entries
for the full campaign (verify the log bucket retention before launch). On a
restart, reuse the existing manifest. For L, use `config.campaign.v3-l.yaml`
and a separate `v3-l.json` only after S/M results have been reconciled.

## Deploy the monitor (maintainer only)

Enable Cloud Run, Cloud Scheduler, Cloud Build and Artifact Registry as needed.
Use an existing or dedicated runtime service account with only
`roles/compute.viewer`, `roles/logging.viewer`, and read access to the manifest
object. The scheduler identity needs `roles/run.invoker` on this job only.
Do not use the benchmark VM service account or grant the monitor Compute Admin.
The deployer needs the appropriate deployment, build and service-account
permissions. No service-account keys are required.

Once these accounts and permissions have been arranged, use the following
commands from the repository root, substituting their actual email addresses:

```bash
MONITOR_SA="<monitor-service-account-email>"
SCHEDULER_SA="<scheduler-service-account-email>"
SOURCE=$(mktemp -d)
cp infrastructure/monitor/Dockerfile "$SOURCE/"
cp runner/utils/monitor.py "$SOURCE/monitor.py"

gcloud run jobs deploy "$JOB" --source "$SOURCE" \
    --project "$PROJECT" --region "$REGION" \
    --service-account "$MONITOR_SA" --tasks 1 --max-retries 0 \
    --task-timeout 8m \
    --args="--project,${PROJECT},--manifest,${MANIFEST}"

gcloud run jobs add-iam-policy-binding "$JOB" \
    --project "$PROJECT" --region "$REGION" \
    --member="serviceAccount:${SCHEDULER_SA}" --role=roles/run.invoker

gcloud run jobs execute "$JOB" --project "$PROJECT" --region "$REGION" --wait
```

Review the job logs before scheduling it. Update the existing alert deployment
in `infrastructure/alerts/` with the same project, recipients and state as
before. The new policies reuse the existing email channels. Inspect the plan
before applying it; do not create a second copy of the existing channels.

Create the schedule only after a successful manual monitor execution:

```bash
gcloud scheduler jobs create http "$JOB" \
    --project "$PROJECT" --location "$REGION" \
    --schedule='*/10 * * * *' --time-zone=UTC \
    --uri="https://run.googleapis.com/v2/projects/${PROJECT}/locations/${REGION}/jobs/${JOB}:run" \
    --http-method=POST --oauth-service-account-email="$SCHEDULER_SA" \
    --message-body='{}'
```

The job should finish before the next ten-minute tick. Pause the schedule if
monitoring is unhealthy or when the phase is complete:

```bash
gcloud scheduler jobs pause "$JOB" --project "$PROJECT" --location "$REGION"
```

For L, update the job arguments to the L manifest and resume the schedule.

## Batch operation

The `BENCHMARK_CAMPAIGN_STATE` structured log reports active VMs (all v3
batches), slots remaining out of 30, completed and pending problems, observed
run counts, critical errors, missing assignments, and quality
warnings. A problem is marked complete only after every expected solver,
release year, version and seed was observed on a VM that reported successful
artifact upload. Reconcile this with the actual GCS files before publication.

The initial S/M manifest limits suggestions to a pilot of two small LPs and
three small MILPs. Once at least one pilot VM has uploaded its results and
all four solver families have returned an `ok` result, review the quality
reports and license use. To authorize further launch recommendations, set
`pilot_only` to `false` in the existing manifest and upload it again. The
monitor then proposes new batches up to the global 30-VM limit. Do not
regenerate the manifest. The L phase assumes the pilot review is complete.

The state log contains a suggested campaign-generation command. Use it from
the frozen checkout, review the generated cost estimate and run configuration,
and execute the printed OpenTofu command yourself. Do not apply a command
from an old notification: check the latest state, confirm that no other
operator is launching VMs, and recheck actual active VMs immediately before
applying. Use a unique campaign name and state for every batch. Never reapply
an old batch state to replenish slots; auto-deleted VMs would be recreated.

The monitor sends email notices when at least five launch slots can be used
(or the remaining tail is smaller), on critical conditions, numerical warnings, and when the phase is complete.
Cloud Monitoring handles incident deduplication and email rate limiting. It withholds new launch
recommendations if there are repeated ERs from the same solver/version/year
on at least three distinct VMs, a disappeared VM with missing results, a VM
with no progress beyond its expected timeout plus margin, a VM still active
30 minutes after upload, or an active VM
whose assignment has not appeared yet. Isolated OOM and normal timeouts are
benchmark outcomes, not reasons to terminate a campaign. The current policy
also keeps incomplete VMs under review until their results are recovered or
rerun. After investigation, a maintainer can explicitly add an error group
from the `critical` list with its current `error_counts` value to
`acknowledged_errors` in the same manifest and upload it again, preserving
its original `since` and expected run keys. Three additional distinct failing
VMs trigger another hold.
It never stops a VM automatically.

The `quality_check` configuration runs an independent primal check and the
existing cross-solver objective check after uploading the solver CSVs, outside
measured runtimes.
Reports are uploaded to `solution_quality/<run-id>/`. Runtime differences
above both 10% of solver-reported time and five minutes are flagged by the
monitor. Numeric flags do not discard results or stop the campaign. Absolute
bound, constraint and integrality violations are reported as raw metrics;
final acceptance thresholds and the HiGHS dual quality API remain to be agreed
or made available. Validate the memory and disk overhead of quality checks
on the pilot, especially before L runs.

Monitor observations are advisory, subject to log-ingestion delay. The
maintainer owns the decision to launch, pause, recover or rerun. No automatic
provisioning or stopping is performed by this job.
