# 场景生成后端交付包（reference_date = 2026-10-09）

输入一天的日前边界（24 行 CSV），输出 **5 套边界 × 3 档报价 = 15 套场景**（78 台火电机组、10,089 个报价段）。
包内自带训练好的模型，**开箱即可复现冻结结果**，`run_check.py` 会验证这一点。

模型来源：原项目 `outputs/baseline`（schema5，ExtraTrees + 兼容近期位置先验）。程序文件与模型文件全部原样复制，未做任何修改。

---

## 1. 包内容

```
backend_handoff/
├── README.md                 本文件
├── requirements.txt          固定版本依赖
├── run_check.py              验收：重新生成并比对冻结结果
├── package_manifest.json     逐文件 sha256
├── program/                  9 个模块（原项目 program/ 原样复制）
│   ├── run_pipeline.py       统一入口（本包只用 --stage infer）
│   ├── preprocess.py         原始 CSV → 64 格曲线、配对数据、历史（推理时不经此文件）
│   ├── modeling.py           5 棵边界森林 + 12 棵报价树、类内位置、先验融合
│   ├── generate.py           15 场景组装、动态规划分段、跨表核验
│   ├── analyze.py            生成报告的复核与图表
│   ├── adaptive_prior.py     V2 风险融合权重（仅 V2 模型需要）
│   ├── refine_adaptive_prior.py      V2 训练/校准（仅重训 V2 需要）
│   ├── analyze_adaptive_revision.py  V2 报告（仅 V2 模型需要）
│   └── adaptive_calibration_data.py  V2 校准数据重建
├── model/                    作为 --model-dir 使用
│   ├── effective_config.json
│   ├── models/model_bundle.joblib    101 MB，含全部森林与历史报价曲线
│   ├── models/metrics.json
│   └── prepared/             预处理缓存（与模型签名绑定，见第 8 节）
├── inputs/forecast_20261009.csv      24 行输入样例（可直接跑）
└── expected/                 冻结结果，用于比对
    ├── bid_scenarios.csv
    ├── boundary_scenarios.csv
    ├── scenario_manifest.csv
    └── SHA256SUMS.txt
```

`program/` 只含必需模块。原项目另有 47 个脚本（对照实验、出清、论文绘图、审计），与本包无关，未包含。

---

## 2. 环境

Python ≥ 3.11。

```powershell
pip install -r requirements.txt
```

原项目把 `scikit-learn` / `joblib` / `threadpoolctl` 隔离在任务目录的 `_deps/` 下，程序启动时会无条件执行 `sys.path.insert(0, TASK_DIR/'_deps')`（目录不存在也无害）。因此有两条等价路径：

- **装进环境**（推荐）：`pip install -r requirements.txt`；
- **复刻原布局**：`pip install --target _deps -r requirements.txt`，`_deps` 放在 `backend_handoff/` 下。

不需要 torch、catboost、plotly——它们只服务已冻结的 Transformer / CatBoost 对比实验，本包不含对应的报价后端。

---

## 3. 跑一次

在 `backend_handoff/` 目录下：

```powershell
$env:OPENBLAS_NUM_THREADS='1'; $env:MKL_NUM_THREADS='1'
$env:OMP_NUM_THREADS='1'; $env:NUMEXPR_NUM_THREADS='1'

python -X utf8 program/run_pipeline.py --stage infer `
  --forecast-file inputs/forecast_20261009.csv `
  --model-dir  model `
  --output-dir runs/my_run `
  --jobs 1
```

| 参数 | 说明 |
|---|---|
| `--forecast-file` | 24 行日前 CSV，必需 |
| `--model-dir` | 指向 `model/`，必需 |
| `--output-dir` | 任意空目录；不能与 `model/` 相同 |
| `--jobs` | 森林并行数。单核即 1；**内存受限时保持 1** |
| `--quote-history-file` | 可选，注入更新的真实历史报价 |

四个线程变量建议显式设为 1，否则 BLAS 会按核数申请线程，内存占用翻倍。

一次推理主要开销是加载 101 MB 模型和 15 次三类报价前向（每套边界 3 × 78 台机组），单核数分钟内完成；建议给到 ≥ 4 GB 可用内存。

---

## 4. 产出

```
runs/my_run/
├── scenarios/
│   ├── bid_scenarios.csv          15 × 78 机组 × 5~10 段，核心输出
│   ├── boundary_scenarios.csv     5 × 24 小时边界曲线
│   ├── unit_quote_summary.csv     逐机组逐场景明细
│   ├── scenario_manifest.csv      15 行场景索引 + 系统级汇总
│   ├── quote_classification_reference.csv
│   ├── quote_history_state.csv    每机组历史可用性
│   ├── scenario_arrays.npz        64 格原始数组
│   └── validation.json            落盘前的跨表核验
├── report.md / report.html        自动报告
├── prepared/                      本次推理使用的历史快照（可追溯）
├── models/metrics.json            训练指标
├── effective_config.json          本次运行的完整配置
└── inference_sources.json         输入文件的 sha256
```

字段含义、JSON 结构、单位与时间口径见前端交付包的 `README.md`（`frontend_handoff_20261009`）；两个包的 `scenarios/` 是同一套数据。

---

## 5. 验收

```powershell
python -X utf8 run_check.py          # 重新生成并比对
python -X utf8 run_check.py --reuse  # 复用上次结果只比对
```

本机实测结果：

```
PASS  bid_scenarios.csv        [数值一致（最大偏差 1.023e-12，列 step_price）；末位格式差异]
PASS  boundary_scenarios.csv   [数值一致（最大偏差 1.000e-11，列 scenario_space_mw）；末位格式差异]
PASS  scenario_manifest.csv    [数值一致（最大偏差 1.480e-12，列 segmentation_mean_rmse_price）；多出诊断列 ['quote_model_family']]

验收通过：本包可在当前环境完整复现冻结场景
```

两处已知且**预期**的差异，都不是数据漂移：

1. **末位浮点差异 ~1e-12**。`run_pipeline` 的推理路径会把历史报价重新落盘成 CSV 再读回（源码注释：CSV 的浮点解析可能改变末位），因此推理结果与训练阶段内存中的结果有 1e-12 量级差异。这是原流程的固有行为。
2. **`scenario_manifest.csv` 多一列 `quote_model_family`**。infer 阶段比 all 阶段多写这一个诊断列，其余 26 列一致。若下游要严格对齐表结构，忽略该列即可。

---

## 6. 作为库调用（不走命令行）

```python
import sys
from pathlib import Path
import joblib, numpy as np

HERE = Path("backend_handoff").resolve()
sys.path.insert(0, str(HERE / "program"))

from modeling import predict_boundary_ensemble, predict_quote_levels
from run_pipeline import read_forecast

bundle = joblib.load(HERE / "model/models/model_bundle.joblib")
date, da, source = read_forecast(HERE / "inputs/forecast_20261009.csv", None)

# ① 五套边界：raw 为施加非负约束前，final 为最终 (5,24,4)
raw, final, details = predict_boundary_ensemble(bundle, da, date)

# ② 每套边界下生成三档报价：3×78×64 曲线
representatives = np.asarray(bundle["interval_representative_errors"], float)
for index in range(5):
    prediction = predict_quote_levels(
        bundle, final[index], date, float(representatives[index])
    )
    curves = prediction["curves"]     # (3, 78, 64)，行序 = low/medium/high
    qmin   = prediction["qmin"]       # (3, 78)
    qmax   = prediction["qmax"]       # (3, 78)
```

要点：

- 第 ① 步的 `final[index]` 就是第 ② 步的边界输入，**不要传原始日前曲线**。
- 第 ② 步的 `error` 是历史代表误差（`bundle["interval_representative_errors"]`），不是分位标签 `0.05`。
- 该片段已在本包实测通过：`(5,24,4)` 边界、五组加权中心与日前偏差 ≤ 4e-12 MW、曲线 `(3,78,64)`。

---

## 7. 做成 HTTP 接口

建议异步任务模式（推理是分钟级）：

| 端点 | 方法 | 请求 | 响应 |
|---|---|---|---|
| `/api/scenarios` | POST | `{ "date": "2026-10-10", "hours": [{ "hour":1, "load_mw":…, "hydro_mw":…, "renewable_mw":…, "net_import_mw":… }, …24 条], "quote_history": null }` | `{ "task_id": "…", "status": "queued" }` |
| `/api/scenarios/{task_id}` | GET | — | `queued` / `running` / `done` / `failed`，`done` 时带与前端包同结构的 JSON |

入参校验（对应程序内部约束，提前挡住比事后报错好）：

- `hours` 必须 24 条，`hour` 1–24 不重复；
- 四分量均为有限数值，`load/hydro/renewable ≥ 0`；
- `net_import` 可正可负（正=受入）；
- `date` 严格晚于模型最后历史日（本模型为 **2026-10-08**，见第 8 节第 1 条）。

---

## 8. 已知约束（部署时最容易踩的）

1. **仿真日必须严格晚于 2026-10-08**。`run_pipeline` 会检查 `date > max(最后训练日, 最后报价日)` 并直接报错——想回放历史日期，需要用对应截止日重新训练的模型，不能复用本包。
2. **输入必须 24 行、四分量完整**，`hour` 为 1–24；不做缺行补齐。
3. **`model/` 内部签名绑定**：`model_bundle.joblib` 里存了预处理数据的签名，与 `model/prepared/` 逐字节对应。只替换其中一个会报"模型与所附历史预处理数据不匹配"。换仿真日**不需要**换它们。
4. **不要手工编辑 `model/prepared/*.csv`**：读入时会校验曲线均值、申报量、日期唯一性与排序，改一个值就会失败。
5. **不要频繁重启进程**：每次启动都要加载 101 MB 模型，建议常驻服务。
6. **新真实报价用 `--quote-history-file` 注入**，格式 `date,unit_id,step_start_mw,step_end_mw,step_price`，日期须早于仿真日。**不能把模型生成的场景当作历史喂回去。**
7. **本包不能重训**：不含三张原始 CSV（274 MB）和 `_deps/`，只能推理。需要重训或改结构请回原项目。
8. **`--quote-model transformer|catboost` 不可用**：这两个后端依赖的库不在本包内。

---

## 9. 换成 V2（自适应融合）模型

代码不用改。把 `model/` 换成原项目 `outputs/adaptive_revision/` 的同名内容即可：

```
model/effective_config.json
model/models/model_bundle.joblib     105 MB
model/models/metrics.json
model/prepared/*
```

`adaptive_prior.py` 与 `analyze_adaptive_revision.py` 已在包内，`run_pipeline` 检测到 `quote_prior_family == "adaptive_recent"` 会自动调用对应路径。注意 V2 的 `prepared/` 与 baseline 的**不同**（同样 13.9 MB 但内容不同），必须成对替换。

V2 与 baseline 的差别只在均价位置的融合权重（风险自适应 vs 固定 n/(n+16)），形状与申报量机制相同。指标差异见原项目 `outputs/adaptive_revision/report.md`。

---

## 10. 与原完整项目的差异

| | 本包 | 原项目 |
|---|---|---|
| 推理（`--stage infer`） | ✅ | ✅ |
| 生成 15 场景 | ✅ | ✅ |
| V2 模型推理 | ✅ | ✅ |
| 重训（`--stage prepare/train`） | ❌ 缺原始 CSV 与 `_deps` | ✅ |
| `--stage generate`（从训练态重生成） | ❌ 缺训练态配置 | ✅ |
| Transformer / CatBoost 对照 | ❌ | ✅ |
| 湖北网架出清 | ❌ | ✅ |
| 论文图与审计脚本 | ❌ | ✅ |

本包体积 119 MiB，其中 101 MiB 是模型，13 MiB 是预处理缓存，代码仅 0.6 MiB。
