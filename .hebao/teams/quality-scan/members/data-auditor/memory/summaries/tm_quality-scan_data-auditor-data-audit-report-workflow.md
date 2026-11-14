---
date: 2026-11-14T03:20:02.339Z
conversation: tm_quality-scan_data-auditor
---

# data-audit-report-workflow

## 会话回顾
data-auditor 对 input_data_20261111 六大域数据集做质量抽查，产出 data-audit-report.md 并回执 lead。发现 3 中 3 低共 6 项问题（README manifest 失配、boundary 缺数、bid_info 时间口径、BOM 混用等），评分 B+。期间多次重画图表修正数据/参数错误。

## 用户偏好
- 收到任务书后应先用 task_list 查任务板和认领任务；认领失败时（如任务不存在/非 ready）不必卡住，可继续按任务书执行并在交付后补认领（证据：assistant 在 task_claim 失败、task_list 为空后仍完成审计）
- 审计过程中发现的疑点应验证后再下结论，疑似口径问题（如 bid_info 文件名日期 vs run_date 范围）标注「待业务确认」，不武断定性（证据：报告中时间口径标为中·待确认）

## 可复用知识
- input_data_20261111_root/input_data_20261111 含六域：01_boundary_data（19列，16487行）、02_bid_info（18列，约33万行）、03_step_curve（7列，约181万行）、04_forecast（6列，两文件各24行）、05_quote_history（5列，1322行）、06_model（只读说明，未复制模型）
- 该数据包 manifest（package_manifest.json）与 README 为 2026-11-11 生成，三张训练大表为硬链接；manifest 记录 n_files=8 不含自身，实际 find 到 9 个文件；README.md bytes 记录 5720 与实际 5771 不符（2026-11 时点）
- 04/05 数据文件带 UTF-8 BOM，02/03 大文件无 BOM——同包编码/BOM 策略不统一

## 失败教训
（无）
