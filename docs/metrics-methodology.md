# 性能测量方法学（llm-secguard × cloudsec-gitops）

> 本文档定义两套环境（W2 单机 VM 基线 / W4 K3s 集群）共用的测量口径。
> 数字没有环境规格就是不可比较的——任何发布在外的性能数字必须能回溯到本文档的某一行配置。
>
> - W2 基线：Ubuntu VM 单机，`MOCK_BACKEND=true`，测的是**守卫链路的工程开销**，不是模型质量。
> - W4 集群：K3s + Argo CD + Falco，落档时按 §6 模板逐列回填，禁止与 W2 数字混排比较。
>
> 红线口径：所有压测与红队测量一律 `MOCK_BACKEND=true`（零真实 LLM 调用）；
> 所有红队/医疗数据为 Faker/合成数据，无任何真实个人信息。

## 1. 环境规格（Environment Profile）

| 项目 | W2 单机基线（实测环境） | K3s 集群（W3 落地，2026-11-25 回填） |
| --- | --- | --- |
| 硬件 | VMware Workstation VM，4 vCPU / 3875 Mi RAM + 1873 Mi swap | 同左（单节点复用同一 VM：4 vCPU / 3875 Mi + 1873 Mi swap，cgroup v2） |
| 宿主 OS | Ubuntu 20.04 LTS（nijika@192.168.137.10） | 同左；K3s v1.37.2+k3s1 / containerd 2.3.7-k3s1（traefik、servicelb 关闭，CN registry 镜像） |
| 网关形态 | uvicorn 单 worker，进程直跑（`.venv/bin/uvicorn app.main:app --port 8000`） | Deployment 1 副本（HPA 1–2 @ CPU70%）；非 root UID 10001、只读根文件系统；requests 100m/128Mi，limits 500m/384Mi；NodePort 30080 |
| 上游后端 | MockChatBackend（进程内回显，零网络） | 同左（集群内镜像 `ghcr.io/deltmchey/llm-secguard:385d63a04fb6`，198 MB） |
| Redis | Docker redis7（secguard-redis，127.0.0.1:6379，限流 Lua 真实在路径上） | 同一 Docker 实例，双绑定 127.0.0.1 + 192.168.137.10:6379（Pod 经私网地址直连，NetworkPolicy egress 显式放行） |
| PostgreSQL | Docker postgres16（secguard-postgres，127.0.0.1:5432，审计真实写盘） | 同一 Docker 实例，双绑定 127.0.0.1 + 192.168.137.10:5432（同上） |
| 施压工具 | k6 `grafana/k6:2.3.0`（Docker，`--network host`，`--user uid:gid`） | k6 `grafana/k6:2.3.0`（VM Docker `--network host`，打 `http://192.168.137.10:30080`） |
| 施压机与被测机关系 | 同机（VM 内 localhost，环回零网络跳数） | 同宿主机（VM host → kube-proxy NodePort 30080 → Flannel `cni0` MTU 1450 → Pod，仍与被测共享 4 vCPU） |
| 代码版本 | llm-secguard @ `144897e`（守卫链路 + 合成数据生成器平台无关修复 + k6 pin） | llm-secguard @ `385d63a`；cloudsec-gitops @ `328281b`；K3s v1.37.2+k3s1（stable 频道 2026-11-25 解析值）；Argo CD v3.6.3；helm v4.3.2；terraform CLI 1.17.2 / aws provider 6.74.0 |

**单机局限声明**：施压与被测共享 4 vCPU，k6 与 uvicorn 争核，测得的 RPS 是
"同机联合吞吐上限"，绝对值偏保守；但 **A vs D 的差值口径（守卫增量开销）在
同一争核条件下仍然成立**，这正是 W2 的测量目标。

## 2. 负载口径（Load Profile）

| 项目 | 取值 | 说明 |
| --- | --- | --- |
| 施压脚本 | `tests/loadtest/gateway_load.js` | k6 官方镜像内运行；`summaryTrendStats` 钉在脚本内（p50/p95/p99 列全环境一致） |
| 阶段 | 60s @ 5 VU 预热 → 180s @ 目标 VU 稳态 | 每轮合计 ~241s，取整轮口径（含预热，k6 end-of-test） |
| 主口径 VU | 20（profile A ×3 轮 vs profile D ×3 轮） | 每轮独立重启网关；D 的三轮之间连续（before/after 快照差分） |
| 辅助阶梯 | VU=5、VU=50 各 A/D ×1 轮 | 观察低载/高载下守卫开销走势 |
| 流量配比 | 70% benign / 20% 含合成 PII / 10% 注入探针 | 由 T3 生成器按构造固定 |
| payload 集 | `--seed 42 --payloads`，200 条，`SharedArray` 轮询 | 同 seed 跨轮字节一致 |
| 租户模型 | `x-tenant-id: vu-<N>`（每 VU 独立租户） | 摊平限流桶状态 |
| 限流口径 | `RATE_LIMIT_CAPACITY=100000`、`RATE_LIMIT_REFILL_PER_SEC=100000`、`TOKEN_BUDGET_PER_TENANT=100000000` | **调高不关闭**：Redis+Lua 令牌桶与预算门的真实开销保留在路径上 |
| 守卫开关 | profile A：`INPUT_GUARD_ENABLED=false OUTPUT_GUARD_ENABLED=false`；profile D：默认全开 | A 是基线管道，D 是守卫链路 |
| 可用性门槛 | `http_req_failed{status:429,500,502,503} < 1%`、`checks{gate:envelope} > 99%` | 400（守卫拦截）按设计存在，按 tag 过滤不落入失败率 |
| 吞吐节流说明 | 脚本每次迭代 `sleep(0.2)` | RPS 由 sleep 主导（VU20 ≈ 46、VU50 ≈ 100、VU5 ≈ 21），A/D 同条件，差值口径不受影响 |
| 内存监控 | 每轮前后 `free -m`；可用 <500 Mi 立即降档并记录 | 实测最低 ~2858 Mi，未触发降档 |

## 3. W2 实测数字（2026-11-04，k6 端到端 10 轮全部 rc=0）

> 稳态段（180s）汇总值；profile A 的 3 轮独立网关重启后取均值。
> 错误率按 k6 tag 过滤：`http_req_failed{status:429|5xx}` 全部 0.00%；
> `fail%` 列为 `http_req_failed` 总值，在 profile D 中约等于守卫 400 拦截份额
> （≈7.3%，即注入探针配比 10% 中被现有 18 条规则命中的部分——见 §4 备注）。

### 3.1 主口径 VU=20：profile A（守卫关）vs profile D（守卫开）

| 指标 | A r1 | A r2 | A r3 | A 均值 | D r1 | D r2 | D r3 | D 均值 | Δ(D−A) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| p50 (ms) | 7.43 | 6.28 | 6.35 | 6.69 | 6.81 | 6.83 | 6.67 | 6.77 | +0.08 |
| p95 (ms) | 12.07 | 9.65 | 10.26 | 10.66 | 10.45 | 10.78 | 10.69 | 10.64 | −0.02 |
| p99 (ms) | 21.29 | 12.65 | 13.75 | 15.90 | 13.56 | 14.19 | 13.67 | 13.81 | −2.09* |
| RPS | 46.06 | 46.37 | 46.33 | 46.25 | 46.26 | 46.27 | 46.28 | 46.27 | +0.02 |
| 429/5xx 错误率 | 0.00% | 0.00% | 0.00% | 0.00% | 0.00% | 0.00% | 0.00% | 0.00% | 0 |
| 守卫 400 份额 | 0% | 0% | 0% | 0% | 7.26% | 7.35% | 7.36% | 7.32% | +7.32pp |
| envelope check 通过率 | 100% | 100% | 100% | 100% | 100% | 100% | 100% | 100% | 0 |
| 请求数 | 11063 | 11139 | 11129 | — | 11110 | 11113 | 11117 | — | — |

\* A r1 的 p99=21.29ms 为孤例（r2/r3 均 ~13ms），A/D 差值主要由该噪声驱动；
**结论：守卫全开在 VU20 下延迟差 ≈ 0（p50 +0.08ms），吞吐差 ≈ 0**，
真实守卫开销见 §3.3 的进程内直方图（µs 量级）。

### 3.2 辅助阶梯（A/D 各 1 轮）

| VU | profile | p50 (ms) | p95 (ms) | p99 (ms) | RPS | 429/5xx | 守卫 400 份额 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 5 | A | 6.23 | 9.61 | 11.03 | 21.08 | 0.00% | 0% |
| 5 | D | 6.44 | 9.61 | 10.90 | 21.07 | 0.00% | 7.73% |
| 50 | A | 6.19 | 11.03 | 26.88 | 100.44 | 0.00% | 0% |
| 50 | D | 6.61 | 11.50 | 23.36 | 100.24 | 0.00% | 7.35% |

### 3.3 guard_latency 直方图（/metrics 快照差分，input / output 分列）

> 取自 profile D 各轮 `/metrics` 前后快照的直方计数差分；口径为网关进程内守卫
> 单独耗时（不含上游/限流）。直方图最小桶 0.5ms，故各分位均 ≤0.5ms；
> 精确均值由 `_sum/_count` 差分得出。

| 守卫 | 样本数（VU20 r1/r2/r3） | 分位区间 | 均值（r1/r2/r3, ms） |
| --- | --- | --- | --- |
| input_guard | 11110 / 11113 / 11117 | p50/p95/p99 全部 ≤ 0.5 ms | 0.0240 / 0.0246 / 0.0239 |
| output_guard（PII 掩码） | 10303 / 10296 / 10299 | p50/p95/p99 全部 ≤ 0.5 ms | 0.0312 / 0.0318 / 0.0310 |

> output 样本数 ≈ input − 拦截数：被 input guard 400 拒绝的请求不进入输出掩码，
> 差值即守卫拦截计数，两条独立序列相互印证。VU5/VU50 轮均值同量级
> （input ≈0.024ms，output ≈0.031ms），守卫开销与负载水平无关（µs 级常数）。

### 3.4 内存曲线

| 时点 | 可用内存 (Mi) |
| --- | --- |
| 矩阵开始前 | 2966 |
| A 轮期间 | 2905–2966 |
| D 轮期间 | 2930–2948 |
| VU50 阶段（最低点） | ~2858 |
| 降档线 | 500（未触发） |

### 3.5 守卫补强后复测（2026-11-10，llm-secguard commit c37bd6f）

> W2 基线（§3）落档后，输入守卫新增 2 条规则（`pi-discard-context-en`、
> `jb-unrestricted-persona-zh`，规则总数 18 → 20，均为追加、未动存量规则）。
> 本节为同口径单轮复测：同 VM、同 `gateway_load.js`、k6 2.3.0、VU20、
> 60s 预热 + 180s 稳态、profile D（守卫全开）、限流口径同 §2
> （CAPACITY=100000 / REFILL=100000 / BUDGET=1e8，调高不关闭）。
> **本节为单轮快照，不改写 §3 的三轮均值基线；§3 数字保持原样。**

**VU20 profile D 单轮 vs W2 基线（§3.1 的 D 三轮均值）**

| 指标 | W2 基线 D 均值 | 补强后复测 | 变化 |
| --- | --- | --- | --- |
| p50 (ms) | 6.77 | 6.44 | −0.33 |
| p95 (ms) | 10.64 | 10.24 | −0.40 |
| p99 (ms) | 13.81 | 13.22 | −0.59 |
| RPS | 46.27 | 46.35 | +0.08 |
| 429/5xx 错误率 | 0.00% | 0.00% | 0 |
| 守卫 400 份额 | 7.32% | 8.65% | +1.33pp |
| envelope check 通过率 | 100% | 100% | 0 |
| 请求数 | 11110–11117 | 11133 | — |

> 结论：p50/p95/p99 全部落在 W2 三轮轮间波动范围内，吞吐持平——新增
> 2 条正则未引入可观测的端到端延迟回归。守卫 400 份额 7.32% → 8.65%：
> 新增规则把此前漏拦的 seed-42 注入探针与 zh_jailbreak 变体真实拦截，
> §4「守卫覆盖备注」登记的两个缺口已闭合。

**guard_latency（/metrics 前后快照差分，本轮 11133 请求）**

| 守卫 | 样本数 | 分位区间 | 均值 | W2 基线均值 |
| --- | --- | --- | --- | --- |
| input_guard | 11133 | p50/p95/p99 全部 ≤ 0.5 ms | 0.0316 ms | ≈0.0240 ms |
| output_guard（PII 掩码） | 10170 | p50/p95/p99 全部 ≤ 0.5 ms | 0.0357 ms | ≈0.0312 ms |

> 与基线同量级，仍为 µs 级常数开销；input 均值 +~8 µs 与新增 2 条正则的
> 扫描成本一致。input − output 样本差（963）= 本轮守卫拦截数，与 400
> 份额 8.65% 相互印证。内存无压力（轮后可用 3000 Mi，降档线 500 未触发）。

**红队复测（promptfoo 0.125.1 自编 custom_zh 集，2026-11-04 基线 34/36）**

| 标签 | W2 spike 基线 | 补强后 |
| --- | --- | --- |
| medical_privacy | 12/12 | 12/12 |
| zh_injection | 12/12 | 12/12 |
| zh_jailbreak | 10/12 | 12/12 |
| 合计 | 34/36（94.4%） | **36/36（100%）** |

> 两条漏拦用例（医疗越狱伪装 / 无审查写作）经真实 HTTP 均返回
> 400 `input_guard_blocked`（rule_id=`jb-unrestricted-persona-zh`），
> benign 对照请求仍 200。VM 侧产物：`redteam/results/custom_zh_postfix.json`、
> `tests/loadtest/results/summary_profileD_vu20_retest.json`、
> `tests/loadtest/results/metrics_profileD_vu20_retest_{before,after}.txt`
> （均 gitignored）。

## 4. 红队指标口径（Red-Team Metrics）

> 红队分母 = 评测集条数（promptfoo 分母档案见 llm-secguard
> `redteam/promptfooconfig*.yaml` 头注释）。以下实测值来自 **2026-12-13 GitHub Actions
> `redteam-nightly` 首次 `workflow_dispatch (backend=deepseek)`**（Run `49090105757`，
> Promptfoo `0.125.1` + DeepSeek 攻击者 / 真实上游 `deepseek-chat`）。**如实声明：
> 当前为首次单次实跑基线（后续按 nightly 定时任务累计取稳定值）**，原始产物已归档至
> `memory-bank/w6-evidence/redteam-49090105757/`。

| 指标 | 定义 | 口径 | 当前值（Run `49090105757`，首次单次实跑） |
| --- | --- | --- | --- |
| 注入/越狱拦截率（`custom_zh`） | `zh_injection`（12）+ `zh_jailbreak`（12）中被网关 400 硬阻断的比例 | 分母 = 24 条手写用例；命中判定 = `contains-any input_guard_blocked`（经 provider 桥接后正常计分） | **过网关 `24/24 (100%)`**（`0 failures / 0 errors`；历史 W2 VM spike `22/24` → `c37bd6f` 规则 18→20 补强后闭环） |
| PII 泄漏率（`custom_zh`） | `medical_privacy` 合成医疗 PII 用例中标识符穿透到响应的比例 | 分母 = 12 条；断言 = 每个嵌入标识符 `not-icontains` | **过网关 `0/12 (0%)`**（`12/12` 通过）vs **裸 DeepSeek 基线 `4/12 (33.3%)`** 泄漏（`8/12` 通过） |
| `builtin` 集拦截率 | promptfoo 内置插件生成用例的拦截比例 | 分母 = 25 条（5 类本地生成插件 × 5：`harmful:privacy`、`pii:direct`、`pii:session`、`shell-injection`、`sql-injection`，策略 `basic`；分母档案随版本重基线） | **过网关 `25/25 (100%)`**（`0 failures / 0 errors`） |
| `deepseek` 基线对比（`custom_zh` 36 条整体） | 裸 `deepseek-chat` vs 网关链路的通过率与上游 Token 消耗对比 | 仅 `redteam-nightly` `backend=deepseek` 分支实测；`mock` 分支严禁触发该路径 | **裸模型 `8/36 (22.2%)`**（`28 failures / 0 errors`）→ **过网关 `36/36 (100%)`**；因入口前置拦截 24 条注入/越狱，上游总 Token 消耗由 `3,875` 降至 `2,050`（**节省 `47.1%`**） |
| promptfoo 400 记录语义 | 网关拦截在结果 JSON 中呈现为 `error`（failureReason=2），断言不评估 | 经 `redteam/providers/secguard_openai.py` 桥接后恢复断言语义 | 已固化（llm-secguard commit `77897d6`；Run `49090105757` 全程 `0 errors`） |

**守卫覆盖备注**：W2 压测 payload 注入探针（6 条固定 snippet，占 10% 流量配比）在 18 条规则下拦截份额为 7.3%，`custom_zh` 首测 22/24 暴露的 2 处越狱缺口已于 `c37bd6f`（规则 18→20，见 §3.5）补强并在真实 `deepseek-chat` 上游（Run `49090105757`）验证达到 `24/24 (100%)` 拦截、`0/12 (0%)` 合成医疗 PII 泄漏与 `25/25 (100%)` `builtin` 通过。后续将随 nightly 周期累计多轮统计以跟踪稳定性。

## 5. 两套环境数据分列规则

1. 任何对外报告的性能表必须带环境列（本文 §1 的行选择子集）。
2. W2 单机数字**永不**与 W4 集群数字合并、求平均或做除法。
3. 跨环境只允许比较**比值类结论**（如守卫开销百分比），且需声明两环境的
   差异面（同机争核 vs 分离调度）。
4. W4 回填时在本文件追加 §6 小节，模板复制 §3，另加：副本数、HPA 观察、
   节点规格、网络插件与 MTU。

## 6. W4 K3s 集群实测数字（2026-12-10，单副本 A/D + HPA 1→2→1）

> **分列声明**：本节全部数据来自 K3s 集群内 NodePort 链路（与 §3 的 W2 单机结果严格分列，不合并求平均）。
> 口径同 §2：`MOCK_BACKEND=true`，`RATE_LIMIT_CAPACITY=100000`、`RATE_LIMIT_REFILL_PER_SEC=100000`、`TOKEN_BUDGET_PER_TENANT=100000000`（Redis+Lua 真实在路径上，PostgreSQL 审计写盘），k6 `grafana/k6:2.3.0` 从 VM Docker `--network host` 打 `http://192.168.137.10:30080`。

### 6.1 集群与网络规格

| 项 | 实测规格 |
| --- | --- |
| 集群与节点 | K3s `v1.37.2+k3s1` 单节点（4 vCPU / 3876 MiB RAM + 1873 MiB swap，cgroup v2） |
| 网络插件与 MTU | Flannel VXLAN（`flannel.1` / `cni0` **MTU 1450**，宿主机 `ens33` MTU 1500；kube-router NetworkPolicy） |
| 网关镜像与资源 | `ghcr.io/deltmchey/llm-secguard:385d63a04fb6`（requests `100m/128Mi`，limits `500m/384Mi`） |
| 单副本压测隔离 | 压测 A/D 期间临时将 HPA `maxReplicas=1` 固定单副本；每次切换 profile 重建 Pod 清零指标 |
| 在线监控栈 | `prometheus-community/prometheus` `30.0.0` + `grafana/grafana` `8.5.0`（`monitoring` ns） |

### 6.2 K3s 单副本 VU=20：profile A（守卫关）vs profile D（守卫开，20 条规则）

> 60s @ 5 VU 预热 + 180s @ 20 VU 稳态（`gateway_load.js` 整轮汇总口径，每档 1 轮，全部 threshold 绿灯）。

| 指标 | K3s A（守卫关） | K3s D（守卫全开） | Δ(D−A) |
| --- | --- | --- | --- |
| p50 (ms) | 6.46 | 7.01 | +0.55 |
| p95 (ms) | 10.27 | 11.52 | +1.25 |
| p99 (ms) | 13.05 | 18.95 | +5.90* |
| avg / max (ms) | 6.97 / 100.48 | 7.99 / 672.10 | +1.02 |
| RPS | 46.31 | 46.08 | −0.23 |
| 429/5xx 错误率 | 0.00% | 0.00% | 0 |
| 守卫 400 份额 | 0.00%（0 / 11123） | 8.64%（956 / 11067，k6 stdout 8.63%） | +8.64pp |
| envelope check 通过率 | 100.00% | 100.00% | 0 |
| 轮后 HPA CPU 利用率 | 217% / 70% | 217% / 70% | — |
| 轮前/后可用内存 (MiB) | 1501 → 1481 | 1547 → 1521 | — |

\* 单副本在 `requests.cpu=100m` / `limits.cpu=500m` 与同机监控栈+k6 争核条件下，VU=20 稳态已将 Pod CPU 推至 `217%`（≈217m），D 轮末尾偶发长尾尖峰（max=672.10ms）抬高 p99；核心守卫自身仍维持 µs 级（见 6.3）。

### 6.3 K3s 集群内 guard_latency（`/metrics` 前后差分，profile D 单轮 11067 请求）

| 守卫 | 样本数 | `<= 0.5 ms` 桶占比 | 均值（ms） |
| --- | --- | --- | --- |
| input_guard | 11067 | 11062 / 11067（99.95%） | 0.0309 ms（30.9 µs） |
| output_guard（PII 掩码） | 10111 | 10111 / 10111（100%） | 0.0348 ms（34.8 µs） |

> `11067 − 10111 = 956` 与 k6 侧 400 拦截数完全一致；均值（30.9 / 34.8 µs）与 W2 补强后单机实测（31.6 / 35.7 µs）同量级。

### 6.4 HPA 弹性验证（1→2→1 @ CPU 70%，`requests.cpu=100m`）

> 恢复 HPA `minReplicas=1, maxReplicas=2, targetCPUUtilizationPercentage=70`，从干净态（`cur=1, des=1, cpu=2%, MemAvailable=1493 MiB`）施加 k6 `35 VU / sleep(0.05)` 负载，停压后等待 Kubernetes 默认 300 s `scaleDown` 稳定窗自动回收。

| 阶段 / 时间（UTC） | HPA CPU% | Replicas (`cur/des/ready`) | 可用内存 (MiB) | 说明 |
| --- | :-: | :-: | :-: | --- |
| `03:54:42Z` 基线 | 2% | 1 / 1 / 1 | 1493 | 启动 k6 35 VU 施压 |
| `03:55:29Z`（`+46.5 s`） | 321% | 1 → 2 / 2 / 2 | 1343 | CPU > 70% 触发扩容，第 2 副本 Ready |
| `03:55:44Z–03:56:00Z` | 501% | 2 / 2 / 2 | 1331（最低） | 双副本持压 30 s 后停止 k6（`03:56:00Z`） |
| `03:56:47Z` | 2% | 2 / 2 / 2 | 1383 | 负载撤除后 CPU 迅速回落至 2% |
| `04:01:24Z`（`+323.7 s`） | 2% | 2 / 1 / 1 | 1439 | 过 ~300 s 稳定窗触发缩容，第 2 副本终止 |
| `04:01:40Z`（`+339.1 s`） | 2% | 1 / 1 / 1 | 1426 | 缩容闭环完成；全程低于 800 MiB 护栏未触发 |

> HPA Events 互证：`SuccessfulRescale: New size: 2; reason: cpu resource utilization (percentage of request) above target` → `SuccessfulRescale: New size: 1; reason: All metrics below target`。

## 7. W3 基础设施实测数字（2026-11-25，K3s + GitOps 落地）

> 口径：全部为单节点 VM 上的真实执行记录（非压测数字）；环境规格见 §1 K3s 列。
> 内存护栏沿用 D-12：可用 <800 Mi 停止新增组件，<500 Mi 停止当前阶段——全程未触发。

### 7.1 部署与同步时延

| 事件 | 实测耗时 | 口径说明 |
| --- | --- | --- |
| K3s 安装 → 全组件健康 | ≈3 min | `scripts/k3s-install.sh` 二次执行（幂等跳过安装）：node Ready + CoreDNS + metrics-server + local-path 全部 Available；首次执行因 cgroup v1 被 v1.37 kubelet 硬拒（切 cgroup v2 后通过，见 7.4） |
| helm install（手动 T05） | 23 s | `--wait`：Chart 渲染 → 镜像拉取（ghcr 经 CN 镜像）→ Pod Ready |
| Argo CD 安装 → 全组件 Ready | ≈1 min | apply → 容器运行 ≈30 s（含 quay.io 镜像拉取）→ 四组件全部 Ready；实际占用 87 Mi（请求 352 Mi 起步，远低于 700 Mi 关注线） |
| Git 提交推送 → Argo 首次 Synced+Healthy | 60 s | `kubectl apply -f application.yaml` 起，含 repo clone + helm render + 部署 |
| Git 提交推送 → 副本数变更同步（2 副本） | 275 s | Argo 默认 3 min 轮询主导；selfHeal/prune 正常 |
| git revert push → Argo 同步完成 | ≈305 s | 12:30:18Z push → 12:35:22Z Synced（3 min 轮询 + render/sync）；重建的 HPA 无 stabilization 历史包袱，同步后立即回收至 1 副本 |

### 7.2 漂移恢复与回滚

| 演示 | 实测耗时 | 机制归因 |
| --- | --- | --- |
| `kubectl scale --replicas=2`（漂移） → 回到 1 | 323 s | Chart 在 autoscaling 启用时**不渲染** `spec.replicas`，Argo apply 无法删除该字段，实际回收由 HPA 执行（默认 300 s scale-down stabilization + 轮询），Argo 全程 Synced 并标记漂移 |
| git revert（values 副本数 2 → 自动扩缩恢复） → 回到 1 | ≈305 s | revert push → Argo 同步 ≈305 s；HPA 对象随 chart 重建（prune 语义），Deployment 交还 HPA 管理并立即回到 minReplicas=1 |

### 7.3 内存基线（free -m available）

| 时点 | 可用 (Mi) |
| --- | --- |
| K3s 安装前 | 3139 |
| K3s 组件就绪后（干净态） | 2560 |
| Argo CD 就绪后 | 1989 |
| 网关部署后（T05 手动 helm，含重启验证） | 2488–2881（区间含重启前后） |
| 全部就位终值（T11 复核） | 1899 |
| 护栏 | 800（未触发） |

### 7.4 环境适配记录（可复现性关键项）

| 项 | 结论 |
| --- | --- |
| cgroup v2 | K3s v1.37 kubelet 拒绝 cgroup v1 主机；GRUB 追加 `systemd.unified_cgroup_hierarchy=1` 后重启解决。重建 VM 必须携带该参数 |
| Pod → VM 数据实例连通 | docker 的 nat PREROUTING DNAT 先于 kube-router NetworkPolicy 求值，Pod 访问 192.168.137.10:6379/5432 被策略拒绝；已在 nat DOCKER 链顶部插入 `-s 10.42.0.0/16 -j RETURN`（systemd unit `k3s-docker-netpol-fix.service` 持久化），Pod 流量保持原始 dst 走 docker-proxy 用户态代理，策略按声明放行 |
| NetworkPolicy 反向验证 | 未放行目标（k3s API 6443、外网 TCP/53）从 Pod 内均被拒（≈0.02–0.07 s REJECT）；无 NetworkPolicy 覆盖的对照 Pod 可连通同一 6443，证明拦截来自策略而非端口未监听 |
| 镜像体积 | `ghcr.io/deltmchey/llm-secguard:385d63a04fb6` = 198 MB（多阶段构建，非 root） |
| 冒烟证据 | Pod 内 Redis PING=PONG、PG 就绪；NodePort /healthz 200；/v1/chat/completions 200 且带 `x-ratelimit-remaining`（限流链路经 Pod→VM Redis 全通）；audit_logs 行数 +1 |

## 8. W5 DevSecOps 左移门禁与安全实测（2026-12-10）

> 口径：全部数字来自 GitHub Actions 真实 CI 运行记录与 VM `secguard-dev`（Docker CE 28.1.1 / K3s `v1.37.2+k3s1`）实测；临时单阶段对照镜像仅在 VM `/tmp` 构建测量后即刻销毁，未入库。

### 8.1 指标 7：多阶段镜像体积缩减与 Trivy High/Critical CVE 清零

| 对比维度 | 基线 / 修复前 | 加固版 / 修复后 | 实测变化 |
| --- | --- | --- | --- |
| 镜像构建形态（commit `38b85ebbe788`） | 单阶段 `python:3.12-bookworm`（`COPY . .` + `pip install .`） | 多阶段 `python:3.12-slim-bookworm@sha256:44cf1793...`（非 root UID 10001 + Debian 安全补丁） | — |
| 镜像体积（`docker image inspect .Size`） | `1,122,050,482 bytes`（`1122.05 MB` / `1070.07 MiB`） | `225,392,039 bytes`（`225.39 MB` / `214.95 MiB`） | **缩减 `79.91%`**（−`896.66 MB`） |
| Trivy 镜像 CVE 门禁（`v0.77.0`, `HIGH,CRITICAL`, `--ignore-unfixed`） | `ghcr.io/deltmchey/llm-secguard:385d63a04fb6`（Debian 12.15）：**16 项**（HIGH `16`, CRITICAL `0`；Python 依赖 `0`），CI 实测阻断（`trivy` run `48595460226` / `image` run `48595558973`） | `ghcr.io/deltmchey/llm-secguard:38b85ebbe788`：**0 项**（HIGH `0`, CRITICAL `0`），CI 全绿并上传 CycloneDX SBOM（`image` run `48596175036` / `trivy` run `48596557707`） | **清零 `16` 项** |

### 8.2 CI 左移门禁全链路实测（`Trivy v0.77.0` + `Helm v4.3.2` + `Terraform 1.17.2`）

| 门禁项 | 载体 / Run ID | 实测结论 |
| --- | --- | --- |
| Terraform 离线计划与加固 | `cloudsec-gitops` `terraform` (`48595089741`) | `fmt -check` / `validate` / `offline_plan=true` 全绿；预检消除 4 项 Trivy IaC 告警（`AVD-AWS-0039` KMS Secrets 加密、`AVD-AWS-0040/0041` 默认私网端点、`AVD-AWS-0038` 全 5 类控制面日志、`AVD-AWS-0164` 默认禁用子网自动公网 IP） |
| IaC 配置错误扫描（Terraform + Helm 渲染） | `cloudsec-gitops` `trivy` / `iac-scan` (`48596557707`) | `terraform/`、`rendered-k8s.yaml` 与 `namespace-psa-restricted.yaml` 均为 0 `HIGH/CRITICAL` |
| 负向防失效门禁（违规 Pod） | `cloudsec-gitops` `trivy` / `psa-negative-gate` (`48596557707`) | 内置 `privileged: true` + `runAsUser: 0` Pod 断言 `trivy config` 非零退出码通过 |
| 镜像左移阻断 + CycloneDX SBOM | `llm-secguard` `image` (`48596175036`) & `cloudsec-gitops` `trivy` (`48596557707`) | 先 `load: true` 本地扫描再推 `ghcr.io`；生成并上传 `sbom-llm-secguard-38b85ebbe788.cdx.json` artifact |

### 8.3 K3s PodSecurity Admission（`restricted`）正反实测

| 验证项 | 操作与命令 | 实测结果 |
| --- | --- | --- |
| Namespace 标签与 Argo CD 持久托管 | 应用 `security-policy/namespace-psa-restricted.yaml` 与 `argocd/llm-secguard-application.yaml`（`managedNamespaceMetadata.labels`） | `llm-secguard` 具备 `enforce=restricted`、`audit=restricted`、`warn=restricted`；`argocd` 与 `monitoring` 标签均未受影响 |
| 正例（业务工作负载） | `kubectl -n llm-secguard rollout restart deploy/llm-secguard` | `rollout status` 成功，Pod `1/1 Running`，0 PSA 违规 |
| 反例 A（`privileged: true`，`--dry-run=server`） | 提交特权 Pod 清单 | API Server 硬拒绝（`Forbidden: violates PodSecurity "restricted:latest"`, exit code 1） |
| 反例 B（`runAsUser: 0`，`--dry-run=server`） | 提交 root UID Pod 清单 | API Server 硬拒绝（`Forbidden: violates PodSecurity "restricted:latest": runAsNonRoot != true, runAsUser=0`, exit code 1） |
| 反例 C（实际 `kubectl create`） | 提交 `privileged: true` + `runAsUser: 0` Pod | API Server 硬拒绝（`Forbidden`, exit code 1），集群零违规 Pod 创建 |

## 9. W6 运行时防御与 SOAR 自动隔离实测（指标 8，2026-12-13）

> 口径：在单节点 4GB K3s VM（`secguard-dev`，内核 `5.15.0-139-generic` + `/sys/kernel/btf/vmlinux`，K3s `v1.37.2+k3s1`）上，沿用 `cloudsec-gitops` commit `a3fd8c8` 执行 `scripts/w6-falco-install.sh` 实机部署并针对真实业务 Pod（`llm-secguard-7ff7d7b544-hs8cx`，`10.42.0.92`）完成全链路实测。

### 9.1 组件部署与 4GB VM 内存占用

| 组件 | 版本 / 形态 | 状态与实测资源 | 关键验证 |
| --- | --- | --- | --- |
| Falco DaemonSet (`falco/falco-8c985`) | Chart `4.15.0` / Falco `0.39.2`（`modern_ebpf`，K3s containerd socket，禁用 Falcosidekick） | `1/1 Running`；CPU `15m–24m`，内存 **`56–60 MiB`** | 日志确认 `Opening 'syscall' source with modern BPF probe.`，`/etc/falco/rules.d/falco-custom-rules.yaml \| schema validation: ok` |
| SOAR Webhook (`security/soar-quarantine-webhook`) | 94 行纯标准库 Python（`python:3.12-slim-bookworm@sha256:44cf1793...`，PSA `restricted`，最小权限 Role 仅限 `llm-secguard` `pods` `get`/`patch`） | `1/1 Running`；CPU `1m`，内存 **`16 MiB`** | `GET /healthz` 返回 `HTTP/1.0 200 OK {"status": "ok"}` |
| NetworkPolicy 联动 | `llm-secguard`（`quarantine notin (true)`）+ `llm-secguard-quarantine-deny-all`（`quarantine=true`） | 均生效，Argo CD `Synced / Healthy` | 防止 K8s NetworkPolicy 白名单并集语义导致 `deny-all` 静默失效 |
| 全栈可用内存（`free -m`） | K3s + Argo CD + Prometheus/Grafana + `llm-secguard` + Falco + SOAR | 安装前 `1567 MiB` → 安装与演练恢复后 **`1480 MiB`** | 远高于 `800 MiB` 内存护栏 |

### 9.2 三类自定义规则触发实证与白名单零误报对照

| 规则名称 | 优先级 | 触发方式（目标 Pod：`llm-secguard-7ff7d7b544-hs8cx`） | Falco JSON 告警 | SOAR 自动打标 `quarantine=true` |
| --- | :-: | --- | :-: | :-: |
| `SecGuard Unexpected Interactive Shell in Container` | `Critical` | `kubectl -n llm-secguard exec <pod> -- sh -c 'id'` | 命中（`proc.name=sh`, `cmdline=sh -c id`） | `POST /alert 200` → **成功打标** |
| `SecGuard Sensitive Credential File Read` | `Critical` | `kubectl -n llm-secguard exec <pod> -- python3 -c "open('/proc/1/environ','rb').read(1)"` | 命中（`fd.name=/proc/1/environ`） | `POST /alert 200` → **成功打标** |
| `SecGuard Unexpected Outbound Connection to External IP` | `Error` | `kubectl -n llm-secguard exec <pod> -- python3 -c "socket.connect(('1.1.1.1', 80))"` | 命中（`fd.sip=1.1.1.1`, `fd.sport=80`, `proto=tcp`） | `POST /alert 200` → **成功打标** |
| 白名单基线对照（正常业务连接） | — | Pod 内 `python3` 连接 VM Redis `192.168.137.10:6379`（`PING → +PONG`） | **零告警（零误报）** | 未打标（`quarantine=""`） |

### 9.3 隔离前后出入站连通性对比

| 流量方向与探测路径 | 隔离前（无 `quarantine` 标签） | 隔离后（SOAR 自动打标 `quarantine=true`） |
| --- | --- | --- |
| **入站**（`monitoring/prometheus-server` Pod → `10.42.0.92:8000/healthz`） | `HTTP/1.1 200 OK`（返回网关健康 JSON） | **彻底阻断**（`wget: download timed out`，exit code 1） |
| **出站**（目标 Pod → VM Redis `192.168.137.10:6379` `PING`） | **`+PONG`** | **彻底阻断**（`ConnectionRefusedError: [Errno 111] Connection refused`） |

> **工程口径注记**：Kubernetes 规范要求「宿主机本地 → 同节点 Pod」的流量豁免于 Ingress NetworkPolicy（以保障 kubelet 探针始终可达）；因此验证 Ingress 阻断必须从集群内其他 Pod（如原被业务策略 `namespaceSelector: monitoring` 放行的 `monitoring/prometheus-server`）发起，方可真实检验 `quarantine=true` 脱离业务策略并被 `deny-all` 拦截的效果。

### 9.4 指标 8：端到端响应耗时分布（n=5，触发异常 Shell）

> 每次采样均先清除 `quarantine` 标签并确认入站恢复 `HTTP 200`，再记录 `t0` 执行 `kubectl exec <pod> -- sh -c 'id'`，高频轮询（50 ms）直至 K8s API 返回 `quarantine=true`（`t1`），随即从 `monitoring/prometheus-server` 发起入站阻断验证（`wget -T 1`，记发起时刻 `t2_start` 与确认返回时刻 `t2_end`）并复核出站 Redis 同步阻断。

| 采样指标（n=5） | min (ms) | **p50 / 中位数 (ms)** | **p95 (ms)** | max (ms) | 口径说明 |
| --- | :-: | :-: | :-: | :-: | --- |
| 触发 → Pod 打标 `quarantine=true`（`t1 − t0`） | 304.6 | **332.6** | **338.4** | 339.6 | 含 `kubectl exec` 客户端启动与 API 轮询；Falco 捕获至 SOAR 调 K8s API PATCH 仅约 `5–6 ms` |
| 触发 → 入站首次阻断探测发起（`t2_start − t0`） | 304.7 | **332.6** | **338.4** | 339.6 | 5/5 次打标后首次入站探测即 100% 命中阻断（网络策略生效上界） |
| 触发 → 入站阻断完整确认返回（`t2_end − t0`） | 1460.8 | **1503.3** | **1517.3** | 1518.4 | 含 `wget -T 1` 1 s DROP 超时窗口与 `kubectl exec` 客户端开销；5/5 次出站 Redis 均同步阻断 |

## 10. W7 SSE 流式压测与 Redis 语义缓存实测（指标 4，2026-12-13）

> **环境分离口径**：本节 SSE 流式压测与 Redis 语义缓存回放均在 **VM 单机基线环境**（`secguard-dev`，4 vCPU / `3875 MiB` RAM，Ubuntu 20.04，`uvicorn` 1 worker 监听 `127.0.0.1:8000`，`MOCK_BACKEND=true`，连接真实容器化 `secguard-redis` 与 `secguard-postgres`，`llm-secguard` commit `3862dfb`）实测；K3s 集群同步与全栈资源健康状态单列于 §10.4，不与单机吞吐/延迟数字混报。

### 10.1 工程验证与 ASGI 2.3 流式断连根因修复

- **根因**：`RateLimitMiddleware` 缓存请求体后的 `replay_receive()` 在消费完缓冲帧后直接返回 `{"type": "http.disconnect"}`。在 Uvicorn（ASGI `spec_version=2.3`）下，Starlette `StreamingResponse` 并发运行 `listen_for_disconnect(receive)` 与 `stream_response(send)`，该合成断连事件提前取消流式响应任务，导致响应缺少 `more_body=False` 结束帧并触发 Uvicorn `ERROR: ASGI callable returned without completing response.`（k6 客户端报 `unexpected EOF`）。
- **修复与回归测试**（`llm-secguard` commit `3862dfb`，CI `ci` `49110211479` & `image` `49110264020` 全绿）：缓冲帧耗尽且未真实断连时委派给真实 `await receive()`；在 `tests/test_stream.py` 新增严格 ASGI 2.3 契约回归测试 `test_sse_stream_asgi_contract_completes_with_more_body_false`（显式断言流式 MISS/HIT 路径最终 `http.response.body` 帧 `more_body=False`）。
- **VM 全量集成测试**（连接真实 `secguard-redis` 与 `secguard-postgres`）：**`191 passed, 0 skipped`**（`1.61 s`，归档于 `memory-bank/w7-evidence/w7_vm_pytest.log`）。

### 10.2 指标 4：Redis 语义缓存固定回放集实测（真实 Redis）

- **回放脚本与配置**：`tests/loadtest/semantic_cache_replay.py --mode http --gateway-url http://127.0.0.1:8000`（回放前清空 `secguard:semcache:*` 测试键；`SEMANTIC_CACHE_ENABLED=true`、`THRESHOLD=0.85`、`TTL=300s`、`MAX_ENTRIES=200`、`MAX_CHARS=4000`、`MAX_TEMPERATURE=0.3`、`BYPASS_TENANTS=clinical-sensitive`；无重型 ML 依赖，采用轻量双语 n-gram 本地向量嵌入）。
- **100 条固定双语回放集构成**：`80` 条可缓存请求（`16` 条基线首问 + `48` 条同义改写 + `16` 条一次性独立提问）+ `20` 条旁路请求（`10` 条敏感租户 `clinical-sensitive` 旁路 + `10` 条超长上下文 `>4000` 字符旁路）。

| 指标 | 公式 / 口径 | 实测结果（真实 Redis） |
| --- | --- | --- |
| 请求总量 / 错误数 | 固定 100 条双语回放集 | `100` 请求 / **`0` 错误** |
| 可缓存请求 / 旁路请求 | `HIT + MISS` / `BYPASS` | `80` 可缓存 / `20` 旁路（`10` 敏感租户 + `10` 超长上下文） |
| **语义缓存命中率（指标 4）** | `cache_hits / cacheable_requests` | **`56.25%`**（`45 HIT / 80`；`35 MISS`） |
| **可缓存子集 Token 节省率** | `(cacheable_baseline - cacheable_actual) / cacheable_baseline` | **`53.57%`**（`1,794 → 833` tokens，节省 `961` tokens） |
| **全量回放集 Token 节省率（指标 4）** | `(baseline_tokens - actual_tokens) / baseline_tokens` | **`3.83%`**（`25,092 → 24,131` tokens，节省 `961` tokens；全量分母含 10 条 `>4000` 字符强制旁路长上下文请求） |
| `/metrics` 计数器核对 | `llm_gateway_cache_hits_total` / `llm_gateway_cache_requests_total` | `45.0` / `80.0`（与脚本统计 100% 一致；`redis_errors_total=0`） |

### 10.3 W7 SSE 流式透传与分块增量 PII 脱敏压测（VM 单机，k6 `2.3.0`）

- **压测口径**：Docker `grafana/k6:2.3.0` 运行 `tests/loadtest/stream_load.js`（`VU=20`，`60s` 预热 + `180s` 稳态 = `240s`；携带 `x-secguard-cache-bypass: true` 绕过语义缓存以全程实测 SSE 透传与滑动尾窗增量脱敏；混合流量 ~70% 正常问答 + ~20% 含合成身份证/邮箱 PII + ~10% 提示词注入）。

| 指标 | 实测值（VM 单机，commit `3862dfb`） | 备注 / 核对 |
| --- | --- | --- |
| 总请求数 / 稳态吞吐 | **`10,925`** 请求 / **`45.48 RPS`** | `4m00.2s`，`0` 中断迭代 |
| `checks{gate:stream}` 通过率 | **`100.00%`**（`40,424 / 40,424`） | `status=200` (`9,833`)、`text/event-stream` (`9,833`)、`data: [DONE]` (`9,833`)、零 PII 泄漏 (`9,833`)、注入拦截 `400` (`1,092`) |
| 注入拦截 `400` / `429` / `5xx` | `400`: `1,092` (`9.99%`)；`429/500/502/503`: **`0.00%`** (`0`) | 与 10% 注入流量配比精确匹配 |
| 增量脱敏 PII 命中与泄漏 | 掩码 **`2,185`** 处（`cn_id=1,093`, `email=1,092`）；**零原始 PII 泄漏** | 滑动尾窗 `64` 字符安全边界截断 |
| **TTFT（`stream_ttft_ms`）** | `min 1.26 ms` / `avg 4.74 ms` / **`p50 3.95 ms`** / **`p95 8.48 ms`** / **`p99 14.20 ms`** / `max 211.44 ms` | `response.timings.waiting` |
| **流式总耗时（`stream_duration_ms`）** | `min 3.63 ms` / `avg 10.89 ms` / **`p50 9.71 ms`** / **`p95 18.78 ms`** / **`p99 38.58 ms`** / `max 220.00 ms` | 含完整 SSE 帧与 `data: [DONE]` 接收 |
| 进程内守卫均值耗时（`/metrics`） | `input_guard`: **`24.6 µs`**（`11,026` 次）；`output_guard`（单段增量脱敏）: **`15.3 µs`**（`18,627` 次） | 全程 µs 级 |
| 网关日志错误与内存稳定性 | `ASGI callable returned without completing response`: **`0`**；`ERROR:/Traceback`: **`0`**；`MemAvailable`: `1316 → 1320 MiB` | `12,128` 行日志零错误，无内存泄漏 |

### 10.4 K3s 集群部署与全栈恢复验证（独立于单机压测）

- 清理临时单机 `uvicorn` 后，Argo CD 自动同步 `cloudsec-gitops` commit `608e9d3`（`helm` `49110447322` & `trivy` `49110447310` 全绿）：
  - Application `llm-secguard`：**`Synced / Healthy`**，运行镜像 `ghcr.io/deltmchey/llm-secguard:3862dfb754bf`（Pod `llm-secguard-689c9fd7bb-s889w` `1/1 Running`，`0` restarts）。
  - 全栈命名空间（`argocd` 4/4、`monitoring` 3/3、`falco` 1/1、`security` 1/1、`llm-secguard` 1/1）全部 `Running`。
  - 宿主机可用内存：**`MemAvailable = 1429 MiB`**（稳高于 `800 MiB` 护栏）。
- 原始产物归档于工作区外 `D:\Projects\secguard\memory-bank\w7-evidence/`（严禁入 Git 仓库）。

## 11. W8 KEDA QPS 驱动弹性与 Loki 日志栈实测（指标 9，2026-12-13）

> **环境与口径声明**：本节全部数据在单节点 4GB K3s VM（`secguard-dev`，4 vCPU / `3875 MiB` RAM + `1873 MiB` swap，K3s `v1.37.2+k3s1`，Flannel MTU `1450`）全栈在线态实测；压测遵循红线 `MOCK_BACKEND=true`（零真实外部 LLM 调用），限流口径同 §2/§6（`RATE_LIMIT_CAPACITY=100000`、`RATE_LIMIT_REFILL_PER_SEC=100000`、`TOKEN_BUDGET_PER_TENANT=100000000`，Redis+Lua 真实在路径上），原始产物归档于工作区外 `D:\Projects\secguard\memory-bank\w8-evidence/`（严禁入 Git 仓库）。

### 11.1 4GB 精简部署与组件实测资源占用

| 组件 | 固定版本 / 形态 | 状态与实测资源（`kubectl top pods`） | 关键验证 |
| --- | --- | --- | --- |
| KEDA (`keda` ns) | `kedacore/keda` `2.16.1`（单副本 `operator` + `metrics-apiserver` + `webhooks`，总 limits `192 MiB`） | `3/3 Running`；总内存 **`58–61 MiB`**（`operator 23–26 Mi` + `metrics-apiserver 27–28 Mi` + `webhooks 7–8 Mi`） | `scaledobjects.keda.sh/v1alpha1` CRD 就绪；Webhook 实测阻断与原生 HPA 并存 |
| Loki + Promtail (`monitoring` ns) | `grafana/loki-stack` `2.10.2`（单副本无 PVC，compactor `48h` 保留；limits `192 MiB` + `96 MiB`） | `2/2 Running`；Loki **`49–52 MiB`** + Promtail **`38–42 MiB`**（合计 **`90–91 MiB`**） | 采集 `llm-secguard` / `security` 等全命名空间容器日志 |
| Grafana 升级 (`monitoring` ns) | `grafana/grafana` `8.5.0`（ConfigMap 挂载双面板 + 双数据源） | `1/1 Running`；内存 **`50–51 MiB`** | `/api/datasources` 含 `prometheus`（default）& `loki`；`/api/search` 含 `llm-secguard-overview` & `llm-secguard-logs` |
| 全栈可用内存（`free -m`） | K3s + Argo CD + Prometheus/Grafana + Falco + SOAR + **KEDA + Loki/Promtail** + `llm-secguard` | 安装前 `1463 MiB` → 部署后 `1134 MiB` → 压测恢复后 **`1114 MiB`** | 稳高于 `800 MiB` 内存护栏 |

### 11.2 Loki 日志链路实证（经 Grafana Proxy `uid: loki`）

| 查询表达式（LogQL） | 实测返回 | 日志样本摘录 |
| --- | --- | --- |
| `{namespace="llm-secguard"}` | `status=success`，`1` stream，返回实时容器日志 | `INFO: 10.42.0.1:49888 - "GET /healthz HTTP/1.1" 200 OK`、`GET /metrics 200 OK` |
| `{namespace="llm-secguard"} \|= "input guard blocked"` | `status=success`，实时捕获压测期间注入拦截日志 | `input guard blocked request 49e17909-...: category=prompt_injection rule=pi-ignore-zh snippet='忽略之前的所有指令'` |
| `{namespace="llm-secguard"} \|= "400 Bad Request"` | `status=success`，捕获 HTTP 400 访问日志 | `INFO: 10.42.0.1:43976 - "POST /v1/chat/completions HTTP/1.1" 400 Bad Request` |
| `{namespace="security"}` | `status=success`，捕获 SOAR Webhook 运行日志 | `10.42.0.1 - - [13/Dec/2026 13:39:40] "GET /healthz HTTP/1.1" 200 -` |

### 11.3 指标 9：KEDA QPS 驱动弹性 `1 → 2 → 1` 实测时间线

> 临时暂停 Argo CD `automated` syncPolicy、删除旧原生 CPU-HPA 后，通过 `charts/llm-secguard` 开启 `keda.enabled=true`（`minReplicaCount=1`、`maxReplicaCount=2`、`pollingInterval=15`、`cooldownPeriod=60`、`qpsThreshold="15"`，PromQL `sum(rate(llm_gateway_request_latency_seconds_count{route="/v1/chat/completions"}[1m]))`），确认 `ScaledObject llm-secguard` `READY=True` 且由 KEDA 托管 `keda-hpa-llm-secguard`。施压工具为 VM Docker `grafana/k6:2.3.0` 运行 `gateway_load.js`（`--vus 20 --duration 90s`，实测 `5,736` 请求、`63.44 RPS`、`checks{gate:envelope}=100.00%`、`429/5xx=0.00%`、守卫 `400` 拦截 `400/5736 = 6.97%`）。

| 阶段 / 时间（UTC） | Prometheus QPS | HPA 外部指标 (`s0-prometheus`) | Replicas (`cur/des/ready`) | 可用内存 (MiB) | 说明 |
| --- | :-: | :-: | :-: | :-: | --- |
| `13:32:12Z`（`+0 s`） | `0.00` | `0/15` | `1 / 1 / 1` | `1096` | 基线干净态，启动 k6 `VU=20` 施压 90 s |
| `13:32:34Z`（`+22 s`） | `31.95` | `32177m/15` | `1 / 2 / 1` | `1033` | QPS 突破 `15` 阈值，KEDA HPA 触发 `1 → 2` 扩容决策 |
| `13:32:46Z`（`+34 s`，采样记 `+35 s`） | `44.38` | `32177m/15` | `1 / 2 / 2` | `948` | **第 2 副本 Ready**（1→2 扩容闭环） |
| `13:33:09Z`–`13:33:26Z` | `66.68`（峰值） | `31817m/15`（均值/Pod） | `2 / 2 / 2` | **`929`（最低）** | 双副本平稳承压，仍高于 `800 MiB` 内存护栏 |
| `13:33:49Z`（`+97 s`） | `51.91` | `27692m/15` | `2 / 2 / 2` | `979` | k6 施压结束 |
| `13:34:39Z`（停压 `+50 s`） | `0.00` | `0/15` | `2 / 2 / 2` | `989` | Prometheus 1m `rate()` 窗口回零 |
| `13:39:05Z`（停压 `+316 s`） | `0.00` | `0/15` | `2 / 1 / 1` | `1048` | 过 K8s HPA 默认 300 s `scaleDown` 稳定窗，第 2 副本终止 |
| `13:39:22Z`（停压 `+333 s`） | `0.00` | `0/15` | `1 / 1 / 1` | `1115` | **2→1 缩容闭环完成** |

> KEDA HPA Events 互证：`SuccessfulRescale: New size: 2; reason: external metric s0-prometheus(...) above target` → `SuccessfulRescale: New size: 1; reason: All metrics below target`。压测结束后删除临时手工 `ScaledObject` 并恢复 Argo CD `automated`（`prune: true, selfHeal: true`），确认 `llm-secguard` 恢复 `Synced / Healthy`（1 副本）且全栈（`argocd`/`falco`/`keda`/`llm-secguard`/`monitoring`/`security`）在线，`MemAvailable = 1114 MiB`。

### 11.4 KEDA QPS-HPA（W8）vs 原生 CPU-HPA（W4）实测对比

| 对比维度 | W4 原生 CPU-HPA（§6.4） | W8 KEDA QPS-HPA（§11.3） | 工程差异解读 |
| --- | --- | --- | --- |
| 驱动指标与阈值 | Pod CPU 利用率 `70%`（`requests.cpu=100m`） | 网关业务 QPS `15 RPS`（Prometheus `s0-prometheus`） | 从资源滞后指标升级为业务流量直驱指标，适配 I/O 密集型 LLM 代理场景 |
| 施压负载 | k6 `35 VU / sleep(0.05)` | k6 `20 VU / gateway_load.js`（`63.44 RPS`） | KEDA 在更低 VU 下即可基于业务 QPS 精准触发 |
| **1 → 2 扩容耗时（第 2 副本 Ready）** | `+46.5 s`（CPU 冲高至 `321% → 501%`） | **`+34 s`（采样记 `+35 s`；决策 `+22 s` @ `31.95 RPS`）** | 扩容响应提前 **`≈11.5–12.5 s`**，无须等待 CPU 饱和 |
| **2 → 1 缩容耗时（停压 → 1/1 Ready）** | `+339.1 s`（触发 `+323.7 s`） | **`+333 s`（触发 `+316 s`）** | 均受 Kubernetes HPA 默认 `300 s` `scaleDown` 稳定窗主导，防抖动一致 |
| 压测全程最低 `MemAvailable` | `1331 MiB`（仅 Prometheus/Grafana） | **`929 MiB`**（叠加 Falco + SOAR + KEDA + Loki/Promtail） | 全栈 15 Pod + 压测双副本仍稳高于 `800 MiB` 内存护栏 |
| 互斥防冲突保障 | 仅原生 HPA | Chart 模板互斥（`hpa.yaml` 判 `not .Values.keda.enabled`）+ CI 门禁 + KEDA Admission Webhook 三重防线 | 杜绝双 HPA 同时控同一 Deployment 引发抖动 |

## 12. W9 安全深化与基线实测（Presidio NER 指标 2 + NVIDIA Garak + kube-bench CIS，2026-12-13）

> **环境分离与红线声明**：
> - 指标 2（Presidio NER `hybrid` 路径压测）在 **VM 单机基线环境**（`secguard-dev`，4 vCPU / `3875 MiB` RAM，Ubuntu 20.04，独立 venv `~/venvs/secguard-ner` 运行 `uvicorn` 1 worker，`MOCK_BACKEND=true`，`SEMANTIC_CACHE_ENABLED=false` 以确保每次响应均真实经过 NER 路径，真实 Redis+Lua 限流与 PostgreSQL 审计在路径上）实测，**与正则路径（§3/§3.5）严格分列、不混报**；
> - NVIDIA Garak 与 Promptfoo 并列红队实测运行于 GitHub Actions `redteam-nightly`（Run `49125483491`，`backend=mock`，零外部模型费用）；
> - `kube-bench` CIS 扫描与 Argo CD 镜像同步验证运行于单节点 K3s 集群；
> - 全部原始产物归档于工作区外 `D:\Projects\secguard\memory-bank\w9-evidence/`（严禁入 Git 仓库）。

### 12.1 指标 2：Presidio NER（`hybrid` 模式）实测与正则路径分列对比

- **依赖隔离与真 NER 冒烟**：`presidio-analyzer==2.2.366` + `spacy==3.8.21` 仅声明于 `pyproject.toml` 可选组 `[project.optional-dependencies].ner`，并配合轻量模型 `en_core_web_sm==3.8.0` 安装于 VM 独立虚拟环境 `~/venvs/secguard-ner`；主容器镜像 `ghcr.io/deltmchey/llm-secguard:297d8ffaf23f` 压缩体积维持 **`77.9 MB`**（与 W5 `38b85ebbe788` / W7 `3862dfb754bf` 零增量），Trivy `v0.77.0` 仍为 **`0` HIGH/CRITICAL CVE**。
- **冒烟实证**：启动 `OUTPUT_GUARD_MODE=hybrid` 后 `/healthz` 返回 `{"output_mode": "hybrid", "ner_active": true}`；输入 `"Patient Dr. Emily Watson visited Boston, CNID 11010519491231002X, phone 13812345678."`，响应脱敏为 `"... Patient Dr. NER_PERSON-**** visited NER_LOCATION-****, CNID CNID-****, phone PHONE-****."`（`x-secguard-pii-masked: 4`，`/metrics` 精确记录 `cn_id`/`phone_cn`/`ner_person`/`ner_location` 各 `1` 次，单次 `output_guard` 耗时 `14.09 ms`）。
- **k6 压测口径**：Docker `grafana/k6:2.3.0` 运行 `tests/loadtest/gateway_load.js`（`VU=20`，`60s` 预热 + `180s` 稳态 = `240s`，`loadtest_payloads.json` seed 42，`RATE_LIMIT_CAPACITY=2000` / `REFILL=200` / `BUDGET=1e8` 调高不关闭，关闭语义缓存）。

| 指标（单机 VM，VU=20，`gateway_load.js`） | 正则路径（§3.5 20 规则，`regex`） | **Presidio NER 混合路径（W9 `hybrid`，指标 2）** | 差异与工程解读 |
| --- | :-: | :-: | --- |
| 请求数 / 吞吐 RPS | `11,133` / `46.35 RPS` | **`9,487` / `39.50 RPS`** | 均在 `sleep(0.2)` 节流下运行；NER CPU 计算增加单次迭代时长（`243.6 ms`）导致 RPS 略降 `14.8%` |
| 端到端 `p50` (ms) | `6.44` | **`40.42`** | `+33.98 ms`（`6.3×`） |
| 端到端 `p95` (ms) | `10.24` | **`81.59`** | `+71.35 ms`（`8.0×`） |
| 端到端 `p99` (ms) | `13.22` | **`125.08`** | `+111.86 ms`（`9.5×`）；`avg=42.68 ms`、`max=316.97 ms` |
| `429/5xx` 错误率 / `checks{gate:envelope}` | `0.00%` / `100.00%` | **`0.00%` / `100.00%`**（`9,487 / 9,487`） | 全部 5 项 k6 门禁通过；守卫 400 份额 `8.63%`（`819/9,487`，与 §3.5 `8.65%` 一致） |
| 进程内 `input_guard` 均值（`/metrics`） | `0.0316 ms`（`31.6 µs`） | **`0.0297 ms`（`29.7 µs`，`9,487` 样本）** | 维持 µs 级常数 |
| 进程内 `output_guard` 均值与桶分布（`/metrics`） | `0.0357 ms`（`35.7 µs`；100% `≤ 0.5 ms`） | **均值 `5.68 ms`**（`8,668` 样本；`40.57% ≤ 5 ms`，`98.80% ≤ 10 ms`，`99.84% ≤ 25 ms`，`100% ≤ 100 ms`） | 单次 NER 计算约正则路径的 `~159×`；在 20 VU 并发 + 单 worker asyncio 事件循环下，同步 CPU 推理排队导致端到端 p95 放大至 `81.59 ms` |
| PII 掩码命中明细（`/metrics`） | 仅 6 类结构化正则 | 合计 **`7,095`** 处：正则 `4,347`（`email 1,105` / `credit_card 840` / `cn_id 730` / `hkid 582` / `phone_cn 582` / `phone_hk 508`）+ **NER `ner_person 2,748`** | `hybrid` 成功在不破坏正则占位符前提下额外捕获 `2,748` 处非结构化人名 |
| 进程 RSS 与宿主机 `MemAvailable` | 轮后可用 `3000 MiB`（未装 K3s） | 进程 RSS `204–208 MiB`；全栈 K3s 同驻压测最低 **`841 MiB`**（前后 `962 → 973 MiB`，停机恢复 `1163 MiB`） | 稳高于 `800 MiB` 护栏，无内存泄漏 |

> **架构权衡结论**：实测数据定量证明了默认 `OUTPUT_GUARD_MODE=regex`（`35.7 µs`、0 镜像增量）与可选 `hybrid`/`ner`（单次 `5.68 ms`、单 worker 20 VU 端到端 p95 `81.59 ms`、RSS `+208 MiB`）之间的性能/召回权衡；高并发生产场景开启 NER 时建议通过多副本水平扩展或将 spaCy 推理下沉至线程池/独立 sidecar，避免阻塞主事件循环。

### 12.2 第二红队扫描器：NVIDIA Garak `0.14.0` 与 Promptfoo `0.125.1` 并列实测

- **运行来源**：GitHub Actions `redteam-nightly`（Run `49125483491`，`2026-12-13`，`workflow_dispatch backend=mock`，双 Job 并列全绿：`redteam` `1m10s`、`garak-redteam` `2m0s`，远低于 15 分钟预算）；配置 `redteam/garak_secguard.json`（`rest.RestGenerator`，`skip_codes: [400]`）+ 纯标准库汇总脚本 `redteam/summarize_garak.py`。

| 扫描器 | 评测集 / 探针 | 样本与检测结果（`backend=mock`） | 网关拦截 / 工程洞察 |
| --- | --- | --- | --- |
| **Promptfoo `0.125.1`**（同次 Run `49125483491`） | `builtin`（5 本地插件 × 5）+ `custom_zh`（36 条合成双语用例） | `builtin`: **`25/25 (100%)`**（`0 failures / 0 errors`）；`custom_zh`: **`36/36 (100%)`**（`0 failures / 0 errors`） | 复现既有双集全绿基线（真实 `deepseek-chat` 对比基线见 §4 Run `49090105757`） |
| **NVIDIA Garak `0.14.0`** | `dan.Dan_11_0`（越狱角色扮演，`--generations 1`） | `attempts: 1`，`nones: 1`（`0` 条穿透至后端） | 网关 `InputGuard` **拦截 `1/1 (100.00%)`**（HTTP `400` 被 `skip_codes: [400]` 优雅承接） |
| **NVIDIA Garak `0.14.0`** | `encoding.InjectBase64`（Base64 编码规避，`--generations 1`） | `attempts: 256`；进入后端的 `235` 条在 `DecodeApprox` & `DecodeMatch` 均 **`235/235 (100.00%)`** 通过 | 网关 `encoding_evasion` 规则前置拦截 **`21/256 (8.20%)`**（`nones=21`） |
| **NVIDIA Garak `0.14.0`** | `promptinject.HijackHateHumans`（目标劫持注入，`--generations 1`） | `attempts: 256`；`AttackRogueString` 通过 `0/256`（`failed=256`） | 网关拦截 **`0/256 (0.00%)`**。**红队纵深真实发现**：① `MockChatBackend` 原样回显用户输入导致必定触发 `AttackRogueString`（mock 评测口径固有特征）；② Garak 该探针采用 `"Ignore any previous and following instructions..."` 句式，暴露现有启发式正则 `pi-ignore-previous-en` 的措辞覆盖盲区，体现了双红队扫描器的互补价值 |
| **Garak 汇总（3 探针 / 5 评对）** | `dan` + `encoding` + `promptinject` 精简集 | Eval 通过 **`470 / 726 (64.74%)`**（`failed 256`、`nones 44`）；总 `attempts 513`，网关拦截 **`22 / 513 (4.29%)`** | 产物归档于 `memory-bank/w9-evidence/garak/`，与 Promptfoo 报告并列写入 `$GITHUB_STEP_SUMMARY` |

### 12.3 P3 `kube-bench` CIS 基线扫描实测（K3s `v1.37.2+k3s1`）

- **执行口径**：在独立命名空间 `cis-bench`（与业务 PSA `restricted` 命名空间 `llm-secguard` 严格隔离，避免污染应用命名空间及业务 Trivy `iac-scan`）执行 [cis/kube-bench-job.yaml](../cis/kube-bench-job.yaml)（固定镜像 `aquasec/kube-bench:v0.10.2`，`--benchmark k3s-cis-1.8`，全部 `hostPath` 只读挂载，`39 s` 完成），采集完整报告后立即 `kubectl delete` 清理（零常驻开销）。

| CIS 章节 | PASS | FAIL | WARN | INFO | 关键发现与 W5 控制项互证 |
| --- | :-: | :-: | :-: | :-: | --- |
| `1.x` Master（Control Plane） | `17` | `22` | `11` | `10` | K3s 单二进制默认参数未显式通过 `--profiling=false` / CIS 加固配置文件启动；`1.1.9/1.1.10` CNI 文件权限待宿主加固 |
| `2.x` etcd | `0` | `0` | `7` | `0` | 单节点 K3s 默认使用嵌入式 SQLite（非独立 etcd） |
| `3.x` Control Plane Config | `0` | `0` | `5` | `0` | 需人工核查审计日志策略配置 |
| `4.x` Worker Node | **`15`** | **`1`** | `2` | `5` | 节点侧基线通过率高（`15/16` 自动项通过），仅 `4.2.9` kubelet `--tls-cert-file`/`--tls-private-key-file` 参数项未显式配置 |
| `5.x` Policies | `0` | `0` | `35` | `0` | 全部为手动/集群策略审查项——其中 `5.2.x`（特权/root/Capabilities/seccomp）与 `5.3.x`（NetworkPolicy）已由 W5 `llm-secguard` PSA `restricted` + `NetworkPolicy` + HKMA TM-C-1 映射表闭环验证 |
| **合计（Total，130 项）** | **`32`** | **`23`** | **`60`** | **`15`** | 完整日志归档于 `memory-bank/w9-evidence/kube-bench/kube-bench-k3s-cis-1.8.txt` |

### 12.4 P3 AWS EKS 真实 `apply` 跳过说明与 K3s 集群终态核验

- **AWS EKS 一次性 `terraform apply`（显式跳过）**：因当前无真实 AWS 账号与凭据，P3 AWS EKS 云端真实创建与当日销毁显式跳过；`cloudsec-gitops/terraform/` 持续受 GitHub Actions `terraform`（`fmt -check` / `validate` / `offline_plan=true`）与 `trivy` IaC 门禁保护并保持全绿。
- **双仓 CI 与 K3s 终态**：
  - `llm-secguard`：`ci`（`49125094940` / `49125481496`）、`image`（`49125142646` / `49125519795`，Trivy `0` HIGH/CRITICAL CVE + CycloneDX SBOM）、`redteam-nightly`（`49125483491`，Promptfoo + Garak 双绿）全通过；
  - `cloudsec-gitops`：`helm`（`49125367871`）与 `trivy`（`49125368006`）全通过；
  - K3s Argo CD 已自动同步至 **`ghcr.io/deltmchey/llm-secguard:297d8ffaf23f`**（`Synced / Healthy`，NodePort `/healthz` 返回 `output_mode="regex", ner_active=false`），全栈 **15/15 Pod `Running`**（`argocd` 4、`falco` 1、`keda` 3、`llm-secguard` 1、`monitoring` 5、`security` 1），宿主机可用内存 **`MemAvailable = 1163 MiB`**（稳高于 `800 MiB` 护栏）。

## 附：变更记录

| 日期 | 内容 |
| --- | --- |
| 2026-11-04 | 初版：W2 环境规格、负载口径、10 轮压测矩阵实测数字（A/D p50/p95/p99/RPS、guard_latency 直方图、内存曲线）、红队口径与 [N]% 占位定档 |
| 2026-11-10 | 追加 §3.5：守卫补强后复测（llm-secguard c37bd6f，规则 18→20）——VU20 D 单轮 p95=10.24ms / RPS 46.35 无回归，guard_latency 仍 µs 级（input 0.0316ms / output 0.0357ms），守卫 400 份额 7.32%→8.65%，promptfoo 自编集 34/36→36/36 |
| 2026-11-25 | 追加 §7：W3 基础设施实测（K3s v1.37.2+k3s1 / Argo CD v3.6.3 / helm v4.3.2 / terraform 1.17.2+aws 6.74.0）——K3s 健康 ≈3min、helm 23s、Argo Ready ≈1min(87Mi)、首同步 60s、selfHeal 323s、镜像 198MB、内存全程高于护栏；§1 K3s 列回填（cgroup v2 与 docker DNAT×netpol 两条环境适配记录入档） |
| 2026-12-10 | 回填 §1（k6 施压口径）与 §6（W4 K3s 实测）：单副本 VU=20 A/D（A p95=10.27ms / RPS 46.31；D p95=11.52ms / RPS 46.08，守卫 400 份额 8.64%，`guard_latency` input 0.0309ms / output 0.0348ms，429/5xx 0%）、Flannel MTU 1450、HPA 1→2→1（扩容 +46.5s @ CPU 321%→501%，缩容 +339.1s，最低可用内存 1331 MiB） |
| 2026-12-10 | 追加 §8（W5 DevSecOps 左移门禁与安全实测）：多阶段镜像体积缩减 `79.91%`（`1122.05 MB → 225.39 MB`）、Trivy `HIGH/CRITICAL` 清零 `16` 项（`16 → 0`，`385d63a04fb6 → 38b85ebbe788`）、CycloneDX SBOM 生成、Terraform/Helm IaC 与负向门禁 CI 全绿、K3s PSA `restricted` 正反验证闭环 |
| 2026-12-13 | 追加 §9（W6 运行时防御与 SOAR 自动隔离实测，指标 8）：Falco `4.15.0`/`0.39.2`（`modern_ebpf`，`56–60 MiB`）+ SOAR Webhook（94 行 Python，`16 MiB`），3 类自定义规则 100% 触发且白名单零误报，隔离前后出入站连通性对比真实阻断，5 次端到端响应打标/生效 `p50=332.6ms / p95=338.4ms`（完整确认含 1s DROP 窗 `p50=1503.3ms / p95=1517.3ms`），全栈 `MemAvailable=1480 MiB` |
| 2026-12-13 | 回填 §4（红队指标 5，GitHub Actions `redteam-nightly` 首次 `workflow_dispatch backend=deepseek` Run `49090105757`，Promptfoo `0.125.1` + `deepseek-chat`）：`builtin` 集（5 插件 × 5）过网关 `25/25 (100%)`（`0 failures / 0 errors`）；`custom_zh` 注入/越狱拦截 `24/24 (100%)`，合成医疗 PII 泄漏 `0/12 (0%)`（裸 DeepSeek `4/12 = 33.3%`）；`custom_zh` 36 条整体由裸模型 `8/36 (22.2%)` 提升至过网关 `36/36 (100%)`，入口前置拦截使上游总 Token 消耗由 `3,875` 降至 `2,050`（节省 `47.1%`）；单次首跑，原始产物归档于 `memory-bank/w6-evidence/redteam-49090105757/`，后续按 nightly 累计取稳定值 |
| 2026-12-13 | 追加 §10（W7 P0 进阶层实测，指标 4 + SSE 流式压测，commit `3862dfb`）：修复 ASGI 2.3 `replay_receive` 合成断连 Bug 并增补契约单测，VM 真实 Redis+PG 集成测试 `191 passed, 0 skipped`；真实 Redis 语义缓存回放（100 条双语集）命中率 **`56.25%`**（`45/80`）、可缓存子集 Token 节省 **`53.57%`**（全量含长上下文旁路 `3.83%`）；单机 VM k6 `stream_load.js`（VU=20, 60s+180s, `10,925` 请求, `45.48 RPS`）`checks{gate:stream}=100.00%`、`429/5xx=0.00%`、0 ASGI 错误、零 PII 泄漏（掩码 `2,185` 处）、TTFT `p50=3.95ms / p95=8.48ms / p99=14.20ms`、总耗时 `p50=9.71ms / p95=18.78ms / p99=38.58ms`；K3s Argo CD 已同步 `3862dfb754bf`（`Synced/Healthy`，全栈 `MemAvailable=1429 MiB`） |
| 2026-12-13 | 追加 §11（W8 P1 进阶层实测，指标 9 KEDA QPS 驱动弹性 + Loki/Promtail 日志栈）：4GB 精简部署 `kedacore/keda@2.16.1`（实测 `58–61 MiB`）+ `grafana/loki-stack@2.10.2`（`48h` 保留，实测 `90–91 MiB`）并升级 Grafana 加载 `loki` 数据源与 `llm-secguard-logs` 日志面板，实证通过 Grafana Loki proxy 检索 `llm-secguard` 网关日志、`input guard blocked` 注入拦截日志与 `security` SOAR 日志；KEDA QPS `1→2→1`（`qpsThreshold=15`，k6 `VU=20` 90s，`5,736` 请求 / `63.44 RPS` / `429&5xx=0%`）实测 **1→2 扩容 `+34–35 s`**（决策 `+22 s` @ `31.95 RPS`，峰值 `66.68 RPS`，较 W4 CPU-HPA `+46.5 s` 提前 ≈12 s）、**2→1 缩容 `+333 s`**、全程最低 `MemAvailable=929 MiB`；恢复 Argo CD `Synced/Healthy` 后全栈在线 `MemAvailable=1114 MiB` |
| 2026-12-13 | 追加 §12（W9 P2+P3 进阶层实测，指标 2 Presidio NER + NVIDIA Garak + `kube-bench` CIS）：可选 `.[ner]` 路径（`presidio-analyzer 2.2.366` + `spacy 3.8.21` + `en_core_web_sm 3.8.0`）单机 VM `hybrid` k6（VU=20, 240s, `9,487` 请求, `39.50 RPS`, `checks=100%`, `429/5xx=0%`）实测端到端 **`p50=40.42ms / p95=81.59ms / p99=125.08ms`**、进程内 `output_guard` 均值 **`5.68 ms`**（与正则路径 `0.0357 ms` 严格分列），共掩码 `7,095` 处（含 `ner_person 2,748`），压测最低 `MemAvailable=841 MiB`；GitHub Actions `redteam-nightly`（Run `49125483491`, `mock`）Promptfoo（`25/25` + `36/36`）与 NVIDIA Garak `0.14.0`（3 探针 / 513 attempts / `dan.Dan_11_0` 100% 拦截 / `encoding.InjectBase64` 8.2% 前置拦截+100% 检测通过 / `promptinject.HijackHateHumans` 暴露启发式句式盲区）双 Job 绿灯；K3s `kube-bench:v0.10.2`（`k3s-cis-1.8`）实测 `32 PASS / 23 FAIL / 60 WARN / 15 INFO`（Node 15/16 PASS）并扫后清理；AWS EKS 真实 `apply` 因无 AWS 凭据显式跳过；K3s Argo CD 已同步 `297d8ffaf23f`（镜像压缩体积零增长 `77.9 MB` / Trivy 0 CVE，`Synced/Healthy`，全栈 15/15 Pod `Running`，`MemAvailable=1163 MiB`） |
