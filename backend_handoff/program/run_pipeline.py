"""统一计算入口：预处理 → 时间验证与训练 → 15场景生成 → 独立核验与分析。

使用示例（在项目根目录）：
  conda run -n huazhong_topo python "scenario generation bidding simulation/program/run_pipeline.py"
  同一命令追加 --stage generate 可用已验证签名的模型重新生成结果。
  追加 --stage analyze 只分析已保存结果；也可直接运行 analyze.py。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time

TASK_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TASK_DIR / "_deps"))
os.environ.setdefault("OMP_NUM_THREADS", "4")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "2")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

import joblib
import numpy as np
import pandas as pd
from threadpoolctl import threadpool_limits

from preprocess import prepare_data, _curve_to_grid
from modeling import train_models, compute_data_signature, POSITION_PRIOR_POLICIES
from generate import generate_scenarios
from analyze import analyze_results


def read_prepared(output_dir: Path) -> dict:
    """只读取本程序创建的非对象NPZ和UTF-8 CSV，不使用不明来源pickle。"""
    folder = output_dir / "prepared"
    if not (folder / "quote_history.csv").is_file():
        raise ValueError("旧预处理缓存缺少完整 quote_history；请重新运行 --stage prepare 或 --stage all")
    with np.load(folder / "prepared_arrays.npz", allow_pickle=False) as arrays:
        data = {key: arrays[key] for key in arrays.files}
    if not {"quote_history_curves", "quote_history_bid_ids"}.issubset(data):
        raise ValueError("旧预处理缓存缺少完整报价历史数组；请重新运行 --stage prepare 或 --stage all")
    data["reference_date"] = str(data["reference_date"].item())
    for key, filename in (("bids", "bid_summary.csv"), ("units", "unit_registry.csv"),
                          ("quote_history", "quote_history.csv")):
        data[key] = pd.read_csv(folder / filename, encoding="utf-8-sig", dtype={"unit_id": str, "bid_id": str, "date": str})
    if not np.array_equal(data["bid_ids"], data["bids"].bid_id.to_numpy(str)):
        raise ValueError("报价CSV和数组顺序不一致；请重新执行prepare阶段")
    data["audit"] = json.loads((folder / "audit.json").read_text(encoding="utf-8"))
    if data["audit"].get("schema_version") != 4:
        raise ValueError("预处理版本不是 schema 4；请重新运行 --stage prepare 或 --stage all")
    history, curves = data["quote_history"], data["quote_history_curves"]
    if not np.array_equal(data["quote_history_bid_ids"], history.bid_id.to_numpy(str)):
        raise ValueError("完整报价历史 CSV 与数组顺序不一致；请重新预处理")
    if (curves.shape != (len(history), data["bid_curves"].shape[1])
            or not np.isfinite(curves).all() or history.duplicated(["date", "unit_id"]).any()
            or history.bid_id.duplicated().any() or not history.unit_id.isin(data["units"].unit_id).all()
            or not history.date.lt(data["reference_date"]).all()):
        raise ValueError("完整报价历史的形状、机组、日期或唯一性校验失败；请重新预处理")
    if (not np.isfinite(history[["qmin", "qmax", "score"]].to_numpy(float)).all()
            or not history.qmax.gt(history.qmin).all() or not history.qmin.ge(0).all()
            or not np.allclose(curves.mean(1), history.score, rtol=0, atol=1e-7)):
        raise ValueError("完整报价历史容量或积分均价与数组不一致；请重新预处理")
    return data


def source_fingerprints() -> dict:
    fingerprints = {}
    for path in sorted(TASK_DIR.glob("*.csv")):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(4 * 1024 * 1024):
                digest.update(chunk)
        fingerprints[path.name] = {"bytes": path.stat().st_size, "sha256": digest.hexdigest()}
    return fingerprints


def read_forecast(path: Path, reference_date: str | None = None) -> tuple[str, np.ndarray, dict]:
    """日常使用只接收日前24点，不需要也不读取仿真日的实时数据。"""
    path = Path(path).resolve()
    frame = pd.read_csv(path, encoding="utf-8-sig")
    columns = ["da_load", "da_hydro", "da_renewable", "da_net_import"]
    if not {"hour", *columns}.issubset(frame.columns):
        raise ValueError("预测CSV须有hour、da_load、da_hydro、da_renewable、da_net_import列；date可由参数提供")
    if any(name.startswith(("rt_", "real_time_")) for name in frame.columns):
        raise ValueError("推理输入请仅提供日前预测列；不接受混入实时观测的表格")
    if "date" in frame:
        dates = pd.to_datetime(frame.date, errors="raise").dt.strftime("%Y-%m-%d").unique()
        if len(dates) != 1:
            raise ValueError("一次推理的预测CSV只能包含一个运行日")
        date = str(dates[0])
        if reference_date is not None and date != str(pd.Timestamp(reference_date).date()):
            raise ValueError("预测CSV日期与--reference-date不一致")
    elif reference_date is not None:
        date = str(pd.Timestamp(reference_date).date())
    else:
        raise ValueError("预测CSV缺少date，请同时提供--reference-date")
    frame["hour"] = pd.to_numeric(frame.hour, errors="raise")
    if len(frame) != 24 or set(frame.hour) != set(range(1, 25)):
        raise ValueError("预测CSV须恰有hour=1至24各一行，不能缺时段或重复")
    da = frame.sort_values("hour")[columns].apply(pd.to_numeric, errors="raise").to_numpy(float)
    if not np.isfinite(da).all() or np.any(da[:, 0] <= 0) or np.any(da[:, 1:3] < 0):
        raise ValueError("日前负荷须为正、水电/新能源非负，所有预测必须为有限数值")
    if float((da[:, 0] - da[:, 1:].sum(1)).mean()) <= 1e-6:
        raise ValueError("日前竞价空间日均非正，不能使用当前相对误差场景模型")
    source = {"path": str(path), "bytes": path.stat().st_size,
              "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
              "input_scope": "day-ahead forecast only; no simulation-day observed realtime inputs"}
    return date, da, source


def read_quote_history(path: Path, units: pd.DataFrame, reference_date: str,
                       grid_size: int = 64,
                       price_bounds: tuple[float, float] = (0., 1000.)) -> tuple[pd.DataFrame, np.ndarray, dict]:
    """读取调用者明确提供的真实历史报价，拒绝当日/未来和生成场景格式。

    固定列为 date,unit_id,step_start_mw,step_end_mw,step_price，可选 step_index。
    每个机组日只允许一套连续非递减曲线；价格范围沿用训练模型原数据处理范围，
    默认 0–1000 元/MWh，不代表市场法规。超出范围须重新训练对应模型。
    文件内容是否真实须由提供者保证，程序不会自动从已生成场景加载历史。
    """
    path = Path(path).resolve()
    lower, upper = map(float, price_bounds)
    if not np.isfinite([lower, upper]).all() or lower >= upper:
        raise ValueError("模型历史报价价格范围无效")
    frame = pd.read_csv(path, encoding="utf-8-sig", dtype={"date": str, "unit_id": str})
    required = {"date", "unit_id", "step_start_mw", "step_end_mw", "step_price"}
    if not required.issubset(frame.columns) or set(frame.columns) - required - {"step_index"}:
        raise ValueError("真实历史报价 CSV 仅接受 date、unit_id、step_start_mw、step_end_mw、step_price（可选 step_index）；不接受生成场景文件")
    if frame.empty or frame[["date", "unit_id"]].isna().any().any():
        raise ValueError("真实历史报价不能为空，日期和机组 ID 不能缺失")
    if not frame.date.str.fullmatch(r"\d{4}-\d{2}-\d{2}").all():
        raise ValueError("真实历史报价 date 必须采用 YYYY-MM-DD")
    dates = pd.to_datetime(frame.date, errors="raise")
    if not dates.lt(pd.Timestamp(reference_date)).all():
        raise ValueError("真实历史报价日期必须严格早于仿真日，不接受当日或未来报价")
    registry = units.set_index("unit_id")
    if not frame.unit_id.isin(registry.index).all():
        raise ValueError("真实历史报价包含模型未注册机组，不能在推理阶段新增机组")
    numeric = ["step_start_mw", "step_end_mw", "step_price"]
    if "step_index" in frame:
        numeric.append("step_index")
    frame[numeric] = frame[numeric].apply(pd.to_numeric, errors="raise")
    if not np.isfinite(frame[numeric].to_numpy(float)).all():
        raise ValueError("真实历史报价含非有限数值")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    rows, curves = [], []
    for (date, unit), group in frame.groupby(["date", "unit_id"], sort=True):
        group = group.sort_values("step_start_mw")
        starts, ends, prices = group[["step_start_mw", "step_end_mw", "step_price"]].to_numpy(float).T
        if (starts[0] < 0 or np.any(ends <= starts)
                or ends[-1] > float(registry.loc[unit, "qmax"]) + 1e-6
                or not np.allclose(starts[1:], ends[:-1], rtol=0, atol=1e-6)
                or group.duplicated(["step_start_mw", "step_end_mw"]).any()):
            raise ValueError(f"{date}/{unit} 报价段重复、不连续或超出注册容量")
        if np.any(np.diff(prices) < -1e-8) or np.any(prices < lower) or np.any(prices > upper):
            raise ValueError(f"{date}/{unit} 报价须非递减且位于模型原数据处理范围 {lower:g}–{upper:g} 元/MWh")
        if "step_index" in group and not np.array_equal(group.step_index.to_numpy(), np.arange(1, len(group) + 1)):
            raise ValueError(f"{date}/{unit} step_index 须按容量顺序连续编号，且不可重复")
        grid, score = _curve_to_grid(starts, ends, prices, grid_size)
        bid_id = "external_" + hashlib.sha256(f"{digest}:{date}:{unit}".encode("utf-8")).hexdigest()[:32]
        rows.append({"date": date, "unit_id": unit, "unit_name": registry.loc[unit, "unit_name"],
                     "members_name": registry.loc[unit, "members_name"] if "members_name" in registry else "",
                     "bid_id": bid_id, "qmin": float(starts[0]), "qmax": float(ends[-1]),
                     "segment_count": len(group), "score": score})
        curves.append(grid)
    source = {"path": str(path), "bytes": path.stat().st_size, "sha256": digest,
              "input_scope": "explicit caller-supplied real historical quotes; not generated scenarios",
              "model_price_bounds": [lower, upper],
              "rows": len(rows), "date_min": str(frame.date.min()), "date_max": str(frame.date.max())}
    return pd.DataFrame(rows), np.asarray(curves), source


def merge_quote_history(data: dict, history: pd.DataFrame, curves: np.ndarray) -> dict:
    """只增补推理历史，同机组同日期以显式新输入替换；不改训练标签或模型。"""
    old = data["quote_history"]
    keys = pd.MultiIndex.from_frame(history[["date", "unit_id"]])
    replaced = pd.MultiIndex.from_frame(old[["date", "unit_id"]]).isin(keys)
    combined = pd.concat([old.loc[~replaced], history], ignore_index=True)
    values = np.vstack([data["quote_history_curves"][~replaced], curves])
    order = combined.sort_values(["date", "unit_id"]).index.to_numpy()
    data["quote_history"] = combined.loc[order].reset_index(drop=True)
    data["quote_history_curves"] = values[order]
    data["quote_history_bid_ids"] = data["quote_history"].bid_id.to_numpy(str)
    return {"previous_rows": len(old), "added_rows": int(len(history) - replaced.sum()),
            "replaced_unit_dates": int(replaced.sum()), "merged_rows": len(combined),
            "policy": "explicit input replaces matching historical unit-date only; fitted model remains unchanged"}


def _write_quote_diagnostics(bundle: dict, model_dir: Path) -> None:
    """导出逐机组及历史可用间隔回测，数值直接来自模型独立测试记录。"""
    quotes = bundle["metrics"].get("quotes", {})
    if "catboost_training" in quotes:
        (model_dir / "quote_catboost_training.json").write_text(
            json.dumps(quotes["catboost_training"], ensure_ascii=False, indent=2), encoding="utf-8")
    if "quote_catboost_test_predictions" in bundle:
        pd.DataFrame(bundle["quote_catboost_test_predictions"]).to_csv(
            model_dir / "quote_catboost_test_predictions.csv", index=False,
            encoding="utf-8-sig", float_format="%.17g")
    adaptive = quotes.get("adaptive_prior", {})
    if adaptive:
        pd.DataFrame(adaptive.get("methods_comparison", [])).to_csv(
            model_dir / "quote_adaptive_comparison.csv", index=False, encoding="utf-8-sig", float_format="%.17g")
        for key, filename in (("quote_adaptive_oof", "quote_adaptive_forward_errors.csv"),
                              ("quote_adaptive_test_predictions", "quote_adaptive_test_predictions.csv")):
            if key in bundle:
                pd.DataFrame(bundle[key]).to_csv(model_dir / filename, index=False,
                                                encoding="utf-8-sig", float_format="%.17g")
    for key, name in (("history_horizon_metrics", "quote_history_horizon_metrics.csv"),
                      ("per_unit_test", "quote_unit_test_metrics.csv"),
                      ("strategy_support", "quote_strategy_support.csv")):
        rows = quotes.get(key)
        if rows is not None:
            pd.DataFrame(rows).to_csv(model_dir / name, index=False, encoding="utf-8-sig", float_format="%.15g")
    if "quote_strategy_labels" in bundle:
        bundle["quote_strategy_labels"].to_csv(model_dir / "quote_strategy_labels.csv", index=False,
                                                encoding="utf-8-sig", float_format="%.15g")
    if "quote_strategy_position_targets" in bundle:
        bundle["quote_strategy_position_targets"].to_csv(
            model_dir / "quote_strategy_position_targets.csv", index=False,
            encoding="utf-8-sig", float_format="%.15g")
    position_stages = quotes.get("strategy_position_stages")
    if position_stages is not None:
        (model_dir / "quote_strategy_position_stages.json").write_text(
            json.dumps(position_stages, ensure_ascii=False, indent=2), encoding="utf-8")
    training_history = quotes.get("transformer_training", {}).get("validation_epoch_history")
    if training_history:
        pd.DataFrame(training_history).to_csv(
            model_dir / "quote_transformer_training_history.csv", index=False,
            encoding="utf-8-sig", float_format="%.15g")
    folds = quotes.get("strategy_reference_audit", {}).get("fold_rows")
    if folds is not None:
        pd.DataFrame(folds).to_csv(model_dir / "quote_reference_folds.csv", index=False,
                                   encoding="utf-8-sig", float_format="%.15g")


def infer_scenarios(arguments) -> None:
    """复用已训练模型，为新日前预测生成场景；训练与推理证据分开保存。"""
    if arguments.forecast_file is None:
        raise ValueError("--stage infer需要--forecast-file，格式见prepared/reference_day_ahead.csv")
    date, da, forecast_source = read_forecast(arguments.forecast_file, arguments.reference_date)
    model_dir = arguments.model_dir.resolve()
    bundle = joblib.load(model_dir / "models" / "model_bundle.joblib")
    prefix = ("catboost_inference_" if bundle.get("quote_model_family") == "catboost"
              else "adaptive_revision_inference_" if bundle.get("quote_prior_family") == "adaptive_recent"
              else "adaptive_prior_inference_" if bundle.get("quote_prior_family") == "adaptive"
              else "transformer_inference_" if bundle.get("quote_model_family") == "transformer"
              else "baseline_inference_")
    output_dir = (arguments.output_dir or TASK_DIR / "outputs" / f"{prefix}{date.replace('-', '')}").resolve()
    if output_dir == model_dir or (output_dir / "models" / "model_bundle.joblib").exists():
        raise ValueError("新日推理输出目录须与训练结果目录不同，以保留原训练证据")
    data = read_prepared(model_dir)
    if (int(bundle.get("schema_version", 0)) != 5
            or bundle.get("boundary_output_mode") != "day_ahead_centered"
            or bundle.get("quote_strategy_model", {}).get("score_parameterization") != "within_class_position"
            or bundle.get("quote_position_prior_policy") not in POSITION_PRIOR_POLICIES
            or bundle.get("quote_generator") != "space_relative_strategy_models"):
        raise ValueError("请先训练 schema 5 类内位置相对策略模型，再运行 infer")
    training_signature = compute_data_signature(data)
    if bundle.get("prepared_signature") != training_signature:
        raise ValueError("已训练模型与所附历史预处理数据不匹配")
    last_training_date = str(max(data["boundary_dates"]))
    last_quote_date = str(data["quote_history"].date.max())
    if date <= max(last_training_date, last_quote_date):
        raise ValueError("仿真日必须晚于模型使用的最后历史日；历史回放请使用对应截止日重新训练")
    sources = json.loads((model_dir / "prepared" / "source_fingerprints.json").read_text(encoding="utf-8"))
    if bundle.get("source_fingerprints") != sources:
        raise ValueError("模型与训练来源记录不一致")
    history_source, history_merge = None, None
    if arguments.quote_history_file is not None:
        extra, extra_curves, history_source = read_quote_history(
            arguments.quote_history_file, data["units"], date, data["bid_curves"].shape[1],
            tuple(bundle["quote_price_bounds"]))
        history_merge = merge_quote_history(data, extra, extra_curves)
    data["reference_date"], data["reference_da"] = date, da
    data["audit"]["reference_date"] = date
    data["audit"]["inference_source"] = forecast_source
    data["audit"]["inference_training_last_date"] = last_training_date
    data["audit"]["inference_quote_history"] = {
        "source": history_source, "merge": history_merge,
        "default_policy": "saved complete valid original quote history; no simulation-day actual inputs",
        "latest_source_date": str(data["quote_history"].date.max()),
    }
    prepared = output_dir / "prepared"
    prepared.mkdir(parents=True, exist_ok=True)
    for source in (model_dir / "prepared").iterdir():
        if source.is_file():
            shutil.copy2(source, prepared / source.name)
    with np.load(prepared / "prepared_arrays.npz", allow_pickle=False) as saved:
        arrays = {key: saved[key] for key in saved.files}
    arrays.update(reference_date=np.asarray(date), reference_da=da,
                  quote_history_curves=data["quote_history_curves"],
                  quote_history_bid_ids=data["quote_history_bid_ids"])
    np.savez_compressed(prepared / "prepared_arrays.npz", **arrays)
    data["quote_history"].to_csv(prepared / "quote_history.csv", index=False,
                                 encoding="utf-8-sig", float_format="%.17g")
    (prepared / "audit.json").write_text(json.dumps(data["audit"], ensure_ascii=False, indent=2), encoding="utf-8")
    # CSV 的浮点解析可能改变末位；生成、签名和后续复查统一使用已落盘状态。
    # 不改变训练缓存的既有解析约定，也不写回训练目录的模型或预处理数据。
    data = read_prepared(output_dir)
    bundle["quote_history"] = data["quote_history"]
    bundle["quote_history_curves"] = data["quote_history_curves"]
    bundle["quote_history_bid_ids"] = data["quote_history_bid_ids"]
    inference_signature = compute_data_signature(data)
    reference = pd.DataFrame(da, columns=["da_load", "da_hydro", "da_renewable", "da_net_import"])
    reference.insert(0, "hour", np.arange(1, 25))
    reference.insert(0, "date", date)
    reference.to_csv(prepared / "reference_day_ahead.csv", index=False, encoding="utf-8-sig")
    (output_dir / "models").mkdir(exist_ok=True)
    shutil.copy2(model_dir / "models" / "metrics.json", output_dir / "models" / "metrics.json")
    _write_quote_diagnostics(bundle, output_dir / "models")
    inference_sources = {"forecast": forecast_source, "quote_history": history_source,
                         "training_prepared_signature": training_signature,
                         "inference_signature": inference_signature}
    (output_dir / "inference_sources.json").write_text(
        json.dumps(inference_sources, ensure_ascii=False, indent=2), encoding="utf-8")
    if history_source is not None:
        (output_dir / "inputs").mkdir(exist_ok=True)
        shutil.copy2(arguments.quote_history_file, output_dir / "inputs" / "quote_history_input.csv")
    config_path = model_dir / "effective_config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config.update(reference_date=date, output_dir=str(output_dir), execution_stage="infer",
                  model_reused=True, training_model_directory=str(model_dir), forecast_source=forecast_source,
                  inference_signature=inference_signature, training_prepared_signature=training_signature,
                  quote_history_source=history_source, quote_history_merge=history_merge,
                  schema_version=5, quote_generator="space_relative_strategy_models",
                  score_parameterization="within_class_position",
                  quote_position_prior_policy=bundle["quote_position_prior_policy"],
                  quote_prior_family=bundle.get("quote_prior_family", "legacy"),
                  quote_selection="unit_levels", seed=arguments.seed)
    config.pop("n_quote_samples", None)
    (output_dir / "effective_config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    with threadpool_limits(limits=max(1, min(arguments.jobs, 4))):
        generate_scenarios(data, bundle, config)
        (output_dir / "source_fingerprints.json").write_text(json.dumps(sources, ensure_ascii=False, indent=2), encoding="utf-8")
        if bundle.get("quote_prior_family") == "adaptive_recent":
            from analyze_adaptive_revision import write_inference_report
            write_inference_report(output_dir, model_dir)
        else:
            analyze_results(output_dir)
    print(f"日前预测与已知历史推理完成：{output_dir / 'report.html'}", flush=True)


def _save_strategy_forecast(output_dir: Path, predictions: pd.DataFrame,
                            da: np.ndarray, date: str) -> Path:
    """保存真正事前的分类输出；不读仿真日实际报价，也不选择场景曲线。"""
    folder = output_dir / "forecasts"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"strategy_probabilities_{date.replace('-', '')}.csv"
    predictions.to_csv(path, index=False, encoding="utf-8-sig", float_format="%.17g")
    source = pd.DataFrame(da, columns=["da_load", "da_hydro", "da_renewable", "da_net_import"])
    source.insert(0, "hour", np.arange(1, 25))
    source.insert(0, "date", date)
    (output_dir / "inputs").mkdir(exist_ok=True)
    source.to_csv(output_dir / "inputs" / "forecast.csv", index=False,
                  encoding="utf-8-sig", float_format="%.17g")
    # 从磁盘读回，避免仅验证内存对象而遗漏导出问题。
    restored = pd.read_csv(path, encoding="utf-8-sig", dtype={"unit_id": str})
    probabilities = restored[["prob_low", "prob_medium", "prob_high"]].to_numpy(float)
    if (not np.isfinite(probabilities).all() or np.any(probabilities < 0)
            or np.any(probabilities > 1)
            or not np.allclose(probabilities.sum(1), 1., rtol=0, atol=1e-12)
            or restored.unit_id.duplicated().any()):
        raise ValueError("分类预测CSV读回未通过概率或机组唯一性校验")
    return path


def run_strategy_classifier(arguments) -> None:
    """独立训练/使用报价档位分类器，保留已有边界和三档报价生成器。"""
    from strategy_classifier import train_strategy_classifier, predict_strategy_probabilities
    from analyze import write_strategy_prediction_report

    started = time.monotonic()
    horizon = None if arguments.strategy_history_horizon == "none" else int(arguments.strategy_history_horizon)
    classifier_dir = arguments.strategy_model_dir.resolve()
    if arguments.stage == "train-strategy":
        if arguments.forecast_file is not None or arguments.quote_history_file is not None:
            raise ValueError("训练分类器使用缓存历史；新日预测请用 --stage infer-strategy")
        baseline_dir = arguments.model_dir.resolve()
        output_dir = (arguments.output_dir or classifier_dir).resolve()
        if output_dir == baseline_dir or (output_dir / "models" / "model_bundle.joblib").exists():
            raise ValueError("分类器须写入独立目录，保留原报价模型和15场景结果")
        data = read_prepared(baseline_dir)
        if arguments.reference_date is not None and arguments.reference_date != data["reference_date"]:
            raise ValueError("分类器参考日与缓存预处理不符；请提供相同截止日的预处理及基线模型")
        sources = source_fingerprints()
        cached_sources = json.loads((baseline_dir / "prepared" / "source_fingerprints.json").read_text(encoding="utf-8"))
        if sources != cached_sources:
            raise ValueError("原始CSV与基线缓存来源不符，须先更新预处理")
        baseline = joblib.load(baseline_dir / "models" / "model_bundle.joblib")
        if baseline.get("prepared_signature") != compute_data_signature(data) or baseline.get("source_fingerprints") != sources:
            raise ValueError("基线模型、预处理及来源签名不一致，不能复用分类标签")
        print("[事前分类] 时间训练/验证/测试；禁止实际边界和实际误差作为输入", flush=True)
        with threadpool_limits(limits=max(1, min(arguments.jobs, 4))):
            bundle = train_strategy_classifier(data, base_bundle=baseline,
                config={"seed": arguments.seed, "n_jobs": arguments.jobs})
        bundle["source_fingerprints"] = sources
        models = output_dir / "models"
        models.mkdir(parents=True, exist_ok=True)
        model_path = models / "strategy_classifier.joblib"
        joblib.dump(bundle, model_path, compress=3)
        (models / "metrics.json").write_text(json.dumps(bundle["metrics"], ensure_ascii=False, indent=2), encoding="utf-8")
        for key in ("validation_predictions", "test_predictions", "training_labels"):
            bundle[key].to_csv(models / f"{key}.csv", index=False, encoding="utf-8-sig", float_format="%.17g")
        # 使用已保存模型运行一次，部署入口不接触仿真日实际报价。
        bundle = joblib.load(model_path)
        date, da = data["reference_date"], data["reference_da"]
        with threadpool_limits(limits=max(1, min(arguments.jobs, 4))):
            predictions = predict_strategy_probabilities(bundle, da, date, horizon=horizon)
        forecast_path = _save_strategy_forecast(output_dir, predictions, da, date)
        manifest = {"execution_stage": arguments.stage, "baseline_model_directory": str(baseline_dir),
                    "prepared_signature": compute_data_signature(data), "source_fingerprints": sources,
                    "classifier_sha256": hashlib.sha256(model_path.read_bytes()).hexdigest(),
                    "prediction_date": date, "history_horizon_days": horizon,
                    "input_scope": "original day-ahead forecast, unit metadata, strictly available prior quotes only"}
    else:
        if arguments.forecast_file is None:
            raise ValueError("--stage infer-strategy 需要 --forecast-file（24行日前边界）")
        date, da, forecast_source = read_forecast(arguments.forecast_file, arguments.reference_date)
        output_dir = (arguments.output_dir or TASK_DIR / "outputs" / f"strategy_prediction_inference_{date.replace('-', '')}").resolve()
        if output_dir == classifier_dir or (output_dir / "models" / "model_bundle.joblib").exists():
            raise ValueError("新日分类预测须写入独立目录，保留训练与原场景证据")
        model_path = classifier_dir / "models" / "strategy_classifier.joblib"
        bundle = joblib.load(model_path)
        history, history_curves = bundle["quote_history"], bundle["quote_history_curves"]
        history_source, history_merge = None, None
        if arguments.quote_history_file is not None:
            extra, extra_curves, history_source = read_quote_history(
                arguments.quote_history_file, bundle["units"], date, history_curves.shape[1],
                tuple(bundle["quote_price_bounds"]))
            combined = {"quote_history": history.copy(), "quote_history_curves": history_curves.copy()}
            history_merge = merge_quote_history(combined, extra, extra_curves)
            history, history_curves = combined["quote_history"], combined["quote_history_curves"]
        with threadpool_limits(limits=max(1, min(arguments.jobs, 4))):
            predictions = predict_strategy_probabilities(bundle, da, date,
                history=history, history_curves=history_curves, horizon=horizon)
        forecast_path = _save_strategy_forecast(output_dir, predictions, da, date)
        if arguments.quote_history_file is not None:
            shutil.copy2(arguments.quote_history_file, output_dir / "inputs" / "quote_history_input.csv")
        manifest = {"execution_stage": arguments.stage, "classifier_model_directory": str(classifier_dir),
                    "classifier_sha256": hashlib.sha256(model_path.read_bytes()).hexdigest(),
                    "prediction_date": date, "history_horizon_days": horizon,
                    "forecast_source": forecast_source, "quote_history_source": history_source,
                    "quote_history_merge": history_merge,
                    "input_scope": "original day-ahead forecast, unit metadata, strictly available prior quotes only"}
    (output_dir / "effective_config.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    if arguments.stage == "train-strategy":
        validation_rows = output_dir / "models" / "validation_predictions.csv"
        test_rows = output_dir / "models" / "test_predictions.csv"
    else:
        validation_rows, test_rows = bundle["validation_predictions"], bundle["test_predictions"]
    write_strategy_prediction_report(output_dir, bundle["metrics"],
        validation_rows, test_rows, predictions=forecast_path)
    print(f"事前分类完成：{forecast_path}；耗时{time.monotonic()-started:.1f}s", flush=True)
    print(f"报告：{output_dir / 'reports' / 'strategy_prediction_report.md'}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stage", choices=("all", "prepare", "train", "generate", "analyze", "infer",
                                          "train-strategy", "infer-strategy"), default="all")
    parser.add_argument("--reference-date", help="训练默认2026-10-09；infer可从预测CSV的date列读取")
    parser.add_argument("--as-of-date", default="2026-11-04", help="数据使用日期上限，避免读取文件中未来实际记录")
    parser.add_argument("--output-dir", type=Path,
                        help="默认outputs/baseline；其他报价实验写入outputs下同名目录；infer另加_inference_日期")
    parser.add_argument("--model-dir", type=Path, default=TASK_DIR / "outputs" / "baseline",
                        help="infer复用的模型目录；Transformer训练时提供冻结边界模型及对照结果")
    parser.add_argument("--strategy-model-dir", type=Path, default=TASK_DIR / "outputs" / "strategy_prediction",
                        help="事前分类器独立目录；train-strategy默认写入，infer-strategy从此加载")
    parser.add_argument("--strategy-history-horizon", choices=("1", "2", "4", "8", "none"), default="1",
                        help="事前分类可见报价截至目标日前多少天；none完全不使用运行时历史")
    parser.add_argument("--forecast-file", type=Path, help="infer输入的24行日前预测CSV")
    parser.add_argument("--quote-history-file", type=Path,
                        help="infer可选真实新增报价：date,unit_id,step_start_mw,step_end_mw,step_price；日期严格早于仿真日")
    parser.add_argument("--history-days", type=int, default=365)
    parser.add_argument("--trees", type=int, default=96)
    parser.add_argument("--quote-model", choices=("forest", "transformer", "catboost"), default="forest",
                        help="报价算法；transformer/catboost复用--model-dir基准，分别另存outputs/transformer与outputs/catboost")
    parser.add_argument("--quote-prior", choices=("legacy", "adaptive"), default="legacy",
                        help="adaptive升级forest的历史先验与位置融合，复用--model-dir基准，默认写入outputs/adaptive_prior")
    parser.add_argument("--transformer-epochs", type=int, default=25, help="Transformer验证训练的最大轮数")
    parser.add_argument("--transformer-patience", type=int, default=4, help="验证指标连续不改善的停止轮数")
    parser.add_argument("--transformer-width", type=int, default=32, help="注意力表示维度，须能被4整除")
    parser.add_argument("--transformer-layers", type=int, default=1)
    parser.add_argument("--transformer-batch-size", type=int, default=256)
    parser.add_argument("--catboost-iterations", type=int, default=200,
                        help="CatBoost每个候选的固定迭代数；测试不提前停止")
    parser.add_argument("--catboost-depths", type=int, nargs="+", default=[4, 6],
                        help="仅在验证集比较的树深候选，默认4和6")
    parser.add_argument("--catboost-learning-rate", type=float, default=.08)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--quote-samples", type=int,
                        help="已停用：schema 5直接学习机组相对策略报价，不再随机采样候选曲线")
    parser.add_argument("--quote-selection", choices=("unit_levels",), default="unit_levels",
                        help="每台机组分别生成低/中/高条件报价")
    parser.add_argument("--seed", type=int, default=20261104)
    arguments = parser.parse_args()
    if arguments.quote_prior == "adaptive" and arguments.quote_model != "forest":
        parser.error("自适应先验仅支持forest；Transformer/CatBoost对照使用原有先验")
    if (arguments.catboost_iterations < 1 or not 0 < arguments.catboost_learning_rate <= 1
            or any(d < 1 or d > 10 for d in arguments.catboost_depths)):
        parser.error("CatBoost迭代数须为正、learning-rate位于(0,1]、树深位于1至10")
    if arguments.quote_samples is not None:
        parser.error("--quote-samples 已停用；请移除此参数，报价改为直接学习机组低/中/高条件曲线")
    if arguments.stage in ("train-strategy", "infer-strategy"):
        run_strategy_classifier(arguments)
        return
    if arguments.stage == "infer":
        infer_scenarios(arguments)
        return
    if arguments.forecast_file is not None or arguments.quote_history_file is not None:
        raise ValueError("--forecast-file 和 --quote-history-file 仅用于 --stage infer")
    arguments.reference_date = arguments.reference_date or "2026-10-09"
    arguments.output_dir = arguments.output_dir or TASK_DIR / "outputs" / (
        "adaptive_prior" if arguments.quote_prior == "adaptive" else
        "catboost" if arguments.quote_model == "catboost" else
        "transformer" if arguments.quote_model == "transformer" else "baseline")
    config = {"reference_date": arguments.reference_date, "as_of_date": arguments.as_of_date,
              "output_dir": str(arguments.output_dir.resolve()), "history_days": arguments.history_days,
              "grid_size": 64, "min_unit_days": 5, "n_estimators": arguments.trees,
              "n_jobs": arguments.jobs, "leaf_candidates": [1, 3, 6], "pca_components": 8,
              "quote_selection": arguments.quote_selection, "seed": arguments.seed,
              "min_segments": 5, "max_segments": 10, "segmentation_tolerance": 5.,
              "schema_version": 5, "quote_generator": "space_relative_strategy_models",
              "score_parameterization": "within_class_position",
              "quote_position_prior_policy": "latest_compatible_else_fitted_position",
              "boundary_output_mode": "day_ahead_centered",
              "quote_model_family": arguments.quote_model,
              "quote_prior_family": arguments.quote_prior,
              "baseline_model_directory": str(arguments.model_dir.resolve()),
              "transformer_epochs": arguments.transformer_epochs,
              "transformer_patience": arguments.transformer_patience,
              "transformer_width": arguments.transformer_width,
              "transformer_layers": arguments.transformer_layers,
              "transformer_batch_size": arguments.transformer_batch_size,
              "catboost_iterations": arguments.catboost_iterations,
              "catboost_depths": list(dict.fromkeys(arguments.catboost_depths)),
              "catboost_learning_rate": arguments.catboost_learning_rate,
              "error_partition_cdf_edges": [0., .15, .375, .625, .85, 1.]}
    started = time.monotonic()
    output_dir = Path(config["output_dir"])
    if ((arguments.quote_model in ("transformer", "catboost") or arguments.quote_prior == "adaptive") and arguments.stage in ("all", "prepare", "train")
            and output_dir == arguments.model_dir.resolve()):
        raise ValueError("实验目录须与复用的边界模型目录不同，以保留原模型及证据")
    output_dir.mkdir(parents=True, exist_ok=True)
    existing_model = output_dir / "models" / "model_bundle.joblib"
    if (arguments.quote_prior == "adaptive" and arguments.stage in ("all", "prepare", "train")
            and existing_model.exists()
            and joblib.load(existing_model).get("quote_prior_family") != "adaptive"):
        raise ValueError("自适应实验目标目录已有其他模型，请使用独立目录以保留原结果")
    if (arguments.quote_model == "catboost" and arguments.stage in ("all", "prepare", "train")
            and existing_model.exists()
            and joblib.load(existing_model).get("quote_model_family") != "catboost"):
        raise ValueError("CatBoost目标目录已有其他模型，请使用独立目录保留原结果")
    if arguments.stage == "analyze":
        saved_config = output_dir / "effective_config.json"
        saved = json.loads(saved_config.read_text(encoding="utf-8")) if saved_config.exists() else {}
        if saved.get("quote_prior_family") == "adaptive_recent":
            from analyze_adaptive_revision import analyze_revision, write_inference_report
            if saved.get("execution_stage") == "infer":
                write_inference_report(output_dir, Path(saved["training_model_directory"]))
            else:
                analyze_revision(output_dir)
        else:
            analyze_results(output_dir)
        print(f"分析完成：{output_dir / 'report.html'}", flush=True)
        return
    sources = source_fingerprints()
    with threadpool_limits(limits=max(1, min(arguments.jobs, 4))):
        if (arguments.quote_prior == "adaptive" or arguments.quote_model == "catboost") and arguments.stage in ("all", "prepare", "train"):
            baseline_dir = arguments.model_dir.resolve()
            cached = json.loads((baseline_dir / "prepared" / "source_fingerprints.json").read_text(encoding="utf-8"))
            if cached != sources:
                raise ValueError("基准预处理与当前原始CSV来源不符，不能复用")
            data = read_prepared(baseline_dir)
            if data["reference_date"] != arguments.reference_date:
                raise ValueError("对照实验参考日须与基准模型相同")
            for key, expected in (("as_of_date", arguments.as_of_date),
                                  ("history_calendar_days", arguments.history_days)):
                if data["audit"].get(key) != expected:
                    raise ValueError(f"对照实验的{key}须与复用的基准预处理相同")
            print("[阶段1] 复用基准预处理，核对来源指纹与数组签名", flush=True)
            shutil.copytree(baseline_dir / "prepared", output_dir / "prepared", dirs_exist_ok=True)
            data = read_prepared(output_dir)
        elif arguments.stage in ("all", "prepare"):
            print("[阶段1] 数据预处理", flush=True)
            data = prepare_data(TASK_DIR, config)
            (output_dir / "prepared" / "source_fingerprints.json").write_text(
                json.dumps(sources, ensure_ascii=False, indent=2), encoding="utf-8")
            if arguments.quote_model == "transformer":
                # 与已有模型采用同一落盘解析结果，避免CSV末位浮点差异触发签名不一致。
                data = read_prepared(output_dir)
        else:
            prepared_sources = output_dir / "prepared" / "source_fingerprints.json"
            if not prepared_sources.exists():
                raise ValueError("预处理缺少来源指纹；请先运行 --stage prepare 或 --stage all")
            if json.loads(prepared_sources.read_text(encoding="utf-8")) != sources:
                raise ValueError("原始CSV与缓存预处理来源不符；请重新预处理，不能用旧缓存训练")
            data = read_prepared(output_dir)
            if data["reference_date"] != arguments.reference_date:
                raise ValueError("缓存预处理的参考日与参数不符；请先运行 --stage prepare 或 --stage all")
            for key, expected in (("as_of_date", arguments.as_of_date),
                                  ("history_calendar_days", arguments.history_days)):
                if data["audit"].get(key) != expected:
                    raise ValueError(f"缓存预处理的{key}与当前参数不符；请重新预处理")
            if data["audit"]["bids"]["min_unit_days"] != config["min_unit_days"]:
                raise ValueError("缓存机组样本筛选口径不同；请重新预处理")
        if arguments.stage == "prepare":
            print(f"预处理完成：{len(data['boundary_dates'])}日、{len(data['units'])}台机组", flush=True)
            return
        model_path = output_dir / "models" / "model_bundle.joblib"
        if arguments.stage in ("all", "train"):
            print("[阶段2] 训练与时间留出回测", flush=True)
            if arguments.quote_prior == "adaptive":
                from modeling import train_adaptive_quotes
                baseline = joblib.load(arguments.model_dir.resolve() / "models" / "model_bundle.joblib")
                if baseline.get("quote_model_family") not in (None, "forest"):
                    raise ValueError("当前自适应先验实验须使用原始森林基准模型")
                if baseline.get("prepared_signature") != compute_data_signature(data):
                    raise ValueError("自适应实验与基准预处理签名不一致")
                if baseline.get("source_fingerprints") != sources:
                    raise ValueError("基准模型来源指纹不一致")
                bundle = train_adaptive_quotes(data, baseline, config)
            elif arguments.quote_model == "transformer":
                from transformer_quote import train_transformer_quotes
                baseline_path = arguments.model_dir.resolve() / "models" / "model_bundle.joblib"
                baseline = joblib.load(baseline_path)
                if baseline.get("prepared_signature") != compute_data_signature(data):
                    raise ValueError("对照模型与实验预处理签名不同；须使用相同参考日、数据与预处理结果")
                if baseline.get("source_fingerprints") != sources:
                    raise ValueError("对照模型与当前原始CSV来源不同；不能复用边界模型")
                bundle = train_transformer_quotes(data, baseline, config)
            elif arguments.quote_model == "catboost":
                import gc
                from catboost_quote import train_catboost_quotes
                baseline_path = arguments.model_dir.resolve() / "models" / "model_bundle.joblib"
                with baseline_path.open("rb") as baseline_stream:
                    baseline_model_digest = hashlib.file_digest(baseline_stream, "sha256").hexdigest()
                baseline = joblib.load(baseline_path)
                if baseline.get("prepared_signature") != compute_data_signature(data):
                    raise ValueError("CatBoost与基准预处理签名不一致")
                if baseline.get("source_fingerprints") != sources:
                    raise ValueError("CatBoost基准模型来源指纹不一致")
                # Quote fitting needs frozen labels/reference and policy metadata.
                # Release the old quote estimators and dormant boundary trees;
                # restore the exact saved boundary model before generation.
                old_policy = baseline.get("quote_strategy_model", {}).get("position_prior_policy")
                old_score_mode = baseline.get("quote_strategy_model", {}).get("score_parameterization")
                baseline["quote_strategy_model"] = {
                    "position_prior_policy": old_policy, "score_parameterization": old_score_mode}
                baseline["boundary_models"] = None
                gc.collect()
                bundle = train_catboost_quotes(data, baseline, config)
                with baseline_path.open("rb") as baseline_stream:
                    if hashlib.file_digest(baseline_stream, "sha256").hexdigest() != baseline_model_digest:
                        raise ValueError("训练期间基准模型文件已变化，不能拼接不同版本的边界与报价")
                bundle["boundary_models"] = joblib.load(baseline_path)["boundary_models"]
                config["baseline_model_sha256"] = baseline_model_digest
                del baseline
                gc.collect()
            else:
                bundle = train_models(data, config)
            model_path.parent.mkdir(parents=True, exist_ok=True)
            bundle["source_fingerprints"] = sources
            joblib.dump(bundle, model_path, compress=3)
            (model_path.parent / "metrics.json").write_text(json.dumps(bundle["metrics"], ensure_ascii=False, indent=2), encoding="utf-8")
            _write_quote_diagnostics(bundle, model_path.parent)
        else:
            bundle = joblib.load(model_path)
            if (bundle.get("schema_version") != 5
                    or bundle.get("quote_strategy_model", {}).get("score_parameterization") != "within_class_position"
                    or bundle.get("quote_position_prior_policy") not in POSITION_PRIOR_POLICIES
                    or bundle.get("quote_generator") != "space_relative_strategy_models"):
                raise ValueError("缓存模型不是 schema 5 类内位置相对策略模型；请重新训练")
            if bundle.get("prepared_signature") != compute_data_signature(data):
                raise ValueError("模型与当前预处理数组签名不符；请重新训练，不能静默复用")
            if "source_fingerprints" in bundle and bundle["source_fingerprints"] != sources:
                raise ValueError("原始CSV指纹已改变，请重新预处理和训练")
        config["actual_training_settings"] = bundle["settings"]
        config["quote_model_family"] = bundle.get("quote_model_family", "forest")
        config["quote_prior_family"] = bundle.get("quote_prior_family", "legacy")
        config["quote_position_prior_policy"] = bundle.get("quote_position_prior_policy")
        config["model_reused"] = arguments.stage == "generate"
        config["execution_stage"] = arguments.stage
        (output_dir / "effective_config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        if arguments.stage == "train":
            print(f"训练完成：{model_path}", flush=True)
            return
        print("[阶段3] 生成边界与报价场景", flush=True)
        generate_scenarios(data, bundle, config)
        (output_dir / "source_fingerprints.json").write_text(
            json.dumps(sources, ensure_ascii=False, indent=2), encoding="utf-8")
        print("[阶段4] 读回校验、绘图与报告", flush=True)
        if bundle.get("quote_prior_family") == "adaptive_recent":
            from analyze_adaptive_revision import analyze_revision
            analyze_revision(output_dir)
        else:
            analyze_results(output_dir)
    print(f"完成：15场景，{len(data['units'])}台机组；本阶段耗时{time.monotonic()-started:.1f}s", flush=True)
    print(f"报告：{output_dir / 'report.html'}", flush=True)


if __name__ == "__main__":
    main()
