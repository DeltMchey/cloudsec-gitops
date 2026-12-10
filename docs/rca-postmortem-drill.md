# W4 混沌演练与故障复盘报告（Postmortem / RCA）

> **状态**：模板已就绪（W4 VM 实测演练后回填 `[X]` 占位符；严禁预填未实测数字）。
> **演练纪律**：演练前必须打 VM 快照（`w4-pre-chaos`），Timebox ≤ 2 小时；真实观测数字需与 Prometheus / Grafana / `kubectl` 截图时间线互证。

## 1. 环境与演练基线（Execution Metadata）

| 字段 | 值（演练时回填） |
| :--- | :--- |
| 演练日期 / Timebox | `[YYYY-MM-DD]` / `[X] min`（上限 120 min） |
| 前置 VM 快照 | `[w4-pre-chaos]` |
| 集群与节点规格 | K3s `v1.37.2+k3s1`（4 vCPU / 3875 MiB RAM + 1873 MiB swap，cgroup v2） |
| 网关版本与副本 | `ghcr.io/deltmchey/llm-secguard:[385d63a04fb6]`（副本数 `[X]`） |
| 监控栈版本 | `prometheus-community/prometheus` `[30.0.0]` + `grafana/grafana` `[8.5.0]` |
| 演练前可用内存 (`free -m`) | `[X] MiB`（护栏 ≥ 800 MiB） |

---

## 2. 场景 A：Redis 依赖中断与限流 Fail-Open / 自愈

- **演练目标**：验证 Redis 不可用时网关按设计 fail-open 放行、`llm_gateway_redis_errors_total` 计数可见并触发 `LlmGatewayRedisErrorsDetected` 告警、以及恢复后限流/预算门重新生效。
- **注入方式**：`kubectl delete pod`（如集群内演练容器化 Redis Pod）或受控停止/重启 `secguard-redis` 容器（注：当前 K3s 数据服务位于 VM Docker `192.168.137.10:6379`，演练时明确记录实际执行方式）。

### 2.1 时间线（UTC）

| 时间 | 事件 / 观测证据 |
| :--- | :--- |
| `[HH:MM:SS]` | 注入故障（基线连续探测流量 `[X] req/s` 启动） |
| `[HH:MM:SS]` | 网关触发 fail-open：`llm_gateway_redis_errors_total` 增速 `[X] /s`，请求保持 HTTP `200`（无 `x-ratelimit-remaining` 降级特征） |
| `[HH:MM:SS]` | Prometheus 规则触发 `LlmGatewayRedisErrorsDetected`（`for: 1m`） |
| `[HH:MM:SS]` | 触发恢复 / K8s 重调度完成，Redis `PING=PONG` |
| `[HH:MM:SS]` | 错误计数停止增长，告警恢复，限流头 `x-ratelimit-remaining` 恢复正常 |

### 2.2 影响与根因机制

- **影响面**：故障窗口 `[X] s` 内共有 `[X]` 个请求跳过令牌桶与 Token 预算门禁（fail-open），核心推理代理可用性维持 `[N]%`（无 5xx 级联雪崩）。
- **根因/机制验证**：`RateLimitMiddleware._run_or_fail_open` 捕获 `(RedisError, OSError)` 后递增 `llm_gateway_redis_errors_total` 并放行，确认可用性优先于硬限流的既定权衡在集群环境中按设计生效；已知风险为故障窗口内存在租户超额消耗（unsettled budget）缺口。
- **MTTR（场景 A）**：`[X] s`（从注入到限流门恢复并告警消除）。

---

## 3. 场景 B：模拟上游超时注入与 Fallback / 软熔断

- **演练目标**：验证主上游超时或连续 5xx 时，网关自动切换备上游（Fallback）、触发进程内软熔断（`closed` → `open` → `half_open` → `closed`）、以及 Grafana / Prometheus 告警可观测性。
- **注入方式**：启动 `scripts/chaos-mock-upstream.py`（临时开启 `networkPolicy.extraEgress` 放行），配置 `--delay-seconds [X]`（> `LLM_REQUEST_TIMEOUT_SECONDS`）或 `--status-sequence [500,500,500,500,500,200]`，令网关主候选失败并观察向备候选切换。

### 3.1 时间线（UTC）

| 时间 | 事件 / 观测证据 |
| :--- | :--- |
| `[HH:MM:SS]` | 启用故障注入 mock 上游，连续发送探测请求 |
| `[HH:MM:SS]` | 主候选超时/5xx：`llm_gateway_fallback_total{from_candidate="primary",reason="[X]"}` 递增，响应头 `x-secguard-upstream` 切换为 `backup` |
| `[HH:MM:SS]` | 连续失败达到阈值（默认 `5`），`/healthz` 与 `llm_gateway_breaker_state{candidate="primary"}` 变为 `2`（`open`） |
| `[HH:MM:SS]` | Prometheus 触发 `LlmGatewayUpstreamErrorOrFallbackHigh` / `LlmGatewayHighP99Latency`（记录实际命中告警与 SLO 预算消耗 `[N]%`） |
| `[HH:MM:SS]` | 撤除故障注入并等待冷却期（默认 `30 s`），`half_open` 单探测成功，熔断状态回到 `0`（`closed`） |

### 3.2 影响与根因机制

- **影响面**：主候选故障期间共触发 `[X]` 次 Fallback、全失败 `502` 响应 `[X]` 次（如有）、网关 P99 延迟峰值 `[X] s`。
- **根因/机制验证**：`ModelRouter.route_chat` 按序尝试候选并在 `TransportError`/5xx/429 时递增 `fallback_total`；`CircuitBreaker` 达到阈值后短路主候选避免持续超时拖垮网关线程，冷却期后经单探测自愈。已知局限：当前软熔断为进程内状态，HPA 扩容多副本时各副本独立计数。
- **MTTR（场景 B）**：`[X] s`（从注入恢复或 Fallback 稳态接管到主候选 `breaker_state=0`）。

---

## 4. 改进行动项（Action Items）

| # | 行动项 | 对应发现 | 优先级 | 计划归属 |
| :-: | :--- | :--- | :---: | :--- |
| 1 | 演练后立即回收 `networkPolicy.extraEgress` 并验证 egress 恢复收紧 | 避免混沌放行规则长期滞留 | P0 | W4 收尾 |
| 2 | 评估是否补充 `redis_exporter` 或保持 `redis_errors_total` 单信号监控 | 当前 4GB 内存预算未挂 exporter | P2 | 视内存余量定 |
| 3 | 多副本场景下持续关注单实例内存内熔断器的独立计数行为 | 进程内熔断器非跨副本共享 | P2 | 架构已知取舍 |
