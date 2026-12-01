#!/usr/bin/env bash

# Deploy, verify, precheck, or remove a Dynamo simulator or production
# environment. Both Kustomize bundles own their target namespace, so cleanup
# removes the namespace and every namespaced resource in it.

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR
readonly POD_READINESS_TIMEOUT="30m"
readonly CLEANUP_TIMEOUT="15m"
readonly API_WAIT_SECONDS=300
readonly MODEL_DOWNLOAD_TIMEOUT_SECONDS=7200
readonly COLOR_GREEN=$'\033[0;32m'
readonly COLOR_RED=$'\033[0;31m'
readonly COLOR_RESET=$'\033[0m'

PHASE="initialization"
COMMAND=""
DEPLOYMENT_TYPE=""
KUSTOMIZE_DIR=""
NAMESPACE=""
GRAPH_NAME=""
FRONTEND_SERVICE=""
GATEWAY_NAME=""
MODEL_NAME=""
REMOTE_SERVICE_PORT=8000
WORK_DIR=""
RENDERED_MANIFEST=""
PORT_FORWARD_PID=""
TRACKED_PV=""
ALLOCATABLE_GPU_DETECTED=false

log() {
    printf '%s[INFO] %s%s\n' "$COLOR_GREEN" "$*" "$COLOR_RESET"
}

warn() {
    printf '[WARN] %s\n' "$*" >&2
}

error() {
    printf '%s[ERROR] %s%s\n' "$COLOR_RED" "$*" "$COLOR_RESET" >&2
}

usage() {
    cat <<'EOF'
Deploy, verify, precheck, or remove a Dynamo environment.

Usage:
  ./dynamo/deploy/deployer.sh <command> <target>

Commands:
  deploy <gpu|sim>     Handle an existing deployment, deploy, and verify the
                        selected environment. Prechecks are not run implicitly.
  undeploy <gpu|sim>   Remove the selected environment and verify cleanup.
                        If it is not installed, exit successfully.
  verify <gpu|sim>     Verify the graph, pods, Istio Gateway, route, and API.
  precheck <gpu|sim>   Check cluster prerequisites, the Dynamo operator/API,
                        RBAC, and deployment configuration.

Examples:
  ./dynamo/deploy/deployer.sh precheck gpu
  ./dynamo/deploy/deployer.sh deploy sim
  ./dynamo/deploy/deployer.sh verify gpu
  ./dynamo/deploy/deployer.sh undeploy sim

When deploy finds the target namespace, it asks whether to remove and reinstall
or skip. Reinstall and undeploy delete the selected namespace and everything in
it. Use the dedicated namespaces configured by these bundles.
EOF
}

stop_port_forward() {
    if [[ -n "$PORT_FORWARD_PID" ]]; then
        kill "$PORT_FORWARD_PID" >/dev/null 2>&1 || true
        wait "$PORT_FORWARD_PID" >/dev/null 2>&1 || true
        PORT_FORWARD_PID=""
    fi
}

clean_local_state() {
    stop_port_forward
    if [[ -n "$WORK_DIR" && -d "$WORK_DIR" ]]; then
        rm -rf -- "$WORK_DIR"
    fi
}

show_diagnostics() {
    [[ -n "$NAMESPACE" ]] || return 0
    command -v kubectl >/dev/null 2>&1 || return 0
    kubectl get namespace "$NAMESPACE" >/dev/null 2>&1 || return 0
    get_resource_summary >&2 || true
    kubectl get events -n "$NAMESPACE" --field-selector type=Warning \
        --sort-by='.lastTimestamp' >&2 || true
}

warn_precheck_before_deploy() {
    if [[ "$COMMAND" == "deploy" && -n "$DEPLOYMENT_TYPE" ]]; then
        warn "Run './dynamo/deploy/deployer.sh precheck ${DEPLOYMENT_TYPE}' before running deploy again."
    fi
}

on_error() {
    local status=$?
    local line="${BASH_LINENO[0]:-unknown}"
    local command="${BASH_COMMAND:-unknown}"

    trap - ERR
    stop_port_forward
    error "Unexpected failure during phase '${PHASE}' (exit ${status}, line ${line})."
    error "Command: ${command}"
    warn_precheck_before_deploy
    show_diagnostics
    exit "$status"
}

on_signal() {
    trap - ERR
    stop_port_forward
    error "Interrupted during phase '${PHASE}'. Cluster resources were left in their current state."
    exit 130
}

trap on_error ERR
trap on_signal INT TERM
trap clean_local_state EXIT

fail_phase() {
    error "$1"
    warn_precheck_before_deploy
    show_diagnostics
    exit 1
}

require_command() {
    if ! command -v "$1" >/dev/null 2>&1; then
        fail_phase "Required command '$1' was not found in PATH."
    fi
}

set_deployment_type() {
    case "$1" in
        gpu)
            DEPLOYMENT_TYPE="gpu"
            KUSTOMIZE_DIR="${SCRIPT_DIR}/gpu"
            ;;
        sim)
            DEPLOYMENT_TYPE="sim"
            KUSTOMIZE_DIR="${SCRIPT_DIR}/sim"
            ;;
        *)
            error "Target must be 'gpu' or 'sim'; received '$1'."
            usage >&2
            exit 2
            ;;
    esac
}

render_and_inspect_manifest() {
    WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/dynamo-deploy.XXXXXX")"
    RENDERED_MANIFEST="${WORK_DIR}/rendered.yaml"

    if ! kubectl kustomize "$KUSTOMIZE_DIR" >"$RENDERED_MANIFEST"; then
        fail_phase "Unable to render ${KUSTOMIZE_DIR}."
    fi

    GRAPH_NAME="$(awk '
        $0 == "kind: DynamoGraphDeployment" { graph = 1; next }
        graph && $0 == "metadata:" { metadata = 1; next }
        graph && metadata && /^  name: / { print $2; exit }
    ' "$RENDERED_MANIFEST")"

    NAMESPACE="$(awk '
        $0 == "kind: DynamoGraphDeployment" { graph = 1; next }
        graph && $0 == "metadata:" { metadata = 1; next }
        graph && metadata && /^  namespace: / { print $2; exit }
    ' "$RENDERED_MANIFEST")"

    if [[ -z "$GRAPH_NAME" || -z "$NAMESPACE" ]]; then
        fail_phase "Could not determine the graph or namespace from the rendered manifest."
    fi

    if [[ ${#NAMESPACE} -gt 63 || \
        ! "$NAMESPACE" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]]; then
        fail_phase "Rendered namespace '${NAMESPACE}' is not a valid Kubernetes namespace name."
    fi

    GATEWAY_NAME="$(awk '
        $0 == "kind: Gateway" { gateway = 1; next }
        gateway && $0 == "metadata:" { metadata = 1; next }
        gateway && metadata && /^  name: / { print $2; exit }
    ' "$RENDERED_MANIFEST")"
    if [[ "$DEPLOYMENT_TYPE" == "gpu" ]]; then
        MODEL_NAME="$(awk '$1 == "MODEL_NAME:" { print $2; exit }' \
            "${KUSTOMIZE_DIR}/base/config.yaml")"
    else
        MODEL_NAME="$(awk '$1 == "MODEL_NAME:" { print $2; exit }' \
            "${KUSTOMIZE_DIR}/config.yaml")"
    fi
    REMOTE_SERVICE_PORT=80
    if [[ -z "$GATEWAY_NAME" || -z "$MODEL_NAME" ]]; then
        fail_phase "Could not determine the ${DEPLOYMENT_TYPE} Gateway or model name."
    fi
    log "Selected ${DEPLOYMENT_TYPE}: graph=${GRAPH_NAME}, namespace=${NAMESPACE}, gateway=${GATEWAY_NAME}."
}

permission_allowed() {
    local verb="$1"
    local resource="$2"
    local scope="${3:-cluster}"
    local result

    if [[ "$scope" == "namespaced" ]]; then
        result="$(kubectl auth can-i "$verb" "$resource" -n "$NAMESPACE" 2>/dev/null)" || return 1
    elif [[ "$scope" == "all-namespaces" || "$scope" == "cluster" ]]; then
        result="$(kubectl auth can-i "$verb" "$resource" --all-namespaces 2>/dev/null)" || return 1
    else
        error "Unknown permission scope '${scope}'."
        return 1
    fi

    [[ "$result" == "yes" ]]
}

require_permission() {
    local verb="$1"
    local resource="$2"
    local scope="${3:-cluster}"

    if ! permission_allowed "$verb" "$resource" "$scope"; then
        fail_phase "Current user cannot '${verb}' resource '${resource}' (${scope} scope)."
    fi
}

check_precheck_permission() {
    local verb="$1"
    local resource="$2"
    local scope="$3"

    if ! permission_allowed "$verb" "$resource" "$scope"; then
        error "Current user cannot '${verb}' resource '${resource}' (${scope} scope)."
        return 1
    fi
    log "Permission granted: ${verb} ${resource} (${scope} scope)."
}

check_precheck_rbac() {
    local permission
    local failed_permissions=0

    for permission in \
        "get namespaces" \
        "create namespaces" \
        "get customresourcedefinitions.apiextensions.k8s.io" \
        "get gatewayclasses.gateway.networking.k8s.io" \
        "list nodes" \
        "list storageclasses.storage.k8s.io"; do
        check_precheck_permission "${permission%% *}" "${permission#* }" cluster || \
            failed_permissions=$((failed_permissions + 1))
    done

    check_precheck_permission list deployments.apps all-namespaces || \
        failed_permissions=$((failed_permissions + 1))
    check_precheck_permission list pods all-namespaces || \
        failed_permissions=$((failed_permissions + 1))

    for permission in \
        "get dynamographdeployments.nvidia.com" \
        "list dynamographdeployments.nvidia.com" \
        "create dynamographdeployments.nvidia.com" \
        "get pods" \
        "list pods" \
        "watch pods" \
        "get pods/log" \
        "get deployments.apps" \
        "list deployments.apps" \
        "get services" \
        "list services" \
        "get endpointslices.discovery.k8s.io" \
        "list endpointslices.discovery.k8s.io" \
        "list events" \
        "get configmaps" \
        "create configmaps" \
        "get secrets" \
        "create secrets" \
        "get jobs.batch" \
        "list jobs.batch" \
        "watch jobs.batch" \
        "create jobs.batch" \
        "delete jobs.batch" \
        "create pods/portforward" \
        "get gateways.gateway.networking.k8s.io" \
        "list gateways.gateway.networking.k8s.io" \
        "watch gateways.gateway.networking.k8s.io" \
        "create gateways.gateway.networking.k8s.io" \
        "get httproutes.gateway.networking.k8s.io" \
        "list httproutes.gateway.networking.k8s.io" \
        "create httproutes.gateway.networking.k8s.io" \
        "get inferencepools.inference.networking.k8s.io" \
        "list inferencepools.inference.networking.k8s.io"; do
        check_precheck_permission "${permission%% *}" "${permission#* }" namespaced || \
            failed_permissions=$((failed_permissions + 1))
    done

    if [[ "$DEPLOYMENT_TYPE" == "gpu" ]]; then
        check_precheck_permission get persistentvolumes cluster || \
            failed_permissions=$((failed_permissions + 1))

        for permission in \
            "get persistentvolumeclaims" \
            "list persistentvolumeclaims" \
            "watch persistentvolumeclaims" \
            "create persistentvolumeclaims" \
            "get poddisruptionbudgets.policy" \
            "create poddisruptionbudgets.policy"; do
            check_precheck_permission "${permission%% *}" "${permission#* }" namespaced || \
                failed_permissions=$((failed_permissions + 1))
        done
    fi

    if (( failed_permissions > 0 )); then
        error "${failed_permissions} required permission check(s) failed."
        return 1
    fi
    log "All required ${DEPLOYMENT_TYPE} permissions are available."
}

check_verify_rbac() {
    local permission

    require_permission get namespaces cluster

    for permission in \
        "get dynamographdeployments.nvidia.com" \
        "list dynamographdeployments.nvidia.com" \
        "get pods" \
        "list pods" \
        "watch pods" \
        "get deployments.apps" \
        "list deployments.apps" \
        "get services" \
        "list services" \
        "get endpointslices.discovery.k8s.io" \
        "list endpointslices.discovery.k8s.io" \
        "list events" \
        "create pods/portforward" \
        "get gateways.gateway.networking.k8s.io" \
        "list gateways.gateway.networking.k8s.io" \
        "watch gateways.gateway.networking.k8s.io" \
        "get httproutes.gateway.networking.k8s.io" \
        "list httproutes.gateway.networking.k8s.io" \
        "get inferencepools.inference.networking.k8s.io" \
        "list inferencepools.inference.networking.k8s.io"; do
        require_permission "${permission%% *}" "${permission#* }" namespaced
    done

    if [[ "$DEPLOYMENT_TYPE" == "gpu" ]]; then
        require_permission get persistentvolumeclaims namespaced
        require_permission list persistentvolumeclaims namespaced
        require_permission watch persistentvolumeclaims namespaced
        require_permission get persistentvolumes cluster
    fi
}

check_reinstall_rbac() {
    require_permission delete namespaces cluster
    require_permission watch namespaces cluster
}

check_undeploy_rbac() {
    local permission

    for permission in \
        "get namespaces" \
        "delete namespaces" \
        "watch namespaces"; do
        require_permission "${permission%% *}" "${permission#* }" cluster
    done

    for permission in \
        "get dynamographdeployments.nvidia.com" \
        "list dynamographdeployments.nvidia.com" \
        "delete dynamographdeployments.nvidia.com" \
        "get configmaps" \
        "delete configmaps" \
        "get secrets" \
        "delete secrets" \
        "get jobs.batch" \
        "delete jobs.batch" \
        "get gateways.gateway.networking.k8s.io" \
        "delete gateways.gateway.networking.k8s.io" \
        "get httproutes.gateway.networking.k8s.io" \
        "delete httproutes.gateway.networking.k8s.io"; do
        require_permission "${permission%% *}" "${permission#* }" namespaced
    done

    if [[ "$DEPLOYMENT_TYPE" == "gpu" ]]; then
        require_permission get persistentvolumes cluster
        for permission in \
            "get persistentvolumeclaims" \
            "delete persistentvolumeclaims" \
            "get poddisruptionbudgets.policy" \
            "delete poddisruptionbudgets.policy"; do
            require_permission "${permission%% *}" "${permission#* }" namespaced
        done
    fi
}

get_resource_summary() {
    local resources="dynamographdeployments,deployments,pods,services,gateways.gateway.networking.k8s.io,httproutes.gateway.networking.k8s.io,inferencepools.inference.networking.k8s.io"

    if [[ "$DEPLOYMENT_TYPE" == "gpu" ]]; then
        resources="${resources},pvc,jobs.batch"
    fi
    kubectl get "$resources" -n "$NAMESPACE" -o wide
}

check_operator() {
    local served_versions
    local operator_available
    local failed_checks=0

    if ! served_versions="$(kubectl get crd dynamographdeployments.nvidia.com \
        -o jsonpath='{range .spec.versions[?(@.served)]}{.name}{"\n"}{end}')"; then
        error "DynamoGraphDeployment CRD is missing. Install Dynamo Platform first."
        failed_checks=$((failed_checks + 1))
    elif ! grep -qx 'v1beta1' <<<"$served_versions"; then
        error "DynamoGraphDeployment CRD does not serve nvidia.com/v1beta1."
        failed_checks=$((failed_checks + 1))
    else
        log "DynamoGraphDeployment CRD serves nvidia.com/v1beta1."
    fi

    if ! operator_available="$(kubectl get deployments -A --no-headers 2>/dev/null | awk '
        !found && tolower($2) ~ /dynamo.*operator/ && ($5 + 0) > 0 {
            print $1 "/" $2
            found = 1
        }
    ')"; then
        error "Unable to query Dynamo operator Deployments."
        failed_checks=$((failed_checks + 1))
    elif [[ -z "$operator_available" ]]; then
        error "No available Dynamo operator Deployment was found in the cluster."
        failed_checks=$((failed_checks + 1))
    else
        log "Found available Dynamo operator ${operator_available}."
    fi

    (( failed_checks == 0 ))
}

check_kubectl_connectivity() {
    if ! kubectl cluster-info >/dev/null 2>&1; then
        error "kubectl cannot connect to the current Kubernetes cluster."
        return 1
    fi

    log "kubectl is available and the cluster is accessible."
}

check_default_storage_class() {
    local default_storage_classes
    local default_count
    local available_storage_classes

    if ! default_storage_classes="$(kubectl get storageclass \
        -o jsonpath='{range .items[?(@.metadata.annotations.storageclass\.kubernetes\.io/is-default-class=="true")]}{.metadata.name}{"\n"}{end}')"; then
        error "Unable to query cluster StorageClasses."
        return 1
    fi

    if [[ -z "$default_storage_classes" ]]; then
        error "No default StorageClass was found. Dynamo requires one for persistent volume provisioning."
        available_storage_classes="$(kubectl get storageclass 2>/dev/null || true)"
        if [[ -n "$available_storage_classes" ]]; then
            printf '%s\n' "$available_storage_classes" >&2
        else
            error "No StorageClasses were found in the cluster."
        fi
        error "Set one with: kubectl patch storageclass <name> -p '{\"metadata\":{\"annotations\":{\"storageclass.kubernetes.io/is-default-class\":\"true\"}}}'"
        return 1
    fi

    default_count="$(awk 'NF { count += 1 } END { print count + 0 }' \
        <<<"$default_storage_classes")"
    log "Default StorageClass(es): $(tr '\n' ' ' <<<"$default_storage_classes" | sed 's/[[:space:]]*$//')."
    if (( default_count > 1 )); then
        warn "Multiple default StorageClasses are configured; persistent volume provisioning may be unpredictable."
    fi
}

check_cluster_gpu_resources() {
    local labeled_gpu_nodes
    local labeled_count
    local allocatable_gpu_nodes
    local valid_gpu_nodes
    local allocatable_count

    labeled_gpu_nodes="$(kubectl get nodes -l nvidia.com/gpu.present=true \
        -o name 2>/dev/null || true)"
    labeled_count="$(awk 'NF { count += 1 } END { print count + 0 }' \
        <<<"$labeled_gpu_nodes")"
    if (( labeled_count > 0 )); then
        log "Found ${labeled_count} GPU node(s) through NVIDIA GPU Feature Discovery labels."
        return
    fi

    allocatable_gpu_nodes="$(kubectl get nodes \
        -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.allocatable.nvidia\.com/gpu}{"\n"}{end}' \
        2>/dev/null || true)"
    valid_gpu_nodes="$(awk '$2 ~ /^[1-9][0-9]*$/ { print }' \
        <<<"$allocatable_gpu_nodes")"
    allocatable_count="$(awk 'NF { count += 1 } END { print count + 0 }' \
        <<<"$valid_gpu_nodes")"

    if (( allocatable_count > 0 )); then
        ALLOCATABLE_GPU_DETECTED=true
        log "Found ${allocatable_count} node(s) with allocatable NVIDIA GPU resources:"
        while read -r node gpu_count; do
            [[ -n "$node" ]] && log "  ${node}: ${gpu_count} GPU(s)"
        done <<<"$valid_gpu_nodes"
        return
    fi

    error "No node has nvidia.com/gpu.present=true or a positive allocatable nvidia.com/gpu value."
    return 1
}

check_gpu_operator() {
    local gpu_operator_pods
    local running_pods
    local total_pods

    gpu_operator_pods="$(kubectl get pods -A \
        -l app.kubernetes.io/name=gpu-operator --no-headers 2>/dev/null || true)"
    if [[ -z "$gpu_operator_pods" ]]; then
        gpu_operator_pods="$(kubectl get pods -A \
            -l app=gpu-operator --no-headers 2>/dev/null || true)"
    fi

    if [[ -z "$gpu_operator_pods" ]]; then
        if [[ "$ALLOCATABLE_GPU_DETECTED" == "true" ]]; then
            warn "GPU Operator pods were not found; continuing because allocatable NVIDIA GPU resources are available."
            warn "GPU support is assumed to come from an external device plugin or node image."
            log "GPU prerequisite passed using allocatable NVIDIA GPU resources."
            return
        fi
        error "GPU Operator pods were not found and no allocatable NVIDIA GPU resources are available."
        return 1
    fi

    running_pods="$(awk '$4 == "Running" { count += 1 } END { print count + 0 }' \
        <<<"$gpu_operator_pods")"
    total_pods="$(awk 'NF { count += 1 } END { print count + 0 }' \
        <<<"$gpu_operator_pods")"

    if (( running_pods == 0 )); then
        error "GPU Operator pods are not running:"
        printf '%s\n' "$gpu_operator_pods" >&2
        return 1
    fi
    if (( running_pods < total_pods )); then
        warn "GPU Operator is partially running: ${running_pods}/${total_pods} pods are Running."
        printf '%s\n' "$gpu_operator_pods" >&2
        log "GPU Operator prerequisite passed with warnings."
        return
    fi

    log "GPU Operator is running (${running_pods}/${total_pods} pods)."
}

check_runtime_image_configuration() {
    local configured_image

    if [[ "$DEPLOYMENT_TYPE" == "gpu" ]]; then
        configured_image="$(awk '$1 == "RUNTIME_IMAGE:" { print $2; exit }' \
            "${KUSTOMIZE_DIR}/base/config.yaml")"
        if [[ -z "$configured_image" || "$configured_image" == "RUNTIME_IMAGE" ]]; then
            error "Set RUNTIME_IMAGE in ${KUSTOMIZE_DIR}/base/config.yaml."
            return 1
        fi
        log "RUNTIME_IMAGE is configured as '${configured_image}'."
    else
        configured_image="$(awk '$1 == "PLANNER_IMAGE:" { print $2; exit }' \
            "${KUSTOMIZE_DIR}/config.yaml")"
        if [[ -z "$configured_image" || "$configured_image" == "PLANNER_IMAGE" ]]; then
            error "Set PLANNER_IMAGE in ${KUSTOMIZE_DIR}/config.yaml."
            return 1
        fi
        log "PLANNER_IMAGE is configured as '${configured_image}'."
    fi
}

check_epp_image_configuration() {
    local config_file
    local configured_epp_image

    if [[ "$DEPLOYMENT_TYPE" == "gpu" ]]; then
        config_file="${KUSTOMIZE_DIR}/base/config.yaml"
    else
        config_file="${KUSTOMIZE_DIR}/config.yaml"
    fi
    configured_epp_image="$(awk '$1 == "EPP_IMAGE:" { print $2; exit }' "$config_file")"
    if [[ -z "$configured_epp_image" || "$configured_epp_image" == "EPP_IMAGE" ]]; then
        error "Set EPP_IMAGE in ${config_file}."
        return 1
    fi
    log "EPP_IMAGE is configured as '${configured_epp_image}'."
}

check_production_storage_class() {
    local storage_class

    [[ "$DEPLOYMENT_TYPE" == "gpu" ]] || return 0
    storage_class="$(awk '$1 == "MODEL_CACHE_STORAGE_CLASS:" { print $2; exit }' \
        "${KUSTOMIZE_DIR}/base/config.yaml")"
    if [[ -z "$storage_class" || "$storage_class" == "RWX_STORAGE_CLASS" ]]; then
        error "Set MODEL_CACHE_STORAGE_CLASS to an RWX-capable class in ${KUSTOMIZE_DIR}/base/config.yaml."
        return 1
    fi
    if ! kubectl get storageclass "$storage_class" >/dev/null 2>&1; then
        error "Configured StorageClass '${storage_class}' does not exist."
        return 1
    fi
    log "Configured StorageClass '${storage_class}' exists."
    warn "Kubernetes does not advertise StorageClass access modes; confirm '${storage_class}' supports RWX."
}

check_production_rwx_access_mode() {
    [[ "$DEPLOYMENT_TYPE" == "gpu" ]] || return 0
    if ! grep -q '^  - ReadWriteMany$' "$RENDERED_MANIFEST"; then
        error "The production model-cache PVC does not request ReadWriteMany access."
        return 1
    fi
    log "The production model-cache PVC requests ReadWriteMany access."
}

check_production_gpu_resources() {
    local allocatable_gpus

    [[ "$DEPLOYMENT_TYPE" == "gpu" ]] || return 0
    if ! allocatable_gpus="$(kubectl get nodes \
        -o jsonpath='{range .items[*]}{.status.allocatable.nvidia\.com/gpu}{"\n"}{end}' | \
        awk '{ total += $1 } END { print total + 0 }')"; then
        error "Unable to query allocatable NVIDIA GPU resources."
        return 1
    fi
    if (( allocatable_gpus < 1 )); then
        error "No allocatable nvidia.com/gpu resources were found."
        return 1
    fi
    log "Found ${allocatable_gpus} allocatable NVIDIA GPU(s)."
}

check_istio_gateway_class() {
    if ! kubectl get gatewayclass istio >/dev/null 2>&1; then
        error "GatewayClass 'istio' is unavailable. Install Istio with Gateway API support."
        return 1
    fi
    log "GatewayClass 'istio' is available."
}

check_gateway_api_gateway_resource() {
    if ! kubectl api-resources --api-group=gateway.networking.k8s.io -o name | \
        grep -qx 'gateways.gateway.networking.k8s.io'; then
        error "Gateway API Gateway resources are unavailable."
        return 1
    fi
    log "Gateway API Gateway resources are available."
}

check_gateway_api_http_route_resource() {
    if ! kubectl api-resources --api-group=gateway.networking.k8s.io -o name | \
        grep -qx 'httproutes.gateway.networking.k8s.io'; then
        error "Gateway API HTTPRoute resources are unavailable."
        return 1
    fi
    log "Gateway API HTTPRoute resources are available."
}

check_gaie_inference_pool_resource() {
    if ! kubectl api-resources --api-group=inference.networking.k8s.io -o name | \
        grep -qx 'inferencepools.inference.networking.k8s.io'; then
        error "GAIE InferencePool resources are unavailable."
        return 1
    fi
    log "GAIE InferencePool resources are available."
}

check_unresolved_configuration_placeholders() {
    if grep -Eq ':[[:space:]]*(NAMESPACE|RUNTIME_IMAGE|EPP_IMAGE|PLANNER_IMAGE|MODEL_NAME|RWX_STORAGE_CLASS)[[:space:]]*$' \
        "$RENDERED_MANIFEST"; then
        error "The rendered manifest still contains an unresolved configuration placeholder."
        return 1
    fi
    log "The rendered manifest contains no unresolved configuration placeholders."
}

initialize_context() {
    PHASE="${COMMAND} initialization"
    require_command kubectl

    if ! kubectl version --request-timeout=10s >/dev/null; then
        fail_phase "kubectl cannot connect to the current cluster."
    fi

    render_and_inspect_manifest
}

run_precheck() {
    local failed_checks=0

    PHASE="${DEPLOYMENT_TYPE} prerequisite checks"
    check_kubectl_connectivity || failed_checks=$((failed_checks + 1))
    if ! command -v curl >/dev/null 2>&1; then
        error "Required command 'curl' was not found in PATH."
        failed_checks=$((failed_checks + 1))
    else
        log "Required command 'curl' is available."
    fi
    check_default_storage_class || failed_checks=$((failed_checks + 1))
    check_cluster_gpu_resources || failed_checks=$((failed_checks + 1))
    check_gpu_operator || failed_checks=$((failed_checks + 1))
    check_precheck_rbac || failed_checks=$((failed_checks + 1))
    check_operator || failed_checks=$((failed_checks + 1))
    check_runtime_image_configuration || failed_checks=$((failed_checks + 1))
    check_epp_image_configuration || failed_checks=$((failed_checks + 1))
    check_production_storage_class || failed_checks=$((failed_checks + 1))
    check_production_rwx_access_mode || failed_checks=$((failed_checks + 1))
    check_production_gpu_resources || failed_checks=$((failed_checks + 1))
    check_istio_gateway_class || failed_checks=$((failed_checks + 1))
    check_gateway_api_gateway_resource || failed_checks=$((failed_checks + 1))
    check_gateway_api_http_route_resource || failed_checks=$((failed_checks + 1))
    check_gaie_inference_pool_resource || failed_checks=$((failed_checks + 1))
    check_unresolved_configuration_placeholders || failed_checks=$((failed_checks + 1))

    if (( failed_checks > 0 )); then
        fail_phase "${failed_checks} ${DEPLOYMENT_TYPE} prerequisite check(s) failed."
    fi
    log "All ${DEPLOYMENT_TYPE} prerequisite checks passed."
}

print_existing_environment() {
    warn "Namespace '${NAMESPACE}' already exists. It may contain an existing or partial deployment."
    get_resource_summary || true
}

handle_existing_environment() {
    local choice

    PHASE="existing deployment check"
    if ! kubectl get namespace "$NAMESPACE" >/dev/null 2>&1; then
        return
    fi

    print_existing_environment
    while true; do
        printf "Remove namespace '%s' and reinstall, or skip? [remove/skip]: " "$NAMESPACE"
        if ! IFS= read -r choice; then
            fail_phase "No existing-deployment action was provided."
        fi
        choice="$(printf '%s' "$choice" | tr '[:upper:]' '[:lower:]')"

        case "$choice" in
            remove|reinstall|r)
                check_reinstall_rbac
                warn "Deleting namespace '${NAMESPACE}' and all resources in it."
                if kubectl delete namespace "$NAMESPACE" --wait=false; then
                    if ! kubectl wait --for=delete namespace/"$NAMESPACE" \
                        --timeout="$CLEANUP_TIMEOUT"; then
                        fail_phase "Existing namespace '${NAMESPACE}' did not terminate within ${CLEANUP_TIMEOUT}."
                    fi
                else
                    fail_phase "Failed to remove the existing '${NAMESPACE}' namespace."
                fi
                log "Existing environment removed."
                return
                ;;
            skip|s)
                log "Deployment skipped; existing resources were left unchanged."
                exit 0
                ;;
            *)
                warn "Enter 'remove' to reinstall or 'skip' to leave it unchanged."
                ;;
        esac
    done
}

wait_for_graph_pods() {
    local attempts=0
    local pod_count=0

    while (( attempts < 60 )); do
        pod_count="$(kubectl get pods -n "$NAMESPACE" \
            -l "nvidia.com/dynamo-graph-deployment-name=${GRAPH_NAME}" \
            --no-headers 2>/dev/null | wc -l | tr -d '[:space:]')"
        if (( pod_count > 0 )); then
            break
        fi
        sleep 5
        ((attempts += 1))
    done

    if (( pod_count == 0 )); then
        fail_phase "The operator did not create pods for graph '${GRAPH_NAME}' within five minutes."
    fi

    if ! kubectl wait --for=condition=Ready pod \
        -l "nvidia.com/dynamo-graph-deployment-name=${GRAPH_NAME}" \
        -n "$NAMESPACE" --timeout="$POD_READINESS_TIMEOUT"; then
        fail_phase "Not all graph pods became Ready within ${POD_READINESS_TIMEOUT}."
    fi
}

verify_gateway_resources() {
    local attempts=0
    local route_conditions=""

    if ! kubectl wait --for=condition=Programmed \
        "gateway/${GATEWAY_NAME}" -n "$NAMESPACE" --timeout=5m; then
        fail_phase "Istio Gateway '${GATEWAY_NAME}' did not become Programmed."
    fi

    while (( attempts < 60 )); do
        if kubectl get inferencepool "${GRAPH_NAME}-pool" -n "$NAMESPACE" >/dev/null 2>&1; then
            route_conditions="$(kubectl get httproute "$GRAPH_NAME" -n "$NAMESPACE" \
                -o jsonpath='{range .status.parents[*].conditions[*]}{.type}={.status}{"\n"}{end}' \
                2>/dev/null || true)"
            if grep -qx 'Accepted=True' <<<"$route_conditions" && \
                grep -qx 'ResolvedRefs=True' <<<"$route_conditions"; then
                log "Gateway, HTTPRoute, and InferencePool are ready."
                return
            fi
        fi
        sleep 5
        ((attempts += 1))
    done

    printf '%s\n' "$route_conditions" >&2
    fail_phase "HTTPRoute '${GRAPH_NAME}' was not accepted with resolved InferencePool references."
}

wait_for_frontend_service() {
    local attempts=0
    local addresses=""

    while (( attempts < 60 )); do
        FRONTEND_SERVICE="$(kubectl get service -n "$NAMESPACE" \
            -l "gateway.networking.k8s.io/gateway-name=${GATEWAY_NAME}" \
            -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
        if kubectl get service "$FRONTEND_SERVICE" -n "$NAMESPACE" >/dev/null 2>&1; then
            addresses="$(kubectl get endpointslice \
                -l "kubernetes.io/service-name=${FRONTEND_SERVICE}" \
                -n "$NAMESPACE" \
                -o jsonpath='{.items[*].endpoints[?(@.conditions.ready==true)].addresses[*]}' \
                2>/dev/null || true)"
            if [[ -n "$addresses" ]]; then
                return
            fi
        fi
        sleep 5
        ((attempts += 1))
    done

    fail_phase "Gateway/frontend service '${FRONTEND_SERVICE:-unresolved}' did not receive a ready endpoint."
}

verify_frontend_api() {
    local local_port=$((18000 + ($$ % 10000)))
    local attempts=0
    local response_file="${WORK_DIR}/models.json"
    local port_forward_log="${WORK_DIR}/port-forward.log"

    kubectl port-forward --address=127.0.0.1 -n "$NAMESPACE" \
        "service/${FRONTEND_SERVICE}" "${local_port}:${REMOTE_SERVICE_PORT}" \
        >"$port_forward_log" 2>&1 &
    PORT_FORWARD_PID=$!

    while (( attempts < API_WAIT_SECONDS )); do
        if ! kill -0 "$PORT_FORWARD_PID" >/dev/null 2>&1; then
            cat "$port_forward_log" >&2 || true
            fail_phase "Port-forward to '${FRONTEND_SERVICE}' stopped unexpectedly."
        fi
        if curl --fail --silent --show-error --max-time 5 \
            -H "X-Gateway-Model-Name: ${MODEL_NAME}" \
            "http://127.0.0.1:${local_port}/v1/models" >"$response_file" 2>/dev/null; then
            stop_port_forward
            log "Istio Gateway /v1/models request succeeded."
            return
        fi
        sleep 2
        ((attempts += 2))
    done

    cat "$port_forward_log" >&2 || true
    fail_phase "Istio Gateway /v1/models did not respond successfully within ${API_WAIT_SECONDS} seconds."
}

wait_for_model_download() {
    local job_name="dynamo-model-download"
    local start_time=$SECONDS
    local conditions

    log "Waiting for Job '${job_name}' to populate the model-cache PVC."
    while (( SECONDS - start_time < MODEL_DOWNLOAD_TIMEOUT_SECONDS )); do
        conditions="$(kubectl get job "$job_name" -n "$NAMESPACE" \
            -o jsonpath='{range .status.conditions[*]}{.type}={.status}{"\n"}{end}' \
            2>/dev/null || true)"
        if grep -qx 'Complete=True' <<<"$conditions"; then
            log "Model-cache pre-population completed successfully."
            return
        fi
        if grep -qx 'Failed=True' <<<"$conditions"; then
            kubectl logs "job/${job_name}" -n "$NAMESPACE" --all-containers >&2 || true
            fail_phase "Model-cache pre-population Job '${job_name}' failed."
        fi
        sleep 10
    done

    kubectl logs "job/${job_name}" -n "$NAMESPACE" --all-containers >&2 || true
    fail_phase "Model-cache pre-population Job '${job_name}' did not complete within ${MODEL_DOWNLOAD_TIMEOUT_SECONDS} seconds."
}

deploy_environment() {
    PHASE="${DEPLOYMENT_TYPE} deployment"
    log "Applying ${KUSTOMIZE_DIR}."
    if kubectl apply -k "$KUSTOMIZE_DIR"; then
        log "Manifest apply completed."
    else
        local status=$?
        error "${DEPLOYMENT_TYPE} deployment failed with exit code ${status}."
        warn_precheck_before_deploy
        show_diagnostics
        exit "$status"
    fi

    if [[ "$DEPLOYMENT_TYPE" == "gpu" ]]; then
        wait_for_model_download
    fi
}

verify_deployment() {
    PHASE="${DEPLOYMENT_TYPE} deployment verification"

    if ! kubectl get namespace "$NAMESPACE" >/dev/null 2>&1; then
        fail_phase "No ${DEPLOYMENT_TYPE} deployment was found: namespace '${NAMESPACE}' does not exist."
    fi

    if ! kubectl get dynamographdeployment "$GRAPH_NAME" -n "$NAMESPACE" >/dev/null; then
        fail_phase "DynamoGraphDeployment '${GRAPH_NAME}' does not exist in namespace '${NAMESPACE}'."
    fi

    if [[ "$DEPLOYMENT_TYPE" == "gpu" ]]; then
        if ! kubectl wait --for=jsonpath='{.status.phase}'=Bound \
            pvc/dynamo-model-cache -n "$NAMESPACE" --timeout=10m; then
            fail_phase "Production model-cache PVC did not become Bound."
        fi
        TRACKED_PV="$(kubectl get pvc dynamo-model-cache -n "$NAMESPACE" \
            -o jsonpath='{.spec.volumeName}')"
    fi

    wait_for_graph_pods
    verify_gateway_resources
    wait_for_frontend_service
    verify_frontend_api

    get_resource_summary
    log "${DEPLOYMENT_TYPE} deployment verification succeeded."
}

undeploy_environment() {
    PHASE="${DEPLOYMENT_TYPE} undeployment"

    if ! kubectl get namespace "$NAMESPACE" >/dev/null 2>&1; then
        log "No ${DEPLOYMENT_TYPE} deployment found; namespace '${NAMESPACE}' does not exist. Nothing to undeploy."
        return
    fi

    if ! kubectl get dynamographdeployment "$GRAPH_NAME" -n "$NAMESPACE" >/dev/null 2>&1; then
        warn "DynamoGraphDeployment '${GRAPH_NAME}' is absent, but namespace '${NAMESPACE}' exists. Cleaning the partial environment."
    fi

    if [[ "$DEPLOYMENT_TYPE" == "gpu" ]] && \
        kubectl get pvc dynamo-model-cache -n "$NAMESPACE" >/dev/null 2>&1; then
        TRACKED_PV="$(kubectl get pvc dynamo-model-cache -n "$NAMESPACE" \
            -o jsonpath='{.spec.volumeName}')"
    fi

    warn "Deleting ${DEPLOYMENT_TYPE} resources and namespace '${NAMESPACE}'."

    if kubectl delete -k "$KUSTOMIZE_DIR" --ignore-not-found=true \
        --wait=true --timeout="$CLEANUP_TIMEOUT"; then
        log "Manifest deletion completed."
    else
        local status=$?
        error "${DEPLOYMENT_TYPE} undeployment failed with exit code ${status}."
        show_diagnostics
        exit "$status"
    fi

    PHASE="${DEPLOYMENT_TYPE} cleanup verification"
    if kubectl get namespace "$NAMESPACE" >/dev/null 2>&1; then
        if ! kubectl wait --for=delete namespace/"$NAMESPACE" \
            --timeout="$CLEANUP_TIMEOUT"; then
            fail_phase "Namespace '${NAMESPACE}' still exists after cleanup."
        fi
    fi

    if kubectl get namespace "$NAMESPACE" >/dev/null 2>&1; then
        fail_phase "Cleanup verification failed: namespace '${NAMESPACE}' still exists."
    fi

    if [[ -n "$TRACKED_PV" ]] && kubectl get persistentvolume "$TRACKED_PV" >/dev/null 2>&1; then
        warn "PersistentVolume '${TRACKED_PV}' was retained by its reclaim policy and is not manifest-managed."
    fi

    log "Cleanup verified: namespace '${NAMESPACE}' and its manifest-managed resources are gone."
}

main() {
    if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
        usage
        exit 0
    fi

    if (($# != 2)); then
        error "Expected a command and a target."
        usage >&2
        exit 2
    fi

    COMMAND="$1"
    set_deployment_type "$2"

    case "$COMMAND" in
        deploy|undeploy|verify|precheck)
            ;;
        *)
            error "Unknown command '${COMMAND}'."
            usage >&2
            exit 2
            ;;
    esac

    initialize_context

    case "$COMMAND" in
        precheck)
            run_precheck
            ;;
        deploy)
            handle_existing_environment
            deploy_environment
            verify_deployment
            ;;
        verify)
            PHASE="${DEPLOYMENT_TYPE} verification checks"
            require_command curl
            check_verify_rbac
            verify_deployment
            ;;
        undeploy)
            PHASE="${DEPLOYMENT_TYPE} undeployment checks"
            require_permission get namespaces cluster
            if kubectl get namespace "$NAMESPACE" >/dev/null 2>&1; then
                check_undeploy_rbac
                undeploy_environment
            else
                log "No ${DEPLOYMENT_TYPE} deployment found; namespace '${NAMESPACE}' does not exist. Nothing to undeploy."
            fi
            ;;
    esac
}

main "$@"
