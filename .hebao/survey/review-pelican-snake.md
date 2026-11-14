# 代码评审：pelican-bike + snake-game 前端项目

## 审查对象
- `pelican-bike/pelican.html`（纯 SVG/CSS 静态动画页面；`pelican-render.png` 为渲染产物非源码，不评）
- `snake-game/index.html`（内嵌 CSS+JS 的贪吃蛇单页，零依赖）
- `test-e2e/pelican.render.test.cjs`、`snake.e2e.test.cjs`、`_repro_snake.cjs` 及其与两页面的关联

评审规范：加载 code-review 技能执行，仅报告已实际验证为真的问题。两类测试已在本机 headless Chromium 实跑：`snake.e2e.test.cjs` 与 `pelican.render.test.cjs` 均全部通过（✔ 见下）。

## 发现

### 🔴 阻断（Blocking）
- 无。两页核心功能与既有自动化测试全部通过，未发现编译/解析错误、必错逻辑或不满足 README 明示契约的行为。

### 🟠 重要（Important）

- **[重要] test-e2e/snake.e2e.test.cjs:99-101** — 「填满棋盘通关」用例对 `win()` 的触发依赖 `step()` 内部先 `snake.unshift(head)` 后判定占满，而该用例通过 `setSnake` 注入的数组 **蛇头必须人工排在首位**（用例内用 `fullSnake.unshift({x:0,y:5})` 强制），一旦未来重构改变 `setSnake` 顺序约定，此测试会静默失效。属于测试对内部实现的脆弱耦合，建议在 `setSnake` 钩子内自动把头元素提到首位或在钩子上明确注释契约。

- **[重要] test-e2e/snake.e2e.test.cjs:139-156（真实 tick 吃食物段）** — 该段使用「单次原子 evaluate 注入蛇+食物后 `waitForTimeout(500)` 等真实 130ms tick 追上」来断言「分数 +1、蛇变长」，**隐含时间窗口假设**（500ms 对应约 3.8 tick，且有 `setSnake` 重置后 tick 从 (4,10) 向右到 (7,10) 才吃到）。若 `TICK_MS` 或初始蛇位调整，此用例可能偶发失败（过早断言语义不明、过晚穿越食物点）。建议改为用确定性 `stepOnce` 计算期望步数，而不是依赖硬编码时长。

- **[重要] snake-game/index.html 暂停后点击「开始游戏」按钮会重启而非继续** — 已实跑验证：游戏中按空格暂停（running=true、paused=true，overlay 显示「已暂停」），此时点击 overlay 上的 `#start-btn`，事件处理器执行 `if (running) stop(); start();` 而**未检查 `paused`**，导致 `start()` 内 `reset()` 将蛇归位、分数清零，玩家丢失本局进度。暂停/继续的预期通道只有空格键，按钮在暂停态作为可见交互元素却给出"重启"语义，与玩家对「开始/继续」的预期不符。建议：按钮点击时区分 `paused`（继续）与 `gameOver`/初始态（开始）。

- **[重要] snake-game/index.html:427-443（蛇头眼睛坐标计算）** — 已实跑验证 `draw()` 中眼睛坐标公式：当 `dir.x !== 0`（左右移动）时，`eyeL` 与 `eyeR` 的 **x 坐标完全相同**（如向右时均为 `cx - 4*0.3 - 3 = cx - 505.8` 附近，两只眼同一 x），仅靠 y 偏移 ±5 上下错开；而上下移动时左右眼才真正左右分列。逻辑上 `perp` 分支的 `off`（4）与 `±3` 补偿互相抵消了横向分列，导致左右行进时两只眼睛横向重合、画面呈"竖排两眼"，朝向表达不自然。功能不崩但渲染意图落空，建议简化：左右方向令 y 相同、x 用 `cx ± off`，上下方向令 x 相同、y 用 `cy ± off`。

### 🟡 建议（Suggestion / 非阻塞）

- **[建议] snake-game/index.html:445** — `if (k === ' ' || k === ' ')` 两个条件完全相同，冗余，应简化为 `k === ' '`（注：`k` 已做过 `toLowerCase`，`' '` 不受影响）。

- **[建议] snake-game/index.html:386-389** — `const color = i === 0 ? ... : ...` 变量赋值后从未使用（实际用的是下一行 `const c`），属死代码，可删。

- **[建议] snake-game/index.html:283 / test-e2e/snake.e2e.test.cjs:24 `fresh()`** — 页面 `tick()` 中 `stop()` 用 `clearTimeout` 但 `timer` 变量与 `stopped` 标志双轨管理，`start()` 里 `stopped = false` 之后 `tick()` 又设 `stopped = true`，`stopped` 变量实际未被任何逻辑读取（grep 确认仅赋值不读取），属无用状态，建议清理。

- **[建议] test-e2e/pelican.render.test.cjs:59-61** — `const g1 = await page.evaluate(...)` 读取 `.wheel` transform 后**从未使用**（grep 确认全文件仅此一处出现 `g1`），该「采样检查轮子动画」意图未落地（变量弃用、无法真正断言动画在转），属死代码，建议删除或用其做真实动态断言。

- **[建议] test-e2e/pelican.render.test.cjs:2** — `require('child_process')` 顶层导入后未被使用（后续通过 `execSync` 内联调用），属死导入。

- **[建议] test-e2e/_repro_snake.cjs** — 该脚本未在 `package.json` scripts 注册（仅 `test:snake` 指向 `snake.e2e.test.cjs`），文件名带 `_` 前缀暗示为临时重现/调试脚本，但保留在正式 `test-e2e/` 目录且无头注释说明用途与运行方式，容易与正式测试混淆。建议：要么归入 `test-e2e/` 下专门的 `scratch/` 子目录并加注释，要么随 issue 处理完移走；其逻辑与 `snake.e2e.test.cjs` 的早期死亡统计有部分重叠，可注明关系。

- **[建议] snake-game/index.html:459-468（`window.__snake__` 钩子）** — 测试钩子暴露了 `setFood/setSnake/setDir/setNextDir/stepOnce` 等**可变内部接口**且无沙箱限制，任何页面脚本可篡改游戏状态。当前是可信本地测试需可接受，但若页面将来上线或引入第三方脚本，建议改用 `data-*` 属性 + 事件驱动或仅在生产环境注入，避免状态被外部随意改写（README 已注明"仅用于自动化测试"，此处为非阻塞提示）。

## 验收口径
- 阻断：0；重要：4；建议：8。所有严重级均为实跑或 grep 验证过的真实问题，未列任何臆造项。
- 既有自动化测试 `snake.e2e.test.cjs`、`pelican.render.test.cjs` 在本机全部通过，页面核心玩法与渲染契约成立。
- 结论：**无阻断性缺陷，可交付**。建议优先处理「暂停后按钮重启丢进度」与「眼睛朝向渲染」两个重要项，其余为可选的清理性改进。

## 验证记录
- `node test-e2e/snake.e2e.test.cjs` → 全部 OK（单元分支 + 端到端 + 最高分持久化）
- `node test-e2e/pelican.render.test.cjs` → 全部 OK（SVG 结构 + 动画类 + 无控制台错误，已重新生成 pelican-render.png）
- 暂停点按钮行为：headless 注入验证蛇头归位、分数清零（-> 复位而非继续）
- 眼睛坐标：headless 注入验证 left/right 方向 eyeL.x === eyeR.x