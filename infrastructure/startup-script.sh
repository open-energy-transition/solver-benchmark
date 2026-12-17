#!/bin/bash
# Add timestamp to each line of output
log_with_timestamp() {
    while IFS= read -r line; do
        echo "$(date '+%Y-%m-%d %H:%M:%S') $line"
    done
}

# Log all output to a file
exec > >(log_with_timestamp | tee -a /var/log/startup-script.log) 2>&1
echo "Starting setup script at $(date)"
start_time=$(date +%s)


# Try to get run_id from metadata (if provided by Terraform for shared parallel runs)
RUN_ID=$(curl -s -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/attributes/run_id" 2>/dev/null || echo "")

# Get instance name (used for file naming even if using shared run_id)
INSTANCE_NAME=$(curl -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/name")

# If no run_id from metadata, generate a unique one using timestamp and instance ID
if [[ -z "${RUN_ID}" ]]; then
    TIMESTAMP=$(date +%Y%m%d_%H%M%S)
    RUN_ID="${TIMESTAMP}_${INSTANCE_NAME}"
    echo "Generated unique run ID: ${RUN_ID}"
else
    echo "Using shared run ID from Terraform: ${RUN_ID}"
fi

# Branch or tag of this repository to run, main unless set
GIT_REF=$(curl -sf -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/attributes/git_ref" 2>/dev/null || echo "")
GIT_REF=${GIT_REF:-main}

MACHINE_TYPE=$(curl -s -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/machine-type")
echo "Run ID: ${RUN_ID}"
echo "Instance: ${INSTANCE_NAME}"
echo "Machine type: ${MACHINE_TYPE##*/}"
echo "Git ref: ${GIT_REF}"

# Update and install packages
echo "Updating packages..."
apt-get -qq update
apt-get -qq install -y tmux git time curl jq build-essential cmake htop

# Install BLAS dependency
echo "Installing BLAS..."
apt-get -qq install -y libopenblas-dev

wget -qO /usr/local/bin/yq https://github.com/mikefarah/yq/releases/latest/download/yq_linux_amd64
chmod a+x /usr/local/bin/yq

# Set up Gurobi license
mkdir -p /opt/gurobi
gcloud storage cp gs://solver-benchmarks-restricted/gurobi-benchmark-40-session.lic /opt/gurobi/gurobi.lic
LICENSE_EXIT_CODE=$?

# Clone the repository
echo "Cloning repository at ${GIT_REF}..."
if git clone --depth=1 -b "${GIT_REF}" https://github.com/open-energy-transition/solver-benchmark.git; then
    echo "Commit: $(git -C solver-benchmark rev-parse HEAD)"
else
    echo "BENCHMARK_ALERT status=ER stage=setup run_id=${RUN_ID} host=${INSTANCE_NAME}"
    echo "ERROR: could not clone ${GIT_REF}, check that it is pushed to GitHub"
    exit 1
fi

# Install a global highs binary for reference runs
echo "Installing reference Highs..."
mkdir -p /opt/highs/bin
gcloud storage cp gs://solver-benchmarks/HiGHSstatic.tar.gz ./
tar -xzf HiGHSstatic.tar.gz -C /opt/highs/
chmod +x /opt/highs/bin/highs
/opt/highs/bin/highs --version

# Go back to root directory
cd /

# Downloading benchmark reference model
curl -L "https://storage.googleapis.com/solver-benchmarks/instances/benchmark-test-model.lp.gz" -o benchmark-test-model.lp.gz
gunzip benchmark-test-model.lp.gz

# Install pixi, which manages both the runner CLI's own dependencies
# (pyyaml, psutil, requests, pandas, typer, ...) and every per-solver-year
# env runner/benchmark.py installs at runtime (each its own pixi manifest
# under runner/envs/).
echo "Installing pixi..."
curl -fsSL https://pixi.sh/install.sh | bash
export PATH="$HOME/.pixi/bin:$PATH"
echo "Elapsed: $(($(date +%s)-start_time))s"

# Get benchmark years from instance metadata
BENCHMARK_YEARS_JSON=$(curl -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/attributes/benchmark_years")
echo "Retrieved benchmark years: ${BENCHMARK_YEARS_JSON}"

# Turn the JSON array into repeated --years flags for runner.benchmark
# (its --years option is repeatable, not a single space-separated string).
YEARS_ARGS=()
while IFS= read -r year; do
    YEARS_ARGS+=(--years "${year}")
done < <(echo "${BENCHMARK_YEARS_JSON}" | jq -r '.[]')
echo "Parsed benchmark years: ${YEARS_ARGS[*]}"

# Get benchmark filename from instance metadata
BENCHMARK_FILE=$(curl -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/attributes/benchmark_file")
echo "Using benchmark file: ${BENCHMARK_FILE}"

# Get reference benchmark interval from instance metadata
REFERENCE_BENCHMARK_INTERVAL=$(curl -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/attributes/reference_benchmark_interval")
echo "Reference benchmark interval: ${REFERENCE_BENCHMARK_INTERVAL} seconds"

# Get benchmark content
BENCHMARK_CONTENT=$(curl -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/attributes/benchmark_content")

# Write the benchmark file - preserve the exact content
echo "${BENCHMARK_CONTENT}" > "/solver-benchmark/benchmarks/${BENCHMARK_FILE}"

cd /solver-benchmark/

# Extract solver_configuration from the benchmark YAML (if present) using yq,
# to enable per-VM solver selection for multi-phase orchestration.
# We assume yq is available on the system.
SOLVER_FROM_YAML=$(printf "%s" "${BENCHMARK_CONTENT}" | yq eval '.solver_configuration // ""' - 2>/dev/null)
# Normalize: strip surrounding quotes and CR, then trim whitespace
SOLVER_FROM_YAML=$(printf "%s" "${SOLVER_FROM_YAML}" | sed -e 's/^"//' -e 's/"$//' | tr -d '\r' | xargs || true)

# Turn a possibly space-separated solver list into repeated --solver-configurations flags
SOLVER_ARGS=()
if [ -n "${SOLVER_FROM_YAML}" ]; then
    echo "Using solver from benchmark YAML: ${SOLVER_FROM_YAML}"
    for solver in ${SOLVER_FROM_YAML}; do
        SOLVER_ARGS+=(--solver-configurations "${solver}")
    done
else
    echo "No solver_configuration field in benchmark YAML, using default solver list for year"
fi

NUM_SEEDS=$(printf "%s" "${BENCHMARK_CONTENT}" | yq eval '.num_seeds // 1' -)
V3=$(printf "%s" "${BENCHMARK_CONTENT}" | yq eval '.v3 // false' -)
STRICT_SETUP=$(printf "%s" "${BENCHMARK_CONTENT}" | yq eval '.strict_setup // false' -)
QUALITY_CHECK=$(printf "%s" "${BENCHMARK_CONTENT}" | yq eval '.quality_check // false' -)
PROBLEM_IDS=$(printf "%s" "${BENCHMARK_CONTENT}" | yq eval '.problems | keys | .[]' -)
if [ -z "${PROBLEM_IDS}" ] || [ -z "${NUM_SEEDS}" ]; then
    echo "BENCHMARK_ALERT status=ER stage=setup run_id=${RUN_ID} host=${INSTANCE_NAME}"
    exit 1
fi
while IFS= read -r problem; do
    echo "BENCHMARK_ASSIGNMENT run_id=${RUN_ID} host=${INSTANCE_NAME} problem=${problem}"
done <<< "${PROBLEM_IDS}"

EXTRA_ARGS=()
if [ "${V3}" = true ]; then
    EXTRA_ARGS+=(--v3)
fi
if [ "${STRICT_SETUP}" = true ]; then
    EXTRA_ARGS+=(--strict-setup)
    if [[ -z "${SOLVER_FROM_YAML}" || " ${SOLVER_FROM_YAML} " == *" gurobi-"* ]] && [ "${LICENSE_EXIT_CODE}" -ne 0 ]; then
        echo "BENCHMARK_ALERT status=ER stage=gurobi_license run_id=${RUN_ID} host=${INSTANCE_NAME}"
        exit 1
    fi
fi

# Run runner.benchmark with our years and the run_id
echo "Starting benchmarks for years: ${YEARS_ARGS[*]} with run_id: ${RUN_ID}"
pixi run --locked -e runner python -m runner.benchmark \
    "${YEARS_ARGS[@]}" \
    -r "${REFERENCE_BENCHMARK_INTERVAL}" \
    -u "${RUN_ID}" \
    "${SOLVER_ARGS[@]}" \
    --num-seeds "${NUM_SEEDS}" \
    "${EXTRA_ARGS[@]}" \
    ./benchmarks/"${BENCHMARK_FILE}"
BENCHMARK_EXIT_CODE=$?

if [ $BENCHMARK_EXIT_CODE -ne 0 ]; then
    echo "ERROR: Benchmark failed with exit code $BENCHMARK_EXIT_CODE at $(date)"
fi

echo "Benchmark runner exited at $(date)"
echo "Elapsed: $(($(date +%s)-start_time))s"

# Result files to preserve, including partial results.
RESULTS_CSV=/solver-benchmark/results/benchmark_results.csv
SEEDS_CSV=/solver-benchmark/results/benchmark_results_seeds.csv
QUALITY_CSV=/solver-benchmark/results/solution_quality.csv
OBJECTIVE_CSV=/solver-benchmark/results/objective_quality.csv
QUALITY_EXIT_CODE=0

# ----- GCS UPLOAD CONFIGURATION -----
UPLOAD_FAILED=false
ENABLE_GCS_UPLOAD=$(curl -sf -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/attributes/enable_gcs_upload")
if [ "${ENABLE_GCS_UPLOAD}" == "true" ]; then
    GCS_BUCKET_NAME=$(curl -sf -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/attributes/gcs_bucket_name")
    echo "Using GCS bucket: ${GCS_BUCKET_NAME}"

    # Ensure gcloud is available (should be on GCP instances by default)
    if ! command -v gcloud &> /dev/null; then
        echo "Installing Google Cloud SDK..."
        apt-get install -y apt-transport-https ca-certificates gnupg curl
        echo "deb [signed-by=/usr/share/keyrings/cloud.google.gpg] https://packages.cloud.google.com/apt cloud-sdk main" | tee -a /etc/apt/sources.list.d/google-cloud-sdk.list
        curl https://packages.cloud.google.com/apt/doc/apt-key.gpg | apt-key --keyring /usr/share/keyrings/cloud.google.gpg add -
        apt-get update && apt-get install -y google-cloud-sdk
    fi

    upload_file() {
        if gcloud storage cp "$1" "$2"; then
            echo "Uploaded $1 to $2"
        else
            UPLOAD_FAILED=true
            echo "Failed to upload $1 to $2"
        fi
    }

    # Upload completed and partial results, preserving the existing GCS layout.
    upload_file "${RESULTS_CSV}" "gs://${GCS_BUCKET_NAME}/results/${RUN_ID}/${INSTANCE_NAME}-result.csv"
    if [ "${NUM_SEEDS}" -gt 1 ] || [ -f "${SEEDS_CSV}" ]; then
        upload_file "${SEEDS_CSV}" "gs://${GCS_BUCKET_NAME}/results_seeds/${RUN_ID}/${INSTANCE_NAME}-result-seeds.csv"
    fi
    # Save the solver results before running independent solution checks.
    if [ "${QUALITY_CHECK}" = true ]; then
        QUALITY_INPUT="${RESULTS_CSV}"
        if [ "${NUM_SEEDS}" -gt 1 ]; then
            QUALITY_INPUT="${SEEDS_CSV}"
        fi
        if [ -f "${QUALITY_INPUT}" ] && \
            PYTHONPATH="/solver-benchmark${PYTHONPATH:+:${PYTHONPATH}}" \
            pixi run --locked --manifest-path runner/envs/benchmark-highs-2026/pixi.toml \
            python -m runner.utils.solution_quality campaign \
            ./benchmarks/"${BENCHMARK_FILE}" "${QUALITY_INPUT}" runner/solutions "${QUALITY_CSV}" && \
            pixi run --locked -e runner python tests/check_objectives.py "${QUALITY_INPUT}" \
            --metadata ./benchmarks/"${BENCHMARK_FILE}" --lp-tol 1e-6 --milp-tol 1e-4 \
            --output "${OBJECTIVE_CSV}"; then
            if grep -Eq ',(outlier|disagree_no_majority)[[:space:]]*$' "${OBJECTIVE_CSV}" ||
                grep -Eq ',(unavailable|objective_mismatch),' "${QUALITY_CSV}"; then
                echo "BENCHMARK_QUALITY run_id=${RUN_ID} host=${INSTANCE_NAME}"
            fi
        else
            QUALITY_EXIT_CODE=1
            echo "BENCHMARK_ALERT status=ER stage=solution_quality run_id=${RUN_ID} host=${INSTANCE_NAME}"
        fi
        upload_file "${QUALITY_CSV}" "gs://${GCS_BUCKET_NAME}/solution_quality/${RUN_ID}/${INSTANCE_NAME}-quality.csv"
        upload_file "${OBJECTIVE_CSV}" "gs://${GCS_BUCKET_NAME}/solution_quality/${RUN_ID}/${INSTANCE_NAME}-objectives.csv"
    fi

    COMPRESSED_DIR="/tmp/compressed_benchmark_files"
    mkdir -p "${COMPRESSED_DIR}/logs" "${COMPRESSED_DIR}/solutions"

    # Compress all log and solution files in parallel, straight from where
    # the runner wrote them, so the disk never holds a second uncompressed
    # copy. Gurobi logs go to the restricted bucket, so keep them in their
    # own folder.
    echo "Compressing log and solution files..."
    mkdir -p "${COMPRESSED_DIR}/logs-restricted"
    compress_into() {
        local destination=$1
        shift
        (set -o pipefail; find "$@" -type f -print0 \
            | xargs -0 -r -P "$(nproc)" -I {} \
                sh -c 'gzip -c "$1" > "$2/$(basename "$1").gz"' _ {} "${destination}") \
            || { UPLOAD_FAILED=true; echo "Failed to compress some files into ${destination}"; }
    }
    compress_into "${COMPRESSED_DIR}/logs" /solver-benchmark/runner/logs/ -name "*.log" ! -name "*gurobi*"
    compress_into "${COMPRESSED_DIR}/logs-restricted" /solver-benchmark/runner/logs/ -name "*.log" -name "*gurobi*"
    compress_into "${COMPRESSED_DIR}/solutions" /solver-benchmark/runner/solutions/ -name "*.sol"

    # Upload each folder with one call, which uploads its files in parallel
    upload_folder() {
        local folder=$1 destination=$2
        if [ -z "$(ls -A "${folder}")" ]; then
            echo "No files to upload to ${destination}"
        elif gcloud storage cp "${folder}/*" "${destination}/"; then
            echo "Uploaded $(ls "${folder}" | wc -l) files to ${destination}"
        else
            UPLOAD_FAILED=true
            echo "Failed to upload files to ${destination}"
        fi
    }
    upload_folder "${COMPRESSED_DIR}/logs" "gs://${GCS_BUCKET_NAME}/logs/${RUN_ID}"
    upload_folder "${COMPRESSED_DIR}/logs-restricted" "gs://${GCS_BUCKET_NAME}-restricted/logs/${RUN_ID}"
    upload_folder "${COMPRESSED_DIR}/solutions" "gs://${GCS_BUCKET_NAME}/solutions/${RUN_ID}"

    # Compress and upload the startup script log
    echo "Processing startup script log..."
    STARTUP_LOG_FILE="/var/log/startup-script.log"
    if [ -f "${STARTUP_LOG_FILE}" ]; then
        STARTUP_LOG_FILENAME="${INSTANCE_NAME}-startup-script.log.gz"
        COMPRESSED_STARTUP_LOG="${COMPRESSED_DIR}/${STARTUP_LOG_FILENAME}"

        echo "Compressing ${STARTUP_LOG_FILE} to ${COMPRESSED_STARTUP_LOG}..."
        gzip -c "${STARTUP_LOG_FILE}" > "${COMPRESSED_STARTUP_LOG}" || UPLOAD_FAILED=true

        upload_file "${COMPRESSED_STARTUP_LOG}" "gs://${GCS_BUCKET_NAME}/logs/${RUN_ID}/${STARTUP_LOG_FILENAME}"
    else
        UPLOAD_FAILED=true
        echo "Warning: Startup script log file not found at ${STARTUP_LOG_FILE}"
    fi

    # Clean up temporary compressed files
    rm -rf "${COMPRESSED_DIR}"
    echo "Compression and upload of all benchmark files completed"
elif [ "${ENABLE_GCS_UPLOAD}" = false ] && [ "${V3}" != true ]; then
    echo "GCS upload is disabled. Skipping upload."
else
    UPLOAD_FAILED=true
    echo "GCS upload configuration missing or disabled for v3"
fi

# ----- AUTO-DESTROY CONFIGURATION -----
if [ "$BENCHMARK_EXIT_CODE" -ne 0 ] || [ "$QUALITY_EXIT_CODE" -ne 0 ] || [ "$UPLOAD_FAILED" = true ]; then
    echo "BENCHMARK_ALERT status=ER stage=campaign_completion run_id=${RUN_ID} host=${INSTANCE_NAME}"
    echo "Benchmark or artifact collection failed; retaining VM for recovery."
    exit 1
fi

if [ "${ENABLE_GCS_UPLOAD}" = true ]; then
    echo "BENCHMARK_VM_COMPLETE run_id=${RUN_ID} host=${INSTANCE_NAME}"
fi

AUTO_DESTROY=$(curl -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/attributes/auto_destroy_vm")
if [ "${AUTO_DESTROY}" == "true" ]; then
    echo "Auto-destroy is enabled. VM will be destroyed after script completion."

    INSTANCE_NAME=$(curl -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/name")
    PROJECT_ID=$(curl -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/attributes/project_id")
    ZONE=$(curl -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/attributes/zone")

    echo "Preparing to destroy instance: ${INSTANCE_NAME} in zone: ${ZONE}, project: ${PROJECT_ID}"

    # Schedule deletion to happen after this script finishes
    nohup bash -c "sleep 30 && curl -X DELETE \
      -H 'Authorization: Bearer $(curl -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token | jq -r .access_token)' \
      -H 'Content-Type: application/json' \
      https://compute.googleapis.com/compute/v1/projects/${PROJECT_ID}/zones/${ZONE}/instances/${INSTANCE_NAME} \
      > /var/log/self-destruct.log 2>&1" &

    echo "VM self-destruct scheduled. Will execute in 30 seconds."
    echo "Benchmark completed successfully at $(date)"
else
    echo "Auto-destroy is disabled. VM will remain running."
    echo "Benchmark completed successfully at $(date)"
fi
