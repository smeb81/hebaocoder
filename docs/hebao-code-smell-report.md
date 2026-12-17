# hebao agent runtime 代码坏味道调研报告

> 调研日期：2026-12-17
> 调研对象：`D:\code\hubeicrneelectricitymarket\services\hebao`（hebao Agent runtime 本体，TypeScript + Fastify，自研替代旧 Python/LangGraph agent）
> 规模：src 约 45,600 行 / 178 个 `.ts` 文件，tests 99 个测试文件（Vitest），依赖 9 个直接依赖；git 状态干净
> 调研方式：5 路子代理分区只读调研（tools/context/compaction/memory/guard/permissions、loop/api/model-provider、eval/metrics/trajectory、mcp/multi-agent/subagent/hooks/error-handling/dream/skills/store/attachments/tasks/plan/algorithms、工程健康面）+ 主线对关键行号 grep/sed 复核

---

## 目录

1. [总体结论](#一总体结论)
2. [高严重度问题](#二高严重度问题)
3. [中严重度问题](#三中严重度问题)
4. [低严重度与正面项](#四低严重度与正面项)
5. [工程健康面](#五工程健康面)
6. [优先修复路线](#六优先修复路线)
7. [附录：调研覆盖与复核口径](#七附录调研覆盖与复核口径)

---

## 一、总体结论

**代码纪律底线明显好于同类自研 agent 代码：**

- src 全库 **0 处** `as any` / `@ts-ignore` / `@ts-expect-error`（`strict: true` 开启）
- `TODO/FIXME/HACK` 全库仅 **5 条**，无被注释掉的死代码块
- 模块间**无循环 import**（subagent/child-run 单向依赖 loop/tools/skills/prompts；mcp/runtime 单向依赖 algorithms/stable-hash）
- 9 个直接依赖全部活跃、无 deprecated 历史包袱（fastify 5 / zod 4 / openai 4 / @anthropic-ai/sdk / dotenv / minimatch / ignore / linkedom / @mozilla/readability）
- 注释密度高，背景/口径说明充分

**核心风险集中在四类：**

| 类别 | 量化 | 后果 |
|---|---|---|
| 巨型函数 | `runAgentLoop` ~1300 行、`runBenchmark` ~1650 行 | 状态机/计分口径无法单测，圈复杂度失控，改口径要同步改 7~8 处 |
| 复制变体 | 双轨工具执行路径、5 份 docker 基建、2 份工具名修复正则、8 处 `trustScore/compositeScore` 样板 | 改 A 忘 B 的行为漂移 |
| 静默吞错 | 空 catch 全局 **189 处**（eval 41 / tools 40 / api 30 / multi-agent 13 / dream 11 / store 10 / mcp 8…） | 运维面黑盒；tasks.json 损坏被当空板并用空板覆盖，数据销毁路径 |
| 全局单例 + 子进程生命周期 | `pendingPermissions`/`pendingAsks` 模块级 Map、MCP/LSP stderr 全丢弃、SIGKILL 不等 exit | 悬挂 Promise 泄漏、子进程泄漏、装配失败零诊断 |

另有两个被明确记成 TODO 的架构级欠账：`error-handling/llm-retry.ts:9`（404 降级 fallback model 仅注释“TODO 接线”）、`loop/query-engine.ts:16`（fork / 按预算周期落库压缩 transcript）。

---

## 二、高严重度问题

以下行号均已主线 grep/sed 复核。

### H1. `runAgentLoop` 单函数约 1300 行

- **位置**：`src/loop/query.ts:880`（函数体 880 → ~2196）
- **现象**：导出生成器 `runAgentLoop` 内包含嵌套工具执行器闭包（913-966）、`for(;;)` 主循环（1321）、压缩/预算/记忆/权限/continue 决策全部逻辑。
- **证据**：`1619: state.messages.push({ role: "user", content: "继续生成" }); // TODO: 按模型协议适配续写指令`
- **为何是问题**：状态机分支无法独立单测；新增 continue 决策点要同时改 `AGENT_STEPS` / `CONTINUE_SITES` / `ROUTINE_SITES` / `DEFAULT_CONTINUE_DECISIONS` 四张并行表（229-324 行），无运行期一致性校验；12 个魔法常量（`RETRY_BACKOFF_MS`、`MAX_EMERGENCY_COMPACTS` 等）硬编码在文件顶部，与 `config.ts` 无关联。

### H2. `runBenchmark` 单函数约 1650 行 + benchmark 名字符串 if 链

- **位置**：`src/eval/runner.ts:831`（函数体 831 → 2482）
- **现象**：内联 swe / deepswe / terminalbench / mcpmark / tau2 / authorizationbench / multiagentbench 七套各 ~180 行 pipeline（prepare workspace → runAgentQuestion → evaluate → trustScore/compositeScore → cleanup），仅靠闭包变量共享。
- **重复**：
  - `trustScore(caseReport)` + `compositeScore(caseReport)` 两行样板逐字重复 8 处（1078-1084、1272-1278、1449-1455、1634-1640、1807-1809、1945-1947、2102-2104、2345-2353）
  - subset 名 if 链：`runner.ts:856-872`（`if (subset === "swe_verified" && mode !== "agent") continue;` 连续 9 个）、`evaluator.ts:127/148/287/312/336`、`prompts/eval-runner.ts:440-497`、`runner.ts:2186-2256` —— 新增 benchmark 至少改 5 个文件
  - `MAX_BUF` 5 份（值不一致：64MB×3 vs 16MB×2）：`swe.ts:45`、`deepswe.ts:49`、`terminalbench.ts:43`、`mcpmark.ts:22`、`tau2.ts:22`
  - `tau2.ts:58-95` ≈ `authorizationbench.ts:63-100` 逐行同构的 Python 子进程 JSON-line RPC 桥
  - docker `execFileP` 包装 + `docker rm -f` 清理在 4 个文件各一份，无共享 `docker.ts` 基建
- **特别危险**：`runner.ts:753-755` `llm!.baseUrl!` / `llm!.apiKey` 连续非空断言，缺 baseUrl 时运行期才炸（undefined 进模板串产生畸形 URL），无启动期校验；`swe!.workRoot`、`ws!.workspace` 等 `!` 断言遍布 swe/deepswe/terminalbench 分支（881、947、1009、1124、1209、1347、1563、1571），正确性靠分支顺序隐式保证，重构调序即 NPE。

### H3. 双轨工具执行路径（两套校验/权限/截断实现）

- **位置**：`src/tools/contract.ts:611-636` vs `src/tools/pipeline.ts:427-506`
- **现象**：`BuiltTool.call` 自己走 `validateArgs → checkPermission → formatExecutionError → renderResultForAssistant → overflowResultToFile`，与 `pipeline.ts` 14 步链平行实现同一批规则。
- **证据**：`contract.ts:611 const v = validateArgs(def.inputSchema, args);` 与 `pipeline.ts:427 const v = validateArgs(ctx.tool!.inputSchema, ctx.args);`
- **为何是问题**：权限文案、截断策略、错误格式化需同步改两处，极难保证不漂移。另：`pipeline.ts`（816 行）名为“流水线”却塞入 MCP 装载闸（228-253）、弱模型工具名修复（257-326，正则复制粘贴两份：274-285 与 340-352，含 prompt 模板残留字面量）、render 同轮硬闸（740-775，60+ 行内联规则、`INLINE_ARGS_THRESHOLD = 2_000` 塞在装配闭包内）、顶层 `bashSession/chart/memoryEdit` raw 探测（660-720）。
- **弱化**：pipeline 全文 52 处 `!` 非空断言维护在途 ctx 契约（`const tool = ctx.tool!` 在 447/468/520 三连），`buildObservationHandler`（547）又用可选访问，同一 ctx 非空契约不一致；`tools/builtin/*` 12 处 `args as unknown as XxxArgs`（bash.ts:276、read.ts:142、grep.ts:114、glob.ts:60、edit.ts:115、multi-edit.ts:126、render.ts:288、bash-process.ts:128 等）绕过自身 zod 推导。
- **分层违规**：`tools/builtin/team.ts:30,35` 直接 import `../../multi-agent/mailbox.js`、`teammate.js`；`tools/builtin/subagent.ts:21-22` import `../../store/context-store.js`、`../../loop/query-engine.js` —— 与 `contract.ts:189-192` 自己声明“emitLoopEvent 类型保持 unknown 以避免 tools→loop 反向依赖”的原则自相矛盾。

### H4. MCP/LSP 子进程 stderr 整体丢弃，装配失败纯黑盒

- **位置**：`src/mcp/client.ts:188`、`src/tools/builtin/lsp-client.ts:264`
- **证据**：`child.stderr!.on("data", () => {}); // server 日志丢弃`
- **为何是问题**：装配失败、启动崩溃时零诊断线索；`!` 还掩盖了 stderr 可能为 null 的事实（`lsp-client.ts:477-478` 另有模块级单例）。

### H5. 空 catch 189 处（静默吞异常）

| 目录 | 数量 |
|---|---|
| `src/eval/` | 41 |
| `src/tools/` | 40 |
| `src/api/` | 30（其中 `routes/admin.ts` 单文件 21 处） |
| `src/multi-agent/` | 13（`teammate.ts` 9 处 `.catch(() => undefined)`） |
| `src/dream/` | 11 |
| `src/store/` | 10 |
| `src/mcp/` | 8 |
| `src/permissions/` | 6 |
| `src/model-provider/` | 6 |
| `src/metrics/` | 6 |
| `src/memory/` | 5 |
| `src/trajectory/` | 3 |

- **具体高危**：
  - `src/tasks/index.ts:100-105` `load()` 空 catch 把 JSON 解析损坏与文件不存在混为一谈 → 静默返回 `{tasks: []}` → 下一次 `save()` 用空板覆盖原文件：**数据销毁路径，无备份**
  - `src/memory/catalog.ts:86-88` 目录读取失败静默返回 `[]`
  - `src/eval/benchmark.ts:55,63,74` 目录缺失/JSON 损坏静默返回空 → “少跑了题却不报错”
  - `src/eval/scoring.ts:100-103` `parseSimpleQaGrade` 用 `/\bC\b/ && !/\bA\b/` 判 NOT_ATTEMPTED，judge 输出含独立字母 C 即误判；兜底 `return "INCORRECT"` 把不可解析 judge 输出静默记错
  - `src/eval/scoring.ts:127-130` `accuracy: recall`，与 precision 分母排除 NOT_ATTEMPTED 的口径不一致，跨 benchmark 对比 accuracy 定义不同
  - `src/api/routes/admin.ts` 21 处空 catch，管理员观测面出错不可诊断
  - `src/eval/multiagentbench.ts:63-105` 连续 5 个 `catch {}`；判分路径吞异常等价于“评测框架故障当模型答错”，应区分系统层失败
  - `src/eval/authorizationbench.ts:75,122,164`、`bfcl.ts:64,96,236`、`multiTurn.ts:46-157` 同类

### H6. 模块级可变全局单例

- **位置**：`src/api/routes/agent.ts:267-269`
- **现象**：`pendingPermissions = new Map<string, PendingPermission>()`、`pendingAsks = new Map<string, (r: string[] | "skipped" | undefined) => void>()` 模块级单例，跨请求共享，依赖 run 结束/断连回调手动清理。
- **证据**：`// 在途 ask_user 确认…与 pendingPermissions 同端点应答`
- **为何是问题**：SSE 断连与 run 结束的时序无保证（同文件 1488 行注释承认“微任务派发同步窗口”竞态），漏清理即悬挂 Promise 泄漏；多实例部署失效。
- **同类全局单例**：`mcp/runtime.ts:257`、`tools/builtin/lsp-client.ts:477-478`、`tools/builtin/process-registry.ts:59-60`（bash 会话跨请求共享句柄，见 `contract.ts:192` TODO）、`eval/benchmark.ts:46`；`api/routes/agent.ts:296-297` 用 `String.fromCharCode(92)`/`(10)` 规避转义手工拼接附件 payload，并用 `input.includes(rel)` 判重（用户输入碰巧含路径即丢附件）。

### H7. MCP 客户端生命周期与冷却语义错误

- `src/mcp/runtime.ts:155-176` `callTool` 失败计数不分错误类型：**用户 abort 也计入 `consecFailures`**，连续 3 次人为中止把 server 打入 60s 冷却（139-142 行）。
- `src/mcp/client.ts:312-318` `dispose()` 直接 `SIGKILL`，不等 exit 事件、不显式关 stdin；Windows 下等价 TerminateProcess，npx 场景可能残留孙进程（注释自认泄漏史）。
- `src/mcp/client.ts` stdio request 的 `signal?.addEventListener("abort", onAbort, {once:true})` 正常 resolve 时不 removeEventListener → 每个带 signal 的请求泄漏一个监听器引用。
- `src/mcp/client.ts:456-470` + `runtime.ts:206/229/247` 错误分类靠 `e.message.includes("-32601")` 字符串匹配（已有 `{code?, message?}` 结构化字段不用），server 报错文本碰巧含该串即误判。

### H8. dream/runner 无取消通道、失败一致性风险

- `src/dream/runner.ts:160-169` 3 个 worker 并发跑 Analyzer，**无 per-analyzer 超时 / AbortSignal**，失败率熔断在 `Promise.all` 之后才判断（173 行）—— LLM 网关挂死时无限期悬挂。
- `runner.ts:268-278` `execute()` 若 Organizer 抛错，state 游标可能已部分推进而 changelog/快照不一致；单飞锁 `current` 是纯内存态，进程重启即丢（`runner.ts:292-296` `void execute(...)` 无 AbortSignal 入口）。
- `runner.ts:82-86 / 112` `applyBudget` 的 while 循环每轮全量重算并读盘摘要（120KB），O(n²) + 每轮磁盘 IO。
- 硬编码常量：`PROMPT_OVERHEAD_TOKENS = 12_000`、`FAILURE_RATE_FUSE = 0.3`、`MIN_FUSE_SAMPLE = 3`、`ANALYZER_CONCURRENCY = 3`，`organizer.ts:35-37` 另有 120_000/1500 魔法数。

### H9. model-provider 重试预算无上限、chat/stream 两套重复

- `src/model-provider/provider.ts:526-543` `withProfileRotation` 的 profile 轮换 × 系统重试装饰器 × fallback 链嵌套（`retryOpts` 透传，78/414 行），最坏路径 = profiles × 重试次数 × fallback 链，**无总预算上限**（`tried` 集合只防死循环）。
- `provider.ts:209-274` chat 和 stream 两条调用路径各写一份 try/catch + rotate + fallback + metrics 样板；`withLlmMetrics` 里 chat/stream 又各一遍 emit 模板，四份近似逻辑。
- `provider.ts:519` `spec.profiles!.length` 非空断言；433 行 `catch {}` 观测面吞错无日志出口。
- `src/error-handling/llm-retry.ts:9,22` 404 `model_not_found` 降级候选 `TODO 接线` 未完成——文档承诺、代码缺席。

---

## 三、中严重度问题

### M1. 重复逻辑（分散在多个模块）

| 重复项 | 位置 |
|---|---|
| 工具名修复正则两份（`dollarCall`/`tagCall`） | `pipeline.ts:274-285` 与 `340-352` |
| 超时/退避三套 | `mcp/client.ts:207`（timer 手工管理）、`mcp/runtime.ts`（AbortController+timer + 手写指数退避）、`algorithms/backoff.ts:18`（已有统一工具未用） |
| wiki 链接抽取正则逐字相同 | `api/routes/admin.ts:1221` 与 `memory/recall.ts:132`（`[...raw.matchAll(/\[\[([^\]]+)\]\]/g)].map((m) => m[1]!.trim())`） |
| 目录扫描“读文件→逐行正则→catch continue” | `memory/recall.ts:89-99` 与 `catalog.ts:86-96` |
| 分页钳制 `Math.min(Math.max(Number(q.limit)||N,1),M)` 7+ 处 | `admin.ts:660/704/808/859/1140/1244/1273` |
| JSON-RPC 子进程桥 4 份（mcp/lsp/tau2/authz） | 见 H2/H3 |
| `ensureSweImage` / `ensureDeepSweImage` / terminalbench 镜像 ensure 同构复制 | `swe.ts:85`、`deepswe.ts:~75`、`terminalbench.ts` |

### M2. API 层校验缺失、业务与 HTTP 混杂

- `src/api/routes/admin.ts` 全文件 1749 行、40+ 路由塞在单一注册函数（587-1648）；**无 Fastify schema**，参数校验全靠 `req.query as { limit?: string }` 断言式弱类型（590-1273 行 20+ 处；body 同：911、1023），非法参数靠 `Number()||默认` 兜底。
- `admin.ts:1248` 注释与 `app.get` 挤在同一行（格式退化信号）；22 处空 catch（见 H5）。
- `api/routes/agent.ts` 1597 行，SSE 生命周期、权限/ask 挂起、附件注入、转写、DI 全在一个文件。

### M3. 类型弱化

- `tsconfig.json:9-10` `"noUncheckedIndexedAccess": false, "exactOptionalPropertyTypes": false`（strict 开了但这两项关键开关关闭）。
- 非空断言 `!.` ~55 处（主线另在 pipeline 单文件数到 52 处），高危集中在 `eval/runner.ts`（15）、`model-provider/provider.ts:519`、`dream/candidates.ts:93-147`、`eval/multiTurn.ts:98`、`eval/tau2.ts:58,95`、`mcp/client.ts:173`、`compaction/compact.ts:288-289`（一行 7 处 `dropped[i]!`）、`microcompact.ts:221-256`、`tools/builtin/task.ts:291-415`、`subagent/child-run.ts:120`（`measured!.prompt`）。
- `tools/builtin/web-fetch.ts:266` `parseHTML(html) as unknown as { document: DomDocument }`。
- 正向：全 src 0 处 `as any` / `@ts-ignore` / `@ts-expect-error`。

### M4. 可观测性与日志

- 全 src 无结构化 logger：`console.warn/log` 30+ 处（`src/index.ts`、`mcp/index.ts`、`mcp/config.ts`、`model-provider/agent-openai.ts:200` 等），无法按级别过滤/持久化。
- 20 处 `.catch(() => {})`（`eval/deepswe.ts:105`、`eval/mcpmark.ts`、`api/routes/models.ts:56` probe 失败静默、`loop/query.ts:1556`）；eval/docker 清理类合理，但 `models.ts:56` probe 与 `query.ts:1556` 属可观测性丢失。
- `multi-agent/teammate.ts` 9 处吞错（180/266/301/464/497/571/580/596/643：检查点失败、通知失败、元数据收尾），单看合理但无日志/计数器，批量静默后 team 状态不可观测。

### M5. prompts 系统提示手工拼接

- `src/prompts/system.ts` 518 行纯 `"+"` 字符串数组手工拼接静态段（200-340 行区段全是手写英文长串）；70+ 行变更日志以注释堆在文件头（PROMPT_VERSION 已到 2.37.0）。
- 虽已有 `manifest.json`（sha256 + version）与 `scripts/prompt-manifest-sync.ts` 做版本管理，但正文无结构化分段/模板化，改一条规则 = 改巨型字符串字面量，回归全靠人工。

### M6. 其他

- `api/routes/agent.ts:296-297` 附件判重 `input.includes(rel)` 内容耦合（见 H6）。
- `src/eval/scoring.ts` vs `score.ts` vs `aggregate.ts` 三文件均产出“分”，职责命名难区分（scoring=Gold Set 确定性判分，score=compositeScore/trustScore，aggregate=repeatStats）；`eval/aggregate.ts:36-44` 用 `toFixed(4)` 返回 number 承载展示精度；`metrics/aggregate.ts` percentile 取整式在 `Math.round(...*1000)/10`、`*10)/10`、`toFixed(2)` 三种间不统一。
- `src/eval/mcpmark.ts:435-438` 宽容解析 `JSON.parse(stdout.trim().split("\n").pop() ?? "{}")`，尾行非 JSON 静默得 `{}` 丢原始 payload；`tau2.ts:43` 用 `existsSync` 探测环境脆弱。
- `src/multi-agent/teammate.ts:617` 替补命名正则 `/^([a-zA-Z][\w]*?)(?:-rev|-rebuild|-replacement|-fix|\d+[a-z])$/i` 魔法字符串承担安全职责，漏 `-v2`/`_retry` 即双写者防线失效。
- `src/tasks/index.ts:117-128` `nextId = task_${Date.now().toString(36)}_${(tasks.length+1).toString(36)}` 时钟回拨/并发撞 id 风险；`withBoardLock` 纯进程内锁，多实例部署失效。
- `src/dream/state.ts:90` saveDreamState 同步写无 tmp+rename，与 tasks 的原子写不一致。
- `src/tools/builtin/web-shared.ts:70-76` 缓存注释自认“Map 插入序近似 FIFO，够用”，但 `webCacheGet` 命中不做 LRU 触碰，热点条目会被逐出。
- 注释债：40+ 条日期戳/run id“实锤”叙事注释固化在生产代码（`pipeline.ts:740` “11-20 run a7dd4a19 实锤”等），历史运行记录代替 issue 跟踪 —— 应提为测试用例固化。

---

## 四、低严重度与正面项

**低严重度**：`compaction/compact.ts:288-289` 强转假设 content 为 string；`memory/catalog.ts` 与 `recall.ts` 共享 reader 缺失；搜索 TODO 仅 1 条（contract.ts:192）；`eval/aggregate.ts` 展示精度当数值；`tasks/index.ts` 等均已列于上文对应条。

**正面项（值得保持）**：

- 类型纪律：0 `as any` / 0 `@ts-ignore`
- 依赖面：9 个全活跃，无体积包袱
- 模块边界：无循环 import；MCP 与 tools 通过函数注入解耦（`inheritMcpTools` 回调）
- TODO/死代码纪律：5 条 TODO、无注释块残留；eval 目录内 TODO 零命中
- git 状态：最近提交正常、工作区干净、`.gitignore` 已排除评测大工作区

---

## 五、工程健康面

### 5.1 测试覆盖缺口（文件名映射 + 间接覆盖判断）

| 文件 | 行数 | 覆盖状态 |
|---|---|---|
| `src/loop/query.ts` | 2314 | **无同名测试**，仅 `tests/agent-query.test.ts`（2329 行）间接覆盖，两文件互锁 |
| `src/api/routes/admin.ts` | 1749 | **无 `admin-route.test.ts`**，仅 `admin-prompts-routes.test.ts` 覆盖 prompts 子面 |
| `src/eval/runner.ts` | 2482 | 无直测，靠 `eval-*.test.ts` 20 个分片外围测 |
| `src/multi-agent/teammate.ts` | 658 | 无直测，仅 `team-mailbox.test.ts` |
| `src/model-provider/{client,parse-args,probe,custom-store,run-context}.ts` | — | 无直测（`probe.ts` 疑似零引用死文件） |
| `src/tools/builtin/{render-chart-types,render-style,web-shared,fs-shared,shell-shared,readonly,memory-guard}.ts` | — | 无直测 |
| `src/dream/{analyzer,candidates,organizer,scheduler,state}.ts` | — | 仅 1 个 `dream.test.ts`（646 行）整体覆盖 |
| `src/mcp/materialize.ts`、`tools/code-run-bridge.ts`、`compaction/file-ops.ts`、`memory/layout.ts`、`subagent/baseline.ts` | — | 无引用也无直测（待 verify-export） |
| `src/eval/runner.ts` + `evaluator.ts` | — | 无 TODO/无 `as any`，属正面 |

### 5.2 测试质量

- **37 处 `setTimeout(r, N)` 硬等**（`tests/agent-query.test.ts:1414,1416,1469,1471`、`agent-route.test.ts:1045`、`ask-tool.test.ts:313`、`team-mailbox.test.ts:284,396,418,633,660`、`bash-tools.test.ts:332` `setTimeout(r, 1200)` 等）→ 竞态依赖时序，CI 慢机必 flaky。
- 测试文件体量失控：`agent-query` 2329 / `render-tool` 1596 / `agent-route` 1429 / `metrics` 1425 行，单文件多主题。
- `tests/agent-route.test.ts` 每用例手写 `buildApp({workspaceRoot...})` + mkdtemp，全 tests 300+ 处样板无共享夹具。
- `vitest.config.ts` 仅配置 exclude，**无 coverage、无 timeout/retry、无 pool 配置** —— 覆盖率完全不可度量。

### 5.3 工具链

- **无 ESLint / Prettier**，风格与死代码无自动化检查。
- 无结构化 logger（30+ 处 console.*）。
- tsconfig 两项宽松开关见 M3。

### 5.4 死代码候选（需 verify-export 确认）

`src/model-provider/probe.ts`（疑似零引用）、`src/tools/builtin/readonly.ts`、`src/subagent/baseline.ts`、`src/memory/layout.ts`、`src/compaction/file-ops.ts`。

---

## 六、优先修复路线

### 第一梯队（低风险、收益最直接）

1. **拆 `runAgentLoop`（query.ts:880-2196）**：先把嵌套工具执行器（913-966）与 continue 决策表（229-324）抽为纯函数/独立模块；`"继续生成"` 硬编码改协议适配表。
2. **拆 `runBenchmark`（runner.ts:831-2482）**：按 subset 抽 `runSweCase / runMcpmarkCase / ...`；8 处 `trustScore/compositeScore` 收敛为 `finalizeCase(caseReport)`；抽 benchmark capability 注册表消掉 5 个文件的 if 链。
3. **统一 tools 执行路径**：`BuiltTool.call`（contract.ts:611-636）委托 pipeline（pipeline.ts:427-506）或反向，单一事实源；同时删除 `pipeline.ts:340-352` 的第二份工具名修复正则；`ToolDefinition<TArgs>` 泛型化消掉 12 处 `args as unknown as XxxArgs`。

### 第二梯队（稳定性/运维可观测）

4. **MCP/LSP 子进程生命周期**：stderr 进 ring buffer/logger；`dispose` 等 exit 事件、关 stdin；abort 监听器正常移除；用户 abort 不计入 `consecFailures`；错误分类改 `{code}` 结构化判定（`client.ts:456`、`runtime.ts:206`）。
5. **tasks 原子写 + 损坏备份**：`load()` 区分文件不存在与 JSON 损坏，损坏抛错或备份 `tasks.json.bak`；与 `dream/state.ts:90` 统一为 tmp+rename。
6. **空 catch 分级**：LSP/MCP/内存目录/benchmark 加载/tasks 五处必改；其余补最小日志或计数器；`api/routes/admin.ts` 21 处收敛。
7. **全局单例收敛**：`pendingPermissions`/`pendingAsks` 改为 run 级实例或加超时清理；`process-registry` bash 会话按 run/请求隔离。

### 第三梯队（结构性）

8. **model-provider 预算上限 + 合并 chat/stream 路径**；`llm-retry.ts:9` 404 fallback 接线。
9. **dream 可取消**：`DreamStartOptions` 加 AbortSignal、每 analyzer 超时、失败路径统一回滚 state。
10. **admin.ts 上 Fastify schema + 分页 helper**（一次消掉 20+ 处 `as`、7 处重复钳制、21 处空吞错）。
11. **eval 抽共享 `docker.ts` 基建 + 统一 MAX_BUF**（估计可删 ~600 行）。
12. **测试健康**：消灭 37 处 setTimeout（改事件/条件等待）；拆巨型测试文件；加 coverage 配置；引入最小 ESLint + 结构化 logger。

### 独立风险项（数据/口径正确性）

- `eval/scoring.ts:100-103` C 字母误判 NOT_ATTEMPTED；`scoring.ts:127-130` accuracy≡recall 口径；判分路径的 catch 需区分“模型答错”与“评测框架故障”（后者应剔除分母）。

---

## 七、附录：调研覆盖与复核口径

- **子代理分区**（5 路，均只读）：
  1. tools/ + context/ + compaction/ + memory/ + guard/ + permissions/（15,319 行）
  2. loop/query.ts + api/ + model-provider/ + app.ts + index.ts + config.ts
  3. eval/ + metrics/ + trajectory/
  4. mcp/ + multi-agent/ + subagent/ + hooks/ + error-handling/ + dream/ + skills/ + store/ + attachments/ + tasks/ + plan/ + algorithms/
  5. 工程健康面（tests/、vitest.config.ts、tsconfig.json、package.json、scripts/、prompts/、git、依赖）
- **主线复核**（grep/sed 抽查）：query.ts:880 函数起止、runner.ts:831、`stderr!.on("data", () => {})` 两处、contract.ts:611 vs pipeline.ts:427、admin.ts 21 处 catch、tasks load、mcp dispose SIGKILL、runtime consecFailures、runner subset 链、provider retry、空 catch 目录分布、`as any`/TODO 全量位置。
- **说明**：行号以 2026-12-17 工作树为准；代码变更后重读源码核行号再引用。本报告未修改任何源码。
- **记忆锚点**：结论已写入 `store/memory/hebao-codebase-smell-findings.md`。
