#!/usr/bin/env bash

# Deploy, verify, precheck, or remove the maintained llm-d simulator and GPU
# environments. Each Kustomize bundle owns a dedicated namespace.

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR
readonly ROUTER_CHART="oci://ghcr.io/llm-d/charts/llm-d-router-gateway"
readonly ROUTER_CHART_VERSION="v0.11.0"
readonly READY_TIMEOUT="30m"
readonly MODEL_TIMEOUT="120m"
readonly CLEANUP_TIMEOUT="15m"
readonly GREEN=$'\033[0;32m'
readonly RED=$'\033[0;31m'
readonly RESET=$'\033[0m'

COMMAND=""
TARGET=""
DEPLOY_DIR=""
NAMESPACE=""
RELEASE=""
GATEWAY=""
DECODE=""
MODEL=""
ROUTER_VALUES=""
PHASE="initialization"
PORT_FORWARD_PID=""
WORK_DIR=""
RENDERED_MANIFEST=""

info() { printf '%s[INFO] %s%s\n' "$GREEN" "$*" "$RESET"; }
warn() { printf '[WARN] %s\n' "$*" >&2; }
error() { printf '%s[ERROR] %s%s\n' "$RED" "$*" "$RESET" >&2; }

usage() {
    cat <<'EOF'
Deploy, verify, precheck, or remove an llm-d environment.

Usage:
  ./llm-d/deploy/deployer.sh <command> <target>

Commands:
  precheck <gpu|sim>  Check local tools, APIs, RBAC, configuration, storage,
                       and GPU capacity. All checks run before failure is reported.
  deploy <gpu|sim>    Deploy and verify the environment. This does not run
                       precheck implicitly.
  verify <gpu|sim>    Verify workloads, Gateway API resources, and /v1/models.
  undeploy <gpu|sim>  Remove the Helm release and deployment namespace.

Examples:
  ./llm-d/deploy/deployer.sh precheck gpu
  ./llm-d/deploy/deployer.sh deploy sim
  ./llm-d/deploy/deployer.sh verify gpu
  ./llm-d/deploy/deployer.sh undeploy sim

Deploy prompts before replacing an existing target namespace. Reinstall and
undeploy remove that namespace and all resources in it, including the GPU model
cache PVC. A retained backing volume may still require storage-admin cleanup.
EOF
}

stop_port_forward() {
    if [[ -n "$PORT_FORWARD_PID" ]]; then
        kill "$PORT_FORWARD_PID" >/dev/null 2>&1 || true
        wait "$PORT_FORWARD_PID" >/dev/null 2>&1 || true
        PORT_FORWARD_PID=""
    fi
}

cleanup() {
    stop_port_forward
    if [[ -n "$WORK_DIR" && -d "$WORK_DIR" ]]; then
        rm -rf -- "$WORK_DIR"
    fi
}

diagnostics() {
    [[ -n "$NAMESPACE" ]] || return 0
    command -v kubectl >/dev/null 2>&1 || return 0
    kubectl get namespace "$NAMESPACE" >/dev/null 2>&1 || return 0
    kubectl get deployments,pods,services,jobs,pvc,gateway,httproute,inferencepool \
        -n "$NAMESPACE" -o wide >&2 || true
    kubectl get events -n "$NAMESPACE" --field-selector type=Warning \
        --sort-by=.lastTimestamp >&2 || true
}

on_error() {
    local status=$?
    trap - ERR
    stop_port_forward
    error "Unexpected failure during '${PHASE}' (exit ${status}, line ${BASH_LINENO[0]:-unknown})."
    error "Command: ${BASH_COMMAND:-unknown}"
    if [[ "$COMMAND" == "deploy" ]]; then
        warn "Run './llm-d/deploy/deployer.sh precheck ${TARGET}' before trying deploy again."
    fi
    diagnostics
    exit "$status"
}

trap on_error ERR
trap cleanup EXIT
trap 'error "Interrupted during ${PHASE}."; exit 130' INT TERM

fail() {
    error "$1"
    if [[ "$COMMAND" == "deploy" ]]; then
        warn "Run './llm-d/deploy/deployer.sh precheck ${TARGET}' before trying deploy again."
    fi
    diagnostics
    exit 1
}

require_command() {
    command -v "$1" >/dev/null 2>&1 || fail "Required command '$1' was not found in PATH."
}

config_value() {
    local key="$1"
    local file="$2"

    awk -v key="$key" '$1 == key ":" { print $2; exit }' "$file"
}

select_target() {
    case "$1" in
        gpu)
            TARGET="gpu"
            NAMESPACE="$(config_value NAMESPACE "${SCRIPT_DIR}/gpu/base/config.yaml")"
            RELEASE="gpu"
            GATEWAY="gpu-inference-gateway"
            DECODE="gpu-decode"
            MODEL="$(config_value MODEL_NAME "${SCRIPT_DIR}/gpu/base/config.yaml")"
            ;;
        sim)
            TARGET="sim"
            NAMESPACE="llm-d-sim"
            RELEASE="sim"
            GATEWAY="llm-d-inference-gateway"
            DECODE="sim-decode"
            MODEL="$(awk '
                /--model=/ {
                    sub(/^.*--model=/, "")
                    gsub(/"/, "")
                    print
                    exit
                }
            ' "${SCRIPT_DIR}/sim/kustomize/patch-sim-decode.yaml")"
            ;;
        *)
            error "Target must be 'gpu' or 'sim'; received '$1'."
            usage >&2
            exit 2
            ;;
    esac
    if [[ -z "$NAMESPACE" || ${#NAMESPACE} -gt 63 || \
        ! "$NAMESPACE" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]]; then
        error "Configured namespace '${NAMESPACE}' is not a valid Kubernetes namespace."
        exit 2
    fi
    DEPLOY_DIR="${SCRIPT_DIR}/${TARGET}"
    ROUTER_VALUES="${DEPLOY_DIR}/router-values.yaml"
}

render_manifest() {
    WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/llmd-deploy.XXXXXX")"
    RENDERED_MANIFEST="${WORK_DIR}/rendered.yaml"
    kubectl kustomize "$DEPLOY_DIR" >"$RENDERED_MANIFEST" || \
        fail "Unable to render ${DEPLOY_DIR}."
    grep -q "name: ${NAMESPACE}" "$RENDERED_MANIFEST" || \
        fail "The rendered bundle does not contain expected namespace '${NAMESPACE}'."
    info "Selected ${TARGET}: namespace=${NAMESPACE}, release=${RELEASE}, gateway=${GATEWAY}."
}

permission_allowed() {
    local verb="$1" resource="$2" scope="$3"
    local result
    if [[ "$scope" == "cluster" ]]; then
        result="$(kubectl auth can-i "$verb" "$resource" --all-namespaces 2>/dev/null)" || return 1
    else
        result="$(kubectl auth can-i "$verb" "$resource" -n "$NAMESPACE" 2>/dev/null)" || return 1
    fi
    [[ "$result" == "yes" ]]
}

precheck_permission() {
    if permission_allowed "$1" "$2" "$3"; then
        info "Permission granted: $1 $2 ($3 scope)."
        return 0
    fi
    error "Current user cannot '$1' resource '$2' ($3 scope)."
    return 1
}

check_rbac() {
    local failed=0 entry
    for entry in \
        "get namespaces cluster" "create namespaces cluster" "delete namespaces cluster" \
        "get gatewayclasses.gateway.networking.k8s.io cluster" \
        "list storageclasses.storage.k8s.io cluster" "list nodes cluster" \
        "get deployments.apps namespaced" "create deployments.apps namespaced" \
        "delete deployments.apps namespaced" "get pods namespaced" "list pods namespaced" \
        "watch pods namespaced" "get pods/log namespaced" \
        "create pods/portforward namespaced" "get services namespaced" \
        "list services namespaced" "get endpointslices.discovery.k8s.io namespaced" \
        "list endpointslices.discovery.k8s.io namespaced" "get configmaps namespaced" \
        "create configmaps namespaced" "get gateways.gateway.networking.k8s.io namespaced" \
        "create gateways.gateway.networking.k8s.io namespaced" \
        "get httproutes.gateway.networking.k8s.io namespaced" \
        "create httproutes.gateway.networking.k8s.io namespaced" \
        "get inferencepools.inference.networking.k8s.io namespaced" \
        "create inferencepools.inference.networking.k8s.io namespaced"; do
        read -r verb resource scope <<<"$entry"
        precheck_permission "$verb" "$resource" "$scope" || failed=$((failed + 1))
    done
    if [[ "$TARGET" == "gpu" ]]; then
        for entry in \
            "get persistentvolumeclaims namespaced" "create persistentvolumeclaims namespaced" \
            "delete persistentvolumeclaims namespaced" "get jobs.batch namespaced" \
            "create jobs.batch namespaced" "delete jobs.batch namespaced" \
            "get secrets namespaced" "create secrets namespaced"; do
            read -r verb resource scope <<<"$entry"
            precheck_permission "$verb" "$resource" "$scope" || failed=$((failed + 1))
        done
    fi
    (( failed == 0 ))
}

check_api() {
    local resource="$1" description="$2"
    local available_resources
    if ! available_resources="$(kubectl api-resources -o name)"; then
        error "Unable to discover Kubernetes API resources."
        return 1
    fi
    if grep -qx "$resource" <<<"$available_resources"; then
        info "${description} API is available."
        return 0
    fi
    error "${description} API is unavailable (${resource})."
    return 1
}

check_configuration() {
    local failed=0 storage_class gpu_count
    if grep -Eq 'RWX_STORAGE_CLASS|REPLACE_MODEL_SERVER_IMAGE' "$RENDERED_MANIFEST"; then
        error "The rendered manifest contains an unresolved placeholder."
        failed=$((failed + 1))
    else
        info "The rendered manifest has no unresolved placeholders."
    fi
    if [[ "$TARGET" == "gpu" ]]; then
        storage_class="$(awk '$1 == "MODEL_CACHE_STORAGE_CLASS:" { print $2; exit }' "${DEPLOY_DIR}/base/config.yaml")"
        if [[ -z "$storage_class" || "$storage_class" == "RWX_STORAGE_CLASS" ]]; then
            error "Set MODEL_CACHE_STORAGE_CLASS in ${DEPLOY_DIR}/base/config.yaml to an RWX-capable class."
            failed=$((failed + 1))
        elif kubectl get storageclass "$storage_class" >/dev/null 2>&1; then
            info "StorageClass '${storage_class}' exists; confirm it supports ReadWriteMany."
        else
            error "Configured StorageClass '${storage_class}' does not exist."
            failed=$((failed + 1))
        fi
        gpu_count="$(kubectl get nodes -o jsonpath='{range .items[*]}{.status.allocatable.nvidia\.com/gpu}{"\n"}{end}' 2>/dev/null | awk '{ total += $1 } END { print total + 0 }')"
        if (( gpu_count > 0 )); then
            info "Found ${gpu_count} allocatable NVIDIA GPU(s)."
        else
            error "No allocatable nvidia.com/gpu resources were found."
            failed=$((failed + 1))
        fi
        if grep -q 'ReadWriteMany' "$RENDERED_MANIFEST"; then
            info "The model-cache PVC requests ReadWriteMany access."
        else
            error "The model-cache PVC does not request ReadWriteMany access."
            failed=$((failed + 1))
        fi
    else
        info "Simulator image and random-mode arguments rendered successfully."
    fi
    (( failed == 0 ))
}

run_precheck() {
    local failed=0
    PHASE="${TARGET} prerequisite checks"
    if kubectl cluster-info >/dev/null 2>&1; then
        info "kubectl is available and the cluster is accessible."
    else
        error "kubectl cannot access the current cluster."
        failed=$((failed + 1))
    fi
    for command in helm curl python3; do
        if command -v "$command" >/dev/null 2>&1; then
            info "Required command '${command}' is available."
        else
            error "Required command '${command}' was not found in PATH."
            failed=$((failed + 1))
        fi
    done
    check_api gateways.gateway.networking.k8s.io "Gateway" || failed=$((failed + 1))
    check_api httproutes.gateway.networking.k8s.io "HTTPRoute" || failed=$((failed + 1))
    check_api inferencepools.inference.networking.k8s.io "InferencePool" || failed=$((failed + 1))
    check_api destinationrules.networking.istio.io "Istio DestinationRule" || failed=$((failed + 1))
    if kubectl get gatewayclass istio >/dev/null 2>&1; then
        info "GatewayClass 'istio' is available."
    else
        error "GatewayClass 'istio' is unavailable."
        failed=$((failed + 1))
    fi
    check_rbac || failed=$((failed + 1))
    check_configuration || failed=$((failed + 1))
    if helm show chart "$ROUTER_CHART" --version "$ROUTER_CHART_VERSION" >/dev/null; then
        info "llm-d router chart ${ROUTER_CHART_VERSION} is accessible."
    else
        error "Unable to fetch llm-d router chart ${ROUTER_CHART_VERSION}."
        failed=$((failed + 1))
    fi
    (( failed == 0 )) || fail "${failed} prerequisite check group(s) failed."
    info "All ${TARGET} prerequisite checks passed."
}

remove_environment() {
    if helm status "$RELEASE" -n "$NAMESPACE" >/dev/null 2>&1; then
        helm uninstall "$RELEASE" -n "$NAMESPACE" --wait --timeout "$CLEANUP_TIMEOUT"
    fi
    kubectl delete -k "$DEPLOY_DIR" --ignore-not-found --wait --timeout "$CLEANUP_TIMEOUT"
    if kubectl get namespace "$NAMESPACE" >/dev/null 2>&1; then
        kubectl delete namespace "$NAMESPACE" --wait --timeout "$CLEANUP_TIMEOUT"
    fi
}

handle_existing() {
    local choice
    kubectl get namespace "$NAMESPACE" >/dev/null 2>&1 || return 0
    warn "Namespace '${NAMESPACE}' already exists and may contain an existing deployment."
    kubectl get deployments,pods,services,jobs,pvc -n "$NAMESPACE" 2>/dev/null || true
    while true; do
        printf "Remove namespace '%s' and reinstall, or skip? [remove/skip]: " "$NAMESPACE"
        IFS= read -r choice || fail "No response received."
        case "$choice" in
            remove) remove_environment; return 0 ;;
            skip) info "Deployment skipped."; exit 0 ;;
            *) warn "Enter 'remove' or 'skip'." ;;
        esac
    done
}

wait_for_deployment() {
    kubectl rollout status "deployment/$1" -n "$NAMESPACE" --timeout "$READY_TIMEOUT"
    info "Deployment '$1' is ready."
}

gateway_service() {
    kubectl get service -n "$NAMESPACE" \
        -l "gateway.networking.k8s.io/gateway-name=${GATEWAY}" \
        -o jsonpath='{.items[0].metadata.name}'
}

verify_api() {
    local service local_port log_file
    service="$(gateway_service)"
    [[ -n "$service" ]] || fail "No Service was found for Gateway '${GATEWAY}'."
    local_port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
    log_file="${WORK_DIR}/port-forward.log"
    kubectl port-forward -n "$NAMESPACE" --address=127.0.0.1 \
        "service/${service}" "${local_port}:80" >"$log_file" 2>&1 &
    PORT_FORWARD_PID=$!
    for _ in {1..30}; do
        if curl --silent --fail --max-time 5 \
            -H "x-gateway-model-name: ${MODEL}" \
            "http://127.0.0.1:${local_port}/v1/models" >/dev/null; then
            info "Gateway API probe succeeded for model '${MODEL}'."
            stop_port_forward
            return 0
        fi
        kill -0 "$PORT_FORWARD_PID" >/dev/null 2>&1 || {
            cat "$log_file" >&2
            fail "Gateway port-forward stopped unexpectedly."
        }
        sleep 2
    done
    cat "$log_file" >&2
    fail "Gateway did not return a successful /v1/models response."
}

run_verify() {
    PHASE="${TARGET} verification"
    kubectl get namespace "$NAMESPACE" >/dev/null || fail "Namespace '${NAMESPACE}' does not exist."
    wait_for_deployment "$DECODE"
    wait_for_deployment "${RELEASE}-epp"
    wait_for_deployment "${GATEWAY}-istio"
    kubectl wait -n "$NAMESPACE" --for=condition=Programmed "gateway/${GATEWAY}" --timeout "$READY_TIMEOUT"
    kubectl get "httproute/${RELEASE}" -n "$NAMESPACE" >/dev/null
    kubectl get "inferencepool/${RELEASE}" -n "$NAMESPACE" >/dev/null
    if [[ "$TARGET" == "gpu" ]]; then
        kubectl wait -n "$NAMESPACE" --for=jsonpath='{.status.phase}'=Bound \
            pvc/llm-d-model-cache --timeout "$READY_TIMEOUT"
    fi
    verify_api
    kubectl get deployments,pods,services,gateway,httproute,inferencepool -n "$NAMESPACE" -o wide
    info "The ${TARGET} deployment is ready."
}

run_deploy() {
    PHASE="${TARGET} deployment"
    require_command helm
    require_command curl
    require_command python3
    handle_existing
    kubectl apply -k "$DEPLOY_DIR"
    if [[ "$TARGET" == "gpu" ]]; then
        if ! kubectl wait -n "$NAMESPACE" --for=condition=Complete \
            job/llm-d-model-download --timeout "$MODEL_TIMEOUT"; then
            kubectl logs -n "$NAMESPACE" job/llm-d-model-download --all-containers >&2 || true
            fail "Model pre-download did not complete."
        fi
        info "Model '${MODEL}' is available on the shared cache PVC."
    fi
    helm upgrade --install "$RELEASE" "$ROUTER_CHART" \
        --version "$ROUTER_CHART_VERSION" --namespace "$NAMESPACE" \
        --values "$ROUTER_VALUES" --wait --timeout "$READY_TIMEOUT"
    run_verify
}

run_undeploy() {
    PHASE="${TARGET} cleanup"
    require_command helm
    if ! kubectl get namespace "$NAMESPACE" >/dev/null 2>&1; then
        info "Namespace '${NAMESPACE}' does not exist; nothing to remove."
        return
    fi
    remove_environment
    kubectl get namespace "$NAMESPACE" >/dev/null 2>&1 && \
        fail "Namespace '${NAMESPACE}' still exists after cleanup."
    info "The ${TARGET} deployment and namespace were removed."
    [[ "$TARGET" == "gpu" ]] && warn "Check for a retained PersistentVolume if the StorageClass reclaim policy is Retain."
}

main() {
    (( $# == 2 )) || { usage >&2; exit 2; }
    COMMAND="$1"
    select_target "$2"
    case "$COMMAND" in
        precheck|deploy|verify|undeploy) ;;
        *) error "Unknown command '${COMMAND}'."; usage >&2; exit 2 ;;
    esac
    require_command kubectl
    render_manifest
    case "$COMMAND" in
        precheck) run_precheck ;;
        deploy) run_deploy ;;
        verify) require_command curl; require_command python3; run_verify ;;
        undeploy) run_undeploy ;;
    esac
}

main "$@"
