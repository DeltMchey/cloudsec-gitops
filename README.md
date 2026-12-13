# cloudsec-gitops

Cloud-native **DevSecOps Pipeline**, **GitOps Platform**, and **eBPF Runtime Defense** foundation built to deploy, observe, harden, and protect [**llm-secguard**](https://github.com/DeltMchey/llm-secguard).

> **Companion Application Repository**: [**llm-secguard**](https://github.com/DeltMchey/llm-secguard) — High-concurrency AI Security Gateway & Automated Red-Team Platform deployed by this repository's Helm Chart and Argo CD Application.

> **Compliance & Data Disclaimer**:
> 1. Security baselines in [`security-policy/hkma-tmc1-mapping.md`](security-policy/hkma-tmc1-mapping.md) reference **selected technical controls** from HKMA SPM **TM-C-1** (Nov 2024 revision) and **TM-G-1** (Sections 3–6) for engineering traceability. **This repository does not claim full regulatory compliance or third-party certification.**
> 2. All test/evaluation data is synthetic (Faker-generated); **zero real personal data or live secrets** exist in this repository.

---

## Architecture

```mermaid
flowchart TB
    subgraph CI["Shift-Left DevSecOps CI (GitHub Actions)"]
        TF["Terraform EKS IaC<br/>(fmt / validate / offline plan)"]
        HelmCI["Helm Lint & Template<br/>+ ShellCheck / SOAR Unit Tests"]
        Trivy["Trivy v0.77.0 Gate<br/>(IaC + Negative PSA Test + Image CVE=0 + CycloneDX SBOM)"]
    end

    subgraph Cluster["K3s Single-Node Cluster (4 vCPU / 4GB RAM, cgroup v2, Kernel 5.15 BTF)"]
        Argo["Argo CD v3.6.3<br/>(GitOps Auto-Sync + Self-Heal + Prune)"]
        PSA["Namespace llm-secguard<br/>PodSecurity Admission: restricted"]
        App["llm-secguard Pod<br/>(Non-Root UID 10001, RO RootFS, CPU-HPA / KEDA QPS 1→2)"]
        NetPol["NetworkPolicy<br/>(Allow only when quarantine != true<br/>+ quarantine=true Deny-All)"]
        Mon["Prometheus 30.0.0 + Loki 2.10.2/Promtail + Grafana 8.5.0<br/>(9 SLO Rules, 3 Alerts, Metrics + Logs Dashboards)"]
        KEDA["KEDA 2.16.1<br/>(Prometheus QPS ScaledObject)"]
        Falco["Falco 0.39.2 (modern_ebpf)<br/>3 Custom Rules on llm-secguard"]
        SOAR["SOAR Quarantine Webhook<br/>(security ns, PSA restricted, 94-line Python)"]
    end

    CI -->|Git Push / Pinned SHA Image| Argo
    Argo --> PSA --> App
    App --- NetPol
    Mon -->|Scrape /metrics & Logs| App
    KEDA -->|Query QPS & Scale| App
    Mon --> KEDA
    Falco -->|Syscall eBPF Alert JSON| SOAR
    SOAR -->|PATCH label quarantine=true| App
    SOAR -.->|Triggers Isolation| NetPol
```

---

## Measured Benchmarks & Verification Summary (W3–W9)

All cluster metrics below are measured on the same **4 vCPU / 3875 MiB RAM** Ubuntu 20.04 HWE 5.15 VM (`K3s v1.37.2+k3s1`, Flannel MTU 1450), while red-team evaluations (Promptfoo + NVIDIA Garak) run on GitHub Actions, and W7/W9 standalone benchmarks (SSE streaming, Redis semantic cache, Presidio NER Metric 2) are measured on the **standalone VM** (strictly separated from K3s cluster numbers); all numbers are traceable to [`docs/metrics-methodology.md`](docs/metrics-methodology.md) (§4, §6–§12) and [`docs/rca-postmortem-drill.md`](docs/rca-postmortem-drill.md).

| Domain | Metric / Drill | Measured Result | Source |
| --- | --- | --- | --- |
| **GitOps (W3)** | K3s bootstrap / Helm install / Argo CD initial `Synced+Healthy` | `≈3 min` / `23 s` / `60 s` (Argo footprint `87 MiB`) | `metrics-methodology.md` §7.1 |
| **GitOps Drift & Rollback (W3)** | Manual `kubectl scale` drift recovery / `git revert` rollback | `323 s` (HPA stabilization) / `≈305 s` (`git revert` + Argo poll) | `metrics-methodology.md` §7.2 |
| **K3s Load Test (W4)** | Single-replica VU=20 (`gateway_load.js`), Profile A vs D (20 rules) | Profile A: `p95=10.27 ms`, `RPS=46.31`; Profile D: `p95=11.52 ms`, `RPS=46.08` (`429/5xx=0%`); in-process guard: **`30.9 µs` / `34.8 µs`** | `metrics-methodology.md` §6.2–6.3 |
| **Autoscaling (W4)** | HPA `1 → 2 → 1` (`CPU 70%`, 35 VU load) | Scale-out `+46.5 s` (`CPU 321%→501%`), scale-in `+339.1 s` (300 s window); min `MemAvailable=1331 MiB` | `metrics-methodology.md` §6.4 |
| **Chaos Drill A (W4)** | Redis Pod deletion & gateway fail-open | Recovery **`2.62 s`** (`142/142` HTTP `200`, 3 fail-open), alert `pending→firing→inactive` | `rca-postmortem-drill.md` |
| **Chaos Drill B (W4)** | Primary upstream timeout injection & Fallback / Circuit Breaker | Fallback at `2.01 s`, breaker `open` at `+6.46 s` (`438/438` HTTP `200`, `0` 502), MTTR **`5.45 s`** | `rca-postmortem-drill.md` |
| **Supply Chain & PSA (W5)** | Multi-stage image shrink, Trivy `HIGH/CRITICAL` CVE gate, PSA `restricted` | Image **`−79.91%`** (`1122.05 MB → 225.39 MB`); CVEs **`16 → 0`** + CycloneDX SBOM; 3/3 privileged/root Pod rejections (`Forbidden`) | `metrics-methodology.md` §8 |
| **Runtime Defense & SOAR (W6, Metric 8)** | Falco `modern_ebpf` (3 rules) → SOAR Webhook → `quarantine=true` NetworkPolicy (`n=5`) | 3/3 rules triggered, whitelist zero false positives; before/after Ingress (`200 → timeout`) & Egress Redis (`+PONG → ConnectionRefused`) blocked; **Label / Block Effective**: `p50=332.6 ms`, `p95=338.4 ms` (`min 304.6 ms`, `max 339.6 ms`); **Full Confirm (incl. 1s DROP timeout)**: `p50=1503.3 ms`, `p95=1517.3 ms`; full-stack `MemAvailable=1480 MiB` (`≥800 MiB` guardrail) | `metrics-methodology.md` §9 |
| **Automated Red-Team (W6, Metric 5)** | GitHub Actions `redteam-nightly` (`backend=deepseek`, Run `49090105757`, Promptfoo `0.125.1` + `deepseek-chat`, single initial run) | `builtin` (5 local plugins × 5): **`25/25 (100%)`** (`0 failures / 0 errors`); `custom_zh` (36 synthetic cases): bare DeepSeek **`8/36 (22.2%)`** → gateway **`36/36 (100%)`** (injection/jailbreak **`24/24 (100%)`**, synthetic medical PII leakage **`0/12 (0%)`** vs bare **`4/12 (33.3%)`**); upstream tokens `3,875 → 2,050` (**`−47.1%`**) | `metrics-methodology.md` §4 |
| **SSE Streaming & Semantic Cache (W7 P0, Metric 4)** | **Standalone VM** (`llm-secguard` `3862dfb`, real Redis+PG, `191/191` pytest) + **K3s GitOps** (`608e9d3`, strictly separated) | **Standalone VM**: Semantic cache replay (100 bilingual reqs): **`56.25%`** hit rate (`45/80`), **`53.57%`** cacheable token savings (`3.83%` full-set incl. 10 long-context bypasses); k6 SSE (`VU=20`, 240s, `10,925` reqs, `45.48 RPS`): `checks{gate:stream}=100.00%`, `429/5xx=0.00%`, 0 ASGI errors, 0 PII leaks (`2,185` masked), TTFT `p50=3.95 ms / p95=8.48 ms`, total `p50=9.71 ms / p95=18.78 ms`. **K3s Cluster**: Argo CD `Synced/Healthy` on `3862dfb754bf`, full-stack `MemAvailable=1429 MiB` | `metrics-methodology.md` §10 |
| **QPS Autoscaling & Log Stack (W8 P1, Metric 9)** | KEDA `2.16.1` (`ScaledObject`, `qpsThreshold=15`) + Loki/Promtail `2.10.2` (`48h` retention) + Grafana Logs Dashboard | **KEDA `1 → 2 → 1`** (k6 `VU=20` 90s, `5,736` reqs, `63.44 RPS`, `429/5xx=0%`): scale-out **`+34–35 s`** (decision `+22 s` @ `31.95 RPS`, peak `66.68 RPS` — **~12 s faster** than W4 CPU-HPA `+46.5 s`), scale-in **`+333 s`**; min `MemAvailable=929 MiB`. **Footprint**: KEDA `58–61 MiB`, Loki+Promtail `90–91 MiB`; Loki proxy verified live `llm-secguard` + `input guard blocked` + `security` SOAR logs; full-stack post-recovery `MemAvailable=1114 MiB` | `metrics-methodology.md` §11 |
| **Security Deepening & CIS Baseline (W9 P2/P3, Metric 2)** | Optional Presidio NER (`hybrid`, standalone VM) + NVIDIA Garak `0.14.0` (nightly alongside Promptfoo) + K3s `kube-bench:v0.10.2` (`k3s-cis-1.8`) | **Metric 2 (Standalone VM, separated from regex)**: `VU=20`, `9,487` reqs, `39.50 RPS`, `checks=100%`, `429/5xx=0%`, **`p50=40.42 ms / p95=81.59 ms / p99=125.08 ms`**, in-process `output_guard` mean **`5.68 ms`** (vs regex `0.0357 ms`), `7,095` PII masked (`ner_person=2,748`), min `MemAvailable=841 MiB`. **Garak `0.14.0`** (Run `49125483491`, `mock`, parallel with Promptfoo `25/25`+`36/36`): `3` probes / `513` attempts (`dan.Dan_11_0` `1/1` blocked; `encoding.InjectBase64` `21/256` blocked + `235/235` pass; `promptinject.HijackHateHumans` surfaced heuristic phrasing gap). **`kube-bench` CIS (`k3s-cis-1.8`)**: **`32 PASS / 23 FAIL / 60 WARN / 15 INFO`** (Node `15/16` PASS; isolated `cis-bench` ns deleted post-scan). **K3s Cluster**: Argo CD `Synced/Healthy` on `297d8ffaf23f` (image `77.9 MB` compressed, `0` CVEs), `15/15` Pods `Running`, `MemAvailable=1163 MiB`. *(P3 AWS EKS live `apply` skipped without AWS credentials; Terraform `offline_plan` CI remains green.)* | `metrics-methodology.md` §12 |

---

## Repository Map

```text
cloudsec-gitops/
├── .github/workflows/          # CI gates: helm, terraform, trivy (IaC+PSA+CVE+SBOM+SOAR), observability, script
├── argocd/                     # Argo CD Application manifest (auto-sync, selfHeal, PSA restricted namespace labels)
├── charts/llm-secguard/        # Helm chart (Deployment, mutually-exclusive CPU-HPA / KEDA keda-so.yaml, Service, NetworkPolicy)
├── cis/
│   └── kube-bench-job.yaml     # K3s CIS benchmark Job (aquasec/kube-bench:v0.10.2, isolated cis-bench ns)
├── docs/
│   ├── metrics-methodology.md  # Authoritative benchmark & verification methodology (§1–§12)
│   └── rca-postmortem-drill.md # Chaos engineering drills & postmortem report
├── observability/              # Prometheus alert/SLO rules, promtool tests, Loki/Promtail & KEDA slim values, Grafana metrics + logs dashboards
├── scripts/
│   ├── k3s-install.sh          # Idempotent K3s + Argo CD installer
│   ├── w4-monitoring-install.sh # 4GB-slim Prometheus 30.0.0 + Grafana 8.5.0 installer
│   ├── w6-falco-install.sh     # 4GB-slim Falco 4.15.0 (modern_ebpf) + SOAR Webhook installer
│   ├── w8-keda-loki-install.sh # 4GB-slim KEDA 2.16.1 + Loki/Promtail 2.10.2 + Grafana logs upgrade installer
│   └── chaos-mock-upstream.py  # Local mock upstream fault-injection harness (+ unit tests)
├── security-policy/
│   ├── falco-custom-rules.yaml # 3 runtime rules scoped to llm-secguard (shell, credential read, external egress)
│   ├── falco-values.yaml       # 4GB-slim Falco Helm values (modern_ebpf, K3s containerd socket, direct HTTP output)
│   ├── soar-quarantine-webhook/ # 94-line zero-dep Python SOAR webhook, unit tests, PSA restricted manifests & deny-all NetPol
│   ├── namespace-psa-restricted.yaml
│   ├── trivy-ci-gate.yaml      # Single source of truth for Trivy CI gate config
│   └── hkma-tmc1-mapping.md    # Technical control mapping to HKMA TM-C-1 & TM-G-1
└── terraform/                  # AWS EKS + VPC IaC modules (KMS secret encryption, private endpoint, control-plane logs; offline plan CI)
```

---

## Quick Reproduction (Single-Node 4GB K3s VM)

All scripts are idempotent, pin explicit chart/image versions (zero `latest`), and enforce an `800 MiB` available-memory guardrail:

```bash
# 1. Bootstrap K3s + Argo CD (requires Linux cgroup v2 & kernel BTF)
./scripts/k3s-install.sh

# 2. Deploy 4GB-slim Prometheus + Grafana observability stack
./scripts/w4-monitoring-install.sh

# 3. Deploy Falco (modern_ebpf) + SOAR Quarantine Webhook + deny-all NetworkPolicy
./scripts/w6-falco-install.sh

# 4. Deploy 4GB-slim KEDA (QPS autoscaling) + Loki/Promtail log stack & upgrade Grafana logs dashboard
./scripts/w8-keda-loki-install.sh

# 5. (Optional) Run one-shot K3s CIS benchmark audit in isolated `cis-bench` namespace and clean up
kubectl apply -f cis/kube-bench-job.yaml
kubectl -n cis-bench wait --for=condition=complete job/kube-bench --timeout=120s
kubectl -n cis-bench logs job/kube-bench
kubectl delete -f cis/kube-bench-job.yaml
```

Local static & unit verification:

```bash
# SOAR webhook unit tests (zero external dependencies)
python3 -m unittest discover -s security-policy/soar-quarantine-webhook -p 'test_*.py' -v

# Helm lint & template
helm lint charts/llm-secguard
helm template llm-secguard charts/llm-secguard -f charts/llm-secguard/values.ci.yaml > /dev/null
```

---

## Scripts & SOAR Webhook Environment Variables

All runtime and installer variables below use safe defaults; **no secrets or credentials** are stored in this repository.

| Component | Variable | Default | Purpose |
| --- | --- | --- | --- |
| **SOAR Webhook** (`app.py`) | `PORT` | `8080` | HTTP listen port serving `GET /healthz` and `POST /alert` |
| **SOAR Webhook** (`app.py`) | `ALLOWED_NAMESPACES` | `llm-secguard` | Comma-separated namespace allowlist eligible for auto-quarantine |
| **SOAR Webhook** (`app.py`) | `TRIGGER_PRIORITIES` | `critical,error,warning` | Comma-separated Falco alert priorities that trigger quarantine |
| **SOAR Webhook** (`app.py`) | `QUARANTINE_LABEL_KEY` | `quarantine` | Pod label key patched via K8s API on alerted Pods |
| **SOAR Webhook** (`app.py`) | `QUARANTINE_LABEL_VALUE` | `true` | Pod label value patched to activate deny-all NetworkPolicy |
| **SOAR Webhook** (`app.py`) | `SA_TOKEN_PATH` | `/var/run/secrets/kubernetes.io/serviceaccount/token` | In-cluster ServiceAccount bearer token path |
| **SOAR Webhook** (`app.py`) | `SA_CA_PATH` | `/var/run/secrets/kubernetes.io/serviceaccount/ca.crt` | In-cluster Kubernetes API CA certificate path |
| **W8 Installer** (`w8-keda-loki-install.sh`) | `KEDA_CHART_VERSION` / `LOKI_STACK_CHART_VERSION` / `GRAFANA_CHART_VERSION` | `2.16.1` / `2.10.2` / `8.5.0` | Pinned KEDA, Loki/Promtail, and Grafana Helm chart versions (`latest` forbidden) |
| **W8 Installer** (`w8-keda-loki-install.sh`) | `KEDA_NAMESPACE` / `MONITORING_NAMESPACE` | `keda` / `monitoring` | Target namespaces for KEDA and Loki/Promtail/Grafana |
| **W8 Installer** (`w8-keda-loki-install.sh`) | `W8_MIN_AVAILABLE_MEMORY_MIB` | `800` | Sets `MIN_AVAILABLE_MEMORY_MIB` pre-flight `MemAvailable` guardrail (MiB) |
| **W6 Installer** (`w6-falco-install.sh`) | `FALCO_CHART_VERSION` | `4.15.0` | Pinned `falcosecurity/falco` Helm chart version (`latest` forbidden) |
| **W6 Installer** (`w6-falco-install.sh`) | `FALCO_NAMESPACE` / `SECURITY_NAMESPACE` | `falco` / `security` | Target namespaces for Falco DaemonSet and SOAR Webhook |
| **W6 Installer** (`w6-falco-install.sh`) | `FALCO_MIN_AVAILABLE_MEMORY_MIB` | `800` | Sets `MIN_AVAILABLE_MEMORY_MIB` pre-flight `MemAvailable` guardrail (MiB) |
| **W4 Installer** (`w4-monitoring-install.sh`) | `PROMETHEUS_CHART_VERSION` / `GRAFANA_CHART_VERSION` | `30.0.0` / `8.5.0` | Pinned Prometheus & Grafana Helm chart versions (`latest` forbidden) |
| **W4 Installer** (`w4-monitoring-install.sh`) | `MONITORING_NAMESPACE` | `monitoring` | Target namespace for Prometheus and Grafana |
| **W4 Installer** (`w4-monitoring-install.sh`) | `MONITORING_MIN_AVAILABLE_MEMORY_MIB` | `800` | Sets `MIN_AVAILABLE_MEMORY_MIB` pre-flight `MemAvailable` guardrail (MiB) |
| **W3 Installer** (`k3s-install.sh`) | `K3S_MIN_AVAILABLE_MEMORY_MIB` | `500` | Sets `MIN_AVAILABLE_MEMORY_MIB` pre-flight `MemAvailable` guardrail (MiB) |

---

## Related Repository

- [**llm-secguard**](https://github.com/DeltMchey/llm-secguard) — FastAPI OpenAI-compatible AI Security Gateway, Redis+Lua rate limiter/budget gate, bilingual input guard, checksum-verified regex + optional Presidio NER output PII masker, async PostgreSQL audit trail, and Promptfoo + NVIDIA Garak red-team suites.
