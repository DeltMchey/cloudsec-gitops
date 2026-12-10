#!/usr/bin/env bash
# Idempotent W4 slim observability stack installer (Prometheus + Grafana) for K3s.
# Pins explicit Helm repositories and chart versions (ADR-004 / ADR-007).
set -Eeuo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
readonly REPO_ROOT

readonly NAMESPACE="${MONITORING_NAMESPACE:-monitoring}"
readonly PROMETHEUS_REPO_NAME="prometheus-community"
readonly PROMETHEUS_REPO_URL="https://prometheus-community.github.io/helm-charts"
readonly GRAFANA_REPO_NAME="grafana"
readonly GRAFANA_REPO_URL="https://grafana.github.io/helm-charts"

# Pinned chart versions (override explicitly for reviewed upgrades; latest is forbidden).
readonly PROMETHEUS_CHART_VERSION="${PROMETHEUS_CHART_VERSION:-30.0.0}"
readonly GRAFANA_CHART_VERSION="${GRAFANA_CHART_VERSION:-8.5.0}"

readonly PROMETHEUS_VALUES="${REPO_ROOT}/observability/prometheus-values.yaml"
readonly GRAFANA_VALUES="${REPO_ROOT}/observability/grafana-values.yaml"
readonly RULES_FILE="${REPO_ROOT}/observability/rules/llm-secguard-rules.yaml"
readonly DASHBOARD_FILE="${REPO_ROOT}/observability/grafana-dashboards/llm-secguard-overview.json"
readonly DASHBOARD_CM_NAME="llm-secguard-grafana-dashboards"
readonly MIN_AVAILABLE_MEMORY_MIB="${MONITORING_MIN_AVAILABLE_MEMORY_MIB:-800}"

RULES_OVERLAY_TMP=""

log() {
    printf '[w4-monitoring] %s\n' "$*"
}

warn() {
    printf '[w4-monitoring] WARNING: %s\n' "$*" >&2
}

die() {
    printf '[w4-monitoring] ERROR: %s\n' "$*" >&2
    exit 1
}

cleanup() {
    if [[ -n "$RULES_OVERLAY_TMP" && -f "$RULES_OVERLAY_TMP" ]]; then
        rm -f -- "$RULES_OVERLAY_TMP"
    fi
}
trap cleanup EXIT

require_commands() {
    local cmd
    for cmd in "$@"; do
        command -v "$cmd" >/dev/null 2>&1 \
            || die "required command is missing: ${cmd}"
    done
}

validate_pinned_versions() {
    local name value
    for name in PROMETHEUS_CHART_VERSION GRAFANA_CHART_VERSION; do
        value="${!name}"
        [[ -n "$value" ]] || die "${name} must not be empty"
        [[ "$value" != "latest" ]] || die "${name}=latest is forbidden (ADR-007)"
    done
}

validate_artifacts() {
    local file
    for file in "$PROMETHEUS_VALUES" "$GRAFANA_VALUES" "$RULES_FILE" "$DASHBOARD_FILE"; do
        [[ -r "$file" ]] || die "missing required observability file: ${file}"
    done
    if command -v promtool >/dev/null 2>&1; then
        log "validating Prometheus rules with promtool"
        promtool check rules "$RULES_FILE"
    else
        warn "promtool not installed locally; skipping pre-flight rule check"
    fi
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
    kubectl create namespace "$NAMESPACE" --dry-run=client -o yaml | kubectl apply -f -
    kubectl label namespace "$NAMESPACE" "kubernetes.io/metadata.name=${NAMESPACE}" --overwrite
}

ensure_helm_repos() {
    helm repo add "$PROMETHEUS_REPO_NAME" "$PROMETHEUS_REPO_URL" --force-update
    helm repo add "$GRAFANA_REPO_NAME" "$GRAFANA_REPO_URL" --force-update
    helm repo update "$PROMETHEUS_REPO_NAME" "$GRAFANA_REPO_NAME"
}

build_rules_overlay() {
    if LC_ALL=C grep -q $'\r' "$RULES_FILE"; then
        die "${RULES_FILE} contains CR (\\r) characters; convert to LF before installing"
    fi
    if grep -Eq '^---([[:space:]]|$)' "$RULES_FILE"; then
        die "${RULES_FILE} contains a top-level YAML document separator (---), which breaks serverFiles overlay indentation"
    fi

    RULES_OVERLAY_TMP="$(mktemp /tmp/w4-prom-rules-overlay.XXXXXX)"
    {
        printf 'serverFiles:\n'
        printf '  alerting_rules.yml:\n'
        awk 'NF { print "    " $0; next } { print "" }' "$RULES_FILE"
    } >"$RULES_OVERLAY_TMP"

    if command -v python3 >/dev/null 2>&1 && python3 -c "import yaml" >/dev/null 2>&1; then
        python3 -c '
import sys, yaml
doc = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
rules = doc.get("serverFiles", {}).get("alerting_rules.yml", {})
assert isinstance(rules, dict) and rules.get("groups"), "invalid alerting_rules.yml overlay"
' "$RULES_OVERLAY_TMP" || die "generated rules overlay YAML validation failed"
    fi

    helm template prometheus "${PROMETHEUS_REPO_NAME}/prometheus" \
        --namespace "$NAMESPACE" \
        --version "$PROMETHEUS_CHART_VERSION" \
        -f "$PROMETHEUS_VALUES" \
        -f "$RULES_OVERLAY_TMP" >/dev/null \
        || die "helm template pre-validation failed for Prometheus values and rules overlay"
}

apply_dashboard_configmap() {
    kubectl -n "$NAMESPACE" create configmap "$DASHBOARD_CM_NAME" \
        --from-file="llm-secguard-overview.json=${DASHBOARD_FILE}" \
        --dry-run=client -o yaml | kubectl apply -f -
}

install_prometheus() {
    log "deploying ${PROMETHEUS_REPO_NAME}/prometheus (${PROMETHEUS_CHART_VERSION}) into ${NAMESPACE}"
    helm upgrade --install prometheus "${PROMETHEUS_REPO_NAME}/prometheus" \
        --namespace "$NAMESPACE" \
        --version "$PROMETHEUS_CHART_VERSION" \
        -f "$PROMETHEUS_VALUES" \
        -f "$RULES_OVERLAY_TMP" \
        --wait \
        --timeout 5m
}

install_grafana() {
    log "deploying ${GRAFANA_REPO_NAME}/grafana (${GRAFANA_CHART_VERSION}) into ${NAMESPACE}"
    helm upgrade --install grafana "${GRAFANA_REPO_NAME}/grafana" \
        --namespace "$NAMESPACE" \
        --version "$GRAFANA_CHART_VERSION" \
        -f "$GRAFANA_VALUES" \
        --wait \
        --timeout 5m
}

print_summary() {
    printf '\n========== W4 monitoring installation summary ==========\n'
    kubectl -n "$NAMESPACE" get pods -o wide
    printf '\nAccess via port-forward:\n'
    printf '  kubectl -n %s port-forward svc/prometheus-server 9090:80\n' "$NAMESPACE"
    printf '  kubectl -n %s port-forward svc/grafana 3000:80\n' "$NAMESPACE"
    printf 'Retrieve generated Grafana admin password:\n'
    printf '  kubectl -n %s get secret grafana -o jsonpath="{.data.admin-password}" | base64 -d; echo\n' "$NAMESPACE"
    printf '\nNEXT GATE: take a VMware snapshot before starting the W4 chaos drills.\n'
}

main() {
    require_commands awk helm kubectl mktemp
    validate_pinned_versions
    validate_artifacts
    check_memory_guardrail
    kubectl cluster-info >/dev/null 2>&1 || die "kubectl cannot reach the target cluster"
    ensure_namespace
    ensure_helm_repos
    build_rules_overlay
    apply_dashboard_configmap
    install_prometheus
    install_grafana
    print_summary
}

main "$@"
