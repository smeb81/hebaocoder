# Dashboard Redis 缓存层 —— 共识定稿（consensus）

> 状态：**定稿**（两个独立视角交叉评审收敛后由 lead 裁定）
> 评审过程：`perf_proposal.md`（性能/命中率视角）↔ `consistency_proposal.md`（一致性/正确性视角）
> 对抗评审：`perf_vs_consistency.md`（性能↔一致性）｜`consistency_vs_perf.md`（一致性↔性能）
> 定稿人：lead（hebao）｜ 依据：方案 A（改造现有 dashboard 为 Redis 缓存优先、内存降级）
> 代码依据：`dashboard/server.mjs`、`dashboard/stats.mjs`、`dashboard/README.md`、`test/dashboard.test.mjs`

---

## 0. 调研事实（定稿前提）

- 数据源 `DEMO_DATA` 为**进程内静态只读数组**，无写操作、不随时间变化（README 明示未来将替换为外部数据源/文件读取）。
- 三个查询接口均 GET 幂等：`/api/stats`（dimension[默认 category]/from/to）、`/api/summary`（同参数）、`/api/data`（无参数）。
- `/api/stats` 与 `/api/summary` 共享 `buildStats` 内核；`/api/data` 无计算。
- 计算成本：`buildStats` normalize 排序 + 三趟聚合（totals/byDimension/trends），生产替换大数组后线性放大——缓存收益主要在 stats/summary。
- 非法日期返回 400（确定性参数错误，不缓存）。
- 合法区间无数据的"空结果"返回 200 空结构（合法业务值，必须缓存防穿透）。
- 本机：Node v24 ESM、无 redis 客户端库、无本地 Redis 服务（6379 关）、有 Docker。

---

## 1. TTL（定稿：只保留两级，无 summary 档）

| 缓存内容 | TTL | 说明 |
| --- | --- | --- |
| `/api/data` 原始数据 | **600s** | 无参数恒定、非业务统计用途 |
| `/api/stats` 统计快照（含 summary 派生源） | **300s** | 看板主数据，对"按小时/按天刷新"足够保守 |
| **空结果**（合法区间无数据，200 空结构） | **600s** | 性能修正：空结果陈旧代价≈0（数据边界外高频稳定查询），更长 TTL 换更高命中率 |
| `/api/summary` | **无独立 TTL** | summary 永不单独缓存、永不单独过期，从 stats 缓存派生（继承 stats 的 300s 时效） |
| 非法日期 400 | **不缓存** | 确定性参数错误，0 业务价值 |

TTL 抖动：写回时对每条 TTL 加 **±10% 随机抖动**（`ttl * (1 - 0.1 + 0.2 * rand)`），空结果与正常结果用**同一基准 TTL** 再各自独立采样抖动，防止热键同刻集体过期致击穿/雪崩。

---

## 2. Cache Key 设计（规范化参数 → 等义请求命中同一 key）

```
hebao:dashboard:{接口}:{规范化列表|data}|{from}|{to}|v{dataVersion}
```

规范化规则（**只保留影响结果的参数 + 排序 + 严格格式**）：
1. **仅纳入 `dimension`/`from`/`to`**；`/api/data` 无参数用固定前缀 `hebao:dashboard:data:v{ver}`。
2. **参数按 key 名排序**后拼接，避免 `?from=x&dimension=y` 与 `?dimension=y&from=x` 分键。
3. **默认值归一**：`dimension` 缺省与显式 `category` 归一为 `category`；`from`/`to` 缺省归一为空串。
4. **URL 解码**：用 `URLSearchParams` 解析（server.mjs 已用），`dimension=访问量` 与 `dimension=%E8%AE%BF...` 归一。
5. **日期校验前置**：规范化前先 `isValidDateStr` 校验，非法日期短路 400，不写缓存。
6. **数据版本号并入 key 末尾** `v{dataVersion}`（当前进程内常数，生产刷新数据时 bump）。

计算示例（prefix `hebao:dashboard:`）：
```
GET /api/stats?dimension=category&from=2025-12-01&to=2025-12-10
→ hebao:dashboard:stats:category|2025-12-01|2025-12-10|v20251201
GET /api/stats?from=2025-12-01&dimension=category&to=2025-12-10（参数乱序）→ 同 key（命中）
GET /api/services/stats?dimension=category  → hebao:dashboard:stats:category|||v20251201
GET /api/data  → hebao:dashboard:data:v20251201
```

---

## 3. 一致性核心约束（不可变快照 + 单键原子读写）

1. **单一真相源**：`/api/stats` 与 `/api/summary` 复用**唯一** stats 缓存单元；summary 命中后从该快照本地派生，**绝不单独缓存、绝不单独过期**。
2. **不可变快照 + 单键原子读写**：`buildStats` 的完整返回体（totals + byDimension + trends）**作为一个完整 JSON、单次 `SET` 写入单个 key**；读取**单次 `GET` 整体解析**。**禁止**把 stats 拆成多键/逐字段写回（否则写回中途读会命中半更新混合体，打破"同源同刻"）。
3. 缓存体读取后**不原地修改**，需刷新则整体重写新 JSON。

---

## 4. 失效策略（定稿）

- **主动失效 = 数据版本号并入 key + 写回前版本号校验**：
  - 数据刷新时 bump 全局 `dataVersion` → 旧 key 空间整个作废（多键一致、原子，优于逐个 DEL 的非原子撕裂）。
  - **写回前校验**：`compute()` 完成后、`SET` 之前重读当前 `dataVersion`；若与回源开始时不一致，**丢弃本次旧版本号写回**，堵死"回源计算中途 bump 导致旧版本号键陈旧泄漏"的竞态。
- **服务启动 `evictAllDataKeys()`**：清除改版/重启后残留，等价于版本号初始化的兜底（一次性、无并发、无需原子性）。
- 正常运行期（静态数据无写操作）**无主动失效触发**，以 TTL 兜底。

---

## 5. 缓存穿透 / 击穿 / 雪崩防护

- **穿透**：
  - 非法参数 400 → 不缓存（非穿透，参数错误无攻击面）。
  - 合法空结果 → **必须缓存**（TTL 600s，防真实大数据集后高频空区间查询穿透回源）。
- **击穿**：单实例用**进程内互斥锁**（对同一 key 的 miss 做 pending 合并，只让一个请求回源，其余等待）。SETNX 分布式锁仅文档预留、不落地（当前单实例用不到）。
- **雪崩**：TTL ±10% 抖动；过期且回源失败时的 STALE-IF-ERROR 降级兜底（见 §6）。

---

## 6. 错误隔离与降级（定稿：分层三类）

| 触发场景 | 行为 | 日志通道 |
| --- | --- | --- |
| **Redis 不可用**（连接失败/超时） | **直接回源实时计算返回，不报错**（Redis 是可选加速层，绝不成为可用性单点） | **健康日志**（`redis-down`，WARN），不计慢查询 |
| **Redis 正常、某键 miss、回源 `compute()` 抛异常、但该键存在旧值（含已过 TTL 值）** | **降级返回旧值 + 标记 `stale`**（STALE-IF-ERROR：陈旧旧值 > 白屏 500） | **健康日志**（`stale=true`），必写，不设耗时门槛 |
| 回源异常且**无任何旧值** | 返回 500 | 错误日志 |

**日志三通道分离**（防掩蔽）：慢查询（端到端 ≥50ms）｜错误/`redis-down`｜降级 `stale`，三者互不遮蔽——"没有慢查询"绝不等于"Redis 一切正常"。

---

## 7. 慢查询日志（定稿：端到端口径 + 必带 hit 字段）

- **判定规则**：只度量端到端 `elapsedMs = handler 开始→响应完成`（含回源计算与 Redis 读）。`elapsedMs >= 50ms` 记慢，**与是否命中无关**。
  - `hit=true` 慢 → 病根在 Redis 侧（网络/客户端/序列化），查 Redis。
  - `hit=false` 慢 → 病根在回源计算（buildStats 多趟遍历放大），查计算。
  - 必须带 `hit` 字段区分慢因，否则运维无法判断修调方向。
- **阈值**：`elapsedMs >= 50ms`（环境变量 `DASH_SLOW_QUERY_MS` 可调）；单次 Redis 命令超时 **500ms** 判 Redis 不可用。
- **降级/回源失败走独立健康日志**（不设耗时门槛），与慢查询分离。
- **输出**：console 结构化 JSON 单行（零依赖，生产可被容器日志采集）。对 Redis 或回源超 1s 视作 `level:"error"` 错误日志而非慢查询。
- 日志字段：`ts / method / path / query / cacheKey / cache(hit|miss|stale|redis-down) / status / elapsedMs / returnedStale / redisError`。

---

## 8. 落地架构（零依赖演进两步走）

- **步骤 A（当前阶段）**：进程内仿真 Redis（`RedisLike` 内存 KV，实现 `get/set/del/keys` 语义，接口与 Redis 客户端一致）。贴合项目零依赖哲学，`node server.mjs` 立即能跑。
  **必须支持故障注入**（性能侧修正，防"假绿"）：`REDIS_FAKE_LATENCY_MS`（给读写加模拟延迟）与 `REDIS_FAKE_DOWN=true`（模拟断联）——否则慢查询 50ms 阈值与降级路径在 memory 后端永远触发不了，测试全绿是假覆盖。
- **步骤 B（接真实数据源时）**：`REDIS_BACKEND=memory|redis` 环境变量切换；`redis` 后端 `npm i redis`（官方客户端，原生 ESM）+ Docker `docker run -d -p 6379:6379 redis:7-alpine`。业务逻辑零改动。
- **降级**：启动 2s 探测失败静默降级直连 + 打印警告；运行中掉线单请求捕获异常降级 + 10s 懒重连。

---

## 9. 最终实施验收清单（合并双方，可判定）

| # | 验收项 | 判定方式 |
| --- | --- | --- |
| 1 | stats 与 summary 同参下任何时刻读值一致（共享单 stats 快照） | 请求同参两接口，断言 KPI 与明细同源 |
| 2 | stats 缓存为**单键单值 JSON**，无多键/分字段写回 | 检查缓存层 set 调用为单次 SET 完整 JSON |
| 3 | TTL 两级：data=600s、stats/空结果=300s/600s，**无 summary 档** | 配置可查，无独立 summary key |
| 4 | 非法日期 400 且不产生缓存 key | curl 非法 from，Redis 无对应 key |
| 5 | 空区间返回 200 空结构且被缓存、二次命中 | 请求 2026 区间，二次请求命中不再回源 |
| 6 | 等义请求命中同一 key（参数乱序/缺省维度/URL 编码） | 变异参数 curl，keys 仅见同一 key |
| 7 | **写回前版本号校验**：bump 后回源中途结果不写旧 key | 注入 bump，断言旧版本号旧结果被丢弃 |
| 8 | 启动 `evictAllDataKeys` 清空数据键 | 重启后旧键清空 |
| 9 | Redis 不可用 → 服务 200 实时返回 + 健康日志 `redis-down` | `REDIS_FAKE_DOWN=true` 后 curl 三接口 |
| 10 | 回源异常且存旧值 → 返回旧值 + 标记 `stale` + 必写健康日志 | 注入 compute 异常，断言 stale + 日志 |
| 11 | 慢查询 50ms 端到端口径、**必带 hit 字段**；命中慢也记 | `REDIS_FAKE_LATENCY_MS=200` 断言 hit=true 记慢 |
| 12 | 三通道分离：降级/redis-down 不因耗时 <50ms 被洗净 | 制造慢 vs 故障，断言分通道记录 |
| 13 | 缓存命中端到端显著低于阈值 | 同 key 二次请求 <10ms |

---

## 10. 定稿记录（lead 裁定）

- 两视角初案 **大方向完全一致**（summary 复用 stats、非法日期不缓存、Redis 可选降级、TTL 抖动、50ms 慢查询）。
- 交叉评审后收敛为 **6 处修正**，lead 全部采纳：
  1. summary 必须基于单键不可变快照、禁跨键拼装（perf 修正）。
  2. 删除 summary 60s TTL 档、声明 summary 永不单独过期（perf 修正）。
  3. 主动失效 = 版本号并入 key + **写回前版本号校验**堵竞态，evictAllDataKeys 降级为仅启动场景（perf 修正）。
  4. 降级补第二类：回源 compute 异常但存旧值 → 返回旧值 + stale，无旧值才 500（perf 修正）。
  5. 空结果 TTL 提到 600s（consistency 修正，零正确性代价的性能增益）。
  6. 仿真 Redis 必须支持 `REDIS_FAKE_LATENCY_MS` / `REDIS_FAKE_DOWN` 故障注入防 "假绿"（consistency 修正）。
  7. 慢查询统一端到端口径、**必带 hit 字段**区分慢因（双方各让一步）。
- 其余数值（50ms、600s/300s、10s 懒重连、非法日期 400、±10% 抖动、启动清空）**双方一致，无异议**。