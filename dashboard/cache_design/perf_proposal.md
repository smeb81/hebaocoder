# 看板 Redis 缓存方案 —— 性能 / 命中率视角评审建议

> 视角：性能与缓存命中率。聚焦 TTL 定值、失效策略、cache key 规范化、慢查询日志、无 Redis 降级五个维度，给出可判定的具体数值与理由。
> 依据代码：`dashboard/server.mjs`、`dashboard/stats.mjs`、`dashboard/README.md`、`test/dashboard.test.mjs`。

---

## 0. 调研结论摘要（三个接口的计算成本）

| 接口 | 请求参数 | 计算产物 | 计算成本特征 | 缓存友好度 |
| --- | --- | --- | --- | --- |
| `/api/stats` | `dimension`(默认 category)、`from`、`to` | `stats.totals` + `stats.byDimension` + `stats.trends` | 最重：buildStats 内 normalize 排序 + 三次遍历聚合（totals/byDimension/trends 三趟 map） | 高（纯 GET 幂等） |
| `/api/summary` | `dimension`(默认 category)、`from`、`to` | `summary`（recordCount/totalValue/…/dimensions/range） | 中：仍调 buildStats 全量计算，但只投影出 summary 子集 | 高（纯 GET 幂等） |
| `/api/data` | 无 | `data` = 整个 DEMO_DATA 数组 | 低：纯内存数组返回，无计算 | 极高（无参数、恒定） |

**关键放大逻辑**：当前 DEMO_DATA 仅 28 条、计算开销微秒级；但 README 明确说明生产会替换为真实大数组，此时 `buildStats` 的 normalize 排序 + 三趟遍历对 `stats`/`summary` 的成本线性放大。**缓存收益主要落在 stats 与 summary 上，/api/data 更多是为恒定返回去重网络序列化。**

---

## 1. TTL 建议：差异化，按接口分档

**结论：**
| 接口 | TTL | 理由 |
| --- | --- | --- |
| `/api/data` | **600s（10 分钟）** | 原始数据、无参数、恒定不变，是最稳定的可缓存对象；10 分钟足够消化大部分瞬时流量，又不会在数据更新时陈旧过久。 |
| `/api/stats` | **300s（5 分钟）** | 聚合分段最重（totals/byDimension/trends），TTL 略短于 data 以平衡"陈旧 vs 命中率"；5 分钟对看板场景可接受。 |
| `/api/summary` | **60s（1 分钟）** | KPI 卡片直接消费，数据陈旧感最直观（页首大数字）；且 summary 是 stats 的投影、计算成本仍为全量 buildStats，但**正确做法是优先复用 stats 缓存、而不是单独缓存 summary**（见第 3 节），独立短路时用 60s 保敏锐。 |

**设计原则：**
- **stats 与 data 取长 TTL（分钟级）**，因为二者是"重计算 / 恒定"对象，命中率收益高、陈旧代价低。
- **summary 取短 TTL（秒~1分钟）**，因为它是面向展示的实时感对象，且存在更优的复用路径（从 stats 缓存投影），不应另外背着独立的过期时钟。
- **不建议用 0-10s 的极短 TTL**：对 buildStats 这种"多趟遍历 + 序列化"的纯粹计算，几十毫秒内重复请求打满 Redis 命中才能体现价值；过短 TTL 会让写回与过期抖动抵消命中收益。
- TTL 应带少量随机抖动（`ttl + rand(0, 顶级 TTL 的 10%)`）以避免某瞬时热点 key 在同一秒集体过期形成缓存击穿波峰——对 stats/summary 这类可能被前端 5s 轮询命中的接口尤其重要。

---

## 2. 失效策略：被动过期为主 + 主动失效作为预留钩子

**结论：以被动过期（TTL 自然到期）为主，主动失效（显式删 key）作为数据变更时的补充，并提供统一失效 API，但当前 DEMO_DATA 场景默认不启用。**

理由：
- 数据源是**静态内存数组 DEMO_DATA**，当前运行期内内容不变，没有"数据变更事件"可挂主动失效。主动失效在此没有任何触发源，强行做只会增加复杂度和错删风险。
- 但生产接入真实数据（文件轮询刷新 / 外部写库）后，需要一个 `invalidate(params)` 钩子：数据刷新时按数据空间批量删相关 key。
- **推荐"按数据源版本号 + TTL 兜底"的组合**：给 DEMO_DATA 缓存一个全局数据版本号（如启动时间戳或刷新计数），把它并入 cache key（见第 3 节）；数据刷新时 bump 版本号，全部旧 key 自然失效，无需逐个枚举删 key——这比主动逐个 `DEL` 更原子、更不易遗漏，是把"主动失效"简化成"版本号比对"的降本方案。

---

## 3. Cache Key 设计：规范化请求参数，保证等义请求命中同一 key

**设计目标**：两个逻辑上"同样"的请求命中同一 key。

**Key 结构（统一前缀 + 规范化 query）：**
```
hebao:dashboard:{接口}:{规范化参数字符串}
```

规范化规则（关键：**只保留对结果有影响的参数 + 排序 + 严格格式**）：
1. **仅纳入影响结果的参数**：stats/summary 只取 `dimension`、`from`、`to`；data 无参数直接用固定 key `hebao:dashboard:data:v{ver}`。
2. **参数排序**：多个参数按 key 名字典序排序后拼接，避免 `?from=x&dimension=y` 与 `?dimension=y&from=x` 两个等义请求分到不同 key。
3. **默认值归一**：`dimension` 缺省与显式 `dimension=category` 必须归一为同一值（都落到 `category`）；`from`/`to` 缺省为空串。这样 `?dimension=category` 与无参请求命中同一 key。
4. **日期格式校验前置**：规范化前先按现有 `isValidDateStr` 校验，**非法日期直接短路返回 400，不做缓存**——避免把非法输入也写坏到 cache key 空间。
5. **URL 编码解码**：用 `URLSearchParams` 解析后再取 `query[param]`（server.mjs 已如此做），保证 `dimension=访问量` 与 `dimension=%E8%AE%BF%E9%97%AE%E9%87%8F` 归一为同一原始字符串。
6. **数据版本号并入 key**：key 末尾追加 `v{dataVersion}`（当前常数，如 `v20251201`），生产刷新数据时 bump，天然实现第 2 节所述的"主动失效"。

**计算示例（统一 prefix `hebao:dashboard:`）：**
```
GET /api/stats?dimension=category&from=2025-12-01&to=2025-12-10
→ hebao:dashboard:stats:category|2025-12-01|2025-12-10|v20251201

GET /api/stats?from=2025-12-01&dimension=category&to=2025-12-10  (参数乱序)
→ 同上 key（命中）

GET /api/stats?dimension=category   (from/to 缺省)
→ hebao:dashboard:stats:category|||v20251201   (from/to 归一为空串)

GET /api/data
→ hebao:dashboard:data:v20251201
```

**关于 summary 的 key 复用**：不加独立缓存，而是**在 stats 命中的缓存体上投影出 summary 字段**。这样 summary 请求退化为"查 stats key + 本地投影"，cache key 空间最小、命中率最高、数据强一致（summary 永远与 stats 同源同刻）。仅当 stats 未命中时才回源算一次并同时写回。**这是比给 summary 单独设 TTL 更优的架构选择。**

---

## 4. 慢查询日志：阈值与接入方式

**结论：慢查询判定放在"回源计算 + 序列化"链路上，阈值默认 50ms，唯一受控于环境变量 `DASH_SLOW_QUERY_MS`（或配置对象，默认 50）。命中缓存即 0-2ms，不构成慢查询，不记日志。**

理由与数值：
- **50ms**：看板本地纯计算当前在微秒~毫秒级，回源+JSON 序列化正常 < 20ms；取 50ms 作为"超出正常一个数量级"的告警线，足以捕获真实数据源放大后的离群回源（如大数组多次遍历）。过低（如 5ms）会天天刷屏，过高（如 500ms）会漏掉真实退化点。
- 用环境变量可调：生产大数组回源成本可能系统性高于 50ms，届时运维调高避免噪音；开发期可调低压测。

**接入方式（统一封装在缓存中间层，不散落各 handler）：**
```
async function serveWithCache(key, compute, ttl) {
  const start = process.hrtime.bigint();
  const cached = await redis.get(key);
  if (cached !== null) { /* 命中：反序列化返回 */ }
  // miss：回源计算
  const hitRun = await compute();
  // 写回 + 记慢查询
  const ms = Number(process.hrtime.bigint() - start) / 1e6;
  if (ms > (slowQueryMs)) {
    logger.warn({ key, computeMs: ms, hit: false }, "slow query (miss back-source)");
  }
  await redis.set(key, JSON.stringify(hitRun), "EX", ttl);
  return hitRun;
}
```

日志字段建议：
| 字段 | 含义 |
| --- | --- |
| `ts` | 时间戳 |
| `key` | 规范化后的 cache key（含参数与版本号） |
| `computeMs` | 回源计算耗时 |
| `hit` | 是否缓存命中（==false） |
| `path` | 对应接口（stats/summary/data） |
| `dataVersion` | 触发时的数据版本号 |

日志输出建议走 **console 结构化 JSON（单行）**——保持零依赖现状，不引日志库；生产可被采集端（journald/容器日志）抓取。对超时（如 Redis 或回源超 1s）应视作**错误日志**而非慢查询，单独标记 `level: "error"`。

---

## 5. 无 Redis 时的降级策略

**结论：缓存层必须做成"可选依赖"，Redis 不可用时静默降级为直连通路，服务不失败、仅失去缓存收益。**

设计要点：
1. **客户端初始化探测**：启动时尝试连接 Redis（短超时，如 2s），失败则设置 `cacheEnabled = false` 并打印一行警告 `[dashboard] Redis 不可用，已降级为无缓存直连`，**不 crash、不退进程**。
2. **懒重连**：运行中若 Redis 掉线，单次 get/set 失败（捕获异常）即**降级该请求为直连**，并启动一个轻量后台重连探测（如每 10s 一次），恢复后自动切回缓存。
3. **回源永不依赖缓存**：`compute()` 是纯函数（buildStats），与 Redis 完全解耦；缓存只是旁路加速。即使 Redis 异常，业务 handler 仍走原始路径，保证功能不降级。
4. **降级时慢查询日志照常**：慢查询判定挂在回源计算上，与是否命中缓存无关，Redis 掉线期间仍能记录退化回源。
5. **Docker 侧**：本机可用 `docker run -d -p 6379:6379 redis:7-alpine` 临时拉起；由于降级策略完备，Redis 未就绪时**服务照常可用**，仅无缓存增益——这是验收降级策略的基线行为（启动前 Redis 关闭，服务仍应返回 200）。

---

## 6. 可判定验收清单（性能 / 命中率视角）

| 编号 | 验收项 | 判定方式 |
| --- | --- | --- |
| P1 | 三接口 TTL 分别为 600s/300s/60s（或统一 300s+summary 复用 stats 投影） | 配置可查，数值明确 |
| P2 | summary 不再独立缓存，从 stats 缓存投影 | 请求两次相同 summary，第二次只发生 stats key 查询 |
| P3 | 等义请求命中同一 key（参数乱序/缺省维度/URL 编码） | curl 变异参数，Redis `keys` 仅见同一 key |
| P4 | 非法日期请求不写缓存、直接 400 | curl 非法 from，确认无缓存 key 生成 |
| P5 | 慢查询阈值 50ms，`DASH_SLOW_QUERY_MS` 可调；命中不计入 | 压测回源，日志含 computeMs/hit=false 字段 |
| P6 | Redis 关闭时服务仍 200 且日志见降级警告 | 停 Redis 后 curl 三接口 |
| P7 | 主动失效=数据版本号 bump 后旧 key 失效 | 变更 dataVersion 后旧 key 不再命中 |