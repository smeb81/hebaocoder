v1
# 长期记忆摘要（常驻注入，≤9KB，首行 v1 为版本哨兵——不符则全量重建）

## 用户偏好
（暂无）

## 可复用知识
- **hebaoCoder 工作区数据包结构**（2026-11-14 审计确认）：D:\code\hebaoCoder\input_data_20261111_root 为数据根目录，六大域布局：01_boundary_data / 02_bid_info / 03_step_curve / 04_forecast / 05_quote_history / 06_model。包级有 README.md + package_manifest.json（含逐文件 sha256 清单）。06_model 无模型实体，模型在工作区外 outputs/baseline/（当前不可见）。
- **Windows + Git Bash 环境**：终端默认 GBK 显示，UTF-8 中文 CSV（如 02_bid_info）直接 head/cat 会乱码但文件无损；Python 读取应使用 utf-8-sig。04_forecast、05_quote_history 带 UTF-8 BOM，朴素 csv 读取会得到 '\ufeffdate' 列名。
- 审计类任务产出统一写入 D:\code\hebaoCoder\audit_out\。

## 路由索引
- summaries/ — 每会话蒸馏 recap（按时间戳命名）
- notes/ — 用户显式「记住/忘掉」的小笔记
- MEMORY.md — 分块手册（按主题检索的详细条目）
