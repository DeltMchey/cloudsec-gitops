#!/usr/bin/env bash
# Idempotent W8 installer for KEDA (QPS-driven autoscaling) + Loki/Promtail
# log stack and Grafana logs dashboard upgrade on single-node K3s.
# Pins explicit Helm repositories and chart versions (ADR-004 / ADR-007).
set -Eeuo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
readonly REPO_ROOT

readonly KEDA_NAMESPACE="${KEDA_NAMESPACE:-keda}"
readonly MONITORING_NAMESPACE="${MONITORING_NAMESPACE:-monitoring}"

readonly KEDA_REPO_NAME="kedacore"
readonly KEDA_REPO_URL="https://kedacore.github.io/charts"
readonly GRAFANA_REPO_NAME="grafana"
readonly GRAFANA_REPO_URL="https://grafana.github.io/helm-charts"

# Pinned chart versions (override explicitly for reviewed upgrades; latest is forbidden).
readonly KEDA_CHART_VERSION="${KEDA_CHART_VERSION:-2.16.1}"
readonly LOKI_STACK_CHART_VERSION="${LOKI_STACK_CHART_VERSION:-2.10.2}"
readonly GRAFANA_CHART_VERSION="${GRAFANA_CHART_VERSION:-8.5.0}"

readonly KEDA_VALUES="${REPO_ROOT}/observability/keda-values.yaml"
readonly LOKI_STACK_VALUES="${REPO_ROOT}/observability/loki-stack-values.yaml"
readonly GRAFANA_VALUES="${REPO_ROOT}/observability/grafana-values.yaml"
readonly OVERVIEW_DASHBOARD_FILE="${REPO_ROOT}/observability/grafana-dashboards/llm-secguard-overview.json"
readonly LOGS_DASHBOARD_FILE="${REPO_ROOT}/observability/grafana-dashboards/llm-secguard-logs.json"
readonly DASHBOARD_CM_NAME="llm-secguard-grafana-dashboards"
readonly MIN_AVAILABLE_MEMORY_MIB="${W8_MIN_AVAILABLE_MEMORY_MIB:-800}"

log() {
    printf '[w8-keda-loki] %s\n' "$*"
}

warn() {
    printf '[w8-keda-loki] WARNING: %s\n' "$*" >&2
}

die() {
    printf '[w8-keda-loki] ERROR: %s\n' "$*" >&2
    exit 1
}

require_commands() {
    local cmd
    for cmd in "$@"; do
        command -v "$cmd" >/dev/null 2>&1 \
            || die "required command is missing: ${cmd}"
    done
}

validate_pinned_versions() {
    local name value
    for name in KEDA_CHART_VERSION LOKI_STACK_CHART_VERSION GRAFANA_CHART_VERSION; do
        value="${!name}"
        [[ -n "$value" ]] || die "${name} must not be empty"
        [[ "$value" != "latest" ]] || die "${name}=latest is forbidden (ADR-007)"
    done
}

validate_artifacts() {
    local file
    for file in \
        "$KEDA_VALUES" \
        "$LOKI_STACK_VALUES" \
        "$GRAFANA_VALUES" \
        "$OVERVIEW_DASHBOARD_FILE" \
        "$LOGS_DASHBOARD_FILE"; do
        [[ -r "$file" ]] || die "missing required W8 file: ${file}"
        if LC_ALL=C grep -q $'\r' "$file"; then
            die "${file} contains CR (\\r) characters; convert to LF before installing"
        fi
    done
}

check_memory_guardrail() {
    if [[ ! -r /proc/meminfo ]]; then
        warn "/proc/meminfo unavailable; skipping host memory guardrail check"
        return
    fi
    local available_mib
    available_mib="$(awk '/^MemAvailable:/ { print int($2 / 1024) }' /proc/meminfo)"
    [[ "$available_mib" =~ ^[0-9]+$ ]] || die "failed to read MemAvailable"
    if (( available_mib < MIN_AVAILABLE_MEMORY_MIB )); then
        die "MemAvailable ${available_mib} MiB is below the ${MIN_AVAILABLE_MEMORY_MIB} MiB guardrail"
    fi
    log "memory guardrail passed: ${available_mib} MiB available (floor: ${MIN_AVAILABLE_MEMORY_MIB} MiB)"
}

ensure_namespace() {
    local ns="$1"
    kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f -
    kubectl label namespace "$ns" "kubernetes.io/metadata.name=${ns}" --overwrite
}

ensure_helm_repos() {
    helm repo add "$KEDA_REPO_NAME" "$KEDA_REPO_URL" --force-update
    helm repo add "$GRAFANA_REPO_NAME" "$GRAFANA_REPO_URL" --force-update
    helm repo update "$KEDA_REPO_NAME" "$GRAFANA_REPO_NAME"
}

install_keda() {
    log "deploying ${KEDA_REPO_NAME}/keda (${KEDA_CHART_VERSION}) into ${KEDA_NAMESPACE}"
    helm upgrade --install keda "${KEDA_REPO_NAME}/keda" \
        --namespace "$KEDA_NAMESPACE" \
        --version "$KEDA_CHART_VERSION" \
        -f "$KEDA_VALUES" \
        --wait \
        --timeout 5m
}

install_loki_stack() {
    log "deploying ${GRAFANA_REPO_NAME}/loki-stack (${LOKI_STACK_CHART_VERSION}) into ${MONITORING_NAMESPACE}"
    helm upgrade --install loki "${GRAFANA_REPO_NAME}/loki-stack" \
        --namespace "$MONITORING_NAMESPACE" \
        --version "$LOKI_STACK_CHART_VERSION" \
        -f "$LOKI_STACK_VALUES" \
        --wait \
        --timeout 5m
}

apply_dashboard_configmap() {
    log "updating Grafana dashboard ConfigMap ${DASHBOARD_CM_NAME} (overview + logs)"
    kubectl -n "$MONITORING_NAMESPACE" create configmap "$DASHBOARD_CM_NAME" \
        --from-file="llm-secguard-overview.json=${OVERVIEW_DASHBOARD_FILE}" \
        --from-file="llm-secguard-logs.json=${LOGS_DASHBOARD_FILE}" \
        --dry-run=client -o yaml | kubectl apply -f -
}

upgrade_grafana() {
    log "upgrading ${GRAFANA_REPO_NAME}/grafana (${GRAFANA_CHART_VERSION}) to load Loki datasource & logs dashboard"
    helm upgrade --install grafana "${GRAFANA_REPO_NAME}/grafana" \
        --namespace "$MONITORING_NAMESPACE" \
        --version "$GRAFANA_CHART_VERSION" \
        -f "$GRAFANA_VALUES" \
        --wait \
        --timeout 5m
    kubectl -n "$MONITORING_NAMESPACE" rollout restart deployment/grafana
    kubectl -n "$MONITORING_NAMESPACE" rollout status deployment/grafana --timeout=180s
}

print_summary() {
    printf '\n========== W8 KEDA + Loki/Promtail installation summary ==========\n'
    kubectl -n "$KEDA_NAMESPACE" get pods -o wide
    kubectl -n "$MONITORING_NAMESPACE" get pods -o wide
    kubectl get crd scaledobjects.keda.sh
    printf '\nVerify Loki readiness & Grafana logs dashboard via port-forward:\n'
    printf '  kubectl -n %s port-forward svc/loki 3100:3100\n' "$MONITORING_NAMESPACE"
    printf '  curl -s http://127.0.0.1:3100/ready; echo\n'
    printf '  kubectl -n %s port-forward svc/grafana 3000:80\n' "$MONITORING_NAMESPACE"
    printf '\nREMINDER: confirm VMware snapshot exists and check free -m before running QPS-HPA load tests.\n'
}

main() {
    require_commands awk grep helm kubectl
    validate_pinned_versions
    validate_artifacts
    check_memory_guardrail
    kubectl cluster-info >/dev/null 2>&1 || die "kubectl cannot reach the target cluster"
    ensure_namespace "$KEDA_NAMESPACE"
    ensure_namespace "$MONITORING_NAMESPACE"
    ensure_helm_repos
    install_keda
    install_loki_stack
    apply_dashboard_configmap
    upgrade_grafana
    print_summary
}

main "$@"
