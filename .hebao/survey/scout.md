# 工作区源码目录盘点（scout / 团队 code-survey）

盘点时间：任务 task_mwf1k40v_1
范围：D:\code\hebaoCoder 下所有含源码目录 + 根级散文件。只做盘点，不做深度代码评审。

## 目录清单

| 目录名 | 语言 | 框架/构建 | 入口文件 | 是否有测试 | 备注 |
|---|---|---|---|---|---|
| pelican-bike | HTML/CSS/SVG | 无（纯静态页面） | pelican.html | 无（页面内测试钩子）+ 关联 test-e2e/pelican.render.test.cjs | 单文件页面，含渲染 PNG 产物 pelican-render.png；由包 e2e 测试覆盖渲染无 JS/SVG 错误 |
| snake-game | HTML/CSS/JS | 无（纯静态页面） | index.html | 无自带测试；但暴露 window.__snake__ 钩子供 test-e2e（snake.e2e.test.cjs、_repro_snake.cjs） | 单文件游戏页面，e2e 通过 Playwright 加载真实 index.html 验证分支逻辑 |
| md-notes | JS (浏览器端) + HTML/CSS | 无（无 bundler，纯原生） | index.html（引 app.js/markdown.js/storage.js styles.css） | 无 | 前端笔记应用：app.js 主逻辑、markdown.js 渲染、storage.js 存储，3 个模块 + 样式 |
| backend_handoff | Python | 无特定框架（标准库 + numpy/sklearn/joblib，见 requirements.txt） | program/run_pipeline.py（主流水线）；run_check.py 为独立验收脚本；extract_6units.py 为数据抽取工具 | 有（run_check.py 可视为自校验回归：与 expected/ 冻结结果比对，退出码判定） | 现货竞价场景生成交付包；含 program/（8 个 py 模块）+ inputs/model/expected/outputs/runs 数据目录；package_manifest.json |
| src | JavaScript (ESM, .mjs) + TypeScript 配置 | Node ESM（package.json type=module）；TS 仅类型检查（tsconfig include:["src"], noEmit） | calc.mjs（核心算法模块）；根级 ma/mb/mc/md.mjs 为占位模块（重导出 version 常量） | 有（同目录 *.test.mjs：fib、isPalindrome、shop/cart；根级 test/ 下 calc.test.mjs、stringStats.test.mjs） | 模块集，含子目录：kanban/、queue/、report/、shop/（cart.test.mjs 内嵌测试）；long-demo.mjs、uc-check.mjs 为工具/演示 |
| test | JavaScript (ESM, .mjs) | Node 内置 test runner（node --test） | calc.test.mjs、stringStats.test.mjs（作为被测入口） | 是（即测试目录本身） | 对应 src 模块的单元测试 |
| test-e2e | Node.js (CommonJS, .cjs) | Playwright（引用全局安装的 playwright 包） | pelican.render.test.cjs、snake.e2e.test.cjs、_repro_snake.cjs | 是（端到端测试集合） | 通过全局 Playwright 无头 Chromium 加载真实页面验证；snake 部分经 npm script `test:snake` 触发 |

## 根级散文件

| 文件 | 语言/形态 | 说明 |
|---|---|---|
| package.json | JSON | Node package，name=calc-tool、type=module；scripts：test=`node --test`、test:snake；devDependencies 仅 typescript |
| tsconfig.json | JSON (TS) | include=["src"]，noEmit 纯类型检查，target ES2022/ESNext |
| gen-calc-intro.cjs | Node (CommonJS) | 使用外部依赖 pptxgenjs 生成 PPTX 文档（calc-intro.pptx 源脚本），import calc-intro.pdf/pptx 产物 |
| input_data_20261111(1).zip | 压缩包 | 数据包归档 |
| input_data_20261111_root | 数据目录 | 内含 input_data_20261111/ 子目录（数据源） |
| _bid_step_option.json / _opt2.json | JSON | 根级脚手架/调试用数据文件 |
| calc-intro.pdf / calc-intro.pptx | 文档产物 | gen-calc-intro.cjs 生成结果 |
| *.md (README.md 等)、.hebao/ | — | 项目文档与团队/技能元数据 |

## 备注与说明
- src 与 test/、src 内 *.test.mjs 均运行在 Node 内置 test runner（`node --test`）下；test-e2e 走 npm script `test:snake`。
- backend_handoff 的 run_check.py 自带"重新生成 vs 冻结 expected 结果"的自校验语义，可视作该包的回归测试入口（成功退出码 0）。
- 各目录入口文件以主执行/加载文件为准；纯数据或产物子目录（backend_handoff 的 inputs/model/expected/outputs/runs）不带独立入口与测试。