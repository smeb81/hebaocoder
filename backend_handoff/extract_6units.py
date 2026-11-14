# -*- coding: utf-8 -*-
"""从 infer_20261010_real 的 bid_scenarios.csv 筛选 6 台代表机组，
提取 E50_medium / 2026-10-10 场景的分段报价阶梯数据（用于 render 多子图）。

数据来源：backend_handoff/runs/infer_20261010_real/scenarios/bid_scenarios.csv（真实推理产物）
读取注意：文件首行带 BOM（\\xef\\xbb\\bf），须用 encoding='utf-8-sig'。
阶梯绘图约定：step:"end"（抬价竖线落在区段右端 = 下一段报价生效点）。

用法（hebao_handoff 环境）：
  cd backend_handoff
  PYTHONIOENCODING=utf-8 "D:\\app\\conda\\envs\\hebao_handoff\\python.exe" -X utf8 extract_6units.py
"""
import json
import pandas as pd

CSV = "runs/infer_20261010_real/scenarios/bid_scenarios.csv"
SCENARIO = "E50_medium"
DATE = "2026-10-10"
PICKS = ["葛店电厂#2", "长宁#2机组", "葛店电厂#1",
         "荆州热电#1", "蒲圻#1", "荆门三期#6机组"]

df = pd.read_csv(CSV, encoding="utf-8-sig")
sub = df[(df["scenario_id"] == SCENARIO) & (df["reference_date"] == DATE)]

out = {}
for name in PICKS:
    m = sub[sub["unit_name"] == name].sort_values("step_index")
    # 阶梯折线点：x 从 0 起，每段末位出力；每条价格通道首尾各一个点
    xs = [0.0] + m["step_end_mw"].tolist()
    ys = []
    for _, r in m.iterrows():
        ys.extend([round(float(r["step_price"]), 1),
                   round(float(r["step_price"]), 1)])
    out[name] = {"x": [round(v, 1) for v in xs], "y": ys}

print(json.dumps(out, ensure_ascii=False, indent=2))