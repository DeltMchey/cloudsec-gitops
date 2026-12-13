#!/usr/bin/env bash
# Idempotent W6 Falco (modern eBPF) + SOAR quarantine webhook installer for K3s.
# Pins explicit Helm repository and chart version (ADR-004 / ADR-007).
set -Eeuo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
readonly REPO_ROOT

readonly FALCO_NAMESPACE="${FALCO_NAMESPACE:-falco}"
readonly SECURITY_NAMESPACE="${SECURITY_NAMESPACE:-security}"
readonly FALCO_REPO_NAME="falcosecurity"
readonly FALCO_REPO_URL="https://falcosecurity.github.io/charts"

# Pinned Falco Helm chart version (override explicitly for reviewed upgrades; latest is forbidden).
readonly FALCO_CHART_VERSION="${FALCO_CHART_VERSION:-4.15.0}"

readonly FALCO_VALUES="${REPO_ROOT}/security-policy/falco-values.yaml"
readonly FALCO_CUSTOM_RULES="${REPO_ROOT}/security-policy/falco-custom-rules.yaml"
readonly SOAR_DIR="${REPO_ROOT}/security-policy/soar-quarantine-webhook"
readonly SOAR_APP="${SOAR_DIR}/app.py"
readonly SOAR_MANIFESTS="${SOAR_DIR}/manifests.yaml"
readonly SOAR_CM_NAME="soar-quarantine-webhook-code"
readonly MIN_AVAILABLE_MEMORY_MIB="${FALCO_MIN_AVAILABLE_MEMORY_MIB:-800}"

log() {
    printf '[w6-falco] %s\n' "$*"
}

warn() {
    printf '[w6-falco] WARNING: %s\n' "$*" >&2
}

die() {
    printf '[w6-falco] ERROR: %s\n' "$*" >&2
    exit 1
}

require_commands() {
    local cmd
    for cmd in "$@"; do
        command -v "$cmd" >/dev/null 2>&1 \
            || die "required command is missing: ${cmd}"
    done
}

validate_pinned_version() {
    [[ -n "$FALCO_CHART_VERSION" ]] || die "FALCO_CHART_VERSION must not be empty"
    [[ "$FALCO_CHART_VERSION" != "latest" ]] || die "FALCO_CHART_VERSION=latest is forbidden (ADR-007)"
}

validate_artifacts() {
    local file
    for file in "$FALCO_VALUES" "$FALCO_CUSTOM_RULES" "$SOAR_APP" "$SOAR_MANIFESTS"; do
        [[ -r "$file" ]] || die "missing required W6 file: ${file}"
        if LC_ALL=C grep -q $'\r' "$file"; then
            die "${file} contains CR (\\r) characters; convert to LF before installing"
        fi
    done
}

check_kernel_btf() {
    if [[ ! -r /sys/kernel/btf/vmlinux ]]; then
        warn "/sys/kernel/btf/vmlinux not found on local host; modern_ebpf requires kernel BTF on the K3s node"
    else
        log "kernel BTF detected: /sys/kernel/btf/vmlinux"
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

deploy_soar_webhook() {
    log "ensuring ${SECURITY_NAMESPACE} namespace and SOAR webhook ConfigMap"
    kubectl create namespace "$SECURITY_NAMESPACE" --dry-run=client -o yaml | kubectl apply -f -
    kubectl -n "$SECURITY_NAMESPACE" create configmap "$SOAR_CM_NAME" \
        --from-file="app.py=${SOAR_APP}" \
        --dry-run=client -o yaml | kubectl apply -f -

    log "applying SOAR webhook manifests and quarantine deny-all NetworkPolicy"
    kubectl apply -f "$SOAR_MANIFESTS"
    kubectl -n "$SECURITY_NAMESPACE" rollout status deployment/soar-quarantine-webhook --timeout=120s
}

ensure_helm_repo() {
    helm repo add "$FALCO_REPO_NAME" "$FALCO_REPO_URL" --force-update
    helm repo update "$FALCO_REPO_NAME"
}

install_falco() {
    log "deploying ${FALCO_REPO_NAME}/falco (${FALCO_CHART_VERSION}) into ${FALCO_NAMESPACE}"
    helm upgrade --install falco "${FALCO_REPO_NAME}/falco" \
        --namespace "$FALCO_NAMESPACE" \
        --create-namespace \
        --version "$FALCO_CHART_VERSION" \
        -f "$FALCO_VALUES" \
        --set-file "customRules.falco-custom-rules\\.yaml=${FALCO_CUSTOM_RULES}" \
        --wait \
        --timeout 5m
}

print_summary() {
    printf '\n========== W6 Falco + SOAR installation summary ==========\n'
    kubectl -n "$SECURITY_NAMESPACE" get pods,svc -o wide
    kubectl -n "$FALCO_NAMESPACE" get pods -o wide
    kubectl -n llm-secguard get networkpolicy
    printf '\nVerify webhook health:\n'
    printf '  kubectl -n %s port-forward svc/soar-quarantine-webhook 18080:8080\n' "$SECURITY_NAMESPACE"
    printf '  curl -s http://127.0.0.1:18080/healthz\n'
    printf '\nREMINDER: ensure a VMware snapshot exists before running W6 intrusion/quarantine drills.\n'
}

main() {
    require_commands awk grep helm kubectl
    validate_pinned_version
    validate_artifacts
    check_kernel_btf
    check_memory_guardrail
    kubectl cluster-info >/dev/null 2>&1 || die "kubectl cannot reach the target cluster"
    deploy_soar_webhook
    ensure_helm_repo
    install_falco
    print_summary
}

main "$@"
