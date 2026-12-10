# W4 混沌演练与故障复盘报告（Postmortem / RCA）

> **状态**：已完成实机演练与证据回填（2026-12-10，VM `secguard-dev`，全程零真实 DeepSeek API 调用）。
> **演练纪律**：演练前已拍 VM 快照 `w4-monitoring-ready`；演练期临时摘除 Argo CD `syncPolicy.automated`，结束后已恢复 `Synced` + `Healthy` 并回收全部临时规则；时间线与 Prometheus TSDB / `/healthz` / `kubectl` 实测互证。

## 1. 环境与演练基线（Execution Metadata）

| 字段 | 实测值 |
| :--- | :--- |
| 演练日期 / Timebox | `2026-12-10` / `~42 min`（上限 120 min；场景 A/B + K3s 压测/HPA 全批次） |
| 前置 VM 快照 | `w4-monitoring-ready` |
| 集群与节点规格 | K3s `v1.37.2+k3s1`（4 vCPU / 3876 MiB RAM + 1873 MiB swap，cgroup v2，Flannel MTU 1450） |
| 网关版本与副本 | `ghcr.io/deltmchey/llm-secguard:385d63a04fb6`（单副本；演练期临时切演练配置） |
| 监控栈版本 | `prometheus-community/prometheus` `30.0.0`（2d 保留）+ `grafana/grafana` `8.5.0` |
| 可用内存 (`free -m`) | 场景 A 前 `1479 MiB` / 场景 B 前 `1496 MiB` / 批次最低 `1331 MiB`（护栏 ≥ 800 MiB） |

## 2. 场景 A：Redis 依赖中断与限流 Fail-Open / 自愈

- **目标**：验证 Redis 不可用时网关 fail-open 放行、`llm_gateway_redis_errors_total` 递增触发 `LlmGatewayRedisErrorsDetected`，以及 Pod 自愈后限流恢复。
- **注入方式**：在 `llm-secguard` namespace 部署临时 `chaos-redis`（`redis:7-alpine` 1 副本 + ClusterIP Service，临时放行 egress TCP 6379，`MOCK_BACKEND=true`，`REDIS_URL` 指向 `chaos-redis`），执行 `kubectl -n llm-secguard delete pod chaos-redis-7b874898f7-5dj6c --wait=false`。

### 2.1 时间线（UTC）

| 时间 | 事件 / 观测证据 |
| :--- | :--- |
| `03:23:17.144Z` | 启动连续探测流（基线 4 req/s；全 HTTP `200` 且带 `x-ratelimit-remaining`；`redis_errors_total=0`） |
| `03:23:22.148Z` (`t0`) | 执行 `kubectl delete pod chaos-redis-...-5dj6c --wait=false`，切 10 req/s 捕获窗口 |
| `03:23:22.390Z–03:23:22.625Z` | 网关 fail-open：3 个探测缺失 `x-ratelimit-remaining` 仍返回 `200`；`redis_errors_total` 增至 `6`（`rate_5m=0.0201–0.0216 /s` > `0.01/s`） |
| `03:23:24.768Z` (`t2`) | 探测响应重新带回 `x-ratelimit-remaining`（`t0+2.62 s`）；`03:23:25.667Z` (`t1`) 轮询确认新 Pod `chaos-redis-...-vhcgc` `Ready=True`（`t0+3.52 s`） |
| `03:24:00.887Z` | Prometheus `LlmGatewayRedisErrorsDetected` 进入 `pending`（TSDB 样本自 `03:23:45Z`）；`03:24:41.014Z` 进入 `firing`（`for: 1m`） |
| `03:28:26.420Z` | `rate([5m])` 归零后告警恢复 `inactive`；随后删除 `chaos-redis` 并回收临时 egress |

### 2.2 影响与根因机制

- **影响面**：故障窗口 ~`2.6 s` 内共 `3` 个请求跳过限流与预算门禁（`redis_errors_total` `0→6`），全程 `142/142` 探测保持 HTTP `200`（可用性 `100%`，0 5xx）。
- **根因/机制验证**：`RateLimitMiddleware._run_or_fail_open` 捕获 `(RedisError, OSError)` 递增计数并放行，确认可用性优先权衡生效；已知缺口为故障期存在租户未结算预算消耗。
- **MTTR（场景 A）**：数据面限流自愈 **`2.62 s`**（`t0→t2`；Pod Ready 轮询 `3.52 s`）；告警消警历时 `304 s`（受 `rate([5m])` 窗口滚出决定）。

## 3. 场景 B：模拟上游超时注入与 Fallback / 软熔断

- **目标**：验证主上游超时时自动切换 `backup`、触发软熔断（`closed → open → half_open → closed`）与 Prometheus 告警。
- **注入方式**：VM 端口 `18081`（`primary`）与 `18082`（`backup`）运行 `scripts/chaos-mock-upstream.py`（临时放行 egress TCP 18081/18082）；网关设 `MOCK_BACKEND=false`（路径无 DeepSeek URL/Key）、`LLM_REQUEST_TIMEOUT_SECONDS=2`、`BREAKER_FAILURE_THRESHOLD=3`、`BREAKER_COOLDOWN_SECONDS=15`；向 `primary` 注入 `--delay-seconds 3.0`。

### 3.1 时间线（UTC）

| 时间 | 事件 / 观测证据 |
| :--- | :--- |
| `03:29:51.919Z` | 基线 `3/3` HTTP `200`、`x-secguard-upstream: primary`（`7.39–9.99 ms`，`breaker_state=0`） |
| `03:29:52.847Z` (`t0`) | 重启 `primary` 注入 `3.0 s` 延迟（> `2.0 s`）；首请求（`03:29:53.262Z`）2.01 s 超时后切换 `backup` 返回 `200` |
| `03:29:57.290Z` | 第 3 次 `transport_error` 达阈值，`/healthz`（`03:29:59.303Z`）确认 `primary` 进入 `open`（`breaker_state=2`），后续请求短路直接走 `backup` |
| `03:30:16.556Z` | `LlmGatewayUpstreamErrorOrFallbackHigh` 与 `LlmGatewayHighP99Latency` 进入 `pending`（P99 峰值 `2.45 s`）；分别于 `03:32:16.698Z` / `03:33:13.523Z` 进入 `firing` |
| `03:33:18.020Z` (`t_clear`) | 撤除延迟（`primary` 恢复 `delay=0.0 s`）；`03:33:23.462Z`（+`5.44 s`，当轮冷却期满）转 `half_open`（`state=1`）；`03:33:23.473Z` 单探测直连 `primary`（`9.54 ms`，`200`）恢复 `closed`（`state=0`） |
| `03:38:14.044Z` | 两告警全部恢复 `inactive`；随后停止 mock 上游、回收 egress 并恢复 Argo CD 自动同步 |

### 3.2 影响与根因机制

- **影响面**：共 `438` 次探测 `100%` HTTP `200`（`0` 次 `502`）；`434` 次切换 `backup`（`fallback_total`：`transport_error=14` 含冷却探测、`circuit_open=420`）；P99 峰值 `2.45 s`；`30d` SLO 5xx 错误预算剩余 `100%`（`slo_error_budget_burn_rate:5m=0`）。
- **根因/机制验证**：`ModelRouter.route_chat` 超时即 Fallback 并驱动 `CircuitBreaker` 短路故障上游，冷却期后单探测自愈；已知局限为进程内熔断器在 HPA 多副本下各副本独立计数。
- **MTTR（场景 B）**：业务面 Fallback 接管 **`2.01 s`**；撤除故障至 `primary` 熔断闭环自愈 **`5.45 s`**（`t_clear→t_closed`）。

## 4. 改进行动项（Action Items）

| # | 行动项 | 对应发现 | 优先级 | 状态 / 归属 |
| :-: | :--- | :--- | :---: | :--- |
| 1 | 演练后立即回收临时 egress 并恢复 Argo CD `automated`（`prune/selfHeal`） | 防止混沌放行规则滞留 | P0 | **已完成**（`Synced/Healthy`） |
| 2 | 评估是否补充 `redis_exporter` 或保持 `redis_errors_total` 单信号监控 | 4GB 预算下 `redis_errors_total` 已精准触发告警 | P2 | 保持单信号（内存余量考量） |
| 3 | 记录 HPA 5m `stabilizationWindow` 对快速连续压测的残余影响 | `profileD` 峰值后需待冷却再测 HPA 扩容 | P2 | 已入档 `metrics-methodology.md` §6 |
