# 长期记忆手册（grep 导向路由层）

检索路径：先 grep 本文件的块标题与关键词 → 命中后按指针打开对应 summaries/ 或 notes/ 文件。
写入纪律：偏好信号必须带用户原话证据（「用户说过：…」），assistant 自述不算事实；
易漂移信息标注记录日期；模型不直接改本文件——经 notes/ 小笔记由整合管线消化。

## 用户偏好
（暂无条目）

## 可复用知识

### hebaoCoder 工作区 / data-auditor（2026-11-14）
- 工作区 D:\code\hebaoCoder：input_data_20261111_root/input_data_20261111 为模型输入数据包。
- 六大域布局：01_boundary_data / 02_bid_info / 03_step_curve / 04_forecast / 05_quote_history / 06_model。
- 包级文件：README.md + package_manifest.json（含逐文件 sha256 清单），用于数据完整性核验。
- 06_model 无模型实体，模型目录在工作区外 outputs/baseline/，当前不可见。
- 审计产出统一写入 D:\code\hebaoCoder\audit_out\（如 data_audit.md v2，抽样+元数据审计通过：8 文件齐全，sha256 7/8 一致，唯一偏差为根 README.md 清单条目过期）。

### Windows + Git Bash 字符编码（2026-11-14）
- 终端默认 GBK 显示，UTF-8 中文 CSV（如 02_bid_info）直接 head/cat 显示乱码但文件无损。
- 审计/读取应使用 Python 以 utf-8-sig 打开。
- 04_forecast、05_quote_history 文件带 UTF-8 BOM，朴素 csv 读取会得到 '\ufeffdate' 列名。
- 已知数据健康度：01 域按列稀疏（正常业务特征），02/03 域健康。

## 失败教训
（暂无条目——格式：情境 → 失败做法 → 正确做法）
