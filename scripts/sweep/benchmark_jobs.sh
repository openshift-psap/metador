#!/usr/bin/env bash
# Internal GuideLLM Job executor; invoked by sweep.engine only.
# Usage: scripts/sweep/benchmark_jobs.sh --experiments-dir <directory> --name <name> [--dry-run]
#   --dry-run: print Job YAML without applying

set -euo pipefail

benchmark_helper() {
    python3 "${REPO_ROOT}/scripts/sweep/benchmark_helpers.py" "$@"
}

# Retry transport/API availability failures, never permanent authorization errors.
# Run-specific apply identities make repeated creation requests idempotent.
kubectl() {
    local attempt=0 stderr_file status output request_timeout=30s
    # Watch commands already carry an explicit rollout/Job deadline.
    for argument in "$@"; do
        if [[ "$argument" == rollout || "$argument" == wait ]]; then request_timeout=0; fi
    done
    stderr_file=$(mktemp)
    while true; do
        status=0
        output=$(command kubectl --request-timeout="$request_timeout" "$@" 2>"$stderr_file") || status=$?
        if [[ "$status" -eq 0 ]]; then
            cat "$stderr_file" >&2
            [[ -z "$output" ]] || printf '%s\n' "$output"
            rm -f "$stderr_file"
            return 0
        fi
        if (( attempt + 1 >= ${API_RETRY_ATTEMPTS:-5} )) || ! benchmark_helper transient-api-error "$stderr_file"; then
            cat "$stderr_file" >&2
            rm -f "$stderr_file"
            return "$status"
        fi
        cat "$stderr_file" >&2
        sleep "$((2 ** attempt))"
        attempt=$((attempt + 1))
    done
}

NAMESPACE="${NAMESPACE:-llm-d-sim}"
GATEWAY_SVC="${GATEWAY_SVC:-}"
SVC_PORT="${SVC_PORT:-}"
MODEL_NAME="${MODEL_NAME:-Qwen/Qwen3-0.6B}"
TOKENIZER_MODEL="${TOKENIZER_MODEL:-}"
HF_TOKEN_SECRET="${HF_TOKEN_SECRET:-}"
DYNAMO_GRAPH_DEPLOYMENT="${DYNAMO_GRAPH_DEPLOYMENT:-sim}"
GUIDELLM_IMAGE="ghcr.io/vllm-project/guidellm:v0.7.3"
RESULTS_PVC="${RESULTS_PVC:-}"
VALIDATE_GATEWAY="${VALIDATE_GATEWAY:-}"
JOB_TIMEOUT_SECONDS="${JOB_TIMEOUT_SECONDS:-}"
EPP_METRICS_PREFIX="${EPP_METRICS_PREFIX:-}"
ROLLOUT_TIMEOUT_SECONDS="${ROLLOUT_TIMEOUT_SECONDS:-600}"
VALIDATE_ROUTE="${VALIDATE_ROUTE:-}"
VALIDATE_POOL="${VALIDATE_POOL:-}"
VALIDATE_EPP_DEPLOYMENT="${VALIDATE_EPP_DEPLOYMENT:-}"
VALIDATE_CLIENT_POD="${VALIDATE_CLIENT_POD:-sim-route-client}"
VALIDATE_LOCAL_PROBE="${VALIDATE_LOCAL_PROBE:-false}"
REAL_BACKEND="${REAL_BACKEND:-false}"
REPLICA_FILTER="${REPLICA_FILTER:-}"
CONCURRENCY_FILTER="${CONCURRENCY_FILTER:-}"
DRY_RUN=false
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
BENCHMARK_PROFILES_DIR="${REPO_ROOT}/configs/benchmark-profiles"
RESULTS_BASE=""
DECODE_DEPLOYMENT=""
DYNAMO_MANAGED=false
RESTORE_REQUIRED=false
DECODE_RESET_AT_START=false
CONFIG_DIR=""
RUN_NAME=""
RUN_TIMESTAMP=""
RUN_RESULTS_DIR=""
GATEWAY_TARGET=""
GUIDELLM_AFFINITY='{}'
ACTIVE_TIMING_FILE=""
DECODE_TIMING_ACTIVE=false
BENCHMARK_TIMING_ACTIVE=false
EXPERIMENT_TIMING_ACTIVE=false

usage() {
    cat <<EOF
Usage: $(basename "$0") --experiments-dir <directory> --name <name> [--dry-run]

Run all <replica>r-<concurrency>c.yaml experiment manifests directly inside the
specified directory. Subdirectories are not searched.

Options:
  --experiments-dir <directory>
             Directory containing the experiment manifests to execute (required).
  --name <name>
             User any name that define this experiment such as epp-no-plugins,
             epp-cheap-only, epp-default  or anything you want to name the test run (required).
             Input is used as the result directory name under
             results/<namespace>/<name>/.
             Results are placed in a timestamped subdirectory beneath it.
             Each experiment directory includes pod-resource-usage.csv with
             EPP and decode CPU and memory samples.

  --namespace <name>
             Kubernetes namespace. Default: llm-d-sim.
  --gateway-svc <address>
             GuideLLM target service hostname. Default:
             sim-epp.<namespace>.svc.cluster.local.
  --svc-port <port>
             GuideLLM target service port. Default: 8000.
  --model-name <name>
             Backend model name. Default: Qwen/Qwen3-0.6B.
  --dynamo-graph-deployment <name>
             DynamoGraphDeployment name. Default: sim.

  --dry-run  Print the generated Kubernetes Job manifests without applying them.
  --validate-gateway <name> Require Gateway/HTTPRoute and streaming validation before each test.
  --job-timeout-seconds <seconds> Job deadline. Default: twice benchmark duration.
  --rollout-timeout-seconds <seconds> Model rollout deadline. Default: 600.
  --replicas <comma-separated values> Select replica counts.
  --concurrencies <comma-separated values> Select concurrency values.

  -h, --help Show this help message.

Example:
  $(basename "$0") --experiments-dir /path/to/generated/experiments --name epp-default
  $(basename "$0") --experiments-dir /path/to/generated/experiments \\
    --name epp-default --namespace dynamo-sim \\
    --gateway-svc inference-gateway-istio.dynamo-sim.svc.cluster.local \\
    --svc-port 80 --model-name Qwen/Qwen3-0.6B \\
    --dynamo-graph-deployment dynamo-sim --validate-gateway inference-gateway
  $(basename "$0") --experiments-dir /path/to/generated/experiments \\
    --name dynamo-gpu --namespace dynamo-gpu \\
    --gateway-svc inference-gateway-istio.dynamo-gpu.svc.cluster.local \\
    --svc-port 80 \\
    --model-name Qwen/Qwen3-0.6B --dynamo-graph-deployment dynamo-gpu


EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --validate-gateway|--job-timeout-seconds|--rollout-timeout-seconds|--replicas|--concurrencies)
            [[ $# -ge 2 && -n "${2:-}" && "${2:-}" != -* ]] || exit 2
            case "$1" in
                --validate-gateway) VALIDATE_GATEWAY="$2" ;;
                --job-timeout-seconds) JOB_TIMEOUT_SECONDS="$2" ;;
                --rollout-timeout-seconds) ROLLOUT_TIMEOUT_SECONDS="$2" ;;
                --replicas) REPLICA_FILTER="$2" ;;
                --concurrencies) CONCURRENCY_FILTER="$2" ;;
            esac
            shift
            ;;
        --dry-run)
            DRY_RUN=true
            ;;
        --experiments-dir)
            if [[ -n "${CONFIG_DIR}" ]]; then
                echo "--experiments-dir may only be specified once." >&2
                usage >&2
                exit 2
            fi
            if [[ $# -lt 2 || -z "${2:-}" || "${2:-}" == -* ]]; then
                echo "--experiments-dir requires a directory." >&2
                usage >&2
                exit 2
            fi
            CONFIG_DIR="$2"
            shift
            ;;
        --name)
            if [[ -n "${RUN_NAME}" ]]; then
                echo "--name may only be specified once." >&2
                usage >&2
                exit 2
            fi
            if [[ $# -lt 2 || -z "${2:-}" || "${2:-}" == -* ]]; then
                echo "--name requires a value." >&2
                usage >&2
                exit 2
            fi
            RUN_NAME="$2"
            shift
            ;;
        --namespace)
            [[ $# -ge 2 && -n "${2:-}" && "${2:-}" != -* ]] || {
                echo "--namespace requires a value." >&2
                usage >&2
                exit 2
            }
            NAMESPACE="$2"
            shift
            ;;
        --namespace=*)
            NAMESPACE="${1#*=}"
            ;;
        --gateway-svc)
            [[ $# -ge 2 && -n "${2:-}" && "${2:-}" != -* ]] || {
                echo "--gateway-svc requires a value." >&2
                usage >&2
                exit 2
            }
            GATEWAY_SVC="$2"
            shift
            ;;
        --gateway-svc=*)
            GATEWAY_SVC="${1#*=}"
            ;;
        --svc-port)
            [[ $# -ge 2 && -n "${2:-}" && "${2:-}" != -* ]] || {
                echo "--svc-port requires a value." >&2
                usage >&2
                exit 2
            }
            SVC_PORT="$2"
            shift
            ;;
        --svc-port=*)
            SVC_PORT="${1#*=}"
            ;;
        --model-name)
            [[ $# -ge 2 && -n "${2:-}" && "${2:-}" != -* ]] || {
                echo "--model-name requires a value." >&2
                usage >&2
                exit 2
            }
            MODEL_NAME="$2"
            shift
            ;;
        --model-name=*)
            MODEL_NAME="${1#*=}"
            ;;
        --dynamo-graph-deployment)
            [[ $# -ge 2 && -n "${2:-}" && "${2:-}" != -* ]] || {
                echo "--dynamo-graph-deployment requires a value." >&2
                usage >&2
                exit 2
            }
            DYNAMO_GRAPH_DEPLOYMENT="$2"
            shift
            ;;
        --dynamo-graph-deployment=*)
            DYNAMO_GRAPH_DEPLOYMENT="${1#*=}"
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

if [[ -z "${CONFIG_DIR}" ]]; then
    echo "--experiments-dir is required." >&2
    usage >&2
    exit 2
fi

if [[ -z "${RUN_NAME}" ]]; then
    echo "--name is required." >&2
    usage >&2
    exit 2
fi

if [[ ! "${RUN_NAME}" =~ ^[[:alnum:]][[:alnum:]_.-]*$ ]]; then
    echo "Invalid --name value: ${RUN_NAME}" >&2
    echo "Use letters, numbers, periods, underscores, or hyphens; start with a letter or number." >&2
    exit 2
fi

if [[ -z "${NAMESPACE}" ]]; then
    echo "--namespace cannot be empty." >&2
    exit 2
fi

if [[ -z "${MODEL_NAME}" ]]; then
    echo "--model-name cannot be empty." >&2
    exit 2
fi
TOKENIZER_MODEL="${TOKENIZER_MODEL:-${MODEL_NAME}}"

if [[ -z "${DYNAMO_GRAPH_DEPLOYMENT}" ]]; then
    echo "--dynamo-graph-deployment cannot be empty." >&2
    exit 2
fi

if [[ ! -d "${CONFIG_DIR}" ]]; then
    echo "Manifest directory does not exist: ${CONFIG_DIR}" >&2
    exit 1
fi

CONFIG_DIR="$(cd "${CONFIG_DIR}" && pwd)"
[[ "${ROLLOUT_TIMEOUT_SECONDS}" =~ ^[1-9][0-9]*$ ]] || exit 2
for filter in "$REPLICA_FILTER" "$CONCURRENCY_FILTER"; do
    [[ -z "$filter" || "$filter" =~ ^[1-9][0-9]*(,[1-9][0-9]*)*$ ]] || exit 2
done
[[ -z "${JOB_TIMEOUT_SECONDS}" || "${JOB_TIMEOUT_SECONDS}" =~ ^[1-9][0-9]*$ ]] || { echo 'Invalid Job deadline' >&2; exit 2; }
JOB_TIMEOUT_OVERRIDE="${JOB_TIMEOUT_SECONDS}"
GATEWAY_SVC="${GATEWAY_SVC:-sim-epp.${NAMESPACE}.svc.cluster.local}"
if [[ "${GATEWAY_SVC}" =~ ^(.+):([0-9]+)$ ]]; then
    embedded_svc_port="${BASH_REMATCH[2]}"
    GATEWAY_SVC="${BASH_REMATCH[1]}"
    SVC_PORT="${SVC_PORT:-${embedded_svc_port}}"
fi
SVC_PORT="${SVC_PORT:-8000}"
if [[ ! "${SVC_PORT}" =~ ^[1-9][0-9]*$ ]] || ((SVC_PORT > 65535)); then
    echo "--svc-port must be an integer from 1 through 65535: ${SVC_PORT}" >&2
    exit 2
fi
export SVC_PORT
GATEWAY_TARGET="${GATEWAY_SVC}:${SVC_PORT}"
RESULTS_BASE="${REPO_ROOT}/results/${NAMESPACE}"
RUN_TIMESTAMP="${SIM_RESULTS_TIMESTAMP:-$(date '+%Y%m%d-%H%M%S')}"
RUN_RESULTS_DIR="${RESULTS_BASE}/${RUN_NAME}/${RUN_TIMESTAMP}"
if [[ -n "${RESULTS_PVC}" ]]; then
    benchmark_helper validate-results-path "${RUN_RESULTS_DIR}" "${RESULTS_PVC_ROOT:?Set RESULTS_PVC_ROOT to the coordinator PVC mount}"
    : "${SWEEP_RUN_AS_USER:?Set SWEEP_RUN_AS_USER to the orchestrator UID}"
    if [[ ! "${SWEEP_RUN_AS_USER}" =~ ^[1-9][0-9]*$ ]]; then
        echo "SWEEP_RUN_AS_USER must be a positive numeric UID." >&2
        exit 1
    fi
    if [[ "${RESULTS_PVC_SUBPATH:-}" == /* || "/${RESULTS_PVC_SUBPATH:-}/" == */../* ]]; then
        echo "RESULTS_PVC_SUBPATH must be a relative PVC path without parent traversal." >&2
        exit 1
    fi
fi
EPP_POD_PREFIX="${GATEWAY_SVC%%.*}"
EPP_POD_PREFIX="${EPP_METRICS_PREFIX:-${EPP_POD_PREFIX}}"
RUN_ID="$(benchmark_helper run-id)"
ORCHESTRATOR_RUN_ID="${SWEEP_ORCHESTRATOR_RUN_ID:-standalone-${RUN_ID}}"
if [[ "${DRY_RUN}" == true ]]; then
    GUIDELLM_AFFINITY=$(benchmark_helper guidellm-exclusion-affinity \
        "${GUIDELLM_EXCLUDE_NODES:-[]}" "${ORCHESTRATOR_RUN_ID}")
fi

# shellcheck source=SCRIPTDIR/resource-sampling.sh

# Shared Prometheus resource collection helpers for the benchmark runners.

PROMETHEUS_URL="${PROMETHEUS_URL:-}"
PROMETHEUS_TOKEN="${PROMETHEUS_TOKEN:-}"
PROMETHEUS_QUERY_STEP="${PROMETHEUS_QUERY_STEP:-15s}"
PROMETHEUS_CPU_RATE_WINDOW="${PROMETHEUS_CPU_RATE_WINDOW:-1m}"
PROMETHEUS_INSECURE_SKIP_VERIFY="${PROMETHEUS_INSECURE_SKIP_VERIFY:-}"
MONITORING_ENABLED="${MONITORING_ENABLED:-true}"
RESOURCE_QUERY_START=""
RESOURCE_QUERY_NAMESPACE=""
RESOURCE_QUERY_DECODE_DEPLOYMENT=""
RESOURCE_QUERY_EPP_PREFIX=""
RESOURCE_QUERY_OUTPUT=""

configure_prometheus() {
    if [[ -z "${PROMETHEUS_URL}" ]]; then
        echo "The orchestrator must configure PROMETHEUS_URL and monitoring credentials." >&2
        return 1
    fi
}

prometheus_tls_arguments() {
    if [[ "${PROMETHEUS_INSECURE_SKIP_VERIFY,,}" =~ ^(1|true|yes)$ ]]; then
        printf '%s\n' "--insecure"
    fi
}

verify_resource_metrics() {
    local namespace="$1"
    local tls_arguments=()

    configure_prometheus || return 1
    mapfile -t tls_arguments < <(prometheus_tls_arguments)
    if ! PROMETHEUS_TOKEN="${PROMETHEUS_TOKEN}" \
        python3 -m sweep.telemetry \
            --url "${PROMETHEUS_URL}" \
            --namespace "${namespace}" \
            --check \
            "${tls_arguments[@]}"; then
        echo "Unable to query Prometheus resource metrics for namespace '${namespace}'." >&2
        echo "The OpenShift user requires access to the thanos-querier API, such as" >&2
        echo "the cluster-monitoring-view role." >&2
        return 1
    fi
}

start_resource_sampling() {
    local namespace="$1"
    local decode_deployment="$2"
    local epp_pod_prefix="$3"
    local output_file="$4"

    RESOURCE_QUERY_START=$(date -u '+%s')
    RESOURCE_QUERY_NAMESPACE="${namespace}"
    RESOURCE_QUERY_DECODE_DEPLOYMENT="${decode_deployment}"
    RESOURCE_QUERY_EPP_PREFIX="${epp_pod_prefix}"
    RESOURCE_QUERY_OUTPUT="${output_file}"
    echo "  Recording experiment window for Prometheus resource queries"
}

stop_resource_sampling() {
    if [[ -z "${RESOURCE_QUERY_START}" ]]; then
        return 0
    fi

    local query_end tls_arguments=() exit_code=0
    query_end=$(date -u '+%s')
    benchmark_helper telemetry-window "$RESOURCE_QUERY_OUTPUT" "$RESOURCE_QUERY_START" "$query_end"
    mapfile -t tls_arguments < <(prometheus_tls_arguments)

    PROMETHEUS_TOKEN="${PROMETHEUS_TOKEN}" \
        python3 -m sweep.telemetry \
            --url "${PROMETHEUS_URL}" \
            --namespace "${RESOURCE_QUERY_NAMESPACE}" \
            --decode-deployment "${RESOURCE_QUERY_DECODE_DEPLOYMENT}" \
            --epp-pod-prefix "${RESOURCE_QUERY_EPP_PREFIX}" \
            --start "${RESOURCE_QUERY_START}" \
            --end "${query_end}" \
            --step "${PROMETHEUS_QUERY_STEP}" \
            --rate-window "${PROMETHEUS_CPU_RATE_WINDOW}" \
            --output "${RESOURCE_QUERY_OUTPUT}" \
            "${tls_arguments[@]}" || exit_code=$?

    RESOURCE_QUERY_START=""
    RESOURCE_QUERY_NAMESPACE=""
    RESOURCE_QUERY_DECODE_DEPLOYMENT=""
    RESOURCE_QUERY_EPP_PREFIX=""
    RESOURCE_QUERY_OUTPUT=""
    return "${exit_code}"
}


discover_decode_deployment() {
    local decode_deployments=()
    local deployment_name
    local deployment_prefix="${DYNAMO_GRAPH_DEPLOYMENT}-decode"

    if kubectl get dynamographdeployment "${DYNAMO_GRAPH_DEPLOYMENT}" \
        --namespace "${NAMESPACE}" >/dev/null 2>&1; then
        DYNAMO_MANAGED=true
        while IFS= read -r deployment_name; do
            [[ -n "${deployment_name}" ]] && decode_deployments+=("${deployment_name}")
        done < <(
            kubectl get deployments \
                --namespace "${NAMESPACE}" \
                --selector "nvidia.com/dynamo-graph-deployment-name=${DYNAMO_GRAPH_DEPLOYMENT},nvidia.com/dynamo-component=decode" \
                -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}'
        )
    else
        DYNAMO_MANAGED=false
    fi

    # The prefix fallback supports llm-d and older Dynamo operator releases
    # that do not put the graph/component labels on child Deployments.
    if [[ "${#decode_deployments[@]}" -eq 0 ]]; then
        while IFS= read -r deployment_name; do
            if [[ "${deployment_name}" == "${deployment_prefix}"* ]]; then
                decode_deployments+=("${deployment_name}")
            fi
        done < <(
            kubectl get deployments \
                --namespace "${NAMESPACE}" \
                -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}'
        )
    fi

    case "${#decode_deployments[@]}" in
        0)
            echo "No decode Deployment for '${DYNAMO_GRAPH_DEPLOYMENT}' found in namespace '${NAMESPACE}'." >&2
            return 1
            ;;
        1)
            DECODE_DEPLOYMENT="${decode_deployments[0]}"
            ;;
        *)
            echo "Multiple decode Deployments for '${DYNAMO_GRAPH_DEPLOYMENT}' found in namespace '${NAMESPACE}':" >&2
            printf '  %s\n' "${decode_deployments[@]}" >&2
            return 1
            ;;
    esac
}

if [[ "${DRY_RUN}" == false ]]; then
    discover_decode_deployment
    if [[ "${MONITORING_ENABLED}" == true ]]; then
        verify_resource_metrics "${NAMESPACE}"
    fi
else
    DECODE_DEPLOYMENT="${DYNAMO_GRAPH_DEPLOYMENT}-decode* (auto-discovered during execution)"
fi

if [[ "${DYNAMO_MANAGED}" == true ]]; then
    VALIDATE_ROUTE="${VALIDATE_ROUTE:-${DYNAMO_GRAPH_DEPLOYMENT}}"
    VALIDATE_POOL="${VALIDATE_POOL:-${DYNAMO_GRAPH_DEPLOYMENT}-pool}"
    VALIDATE_EPP_DEPLOYMENT="${VALIDATE_EPP_DEPLOYMENT:-${DYNAMO_GRAPH_DEPLOYMENT}-epp}"
else
    VALIDATE_ROUTE="${VALIDATE_ROUTE:-sim}"
    VALIDATE_POOL="${VALIDATE_POOL:-sim}"
    VALIDATE_EPP_DEPLOYMENT="${VALIDATE_EPP_DEPLOYMENT:-sim-epp}"
fi

echo "=== Sim Benchmark Runner ==="
echo "Namespace:  ${NAMESPACE}"
echo "Deployment: ${DECODE_DEPLOYMENT}"
echo "DynamoGraphDeployment: ${DYNAMO_GRAPH_DEPLOYMENT}"
echo "Gateway:    ${GATEWAY_TARGET}"
echo "Service port: ${SVC_PORT}"
echo "Model:      ${MODEL_NAME}"
echo "Image:      ${GUIDELLM_IMAGE}"
echo "Config dir: ${CONFIG_DIR}"
echo "Results:    ${RUN_RESULTS_DIR}"
echo ""

# Parse an experiment and its referenced benchmark profile into Job parameters.
parse_config() {
    local file="$1"
    benchmark_helper parse-config "${file}" "${BENCHMARK_PROFILES_DIR}"
}

record_timing_event() {
    local output="$1" section="$2" event="$3"
    benchmark_helper record-timing "$output" "$section" "$event"
}

build_guidellm_affinity() {
    local deployments_file pods_file
    deployments_file=$(mktemp)
    pods_file=$(mktemp)
    kubectl get deployments \
        "${DECODE_DEPLOYMENT}" "${VALIDATE_EPP_DEPLOYMENT}" \
        --namespace "${NAMESPACE}" -o json >"${deployments_file}"
    kubectl get pods --namespace "${NAMESPACE}" -o json >"${pods_file}"
    benchmark_helper guidellm-affinity "${deployments_file}" "${pods_file}" \
        "${DECODE_DEPLOYMENT}" "${VALIDATE_EPP_DEPLOYMENT}" \
        "${ORCHESTRATOR_RUN_ID}" "${GUIDELLM_EXCLUDE_NODES:-[]}" \
        "${GUIDELLM_ALLOW_WORKER_COLOCATION:-false}"
    local status=$?
    rm -f "${deployments_file}" "${pods_file}"
    return "${status}"
}

# Generate a GuideLLM K8s Job YAML
gen_job() {
    local name="$1" concurrency_per="$2" duration_seconds="$3" stream="$4" prompt_tokens="$5" output_tokens="$6" instance_idx="$7"

    local job_name="${name}-${RUN_ID}"
    if [ "$instance_idx" -gt 0 ]; then
        job_name="${name}-${RUN_ID}-lg${instance_idx}"
    fi

    local pod_security=""
    if [[ -n "${SWEEP_RUN_AS_USER:-}" ]]; then
        pod_security="      securityContext:
        runAsNonRoot: true
        runAsUser: ${SWEEP_RUN_AS_USER}
        fsGroup: ${RESULTS_FS_GROUP:-${SWEEP_RUN_AS_USER}}"
    fi
    local hf_environment=""
    if [[ -n "$HF_TOKEN_SECRET" ]]; then
        hf_environment="        - name: HF_TOKEN
          valueFrom:
            secretKeyRef:
              name: ${HF_TOKEN_SECRET}
              key: HF_TOKEN"
    fi
    local results_subpath="$8"
    cat <<YAML
apiVersion: batch/v1
kind: Job
metadata:
  name: ${job_name}
  namespace: ${NAMESPACE}
  labels:
    app: sim-sweep
    app.kubernetes.io/managed-by: sweep-orchestrator
    experiment.psap.redhat.com/orchestrator-run-id: "${ORCHESTRATOR_RUN_ID}"
    experiment: ${name}
    run-id: "${RUN_ID}"
spec:
  backoffLimit: 0
  activeDeadlineSeconds: ${JOB_TIMEOUT_SECONDS}
  ttlSecondsAfterFinished: 3600
  template:
    metadata:
      labels:
        app: sim-sweep
        app.kubernetes.io/managed-by: sweep-orchestrator
        experiment.psap.redhat.com/orchestrator-run-id: "${ORCHESTRATOR_RUN_ID}"
        experiment.psap.redhat.com/scheduling-role: loadgen
        experiment: ${name}
        run-id: "${RUN_ID}"
      annotations:
        sidecar.istio.io/inject: "false"
    spec:
      restartPolicy: Never
${pod_security}
      affinity: ${GUIDELLM_AFFINITY}
      containers:
      - name: guidellm
        image: ${GUIDELLM_IMAGE}
        env:
        - name: GUIDELLM__LOGGING__CONSOLE_LOG_LEVEL
          value: "DEBUG"
        - name: GUIDELLM__SPEC__BACKEND
          value: '{"kind": "openai_http", "target": "http://${GATEWAY_TARGET}", "model": "${MODEL_NAME}", "stream": ${stream}, "max_tokens": ${output_tokens}, "extras": {"headers": {"X-Gateway-Model-Name": "${MODEL_NAME}"}}}'
        - name: GUIDELLM__SPEC__PROFILE
          value: '{"kind": "concurrent", "streams": [${concurrency_per}]}'
        - name: GUIDELLM__SPEC__CONSTRAINTS
          value: '[{"kind": "max_duration", "seconds": ${duration_seconds}}]'
        - name: GUIDELLM__SPEC__DATA
          value: '[{"kind": "synthetic_text", "prompt_tokens": ${prompt_tokens}, "output_tokens": ${output_tokens}}]'
        - name: GUIDELLM__SPEC__TOKENIZER
          value: '{"kind": "huggingface_auto", "model": "${TOKENIZER_MODEL}"}'
        - name: GUIDELLM__SPEC__OUTPUTS
          value: '[{"kind": "json", "path": "/results/${job_name}.json"}]'
${hf_environment}
        resources:
          requests:
            cpu: "16"
            memory: "32Gi"
          limits:
            cpu: "16"
            memory: "32Gi"
        volumeMounts:
        - name: results
          mountPath: /results
          subPath: "${results_subpath}"
      volumes:
      - name: results
        persistentVolumeClaim:
          claimName: ${RESULTS_PVC:-${DYNAMO_GRAPH_DEPLOYMENT}-orchestrator-results}
---
YAML
}

# Scale decode replicas
wait_for_decode_rollout() {
    local timeout="$1"
    local rollout_output
    local not_ready_pods=()

    if rollout_output=$(kubectl rollout status \
        "deployment/${DECODE_DEPLOYMENT}" \
        --namespace "${NAMESPACE}" \
        --timeout="${timeout}" 2>&1); then
        [[ -n "${rollout_output}" ]] && echo "${rollout_output}"
        return 0
    fi

    echo "${rollout_output}" >&2
    return 1
}

scale_replicas() {
    local replicas="$1"
    echo "  Scaling decode to ${replicas} replicas..."

    if [[ "${DYNAMO_MANAGED}" == true ]]; then
        local component_index
        component_index=$(
            kubectl get dynamographdeployment "${DYNAMO_GRAPH_DEPLOYMENT}" \
                --namespace "${NAMESPACE}" \
                -o json |
                benchmark_helper decode-component-index
        ) || return 1

        echo "  Updating ${DYNAMO_GRAPH_DEPLOYMENT} decode component to ${replicas} replicas..."
        kubectl patch dynamographdeployment "${DYNAMO_GRAPH_DEPLOYMENT}" \
            --namespace "${NAMESPACE}" \
            --type=json \
            --patch "[{\"op\":\"add\",\"path\":\"/spec/components/${component_index}/replicas\",\"value\":${replicas}}]" || return 1
    else
        kubectl scale "deployment/${DECODE_DEPLOYMENT}" \
            --replicas="${replicas}" -n "${NAMESPACE}" --timeout="${ROLLOUT_TIMEOUT_SECONDS}s" || return 1
    fi

    wait_for_decode_rollout "${ROLLOUT_TIMEOUT_SECONDS}s" || return 1
    echo "  Decode scaled to ${replicas}"

    if [[ "${replicas}" -eq 0 ]]; then
        # Rollout completion alone does not prove old pods have terminated.
        local selector
        selector=$(kubectl get deployment "${DECODE_DEPLOYMENT}" -n "${NAMESPACE}" -o json |
            benchmark_helper deployment-selector) || return 1
        [[ -n "$selector" ]] || return 1
        kubectl wait --for=delete pods -n "${NAMESPACE}" -l "$selector" --timeout="${ROLLOUT_TIMEOUT_SECONDS}s" || return 1
        echo "  Waiting 30 seconds after scaling decode to 0..."
        sleep 30
        return 0
    fi

    echo "  Waiting for EPP endpoint discovery..."
    # Gateway mode uses the stronger streaming/route gate immediately before Jobs.
    if [[ -n "${VALIDATE_GATEWAY}" ]]; then return 0; fi
    for attempt in $(seq 1 12); do
        if kubectl run ep-check-${RANDOM} --rm -i --restart=Never \
            --image=cfmanteiga/alpine-bash-curl-jq \
            --namespace="${NAMESPACE}" \
            -- curl -sf -H "X-Gateway-Model-Name: ${MODEL_NAME}" \
            "http://${GATEWAY_TARGET}/v1/models" >/dev/null 2>&1; then
            echo "  EPP endpoint validated"
            return 0
        fi
        echo "  EPP not ready yet (attempt ${attempt}/12)..."
        sleep 10
    done
    echo "Endpoint discovery failed; refusing to start a benchmark." >&2
    return 1
}

restore_replicas() {
    echo ""
    echo "Restoring ${DECODE_DEPLOYMENT} to 1 replica..."
    scale_replicas 1 || return 1
    echo "Replica count restored to 1."
}

handle_exit() {
    local exit_code=$?
    trap - EXIT
    if [[ "${DRY_RUN}" == false ]]; then
        # Never leave sibling shards running into another experiment attempt.
        if ! kubectl delete jobs -n "${NAMESPACE}" -l "app=sim-sweep,run-id=${RUN_ID}" \
            --ignore-not-found --cascade=foreground --wait=true --timeout="${ROLLOUT_TIMEOUT_SECONDS}s"; then
            exit_code=1
            touch "${RUN_RESULTS_DIR}/cleanup-failed-${RUN_ID}"
        fi
        if [[ "${exit_code}" -ne 0 ]] && ! scale_replicas 0; then
            touch "${RUN_RESULTS_DIR}/cleanup-failed-${RUN_ID}"
        fi
    fi

    if [[ "${exit_code}" -ne 0 && -n "${ACTIVE_TIMING_FILE}" ]]; then
        if [[ "${BENCHMARK_TIMING_ACTIVE}" == true ]]; then
            record_timing_event "${ACTIVE_TIMING_FILE}" benchmark failed || true
        fi
        if [[ "${DECODE_TIMING_ACTIVE}" == true ]]; then
            record_timing_event "${ACTIVE_TIMING_FILE}" decode_setup failed || true
        fi
        if [[ "${EXPERIMENT_TIMING_ACTIVE}" == true ]]; then
            record_timing_event "${ACTIVE_TIMING_FILE}" experiment failed || true
        fi
    fi

    if ! stop_resource_sampling; then
        echo "WARNING: Failed to collect Prometheus resource metrics." >&2
    fi

    if [[ "${exit_code}" -eq 0 && "${RESTORE_REQUIRED}" == true ]]; then
        if ! restore_replicas; then
            echo "WARNING: Failed to restore the replica count to 1." >&2
            exit_code=1
        fi
    elif [[ "${RESTORE_REQUIRED}" == true ]]; then
        echo "WARNING: Benchmark exited with status ${exit_code}; decode replicas will not be restored." >&2
    fi

    exit "${exit_code}"
}

if [[ "${DRY_RUN}" == false ]]; then
    trap handle_exit EXIT
fi

# Wait for all jobs with a given label to complete
wait_for_jobs() {
    local experiment="$1"
    local expected_jobs="$2"
    local wait_started=${SECONDS}
    local consecutive_api_errors=0
    local max_consecutive_api_errors=12
    local siblings_cancelled=false
    echo "  Waiting for jobs (experiment=${experiment})..."
    while true; do
        if (( SECONDS - wait_started > JOB_TIMEOUT_SECONDS + 120 )); then
            echo "Job controller did not report a terminal state within the deadline." >&2
            return 2
        fi
        local total succeeded failed jobs_json counts
        if ! jobs_json=$(kubectl get jobs \
            --namespace "${NAMESPACE}" \
            --selector "experiment=${experiment},run-id=${RUN_ID}" \
            -o json); then
            consecutive_api_errors=$((consecutive_api_errors + 1))
            if [[ "${consecutive_api_errors}" -ge "${max_consecutive_api_errors}" ]]; then
                echo "Kubernetes API remained unavailable for ${consecutive_api_errors} consecutive job-status polls." >&2
                return 1
            fi
            echo "  Kubernetes API poll failed (${consecutive_api_errors}/${max_consecutive_api_errors}); retrying in 15 seconds..." >&2
            sleep 15
            continue
        fi
        consecutive_api_errors=0

        counts=$(benchmark_helper job-counts <<< "${jobs_json}")
        read -r total succeeded failed <<< "${counts}"
        if [[ "${total}" -ne "${expected_jobs}" ]]; then
            echo "Expected ${expected_jobs} shards, found ${total}; failing the whole attempt." >&2
            return 2
        fi

        if [[ "${failed}" -gt 0 && "${siblings_cancelled}" == false ]]; then
            echo "  A shard failed; terminating sibling shards without restarting them."
            local active_job
            while read -r active_job; do
                [[ -n "$active_job" ]] || continue
                kubectl patch job "$active_job" -n "${NAMESPACE}" --type=merge \
                    -p '{"spec":{"activeDeadlineSeconds":1}}' || return 2
            done < <(benchmark_helper active-jobs <<< "${jobs_json}")
            siblings_cancelled=true
        fi
        if [[ "${total}" -gt 0 && "$((succeeded + failed))" -ge "${total}" ]]; then
            echo "  Done: ${succeeded} succeeded, ${failed} failed out of ${total}"
            [[ "${failed}" -eq 0 ]]
            return $?
        fi
        echo "  Running: $((total - succeeded - failed)) of ${total} still active..."
        sleep 15
    done
}

# Collect logs from completed jobs
# Shared simulator collection; sourced by benchmark_jobs.sh.
collect_results() {
    local experiment="$1"
    local replicas="$2"
    local concurrency="$3"
    local input_tokens="$4"
    local output_tokens="$5"
    local results_dir
    results_dir="${RUN_RESULTS_DIR}/${replicas}r-${concurrency}c-${input_tokens}it-${output_tokens}ot"
    mkdir -p "${results_dir}"

    kubectl get jobs,pods -n "${NAMESPACE}" -l "experiment=${experiment},run-id=${RUN_ID}" -o json > "${results_dir}/jobs-and-pods.json"
    for pod in $(kubectl get pods -n "${NAMESPACE}" -l "experiment=${experiment},run-id=${RUN_ID}" -o jsonpath='{.items[*].metadata.name}'); do
        echo "  Collecting logs from ${pod}..."
        kubectl logs "${pod}" -n "${NAMESPACE}" --container guidellm > "${results_dir}/${pod}.log" 2>/dev/null || true
    done
    if ! python3 -m sweep.result_artifacts "${results_dir}" "${results_dir}/jobs-and-pods.json"; then
        echo "  WARNING: Missing/invalid GuideLLM results; see result-artifacts.json." >&2
    fi
    record_pod_placement "${experiment}" "${results_dir}/pod-placement.json"
    echo "  Results saved to ${results_dir}/"
}

record_pod_placement() {
    local experiment="$1" output="$2" deployments_file pods_file
    deployments_file=$(mktemp)
    pods_file=$(mktemp)
    kubectl get deployments "${DECODE_DEPLOYMENT}" "${VALIDATE_EPP_DEPLOYMENT}" \
        --namespace "${NAMESPACE}" -o json >"${deployments_file}"
    kubectl get pods --namespace "${NAMESPACE}" -o json >"${pods_file}"
    benchmark_helper pod-placement "${deployments_file}" "${pods_file}" "${DECODE_DEPLOYMENT}" \
        "${VALIDATE_EPP_DEPLOYMENT}" "${experiment}" "${RUN_ID}" \
        "${ORCHESTRATOR_RUN_ID}" "${output}"
    local status=$?
    rm -f "${deployments_file}" "${pods_file}"
    return "${status}"
}



# Discover manifests directly inside the requested directory.
configs=()
shopt -s nullglob
for config in "${CONFIG_DIR}"/*.yaml; do
    if [[ ! "$(basename "${config}")" =~ ^[0-9]+r-[0-9]+c\.yaml$ ]]; then
        echo "Invalid experiment manifest filename: ${config}" >&2
        echo "Expected format: <replica>r-<concurrency>c.yaml" >&2
        exit 1
    fi
    configs+=("${config}")
done
shopt -u nullglob
if [[ "${#configs[@]}" -gt 0 ]]; then
    mapfile -t configs < <(printf '%s\n' "${configs[@]}" | sort -V)
fi

if [[ "${#configs[@]}" -eq 0 ]]; then
    echo "No experiment manifests found in ${CONFIG_DIR}." >&2
    echo "The orchestrator must generate the selected experiment matrix." >&2
    exit 1
fi

echo "Found ${#configs[@]} experiment configs"
echo ""

# Group by replica count for predictable execution order.
declare -A by_replicas
for config in "${configs[@]}"; do
    parsed=$(parse_config "$config")
    replicas=$(echo "$parsed" | cut -d'|' -f2)
    concurrency=$(echo "$parsed" | cut -d'|' -f3)
    [[ -z "$REPLICA_FILTER" || ",$REPLICA_FILTER," == *",$replicas,"* ]] || continue
    [[ -z "$CONCURRENCY_FILTER" || ",$CONCURRENCY_FILTER," == *",$concurrency,"* ]] || continue
    by_replicas["$replicas"]+="${config}|"
done

[[ ${#by_replicas[@]} -gt 0 ]] || { echo "No scenarios match the selected replica/concurrency values." >&2; exit 2; }

if [[ "${DRY_RUN}" == false ]]; then
    RESTORE_REQUIRED=true
    echo "Resetting any lingering decode replicas before starting experiments..."
    scale_replicas 0
    DECODE_RESET_AT_START=true
fi

for replicas in $(echo "${!by_replicas[@]}" | tr ' ' '\n' | sort -n); do
    echo "=========================================="
    echo "Replica count: ${replicas}"
    echo "=========================================="

    IFS='|' read -ra config_list <<< "${by_replicas[$replicas]}"
    for config in "${config_list[@]}"; do
        [ -z "$config" ] && continue

        parsed=$(parse_config "$config")
        IFS='|' read -r name _ concurrency concurrency_per instances duration_seconds profile_name benchmark_duration stream prompt_tokens output_tokens <<< "$parsed"
        results_dir="${RUN_RESULTS_DIR}/${replicas}r-${concurrency}c-${prompt_tokens}it-${output_tokens}ot"
        if [[ "${DRY_RUN}" == false && "${SKIP_RECORDED_SCENARIOS:-false}" == true && -f "${results_dir}/outcome.txt" ]]; then
            echo "Already recorded: ${name}; retaining its outcome without rerunning."
            continue
        fi

        echo ""
        echo "--- ${name} ---"
        echo "  Concurrency: ${concurrency} (${instances} instances × ${concurrency_per})"
        echo "  Duration: ${benchmark_duration}s per instance (no request-count cap)"
        echo "  Profile: ${profile_name} (stream=${stream}, ${prompt_tokens}→${output_tokens} tokens)"

        if [[ "${DRY_RUN}" == false ]]; then
            mkdir -p "${results_dir}"
            mkdir -p "${results_dir}/raw"
            ACTIVE_TIMING_FILE="${results_dir}/timings.json"
            EXPERIMENT_TIMING_ACTIVE=true
            record_timing_event "${ACTIVE_TIMING_FILE}" experiment started
            if [[ "${DECODE_RESET_AT_START}" == true ]]; then
                echo "  Decode is already at 0 replicas from the startup reset"
                DECODE_RESET_AT_START=false
            else
                echo "  Resetting decode deployment before the test..."
                scale_replicas 0
            fi
            DECODE_TIMING_ACTIVE=true
            record_timing_event "${ACTIVE_TIMING_FILE}" decode_setup started
            scale_replicas "${replicas}"
            record_timing_event "${ACTIVE_TIMING_FILE}" decode_setup completed
            DECODE_TIMING_ACTIVE=false
            echo "  Waiting 30 seconds before starting the test..."
            sleep 30
            GUIDELLM_AFFINITY=$(build_guidellm_affinity)
        fi

        JOB_TIMEOUT_SECONDS="${JOB_TIMEOUT_OVERRIDE:-$((benchmark_duration * 2))}"

        # Generate Jobs only after serving pods are scheduled so their nodes can
        # be excluded from GuideLLM placement.
        results_subpath=$(benchmark_helper results-subpath "${results_dir}/raw" \
            "${RESULTS_PVC_ROOT:-${RESULTS_BASE}}" "${RESULTS_PVC_SUBPATH:-results}")
        job_yaml=""
        for i in $(seq 0 $((instances - 1))); do
            job_yaml+=$(gen_job "$name" "$concurrency_per" "$duration_seconds" "$stream" "$prompt_tokens" "$output_tokens" "$i" "$results_subpath")
            job_yaml+=$'\n'
        done

        if [[ "${DRY_RUN}" == true ]]; then
            echo "$job_yaml"
        else
            if [[ -n "${CALIBRATED_STATUS_FILE:-}" ]]; then
                benchmark_helper active-scenario "${CALIBRATED_STATUS_FILE}" "$name" "${results_dir}"
            fi
            if [[ "${VALIDATE_DYNAMO:-false}" == true ]]; then
                python3 -m sweep.dynamo_validation \
                    --namespace "$NAMESPACE" --graph-deployment "$DYNAMO_GRAPH_DEPLOYMENT" \
                    --target "http://${GATEWAY_TARGET}" --model "$MODEL_NAME" \
                    --input-tokens "$prompt_tokens" --output-tokens "$output_tokens" \
                    --output "${results_dir}/route-validation.json"
            fi
            if [[ -n "${VALIDATE_GATEWAY}" ]]; then
                validation_options=(--route "$VALIDATE_ROUTE" --pool "$VALIDATE_POOL" --decode-deployment "$DECODE_DEPLOYMENT" --epp-deployment "$VALIDATE_EPP_DEPLOYMENT")
                if [[ "$VALIDATE_LOCAL_PROBE" == true ]]; then
                    validation_options+=(--local-probe)
                else
                    validation_options+=(--client-pod "$VALIDATE_CLIENT_POD")
                fi
                [[ "$REAL_BACKEND" != true ]] || validation_options+=(--real-backend)
                if ! python3 -m sweep.sim_validation check \
                    --namespace "${NAMESPACE}" --gateway "${VALIDATE_GATEWAY}" "${validation_options[@]}" \
                    --target "http://${GATEWAY_TARGET}" --model "${MODEL_NAME}" \
                    --input-tokens "${prompt_tokens}" --output-tokens "${output_tokens}" \
                    --output "${results_dir}/route-validation.json"; then
                    kubectl get gateways,httproutes,inferencepools,deployments,pods,events -n "${NAMESPACE}" -o yaml > "${results_dir}/validation-diagnostics.yaml"
                    exit 1
                fi
            fi
            printf '%s\n' "$job_yaml" > "${results_dir}/jobs.yaml"
            BENCHMARK_TIMING_ACTIVE=true
            record_timing_event "${ACTIVE_TIMING_FILE}" benchmark started
            echo "$job_yaml" | kubectl apply -n "${NAMESPACE}" -f -
            if [[ "${MONITORING_ENABLED}" == true ]]; then
                start_resource_sampling \
                    "${NAMESPACE}" "${DECODE_DEPLOYMENT}" "${EPP_POD_PREFIX}" \
                    "${results_dir}/pod-resource-usage.csv"
            fi
            job_outcome=complete
            job_exit=0
            if wait_for_jobs "$name" "$instances"; then :; else job_exit=$?; job_outcome=failed; fi
            if [[ "${job_outcome}" == complete ]]; then
                record_timing_event "${ACTIVE_TIMING_FILE}" benchmark completed
            else
                record_timing_event "${ACTIVE_TIMING_FILE}" benchmark failed
            fi
            BENCHMARK_TIMING_ACTIVE=false
            telemetry_outcome=disabled
            if [[ "${MONITORING_ENABLED}" == true ]]; then
                telemetry_outcome=complete
                if ! stop_resource_sampling; then
                    telemetry_outcome=failed
                    echo "  WARNING: Failed to collect Prometheus resource metrics for ${name}." >&2
                fi
            fi
            printf '%s\n' "$telemetry_outcome" > "${results_dir}/telemetry-outcome.txt"
            record_timing_event "${ACTIVE_TIMING_FILE}" artifact_collection started
            collect_results "$name" "$replicas" "$concurrency" "$prompt_tokens" "$output_tokens"
            # Stop surviving shards before reporting or entering another attempt.
            kubectl delete jobs -n "${NAMESPACE}" -l "experiment=${name},run-id=${RUN_ID}" \
                --ignore-not-found --cascade=foreground --wait=true --timeout="${ROLLOUT_TIMEOUT_SECONDS}s"
            record_timing_event "${ACTIVE_TIMING_FILE}" artifact_collection completed
            printf '%s\n' "${job_outcome}" > "${results_dir}/outcome.txt"
            artifact_outcome=$(cat "${results_dir}/artifact-outcome.txt")
            if [[ "${job_outcome}" == complete && "${telemetry_outcome}" != failed && "${artifact_outcome}" == complete ]]; then
                record_timing_event "${ACTIVE_TIMING_FILE}" experiment completed
            else
                record_timing_event "${ACTIVE_TIMING_FILE}" experiment failed
            fi
            EXPERIMENT_TIMING_ACTIVE=false
            ACTIVE_TIMING_FILE=""
            if [[ "${job_outcome}" == failed ]]; then
                kubectl get events -n "${NAMESPACE}" -o yaml > "${results_dir}/failure-events.yaml"
                echo "Scenario failed; health validation will gate the next test."
            fi
            if [[ "${job_outcome}" != complete || "${telemetry_outcome}" == failed || "${artifact_outcome}" != complete ]]; then
                exit 1
            fi
            if [[ "${job_exit}" -eq 2 ]]; then
                echo "Stopping because terminal Job state is unknown." >&2
                exit 1
            fi
        fi
    done
done

if [[ "${DRY_RUN}" == false && "${RESTORE_REQUIRED}" == true ]]; then
    trap - EXIT
    restore_replicas
    RESTORE_REQUIRED=false
fi

echo ""
echo "=== Sweep complete ==="
