# 全工作区架构地图（scout 测绘）

> 巡检成员：scout　|　范围：`D:\code\hebaoCoder`（只读测绘）
> 用途：为 lead 多领域质量巡检提供架构坐标——目录职责、子项目入口、数据流向。
> 关键文件均标注「路径 + 行号」。

---

## 0. 工作区总览

工作区是一个「多项目混合仓库」，顶层并存三族资产：

| 族 | 目录 | 技术栈 | 定位 |
|---|---|---|---|
| **后端预测管线** | `backend_handoff/` | Python（numpy/pandas/sklearn/catboost/torch + joblib） | 电力现货市场日前预测场景生成，四阶段管线，核心交付物 |
| **前端小应用** | `src/`、`md-notes/`、`snake-game/`、`pelican-bike/` | 原生 JS（ESM）/ 纯 HTML | 教学/演示型子应用与工具函数 |
| **测试** | `test/`、`test-e2e/` | node:test（builtin）/ Playwright（全局） | 单测与端到端回归 |
| **数据包** | `input_data_20261111_root/` | CSV | 《模型输入数据规范》落地包（训练三表硬链接） |

根 `package.json`（`package.json:1`，name=`calc-tool`）：
- `scripts.test` = `node --test`（`package.json:6`）
- `scripts.test:snake` = `node test-e2e/snake.e2e.test.cjs`（`package.json:7`）
- devDependency 仅 `typescript`（`package.json:9`）

根目录另有存量测绘输出 `.hebao_survey_dir_structure.md`、`.hebao_survey_stats.md`（历史快照，供参考）。

---

## 1. `backend_handoff/` —— 后端预测管线（主交付物）

### 1.1 目录职责

| 路径 | 职责 |
|---|---|
| `backend_handoff/program/` | 全部管线源码（Python 模块） |
| `backend_handoff/program/run_pipeline.py` | 统一 CLI 入口 + 编排 / infer 推理主路径（50330 B） |
| `backend_handoff/program/preprocess.py` | 预处理（`prepare_data` @ `program/preprocess.py:462`） |
| `backend_handoff/program/modeling.py` | 模型训练（`train_models` @ `program/modeling.py:2077`） |
| `backend_handoff/program/generate.py` | 场景生成（`generate_scenarios` @ `program/generate.py:170`） |
| `backend_handoff/program/analyze.py` | 结果分析（`analyze_results` @ `program/analyze.py:2295`） |
| `backend_handoff/program/adaptive_prior.py` 等 | 报价自适应先验家族（`adaptive_calibration_data.py` / `adaptive_prior.py` / `refine_adaptive_prior.py` / `analyze_adaptive_revision.py`） |
| `backend_handoff/inputs/` | 单日推理输入：`forecast_20261006_synth.csv`、`forecast_20261009.csv`、`forecast_20261010.csv`、`forecast_20261011.csv`、`forecast_20261012.csv` |
| `backend_handoff/expected/` | 冻结验收基准：`SHA256SUMS.txt` + `bid_scenarios.csv`(2.08MB) + `boundary_scenarios.csv` + `scenario_manifest.csv` |
| `backend_handoff/outputs/` | 推理产物（当前含 `baseline_inference_20261012/`） |
| `backend_handoff/runs/` | 分次运行记录（`check_20261009` / `infer_20261010~12_real` / `infer_20261011_manual`） |
| `backend_handoff/model/` | 已训练模型快照：`models/model_bundle.joblib` + `prepared/` 预处理缓存 + `effective_config.json` |
| `backend_handoff/run_check.py` | 验收脚本：重跑 2026-10-09 并 SHA256 比对冻结结果（`run_check.py:1`，main @ `run_check.py:71`） |
| `backend_handoff/extract_6units.py` | 辅助抽取 6 机组数据的小工具 |
| `backend_handoff/requirements.txt` | Python 依赖清单 |
| `backend_handoff/package_manifest.json` | 交接清单（列输入/模型/期望产物） |
| `backend_handoff/README.md` | 交付说明 |

### 1.2 统一 CLI（run_pipeline.py）

- 入口：`main()` @ `program/run_pipeline.py:474`
- 子命令开关：`--stage`，可选 `all / prepare / train / generate / analyze / infer / train-strategy / infer-strategy`（`run_pipeline.py:476`）
- 常用参数：`--reference-date`（默认 **2026-10-09**，`run_pipeline.py:479`）、`--as-of-date`（默认 **2026-11-04**，`run_pipeline.py:480`）、`--output-dir`、`--model-dir`、`--forecast-file`、`--quote-history-file`、`--quote-model`（forest/transformer/catboost）、`--quote-prior`（legacy/adaptive）、`--seed`（默认 20261104）。
- `all` 阶段分发：`prepare_data` → `train_models` → `generate_scenarios` → `analyze_results`（`run_pipeline.py:667 / 695 / 2703`；analyze @ `run_pipeline.py:570`）
- `infer` 分支：直接走 `infer_scenarios(arguments)`（`run_pipeline.py:516`）

### 1.3 数据流向（核心）

**A. 训练 / 全量管线（inputs → program → outputs）**

```
inputs（边界/机组/曲线/日前预测/历史报价）
   │  prepare_data(预处理, 去未来泄漏)  @ preprocess.py:462
   ▼
模型训练 train_models(modeling.py:2077)
   → 产出 model_bundle.joblib + prepared/ 缓存 + effective_config.json → model/ 或 outputs/<variant>/
   ▼
场景生成 generate_scenarios(generate.py:170)
   → 24h 日前边界场景 + 机组报价曲线（bid/boundary/manifest 三表）
   ▼
结果分析 analyze_results(analyze.py:2295)
   → 诊断报表 → outputs/<variant>/（如 adaptive_prior / catboost / transformer / baseline）
```

管线验证证据链：
- `compute_data_signature`（`program/run_pipeline.py:34` 引用自 modeling）用于训练/推理输入指纹校验；
- `source_fingerprints`（`program/run_pipeline.py:72`）记录各输入源文件哈希，防止来源漂移；
- `run_check.py` 用 `sha256` 逐字节比对（`run_check.py:39`），允许 `≤1e-9` 末位浮点差（`run_check.py:74`）。

**B. 推理（infer，复用已训练模型给"新日"出场景）**

主流程 `infer_scenarios` @ `program/run_pipeline.py:242`：
1. 校验 `--forecast-file`（须为 24 行日前预测，缺省抛错 @ `run_pipeline.py:244-245`）；
2. `read_forecast` 读入预测并记录来源（`run_pipeline.py:246`；`read_forecast` @ `run_pipeline.py:83`）；
3. `joblib.load` 加载 `model_bundle.joblib`（`run_pipeline.py:247-248`）；按模型族选输出前缀（catboost/adaptive/transformer/baseline，`run_pipeline.py:249-254`）；
4. `read_prepared(model_dir)` 复用训练预处理缓存（`run_pipeline.py:39` / 调用 @ `:256`）；
5. 多重一致性/防泄漏闸门：
   - 拒绝 schema 版本/边界模式/评分参数化不匹配（`run_pipeline.py:258-264`）；
   - `compute_data_signature` 校验训练指纹一致（`:266-269`）；
   - **拒绝仿真日早于或等于最后历史日**（防未来信息泄漏，`run_pipeline.py:272-276`）；
   - 模型与训练来源指纹比对（`:278-281`）；
6. 可选补入真实报价历史 `--quote-history-file`（`read_quote_history` / `merge_quote_history`，`:283-289`）；
7. 写入推理证据：复制 `prepared/`（`:294-297`）、重写 `prepared_arrays.npz` 带 reference_date/da（`:298-302`）、落 `quote_history.csv` + `audit.json`（`:303-307`）、落 `reference_day_ahead.csv`（`:315-319`）、复制 `metrics.json` + 报价诊断（`:320-321`）、写 `inference_sources.json`（`:322-326`）、必要时留 `inputs/quote_history_input.csv`（`:327-330`）、写 `effective_config.json`（含引用训练目录，`:331-348`）；
8. 之后走 `generate_scenarios` + `analyze_results`（`run_pipeline.py:339 / 345`）产出当日场景与报告。

推理产物目录形态：`outputs/<前缀>_inference_<YYYYMMDD>/`（如 `outputs/baseline_inference_20261012/`）。
推理输出目录刻意与训练目录隔离（`run_pipeline.py:257`），不移除原训练证据。

**C. 事前策略分类器（train-strategy / infer-strategy）**
- 独立于主管线：`run_strategy_classifier` @ `program/run_pipeline.py:380`（`write_strategy_prediction_report` @ `:376`）；
- 默认目录 `outputs/strategy_prediction`（`run_pipeline.py:486`）；
- 依赖 `classifier_sha256` 指纹 + `--strategy-history-horizon`（1/2/4/8/none）控制可见报价天数（`run_pipeline.py:489`）。

---

## 2. `src/` —— 前端小应用 + 工具函数（ESM）

根 `package.json` 为 `"type": "module"`，`src/` 均为 ESM。

### 2.1 四个小应用

| 子目录 | 角色 | 入口文件 | 关键行号 |
|---|---|---|---|
| `src/kanban/` | Markdown 任务看板 | `cli.mjs` | `main` @ `cli.mjs:25`；addTask @ `:35-38`；moveTask @ `:41`；toggleTask @ `:45` |
| `src/queue/` | 迷你并发任务队列 | `demo.mjs` | 20 个 Job、5 个会失败、concurrency=3；`process` @ `queue.mjs:149`、防并发 @ `queue.mjs:150`、`_processOne` @ `:107` |
| `src/shop/` | 购物车 | `index.mjs` | 导出 `catalog`（80 商品，`index.mjs:3`），import `data.mjs` |
| `src/report/` | 报告数据源（仅数据文件） | `data.mjs` | 全国 30+ 城市 {name, kwh, price} 序列，起点 @ `data.mjs:1` |

支撑模块：
- `src/kanban/board.mjs`（看板操作：`addTask` @ `board.mjs:24`）、`parser.mjs`（解析 board.md）、`board.md`（看板内容数据）
- `src/queue/job.mjs`（Job 定义）、`queue.mjs`（TaskQueue 实现）
- `src/shop/cart.mjs`（购物车业务：`createCart` @ `cart.mjs:25`、`applyCoupon` @ `cart.mjs:113`）、`data.mjs`（商品数据）

### 2.2 工具函数（根 `src/` 平铺）

| 文件 | 导出函数 | 行号 |
|---|---|---|
| `src/calc.mjs` | `add/sub/mul/div` | 1 / 5 / 9 / 13 |
| `src/fib.mjs` | `fibonacci` | `fib.mjs:8` |
| `src/isPalindrome.mjs` | `isPalindrome` | `:1` |
| `src/stringStats.mjs` | `countWords` / `longestWord` | `:1` / `:6` |
| `src/long-demo.mjs` | 演示脚本（110 行） | — |

⚠️ 发现：`src/ma.mjs`、`src/mb.mjs`、`src/mc.mjs`、`src/md.mjs`、`src/uc-check.mjs` 均为 **0 字节空文件**（疑似未完成占位），需在巡检中核实是否为有意占位或残留。

### 2.3 单测（`test/` + 内嵌）
- `test/calc.test.mjs`、`test/stringStats.test.mjs`（root `node --test` 运行）
- 每个应用内嵌自测：`src/fib.test.mjs`、`src/isPalindrome.test.mjs`、`src/shop/cart.test.mjs`

---

## 3. `md-notes/` —— Markdown 笔记应用（原生 JS）

纯浏览器应用，无 npm 依赖，直接打开 `index.html`。

| 文件 | 职责 |
|---|---|
| `md-notes/index.html` | 页面骨架 |
| `md-notes/app.js` | 入口脚本：状态管理 + 事件绑定 + 渲染（零依赖，IIFE，`app.js:1`；含示例笔记 `SAMPLE_NOTE` @ `app.js:14`） |
| `md-notes/markdown.js` | Markdown 解析器 |
| `md-notes/storage.js` | localStorage 持久化 |
| `md-notes/styles.css` | 样式 |

---

## 4. `snake-game/` —— 贪吃蛇（纯 HTML 单文件）

- `snake-game/index.html`（14.4KB）：单文件游戏实现，暴露 `window.__snake__` 测试钩子（供 e2e 复用，`test-e2e/snake.e2e.test.cjs:1` 说明）。
- 运行方式：浏览器直接打开（file://）。

---

## 5. `pelican-bike/` —— 鹈鹕骑行页（纯静态）

- `pelican-bike/pelican.html`（11KB）：静态页面。
- `pelican-bike/pelican-render.png`（121KB）：渲染截图（e2e 产物）。

---

## 6. `test-e2e/` —— 端到端 / 复现测试

| 文件 | 定位 |
|---|---|
| `test-e2e/snake.e2e.test.cjs`（8.7KB） | 贪吃蛇单元 + 端到端（Playwright 全局无头 Chromium 加载真实 index.html；依赖 `window.__snake__` 钩子，`snake.e2e.test.cjs:1-5`） |
| `test-e2e/pelican.render.test.cjs`（3.2KB） | 鹈鹕页渲染断言（生成 `pelican-render.png`） |
| `test-e2e/_repro_snake.cjs`（1.7KB） | 问题复现脚本（snake 相关） |

> 注：Playwright 从全局 node_modules 定位（`snake.e2e.test.cjs:4`），非仓库 devDependency。

---

## 7. `input_data_20261111_root/` —— 模型输入数据包

结构与清单（README 见 `input_data_20261111/README.md:1`，manifest 见 `input_data_20261111/package_manifest.json:1`）：

| 域 | 文件 | 规模（manifest） | 必需性 |
|---|---|---|---|
| `01_boundary_data` | `boundary_data.csv` | 3.09MB | 训练必需，硬链接 |
| `02_bid_info` | `spot_unit_bid_info_202611041451.csv` | 95.2MB | 训练必需，硬链接 |
| `03_step_curve` | `spot_step_curve_data_202611041552.csv` | 195.2MB | 训练必需，硬链接 |
| `04_forecast` | `forecast_20261009.csv` / `forecast_20261010.csv` | 1.1KB / 1.236B | 推理模板（副本） |
| `05_quote_history` | `quote_history_recent_3days.csv` | 76KB｜1322 行/234 机组日/78 机组 | 可选（严格早于仿真日） |
| `06_model` | `README.md` | 574B | 说明 |

要点：
- 01–03 三个训练大表与任务根目录原始 CSV 是**同一 inode 硬链接**，不重复占盘（包总 280.0MB，仅新增 ≈83KB，`README.md:16-18`）；
- 每文件带 sha256，`package_manifest.json` 已列（如 boundary `39c1da6a…`）；
- 报价历史样例来自已校验真实记录（2026-10-05~07，面积守恒误差 1.1e-13，`README.md:52`）；
- 定位与 `backend_handoff/inputs/` 不同：后者是**单次推理输入**（仅日前预测），本包是**规范 A–F 全量落地**。

---

## 8. 数据流全局一图

```
[训练输入] input_data_20261111_root/01-03 (硬链接原始表)
      │ （也可来自 backend_handoff/inputs 日前预测做单日推理）
      ▼
backend_handoff/program/run_pipeline.py --stage all|infer
   ├─ prepare (preprocess.py:462)
   ├─ train   (modeling.py:2077)  ──► joblib 模型 bundle → output/<variant>/models + prepared/
   ├─ generate(generate.py:170)   ──► bid/boundary/scenario_manifest.csv
   └─ analyze (analyze.py:2295)   ──► 诊断报表 + metrics
      ▼
backend_handoff/outputs/<variant>[_inference_<date>]/
      │  （run_check.py 以 expected/ SHA256 冻结回验）
      ▼
验收通过 = 完整复现冻结场景
```

防守性设计亮点（数据质量角度，供后续巡检引用）：
1. **防未来数据泄漏**：训练用 `--as-of-date`（默认 2026-11-04，`run_pipeline.py:480`）；推理强制"仿真日 > 最后历史日"闸门（`run_pipeline.py:272-276`）。
2. **输入指纹固化**：`compute_data_signature` + `source_fingerprints` + 模型附带签名双向校验（`run_pipeline.py:266-281`）。
3. **训练/推理证据分离**：推理输出目录强制不与训练目录同址（`run_pipeline.py:257`），且复制完整 prepared 快照到当日输出（`run_pipeline.py:294-297`）。
4. **冻结验收**：`run_check.py` 字节级 SHA256 + 浮点容差回归 expected/。

---

## 附：遗留观察（供各领域审计员跟进）

| 观察 | 位置 | 建议负责人 |
|---|---|---|
| `src/` 下 5 个空文件（ma/mb/mc/md/uc-check.mjs，0 字节） | `src/` | js-auditor 确认是否占位 |
| Playwright 依赖全局 root，无明确 devDependency | `test-e2e/*.cjs:4` | lead/js-auditor 确认可复现性 |
| 训练 input 大表以硬链接挂接，路径替换有连带覆盖风险（README 已警示只读） | `input_data_20261111/README.md:22-25` | data-auditor |

*报告完*