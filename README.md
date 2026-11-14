# calc-tool

这是一个名为 calc-tool 的轻量级计算工具工作区（狗食工作区），用于日常验证与实践——它既可以看作一个简单实用的命令行计算小工具集合，也可以视为一个随时拿来"试刀"的开发沙盒：无论是验证某个函数的边界行为、试验 TypeScript 新特性，还是测试 Node.js 内置的 `node --test` 测试运行器与 LSP 配置是否顺手，这里都是一个低风险、快反馈的试验场。项目采用纯 ESM（`"type": "module"`）组织，JavaScript 部分位于 `src/` 目录，包含 `calc.mjs`（基础四则运算封装）、`fib.mjs`（斐波那契数列实现）、`isPalindrome.mjs`（回文判断）等核心模块，以及配套的 `fib.test.mjs`、`isPalindrome.test.mjs` 单元测试；测试代码放在 `test/` 目录中（如 `calc.test.mjs`），与源码分离，保持清晰的职责边界；`.hebao/` 目录则保存了工具自身（LSP 与编辑器）的配置文件，用于保证语言服务的行为可复现。整个工程刻意保持"零运行时依赖"，唯一的开发依赖是 `typescript`，因而安装快、可维护性高、心智负担小，任何拿到仓库的人都可以在几秒内跑起来：安装依赖后执行 `npm test` 即可通过 Node 原生测试框架跑通全部用例，无需额外的测试框架或构建配置。总之，calc-tool 不追求功能的大而全，而是追求结构的清晰、约束的明确与流程的顺滑——它既是一个可以直接拿来使用的小型工具库，也是一块可以安全折腾、随时推倒重来的自留地，适合用来验证想法、回归基础、打磨工具链，让每一次改动都有测试兜底、有类型护航、有清晰目录结构可依。

---

## 🐍 贪吃蛇小游戏（`snake-game/`）

工作区内的一个可直接在前端试玩的贪吃蛇小游戏，全部代码封装在单文件 `snake-game/index.html` 中（内嵌 CSS + JS，零依赖、零构建，纯原生 Canvas 渲染）。

### 玩法
- 控制小蛇吃掉红色食物，每吃一个得 1 分、蛇身变长；
- 撞到墙壁或咬到自己 → 游戏结束；填满整个棋盘 → 通关；
- 最高分会通过 `localStorage` 在本地浏览器中持久保存。

### 操作方式
| 操作 | 按键 |
| --- | --- |
| 移动 | 方向键 ↑↓←→，或 `W` `A` `S` `D` |
| 暂停 / 继续 | 空格键 |
| 移动（触屏） | 在画布上滑动 |
| 移动（鼠标） | 页面上的方向按钮 |

> 说明：开始前按任意方向键即可直接开始；游戏内禁止 180° 掉头（不能直接反向撞到自己）。

### 如何试玩
本地起一个静态服务器后打开页面即可（任选其一）：

```bash
# 方式一：Node 内置 npx serve（若已安装）
npx serve snake-game

# 方式二：纯静态服务器
python3 -m http.server 8787   # 然后浏览器访问 http://127.0.0.1:8787/snake-game/index.html
```

也可以直接用浏览器打开 `snake-game/index.html` 文件（双击即可），无需任何依赖。

### 特性速览
- 20×20 网格，圆角卡通风格渲染（蛇头带方向眼睛）；
- 深色霓虹主题 UI，实时分数与最高分；
- 键盘 / 方向按钮 / 触摸滑动三种输入方式全覆盖；
- 食物永不与蛇体重叠，占满棋盘时判定通关。

### 测试

小游戏附带一套自动化测试（`test-e2e/snake.e2e.test.cjs`），使用全局安装的 **Playwright 无头 Chromium** 加载真实的 `index.html` 并执行完整游戏循环，覆盖：

- **单元级（确定性分支）**：吃食物变长、分数累加、撞墙判负、禁止 180° 掉头、咬到自己判负、填满棋盘通关；
- **端到端（真实浏览器交互）**：页面加载无 JS 错误、点击开始、空格暂停/继续、方向按钮、真实 tick 循环吃到食物、最高分写入并读回本地存储。

运行方式（需已全局安装 `playwright`）：

```bash
npm run test:snake
```

> 说明：页面在加载时挂载了一个仅用于测试的只读钩子 `window.__snake__`（暴露内部状态与单步函数），正常游玩不受任何影响。

---

## 🗂️ 工作区布局（多独立工程共仓）

本工作区为**多个互不相关的工程与数据混居**，已按边界归类，单 git 仓统一管理（`.gitignore` 排除大数据与产物）：

```
hebaoCoder/
├── src/                  # calc-tool 前端工程（纯 ESM）
│   ├── calc/fib/isPalindrome/stringStats.mjs   # 核心算法工具函数
│   └── products/         # 玩具子模块：kanban / queue / shop
├── test/                 # calc-tool 单元测试（node --test）
├── snake-game/           # 贪吃蛇（单文件 HTML，独立玩具）
├── pelican-bike/         # 骑车鹈鹕 SVG 渲染（独立玩具）
├── md-notes/             # Markdown 笔记前端应用（独立玩具）
├── test-e2e/             # Playwright 端到端测试（覆盖 snake/pelican）
├── backend_handoff/      # 电力市场报价场景生成推理包（独立 Python 工程）
├── input_data_20261111_root/  # 模型输入数据（zip 解压副本，不入库）
├── input_data_20261111(1).zip # 数据压缩包（同上，二选一保留，未删）
├── archive/              # 历史产物归档：artifacts / audit_reports / survey 快照
└── .hebao/               # hebao 工具运行时元数据与配置
```

> **工程边界说明**：`src/` 与 `test/` 同属 calc-tool 工程（`package.json` name=calc-tool）；`snake-game`、`pelican-bike`、`md-notes`、`test-e2e` 为纯前端玩具组（相互独立但 e2e 引用页面，故未拆开）；`backend_handoff` 为独立 Python 推理包，与前端零依赖。`input_data` 两份（zip 73MB + 解压 281MB）为同一数据互为副本，当前按约定保留未删。
