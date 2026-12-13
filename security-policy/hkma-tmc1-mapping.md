# 平台基线策略 ↔ HKMA TM-C-1 / TM-G-1 控制项映射表

> **声明（Scope & Non-Compliance Disclaimer）**：本平台参照香港金融管理局（HKMA）监管政策手册（Supervisory Policy Manual, SPM）中的**部分技术与网络风险控制项**设计工程基线策略，用于求职作品集的安全架构实践与可追溯对照。**本项目不声称满足 HKMA 完整监管合规要求，亦不构成任何形式的合规认证或第三方审计结论。**

## 参考框架区分

为确保引用准确，本文明确区分 HKMA SPM 中两份互补的核心指引：

- **TM-C-1**（*Supervisory Approach on Cyber Risk Management*，2024 年 11 月修订版）：聚焦网络风险的整体监管方法，涵盖网络防卫评估框架（C-RAF，Cyber Resilience Assessment Framework）、持续威胁监控与侦测、以及网络事件响应与业务恢复能力。
- **TM-G-1**（*General Principles for Technology Risk Management*）：规定科技风险管理的通用控制原则，涵盖 **Section 3** 信息安全管理（3.1 安全治理与策略、3.2 访问控制与最小权限、3.3 数据与密钥保护、3.4 安全监控与漏洞管理）、**Section 4** 系统开发与变更管理、**Section 5** 信息处理与审计日志留存，以及 **Section 6** 通信与网络安全（含 6.2 网络分段与边界隔离）。

## 平台基线策略 ↔ HKMA 控制项映射（7 项）

| # | 平台基线策略与工程载体 | 参照 TM-G-1 控制域 | 参照 TM-C-1 控制域 | 当前状态 |
| :--- | :--- | :--- | :--- | :--- |
| 1 | **Trivy 高危 CVE CI 阻断 + IaC 扫描 + CycloneDX SBOM**<br>(`security-policy/trivy-ci-gate.yaml`, `.github/workflows/trivy.yml`, `llm-secguard/.github/workflows/image.yml`) | **Section 4**（系统开发与变更管理：上线前变更安全评审与基线检查）；**Section 3.4**（漏洞管理与软件供应链风险识别） | 网络风险预防与暴露面收敛（C-RAF 漏洞与补丁管理、供应链组件清单可追溯） | **W5 已落地** |
| 2 | **PodSecurity Admission (`restricted`) 强制 + 非 root 只读容器基线**<br>(`security-policy/namespace-psa-restricted.yaml`, `argocd/llm-secguard-application.yaml`, `charts/llm-secguard/templates/deployment.yaml`) | **Section 3.2**（访问控制与最小权限：禁止特权提升、`runAsNonRoot`、丢弃全部 Linux Capabilities、`readOnlyRootFilesystem`） | 系统与工作负载安全加固（降低容器逃逸与横向提权攻击面） | **W3/W5 已落地** |
| 3 | **Kubernetes NetworkPolicy 默认收紧与命名空间隔离**<br>(`charts/llm-secguard/templates/networkpolicy.yaml`) | **Section 6.2**（通信网络安全：默认拒绝、按端口与来源白名单实施网络分段隔离） | 网络分段与东西向流量控制（限制受损工作负载横向移动） | **W3 已落地** |
| 4 | **Falco（modern eBPF）运行时威胁检测与告警**<br>(`security-policy/falco-custom-rules.yaml`, `security-policy/falco-values.yaml`, `scripts/w6-falco-install.sh`) | **Section 3.4**（安全监控与异常事件侦测：容器内异常 Shell、敏感凭据读取、异常外联） | C-RAF 持续威胁监控与异常行为侦测（运行时可见性） | **W6 已落地** |
| 5 | **SOAR 自动打标与 `quarantine` NetworkPolicy 隔离响应**<br>(`security-policy/soar-quarantine-webhook/app.py`, `security-policy/soar-quarantine-webhook/manifests.yaml`, `charts/llm-secguard/templates/networkpolicy.yaml`) | **Section 3.4**（安全事件处置与遏制：自动化响应以缩短受损暴露窗口） | 网络事件响应、遏制与恢复（缩短从侦测到隔离的响应耗时） | **W6 已落地** |
| 6 | **PostgreSQL 异步审计流水留存（Alembic 版本化管理）**<br>(`llm-secguard/app/audit/`, `llm-secguard/alembic/`) | **Section 5**（信息处理与审计日志：请求元数据、守卫拦截明细与模型调用记录留存，支持事后追溯） | 事件取证与审计可追溯性（支撑事后根因分析与复盘） | **W1 已落地** |
| 7 | **Secrets 三层分离管理 + EKS KMS Secret 静态加密**<br>(`.env` gitignore / K8s `existingSecret` / GitHub Actions Secrets / `terraform/modules/eks/main.tf`) | **Section 3.3**（数据与密钥保护：凭据全生命周期不入 Git、运行时引用注入、KMS 密钥轮换） | 敏感凭据保护与防泄漏（降低凭据窃取引发的连锁风险） | **W1/W3/W5 已落地** |

## 边界说明

- 本表仅覆盖可由 CI/CD、Kubernetes 与应用网关代码化落地的技术控制项；不涵盖 HKMA SPM 中要求机构层面的治理架构、董事会监督、独立外部渗透测试（iCAST）、业务连续性演练与监管报备流程。
- 项目全部 PII 测试数据均由 Faker 合成，不含任何真实个人或金融/医疗数据。
