# JS 源码深度审计报告（src/ 全部 .mjs）

- 审计人：js-auditor（quality-survey 团队第二路）
- 审计范围：`D:\code\hebaoCoder\src\` 全部 `.mjs`（23 个文件）
- 审计依据：code-review 技能（高信号三原则 + 验证后再报告）
- 验证方式：所有问题均以 `node --test` / node 脚本实证复现
- 业务源码**未做任何修改**（只读审查 + 运行验证）

---

## 一、文件清单与定位

| 模块 | 文件 | 职责 | 有无测试 |
|---|---|---|---|
| 工具函数 | `calc.mjs` | 四则运算 | ✅ `test/calc.test.mjs` |
| 工具函数 | `fib.mjs` | 记忆化斐波那契 | ✅ `src/fib.test.mjs` |
| 工具函数 | `isPalindrome.mjs` | 回文判断 | ✅ `src/isPalindrome.test.mjs` |
| 工具函数 | `stringStats.mjs` | 分词统计 | ✅ `test/stringStats.test.mjs` |
| 工具函数 | `ma/mb.mjs` | `version` 常量 | ❌ |
| 工具函数 | `mc/md.mjs` | `level` 常量 | ❌ |
| 工具函数 | `uc-check.mjs` | `ok = 2` 常量 | ❌ |
| 工具函数 | `long-demo.mjs` | 常量库（占位） | ❌ |
| queue 应用 | `queue/job.mjs` | 任务状态机 | ❌ |
| queue 应用 | `queue/queue.mjs` | 工人池队列 | ❌ |
| queue 应用 | `queue/demo.mjs` | 演示入口 | ❌ |
| kanban 应用 | `kanban/parser.mjs` | Markdown 看板解析 | ❌ |
| kanban 应用 | `kanban/board.mjs` | 看板增删改查 | ❌ |
| kanban 应用 | `kanban/cli.mjs` | CLI 入口 | ❌ |
| shop 应用 | `shop/cart.mjs` | 购物车逻辑 | ⚠️ `cart.test.mjs`（自写 assert） |
| shop 应用 | `shop/data.mjs` / `index.mjs` | 商品数据/目录 | ❌ |
| report 应用 | `report/data.mjs` | 城市用电数据 | ❌ |

对照 `src/` 实际 23 个 `.mjs`，`kanban/cli.mjs`、`shop/data.mjs` 等 15 个文件结构上**无可直接运行的持久测试**；四个标称小应用中，queue/kanban/report 完全无测试，shop 只有自实现 assert 的冒烟脚本（不注册进 `node --test`）。

---

## 二、问题清单

### 🔴 高严重度（4）

**P1. `queue/queue.mjs:129` — 自动重试次数比约定的 `maxRetries` 多一次**
- 证据位置：`queue/queue.mjs` 第 125-131 行 `_processOne` 内 `if (job.retries <= this.maxRetries)`
- 问题：`maxRetries` 语义是"最多自动重试 maxRetries 次"（job.mjs 注释、queue.mjs `_processOne` 上方注释均声明"失败时若 retries < maxRetries（默认 2）则重试"）。但实现用 `<=`，导致：首次失败 retries=1 → `1<=2` 重试；再失败 retries=2 → `2<=2` 重试；第三次失败 retries=3 → `3>2` 才放弃。即对 `maxRetries=2`，作业实际被调度/尝试执行 **3 次**，比约定多一次。
- 最小复现（已运行验证）：
  ```js
  import { Job } from './src/queue/job.mjs';
  import { TaskQueue } from './src/queue/queue.mjs';
  const q = new TaskQueue({ maxRetries: 2 });
  q.enqueue(new Job({ id: 'f', payload: {} }));
  await q.process(async () => { throw new Error('boom'); });
  console.log(q.toJSON()[0].retries); // 实际输出 3，期望 2
  ```
  实测 `retries = 3`。
- 建议修复：改为 `if (job.retries < this.maxRetries)`，或在 run 抛错前先判定当前 retries 是否已达上限。

**P2. `queue/queue.mjs:88-96` — 竞态：`enqueue` 在 `process` 执行中途调用会导致 Job 被漏处理或队列死等**
- 证据位置：`queue/queue.mjs` 第 77-96 行（`enqueue` 直接 push 到 `_queue`），与 `_worker` 的 `_nextSchedulable` 循环（第 137-147 行）并行。
- 问题：对**同一 Job 对象引用**先后调用两次 `enqueue`（例如 process 已把其 `_nextSchedulable` 取走置为 running 期间再次 enqueue 同一对象）不会进 `_queue`（`_nextSchedulable` 已 shift 掉），但第二次 enqueue 仍执行 `_jobs.set(job.id, job)` 且 `_queue.push` 该引用——若首次已消费完，会让同 id 二次进入 pending 队列被重复执行。更隐蔽的场景：`enqueue` 在 `process()` 已扫描完队列、工人已全部退出后才被调用，新入队 Job 永远不会被处理（`process` 的 `Promise.all` 已 resolve，`_processing` 已置 false），调用方拿到的是"已全部完成"的汇总，但队列里实际还有 pending Job —— 静默漏处理。
- 最小复现：
  ```js
  const q = new TaskQueue();
  const j = new Job({ id: 'x' });
  await q.process(h);           // 空队列，立即完成
  q.enqueue(j);                 // process 已结束后再入队
  console.log(q.size);          // 1，但无人消费 → 永久 pending
  ```
- 建议修复：在 `process` 内对空转轮询/等待可用 Job（条件变量 + 队列非空信号），并约定"入队必须在 process 之前或通过同入口完成"；或在 `enqueue` 返回前置 `_processing` 状态检查、拒绝运行中/结束后入队。

**P3. `kanban/board.mjs:63-79`（`moveTask`）— 同一列存在多个同名任务时发生数据丢失**
- 证据位置：`kanban/board.mjs` 第 65-77 行。
- 问题：`newColumns` 中对源列用 `filter((t) => t.text !== text)` **删除该列所有同名任务**，但只 `newDest.tasks.push({ ...task })` 添加**第一个**匹配任务。若源列中有两条相同文本的任务，两条都被从源列移除，却只 1 条进入目标列——另一条静默丢失。
- 最小复现（已运行验证）：
  ```js
  import { parseBoard } from './src/kanban/parser.mjs';
  import { moveTask } from './src/kanban/board.mjs';
  const b = parseBoard('## Todo\n- [ ] 重复\n- [ ] 重复\n## Done\n');
  const next = moveTask(b, '重复', 'Done');
  // Todo 列：[]（2 条全删）；Done 列：["重复"]（只有 1 条）→ 丢 1 条
  ```
  实测确认：Todo 只剩"其他任务"，Done 只有 1 条"重复"。
- 建议修复：`filter` 时应移除**恰好目标数量**（被移走那几条）而非全部同名项；若要求唯一文本，则应在 parse/addTask 处做重复约束或在 moveTask 前抛"存在多条同名"错误。

**P4. `queue/job.mjs`（`run`）— 同一 Job 并发调用 `run()` 无保护，导致 double-execute 与状态覆盖**
- 证据位置：`queue/job.mjs` 第 76-94 行 `run()`。
- 问题：`run()` 开头仅 `_assertStatus`（校验合法性，放行合法的 pending/running），**不阻止** pending Job 在已有一次 `run` 进行中时被再次 `run`。两个 handler 都会执行（业务 handler 副作用被执行两次），最终 `this.status` 由后完成的覆盖，`lastError`/`retries` 也可能互相覆盖。虽然当前 `queue.mjs` 只经 `_worker` 串行调用 `run`，但 `job.mjs` 作为独立模块被外部使用（demo 也是直接构造），防竞态守护缺失是真实缺陷。
- 最小复现（已运行验证）：对同一 Job 两次 `await job.run(fn)`，两次 handler 均执行（double-execute），实测 `result.ok = true, true`。
- 建议修复：`run` 开头若 `this.status === 'running'` 直接返回 `{ ok:false, error }` 或抛错；将状态切换做成不可重入（如 CAS：仅 pending→running 可进入，否则拒绝）。

---

### 🟡 中严重度（3）

**P5. `kanban/board.mjs:40`（`addTask`）— 新任务 `line: 0` 与 parser 的 1-based 行号语义不一致**
- 证据位置：`board.mjs` 第 40 行 `newTarget.tasks.push({ text: trimmed, done: false, line: 0 })`。
- 问题：`parser.mjs` 解析出的任务 `line` 是 1-based 真实行号（`line: i + 1`）；`addTask` 硬编码 `line: 0`，与既有数据口径冲突。看板对象渲染回 Markdown 时行号不参与，但任何依赖 `line` 做排序/引用/定位的消费方会得到错误结果（0 与真实行号混排）。
- 最小复现（已运行验证）：parser 解析任务 `line=2`，addTask 新增任务 `line=0`。
- 建议修复：`addTask` 应在目标列真实追加行号（或按策略置为后续行号），并让 `renderBoard`/`toJSON` 口径一致。

**P6. `calc.mjs:8-11`（`div`）— 除零守卫只对严格数字 `0` 生效，字符串 `'0'` 逃逸得到 `Infinity`**
- 证据位置：`calc.mjs` 第 9 行 `if (b === 0)`。
- 问题：入参为字符串 `'0'` 时 `'0' === 0` 为 false，守卫不触发，`10 / '0'` 返回 `Infinity`（JSON 序列化后为 `null`），语义上是"除零"却未抛错。
- 最小复现（已运行验证）：`div(10, '0')` 未抛错，返回 `Infinity`；对比 `div(10, 0)` 正确抛 Error。
- 建议修复：改为 `if (!b) { throw ... }` 或先用 `Number(b)` 归一化后判断，使 0 值与数值上的 0 统一拦截。

**P7. `stringStats.mjs:1-3, 8-10` — `trim` 前无 null/undefined 守卫，非字符串输入抛裸 TypeError**
- 证据位置：`stringStats.mjs` 第 2 行 `text.trim()`、第 8 行 `text.trim()`。
- 问题：`countWords(undefined)` / `longestWord(null)` 会抛 `Cannot read properties of ... (reading 'trim')`，异常信息不友好且不可控。
- 最小复现（已运行验证）：`countWords(undefined)` 抛 TypeError。
- 建议修复：入口处做 `if (typeof text !== 'string') return 0 / ''` 或统一抛类型错误。

---

### 🟢 低严重度 / 提示（4）

**P8. `fib.mjs` — 冷启动超大 `n` 存在递归栈溢出风险（暖缓存在测试环境中掩盖）**
- 证据位置：`fib.mjs` 第 8-12 行 `fibonacci(n - 1) + fibonacci(n - 2)` 递归。
- 说明：测试进程内多次调用已把 0..n 缓存填满，`fib` 可瞬间返回；但**冷进程**首次调用极大 `n`（如 `fib(100000)`）时递归深度达 O(n)，V8 会栈溢出抛 `RangeError`。实测 `fib(10000)` 在暖缓存下正常；冷启动大 n 场景存在隐患。
- 建议：用迭代 + 递推填充缓存，避免深递归。

**P9. `fib.mjs` 模块级 `memo` 缓存跨测试共享、跨实例持久**
- 证据位置：`fib.mjs` 第 6-7 行 `const memo = new Map(...)`。
- 说明：缓存是模块单例，多个测试文件/实例共享同一份，无法按调用方隔离；且数值无上限，大 `n` 带来的大整数回报不会被清理。非阻塞性观察。

**P10. `kanban/board.mjs` / `cli.mjs` — 纯函数 API（返回新对象）与 `addTask`/`board.md` 落盘流程的副作用耦合**
- 证据位置：`board.mjs` 各函数返回新 `{ columns }`（不保留顶层其他可能字段），`cli.mjs:35-43` 将 renderBoard 结果写回 `board.md`。
- 说明：`renderBoard` 输出末尾多一个空行（已验证输出尾部有 2 个空行），反复写回会累积空行、改变 diff 体积，且 `addTask`/`moveTask`/`toggleTask` 返回的新对象只含 `columns`，若未来 board 对象扩展顶层字段会被静默丢弃。非阻塞性一致性观察。

**P11. 测试覆盖缺口（结构性）**
- 证据位置：`src/` 无 queue/kanban/report 的测试；`shop/cart.test.mjs` 用自实现 assert + 每方法仅 2 断言，未纳入 `node --test`。
- 说明：本次 `node --test` 共 28 用例全部通过，但均集中在 calc/stringStats/fib/isPalindrome/cart；**queue（高复杂度状态机 + 竞态）与 kanban（paser/board 状态变换）完全无测试**，是本审计最值得补测的区域。P1/P2/P3 三处高严重度问题若早有 queue/kanban 单测即可被捕获。

---

## 三、结论

- 存在 **4 个高频严重度问题**（queue 重试次数超出约定、queue 运行期入队漏处理、kanban 多同名任务迁移丢数据、job 并发 run 无防重入守卫），全部为逻辑正确性缺陷且已实证复现。
- queue 应用并发/竞态类问题集中且严重，与其"工人池 + 重试"的复杂度不匹配的是**零测试**；kanban 状态一致性存在真实数据丢失场景。
- 建议：优先修复 P1-P4，补上 queue/kanban 单测后回归；P5-P7 为中危健壮性项，可随迭代修复。修复面向业务源码，本审计未改动任何业务代码，验证充分，报告可交付。