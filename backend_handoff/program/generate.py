"""生成五组误差条件边界、十五套报价，并集中完成约束验证和结果展示。

低/中/高由同等竞价空间下的相对策略定义，三个模型分别学习实际整条报价。
参考分类排除运行时历史，生成允许使用已知历史；不赋予15个组合联合概率。
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '_deps'))

import numpy as np
import pandas as pd
from scipy.spatial.distance import cdist

from modeling import (assign_error_intervals, make_features,
                      predict_boundary_ensemble, predict_quote_levels, predict_quote_reference,
                      POSITION_PRIOR_POLICIES, ADAPTIVE_POSITION_PRIOR_POLICY,
                      RECENT_ADAPTIVE_POSITION_PRIOR_POLICY)
from preprocess import COMPONENTS, competitive_space


ERROR_QUANTILES = (0.05, 0.25, 0.50, 0.75, 0.95)
QUOTE_LEVELS = (("low", "低", 0), ("medium", "中", 1), ("high", "高", 2))


def write_csv(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False, encoding="utf-8-sig", float_format="%.15g")


def _recent_risk_loss_columns(columns) -> list[str]:
    """Recover numeric loss-column order without assuming eleven weights."""
    indexed = []
    for name in columns:
        if str(name).startswith("recent_risk_loss_"):
            suffix = str(name).removeprefix("recent_risk_loss_")
            if not suffix.isdigit():
                raise ValueError("Recent MAE loss columns must have numeric indices")
            indexed.append((int(suffix), name))
    indexed.sort()
    if len(indexed) < 2 or [index for index, _ in indexed] != list(range(len(indexed))):
        raise ValueError("Recent MAE loss indices must be contiguous from zero with at least two weights")
    return [name for _, name in indexed]


def _recent_risk_grid_json(columns) -> str:
    """Export the uniform grid guaranteed by fit_recent_risk_bank's step API."""
    size = len(_recent_risk_loss_columns(columns))
    return json.dumps(np.linspace(0., 1., size).tolist(), separators=(",", ":"))


def _recent_mae_readback_weights(scores: pd.DataFrame) -> np.ndarray:
    """Reconstruct fine-grid MAE choices; older exports infer their uniform grid."""
    columns = _recent_risk_loss_columns(scores.columns)
    loss = scores[columns].to_numpy(float)
    if not np.isfinite(loss).all() or np.any(loss < 0):
        raise ValueError("Recent MAE readback losses must be finite and nonnegative")
    if "recent_risk_weight_grid" in scores:
        try:
            grid = np.asarray([json.loads(value) for value in scores.recent_risk_weight_grid], float)
        except (TypeError, ValueError) as exc:
            raise ValueError("Recent MAE readback grid is not a numeric JSON array") from exc
        if (grid.shape != loss.shape or not np.isfinite(grid).all()
                or np.any(np.diff(grid, axis=1) <= 0)
                or not np.allclose(grid[:, 0], 0., rtol=0, atol=1e-12)
                or not np.allclose(grid[:, -1], 1., rtol=0, atol=1e-12)):
            raise ValueError("Recent MAE readback grid must align with losses and increase from zero to one")
    else:
        grid = np.broadcast_to(np.linspace(0., 1., len(columns)), loss.shape)
    fallback = scores.strategy_support_weight.to_numpy(float)
    tied = loss <= loss.min(1)[:, None] + 1e-10
    distance = np.where(tied, np.abs(grid - fallback[:, None]), np.inf)
    return grid[np.arange(len(scores)), distance.argmin(1)]


def fit_segments(values: np.ndarray, qmin: float, qmax: float,
                 max_segments: int = 10, min_segments: int = 5,
                 tolerance: float = 5.) -> tuple[list[tuple], dict]:
    """动态规划拟合非递减网格，按误差容差选最少段数，保留整条曲线面积。"""
    values = np.asarray(values, float)
    if values.ndim != 1 or not np.isfinite(values).all() or qmax <= qmin:
        raise ValueError("无效报价曲线或申报范围")
    if np.any(np.diff(values) < -1e-8):
        raise ValueError("分段拟合输入必须非递减")
    n = len(values)
    max_segments = min(int(max_segments), n)
    min_segments = min(max(1, int(min_segments)), max_segments)
    total = np.r_[0., np.cumsum(values)]
    square = np.r_[0., np.cumsum(values ** 2)]
    cost = np.full((n + 1, n + 1), np.inf)
    for end in range(1, n + 1):
        starts = np.arange(end)
        cost[starts, end] = np.maximum(
            0., square[end] - square[starts] - (total[end] - total[starts]) ** 2 / (end - starts))
    dp = np.full((max_segments + 1, n + 1), np.inf)
    previous = np.full((max_segments + 1, n + 1), -1, int)
    dp[0, 0] = 0
    for count in range(1, max_segments + 1):
        for end in range(count, n + 1):
            starts = np.arange(count - 1, end)
            candidate = dp[count - 1, starts] + cost[starts, end]
            chosen = int(np.argmin(candidate))
            dp[count, end] = candidate[chosen]
            previous[count, end] = starts[chosen]
    count = max_segments
    for candidate in range(min_segments, max_segments + 1):
        if np.sqrt(dp[candidate, n] / n) <= tolerance:
            count = candidate
            break
    spans, end = [], n
    for remaining in range(count, 0, -1):
        start = int(previous[remaining, end])
        spans.append((start, end))
        end = start
    spans.reverse()
    width = (qmax - qmin) / n
    segments = [(qmin + start * width, qmin + end * width, float(values[start:end].mean()))
                for start, end in spans]
    score = sum((b - a) * p for a, b, p in segments) / (qmax - qmin)
    return segments, {"segment_count": count,
                      "grid_fit_rmse_price": float(np.sqrt(dp[count, n] / n)),
                      "area_score_error": float(abs(score - values.mean())),
                      "within_fit_tolerance": bool(np.sqrt(dp[count, n] / n) <= tolerance)}


def _feature_support(data: dict, boundary: np.ndarray | None = None,
                     historical_indices: np.ndarray | None = None,
                     date: str | None = None) -> dict:
    """只诊断指定日前边界/日历特征与指定历史子集的距离，不参与生成。

    尺度及历史近邻阈值均由子集自身计算。这里未检查机组身份、容量或历史
    报价特征，不能解释为报价模型完整输入支持、预测精度或概率覆盖率。
    """
    history_da = np.asarray(data["da"], float)
    history_dates = np.asarray(data["boundary_dates"]).astype(str)
    indices = np.arange(len(history_da))
    if historical_indices is not None:
        indices = np.atleast_1d(indices[np.asarray(historical_indices)])
    if not len(indices):
        raise ValueError("输入支持诊断的历史子集不能为空")
    history_dates = history_dates[indices]
    historical = make_features(history_da[indices], history_dates).astype(float)
    target_boundary = data["reference_da"] if boundary is None else boundary
    target_date = str(data["reference_date"] if date is None else date)
    reference = make_features(target_boundary, [target_date])[0].astype(float)
    scale = np.maximum(historical.std(0), 1e-6)
    distances = np.sqrt(np.mean(((historical - reference) / scale) ** 2, axis=1))
    threshold = None
    if len(historical) > 1:
        standardized = historical / scale
        pairwise = cdist(standardized, standardized) / np.sqrt(historical.shape[1])
        np.fill_diagonal(pairwise, np.inf)
        threshold = float(np.quantile(pairwise.min(axis=1), .95))
    nearest = int(np.argmin(distances))
    return {"nearest_date": str(history_dates[nearest]),
            "standardized_distance": float(distances[nearest]), "historical_nn_95pct": threshold,
            "out_of_support": bool(distances[nearest] > threshold) if threshold is not None else None,
            "reference_date": target_date, "n_history_days": len(indices),
            "history_start": str(min(history_dates)), "history_end": str(max(history_dates)),
            "n_boundary_calendar_features": historical.shape[1],
            "feature_scope": "day-ahead boundary and calendar features only; excludes unit identity, capacity and historical quote-state features",
            "threshold_scope": "95th percentile of within-subset leave-one-out nearest distances; a heuristic diagnostic, not a calibrated coverage probability",
            "use": "distance diagnostic only; does not establish quote accuracy or full model input support; no historical-day copying or output adjustment"}


def generate_scenarios(data: dict, bundle: dict, config: dict) -> dict:
    """完整生成15场景；所有约束核验通过后才保存正式场景文件。"""
    output_dir = Path(config["output_dir"])
    destination = output_dir / "scenarios"
    destination.mkdir(parents=True, exist_ok=True)
    da, date = np.asarray(data["reference_da"], float), str(data["reference_date"])
    quantiles = np.quantile(data["errors"], ERROR_QUANTILES)
    strict = ~np.asarray(data["daily_imputed"], bool)
    strict_quantiles = np.quantile(data["errors"][strict], ERROR_QUANTILES)
    units = bundle["units"]
    price_limits = tuple(map(float, bundle["quote_price_bounds"]))
    if (int(bundle.get("schema_version", 0)) != 5
            or bundle.get("quote_generator") != "space_relative_strategy_models"
            or bundle.get("quote_strategy_model", {}).get("score_parameterization") != "within_class_position"
            or bundle.get("quote_position_prior_policy") not in POSITION_PRIOR_POLICIES
            or bundle.get("boundary_output_mode") != "day_ahead_centered"):
        raise ValueError("当前生成入口要求schema5类内位置相对策略模型，请先重新训练。")
    selection = config.get("quote_selection", "unit_levels")
    if selection != "unit_levels":
        raise ValueError("相对策略模型仅支持unit_levels，不提供全系统联合概率抽样。")
    boundary_rows, segment_rows, score_rows, manifest_rows, hourly_rows = [], [], [], [], []
    boundary_checks, selected_grids, quote_condition_support, history_rows = [], [], [], []
    missing_history_rows = []
    realized, initial = [], []
    classification_reference = predict_quote_reference(bundle, da, date).copy()
    if list(classification_reference.unit_id.astype(str)) != list(units.unit_id.astype(str)):
        raise ValueError("分类参考的机组顺序与注册表不一致")
    classification_reference["reference_date"] = date
    classification_reference["input_role"] = "original_day_ahead_input; no runtime quote history"
    raw_all, scenarios_all, ensemble_audit = predict_boundary_ensemble(bundle, da, date)
    for quantile_index, (quantile, error) in enumerate(zip(ERROR_QUANTILES, quantiles)):
        boundary_id = f"E{round(quantile * 100):02d}"
        raw, rt = raw_all[quantile_index], scenarios_all[quantile_index]
        boundary_diagnostic = dict(ensemble_audit["diagnostics"][quantile_index])
        boundary_diagnostic["boundary_id"] = boundary_id
        boundary_diagnostic["historical_quantile_error"] = float(error)
        for i, component in enumerate(COMPONENTS[:3]):
            boundary_diagnostic[f"day_ahead_{component}_mean_mw"] = float(da[:, i].mean())
            boundary_diagnostic[f"initial_{component}_mean_mw"] = float(raw[:, i].mean())
            boundary_diagnostic[f"generated_{component}_mean_mw"] = float(rt[:, i].mean())
        boundary_checks.append(boundary_diagnostic)
        initial.append(raw)
        realized.append(rt)
        da_space, rt_space = competitive_space(da), competitive_space(rt)
        generated_error = float(rt_space.mean() / da_space.mean() - 1)
        for hour in range(24):
            row = {"boundary_id": boundary_id, "reference_date": date, "hour": hour + 1,
                   "boundary_output_mode": "day_ahead_centered",
                   "boundary_weight": float(bundle["boundary_group_weights"][quantile_index]),
                   "error_quantile": quantile, "historical_quantile_error": float(error),
                   "generated_relative_error": generated_error,
                   "error_interval_index": int(boundary_diagnostic["interval_index"]),
                   "error_interval_lower": boundary_diagnostic["interval_lower"],
                   "error_interval_upper": boundary_diagnostic["interval_upper"],
                   "timestamp_end": (pd.Timestamp(date) + pd.Timedelta(hours=hour + 1)).isoformat(),
                   "day_ahead_space_mw": da_space[hour], "scenario_space_mw": rt_space[hour],
                   "real_time_space_mw": rt_space[hour]}
            row.update({f"day_ahead_{name}_mw": da[hour, i] for i, name in enumerate(COMPONENTS)})
            row.update({f"scenario_{name}_mw": rt[hour, i] for i, name in enumerate(COMPONENTS)})
            row.update({f"real_time_{name}_mw": rt[hour, i] for i, name in enumerate(COMPONENTS)})
            row.update({f"initial_{name}_mw": raw[hour, i] for i, name in enumerate(COMPONENTS)})
            for i, name in enumerate(COMPONENTS[:3]):
                row[f"learned_response_{name}_mw"] = ensemble_audit["raw_response_residual_mw"][quantile_index][hour][i]
                row[f"removed_common_bias_{name}_mw"] = ensemble_audit["removed_common_bias_mw"][hour][i]
                row[f"validation_alpha_{name}"] = float(bundle["boundary_shrinkage"][i])
                row[f"physical_beta_{name}"] = ensemble_audit["physical_beta"][hour][i]
            boundary_rows.append(row)
        prediction = predict_quote_levels(bundle, rt, date, float(error))
        history = prediction["diagnostics"].copy().reset_index(drop=True)
        if list(history.unit_id.astype(str)) != list(units.unit_id.astype(str)):
            raise ValueError("报价历史诊断的机组顺序与模型注册表不一致")
        history.insert(0, "boundary_id", boundary_id)
        history_rows.append(history)
        quote_condition_support.append({
            "boundary_id": boundary_id, "method": "space_relative_strategy_models",
            "historical_error_condition": float(error),
            "n_units": len(units), "n_cold_start_units": int(history.cold_start.sum()),
            "median_history_age_days": float(
                history.loc[history.history_count.gt(0), "history_age_days"].median()),
            "latest_available_quote_date": str(history.last_quote_date.max()),
            "quote_strategy_classes": "low;medium;high",
            "interpretation": "three separately trained relative-strategy models shared across error groups"})
        if boundary_id == "E50":
            # 固定同一套边界和模型，只改变可用历史截止日；不改变正式15套结果。
            for horizon in (1, 2, 4, 8, None):
                alternative = prediction if horizon == 1 else predict_quote_levels(
                    bundle, rt, date, float(error), horizon=horizon)
                state = alternative["diagnostics"].reset_index(drop=True)
                for unit, metadata in enumerate(units.itertuples(index=False)):
                    missing_history_rows.append({
                        "reference_date": date, "boundary_id": boundary_id,
                        "unit_id": metadata.unit_id, "unit_name": metadata.unit_name,
                        "history_mode": "no_history" if horizon is None else f"gap_{horizon - 1}d",
                        "missing_recent_days": None if horizon is None else horizon - 1,
                        "history_age_days": float(state.iloc[unit].history_age_days),
                        "history_count": int(state.iloc[unit].history_count),
                        "baseline_score": float(state.iloc[unit].baseline_score),
                        "baseline_source": str(state.iloc[unit].baseline_source),
                        "baseline_training_observations": int(state.iloc[unit].baseline_training_observations),
                        "last_quote_date": str(state.iloc[unit].last_quote_date),
                        "reference_offer_price": float(state.iloc[unit].reference_offer_price),
                        "strategy_lower_threshold": float(state.iloc[unit].strategy_lower_threshold),
                        "strategy_upper_threshold": float(state.iloc[unit].strategy_upper_threshold),
                        "low_offer_price": float(alternative["target_scores"][0, unit]),
                        "medium_offer_price": float(alternative["target_scores"][1, unit]),
                        "high_offer_price": float(alternative["target_scores"][2, unit]),
                        "medium_change_vs_full_history": float(
                            alternative["target_scores"][1, unit] - prediction["target_scores"][1, unit])})
        for level_index, (level, label, strategy_index) in enumerate(QUOTE_LEVELS):
            scenario_id = f"{boundary_id}_{level}"
            selected = np.asarray(prediction["curves"][level_index], float)
            lows = np.asarray(prediction["qmin"][level_index], float)
            highs = np.asarray(prediction["qmax"][level_index], float)
            target_scores = np.asarray(prediction["target_scores"][level_index], float)
            if not np.allclose(selected.mean(axis=1), target_scores, rtol=0, atol=1e-7):
                raise AssertionError("策略曲线均价与目标均价不一致")
            selected_grids.append(selected)
            export_blocks = []
            rmses = []
            for unit, metadata in enumerate(units.itertuples(index=False)):
                adaptive_fields = {}
                if bundle.get("quote_position_prior_policy") == ADAPTIVE_POSITION_PRIOR_POLICY:
                    for key, value in history.iloc[unit].items():
                        prefix = f"{level}_"
                        if key.startswith(prefix):
                            suffix = key[len(prefix):]
                            if suffix.startswith("risk_"):
                                adaptive_fields[suffix] = value
                            elif suffix.startswith(("own_", "group_", "global_")) or suffix in ("support_counts", "prior_source"):
                                adaptive_fields[f"hierarchical_{suffix}"] = value
                    adaptive_fields["position_fusion_mode"] = bundle["quote_strategy_model"]["fusion_mode"]
                if bundle.get("quote_position_prior_policy") == RECENT_ADAPTIVE_POSITION_PRIOR_POLICY:
                    prefix = f"{level}_recent_risk_"
                    for key, value in history.iloc[unit].items():
                        if key.startswith(prefix):
                            adaptive_fields[key[len(level)+1:]] = value
                    adaptive_fields["recent_risk_weight_grid"] = _recent_risk_grid_json(adaptive_fields)
                    adaptive_fields["position_fusion_mode"] = bundle["quote_strategy_model"]["fusion_mode"]
                segments, diagnostics = fit_segments(
                    selected[unit], float(lows[unit]), float(highs[unit]),
                    int(config.get("max_segments", 10)), int(config.get("min_segments", 5)),
                    float(config.get("segmentation_tolerance", 5.)))
                rmses.append(diagnostics["grid_fit_rmse_price"])
                score_rows.append({"scenario_id": scenario_id, "boundary_id": boundary_id,
                                   "quote_level": level, "unit_id": metadata.unit_id,
                                   "unit_name": metadata.unit_name,
                                   "members_name": getattr(metadata, "members_name", ""), "qmin_mw": lows[unit],
                                   "qmax_mw": highs[unit], "weighted_offer_price": selected[unit].mean(),
                                   "strategy_label": level,
                                   "strategy_index": strategy_index,
                                   "reference_offer_price": float(history.iloc[unit].reference_offer_price),
                                   "strategy_lower_threshold": float(history.iloc[unit].strategy_lower_threshold),
                                   "strategy_upper_threshold": float(history.iloc[unit].strategy_upper_threshold),
                                   "reference_unit_training_observations": int(history.iloc[unit].reference_unit_training_observations),
                                   "strategy_training_observations": int(history.iloc[unit][f"unit_{level}_training_observations"]),
                                   "strategy_support_weight": float(history.iloc[unit][f"unit_{level}_support_weight"]),
                                   "position_model_weight": float(prediction["position_model_weight"][level_index, unit]) if "position_model_weight" in prediction else float(history.iloc[unit][f"unit_{level}_support_weight"]),
                                   "position_prior_policy": bundle["quote_position_prior_policy"],
                                   "strategy_position": float(prediction["strategy_position"][level_index, unit]),
                                   "strategy_position_model": float(prediction["strategy_position_model"][level_index, unit]),
                                   "strategy_position_prior": float(prediction["strategy_position_prior"][level_index, unit]),
                                   "strategy_position_fitted_prior": float(prediction["strategy_position_fitted_prior"][level_index, unit]),
                                   "strategy_latest_compatible": bool(prediction["strategy_latest_compatible"][level_index, unit]),
                                   "strategy_latest_position": float(prediction["strategy_latest_position"][level_index, unit]),
                                   "strategy_latest_position_roundoff_price": float(prediction["strategy_latest_position_roundoff_price"][level_index, unit]),
                                   "latest_quote_offer_price": float(history.iloc[unit].latest_quote_offer_price),
                                   "strategy_position_prior_source": str(history.iloc[unit][f"{level}_position_prior_source"]),
                                   "strategy_fitted_position_prior_source": str(history.iloc[unit][f"{level}_fitted_position_prior_source"]),
                                   "strategy_domain_lower": float(prediction["strategy_domain_lower"][level_index, unit]),
                                   "strategy_domain_upper": float(prediction["strategy_domain_upper"][level_index, unit]),
                                   "strategy_domain_degenerate": bool(prediction["strategy_domain_degenerate"][level_index, unit]),
                                   "relative_deviation_price": float(target_scores[unit] - history.iloc[unit].reference_offer_price),
                                   "raw_target_offer_price": float(prediction["raw_target_scores"][level_index, unit]),
                                   "class_target_adjustment_price": float(target_scores[unit] - prediction["raw_target_scores"][level_index, unit]),
                                   "target_offer_price": float(target_scores[unit]),
                                   "quote_generator": "space_relative_strategy_models",
                                   "quote_model_family": bundle.get("quote_model_family", "forest"),
                                   "price_lower_bound": price_limits[0],
                                   "price_upper_bound": price_limits[1],
                                   "history_age_days": float(history.iloc[unit].history_age_days),
                                   "history_count": int(history.iloc[unit].history_count),
                                   "baseline_score": float(history.iloc[unit].baseline_score),
                                   "baseline_source": str(history.iloc[unit].baseline_source),
                                   "baseline_training_observations": int(history.iloc[unit].baseline_training_observations),
                                   "cold_start": bool(history.iloc[unit].cold_start),
                                   "last_quote_date": str(history.iloc[unit].last_quote_date),
                                   "shape_projection_rmse_price": float(
                                       prediction["projection_rmse_price"][level_index, unit]),
                                   "shape_scale": float(prediction["projection"]["shape_scale"][level_index, unit]),
                                   "raw_shape_span_price": float(prediction["projection"]["raw_shape_span_price"][level_index, unit]),
                                   "final_shape_span_price": float(prediction["projection"]["final_shape_span_price"][level_index, unit]),
                                   "flat_due_to_price_bound": bool(prediction["projection"]["flat_due_to_price_bound"][level_index, unit]),
                                   "history_days": int(getattr(metadata, "observed_days", 0)),
                                   **adaptive_fields,
                                   **diagnostics})
                for segment_index, (start, end, price) in enumerate(segments, 1):
                    segment_rows.append({"scenario_id": scenario_id, "boundary_id": boundary_id,
                                         "reference_date": date, "quote_level": level,
                                         "unit_id": metadata.unit_id, "unit_name": metadata.unit_name,
                                         "members_name": getattr(metadata, "members_name", ""),
                                         "step_index": segment_index, "step_start_mw": start,
                                         "step_end_mw": end, "step_price": price,
                                         "time_begin": date + " 00:00:00",
                                         "time_end": (pd.Timestamp(date) + pd.Timedelta(days=1)).strftime("%Y-%m-%d 00:00:00")})
                    export_blocks.append((price, end - start))
            widths = highs - lows
            total_score = float(np.average(selected.mean(axis=1), weights=widths))
            # 仅供场景差异核查的单节点分段供给栈，不冒称网络SCUC/SCED。
            stack = sorted(export_blocks)
            cumulative = np.cumsum([width for _, width in stack])
            stack_prices = np.array([price for price, _ in stack])
            for hour in range(24):
                target = max(float(rt_space[hour] - lows.sum()), 0.)
                shortage = max(target - float(cumulative[-1]), 0.)
                marginal = np.nan if shortage > 1e-6 else float(stack_prices[min(np.searchsorted(cumulative, target), len(stack_prices) - 1)])
                hourly_rows.append({"scenario_id": scenario_id, "hour": hour + 1,
                                    "scenario_space_mw": rt_space[hour],
                                    "real_time_space_mw": rt_space[hour], "offer_start_sum_mw": lows.sum(),
                                    "offer_end_sum_mw": highs.sum(),
                                    "indicative_stack_price": marginal,
                                    "shortage_above_offer_end_mw": shortage,
                                    "space_below_offer_start_mw": max(float(lows.sum() - rt_space[hour]), 0.),
                                    "method": "single-node stack with all offer starts provisionally supplied; no UC/network/settlement"})
            manifest_rows.append({"scenario_id": scenario_id, "boundary_id": boundary_id,
                                  "boundary_output_mode": "day_ahead_centered",
                                  "boundary_weight": float(bundle["boundary_group_weights"][quantile_index]),
                                  "quote_boundary_input": "generated_day_ahead_scenario",
                                  "reference_date": date, "error_quantile": quantile,
                                  "relative_error": generated_error,
                                  "historical_quantile_error": float(error),
                                  "error_interval_index": int(boundary_diagnostic["interval_index"]),
                                  "error_interval_lower": boundary_diagnostic["interval_lower"],
                                  "error_interval_upper": boundary_diagnostic["interval_upper"],
                                  "quote_level": level,
                                  "quote_level_cn": label, "strategy_index": strategy_index,
                                  "quote_generator": "space_relative_strategy_models",
                                  "quote_model_family": bundle.get("quote_model_family", "forest"),
                                  "n_units": len(units), "offer_end_sum_mw": float(highs.sum()),
                                  "weighted_system_offer_price": total_score,
                                  "segmentation_mean_rmse_price": float(np.mean(rmses)),
                                  "da_space_mean_mw": float(da_space.mean()),
                                  "rt_space_mean_mw": float(rt_space.mean()),
                                  "quote_selection": selection, "probability": "not_assigned",
                                  "boundary_file": "boundary_scenarios.csv",
                                  "quote_file": "bid_scenarios.csv"})
        print(f"[场景] {boundary_id}区间模型，生成场景偏差{generated_error:.3%}，三套报价完成", flush=True)
    boundaries, bids = pd.DataFrame(boundary_rows), pd.DataFrame(segment_rows)
    scores, manifest = pd.DataFrame(score_rows), pd.DataFrame(manifest_rows)
    hourly = pd.DataFrame(hourly_rows)
    validations = validate_scenarios(boundaries, bids, scores, manifest, len(units), selection)
    if not all(validations.values()):
        raise AssertionError(f"场景校验失败：{validations}")
    for frame, name in ((boundaries, "boundary_scenarios.csv"), (bids, "bid_scenarios.csv"),
                        (scores, "unit_quote_summary.csv"), (manifest, "scenario_manifest.csv"),
                        (hourly, "indicative_supply_stack.csv")):
        write_csv(frame, destination / name)
    write_csv(pd.concat(history_rows, ignore_index=True), destination / "quote_history_state.csv")
    write_csv(classification_reference, destination / "quote_classification_reference.csv")
    write_csv(pd.DataFrame(missing_history_rows), destination / "quote_missing_history_sensitivity.csv")
    write_csv(pd.DataFrame(quote_condition_support), destination / "quote_condition_support.csv")
    write_csv(pd.DataFrame(boundary_checks), destination / "boundary_diagnostics.csv")
    write_csv(pd.DataFrame({"quantile": ERROR_QUANTILES, "relative_error": quantiles,
                            "strict_complete_days_only": strict_quantiles}), destination / "error_quantiles.csv")
    condition_ranges = scores.groupby(["unit_id", "unit_name", "quote_level"], as_index=False).agg(
        minimum_score=("weighted_offer_price", "min"), maximum_score=("weighted_offer_price", "max"))
    condition_ranges["error_condition_score_range"] = condition_ranges.maximum_score - condition_ranges.minimum_score
    write_csv(condition_ranges, destination / "quote_condition_sensitivity.csv")
    support = _feature_support(data)
    historical_groups = assign_error_intervals(data["errors"], bundle["interval_edges"])
    scenario_support = []
    for group, scenario in enumerate(scenarios_all):
        diagnostics = _feature_support(data, boundary=scenario,
                                       historical_indices=historical_groups == group, date=date)
        diagnostics.update(boundary_id=f"E{round(ERROR_QUANTILES[group] * 100):02d}",
                           interval_index=group,
                           input_role="generated_day_ahead_boundary_supplied_to_quote_model",
                           history_scope="within-group diagnostic subset; strategy models are trained across all five groups")
        scenario_support.append(diagnostics)
    audit = {"schema_version": 5, "checks": validations, "boundary_diagnostics": boundary_checks,
             "boundary_output_mode": "day_ahead_centered",
             "boundary_group_weights": np.asarray(bundle["boundary_group_weights"]).tolist(),
             "boundary_shrinkage": np.asarray(bundle["boundary_shrinkage"]).tolist(),
             "day_ahead_centering": ensemble_audit["centering"],
             "boundary_generation_method": "independent interval MW-response models, weighted common-bias removal, validation-calibrated contrasts, joint nonnegative scaling preserving the day-ahead center",
             "quote_boundary_input": "each quote model receives its generated day-ahead boundary scenario and the historical error condition",
             "column_semantics": "scenario_* are generated day-ahead-centered boundaries; real_time_* and NPZ rt are equal legacy aliases, not actual values or direct realtime forecasts",
             "interval_edges": np.asarray(bundle["interval_edges"]).tolist(),
             "interval_cdf_edges": [0., .15, .375, .625, .85, 1.],
             "prepared_signature": bundle.get("prepared_signature"),
             "source_fingerprints": bundle.get("source_fingerprints", {}),
             "reference_support": support, "generated_boundary_input_support": scenario_support,
             "quote_selection": selection,
             "quote_generator": "space_relative_strategy_models",
             "quote_model_family": bundle.get("quote_model_family", "forest"),
             "score_parameterization": "within_class_position",
             "quote_position_prior_policy": bundle["quote_position_prior_policy"],
             "quote_prior_family": bundle.get("quote_prior_family", "legacy"),
             "quote_generation_method": "space-and-unit conditional reference; chronological out-of-fold strategy labels; three strategy-specific full-curve estimators with shared error-group features",
             "strategy_threshold_quantiles": [1/3, 2/3],
             "strategy_definition": "relative to frozen same-space unit reference; reference excludes runtime quote history; class outputs are not quote quantiles",
             "strategy_boundary_semantics": "observed-price labels assign threshold ties to medium; generated strategy domains are closed, so low/high outputs exactly at thresholds are boundary representatives rather than strict class-interior samples",
             "n_quote_candidates_per_boundary": 0, "seed": config.get("seed", 20261104),
             "observed_price_envelope": price_limits,
             "quote_error_condition_sensitivity": {
                 "unit_level_pairs": len(condition_ranges),
                 "pairs_with_distinct_error_condition_scores": int(condition_ranges.error_condition_score_range.gt(1e-6).sum()),
                 "maximum_score_range_price": float(condition_ranges.error_condition_score_range.max()),
                 "median_score_range_price": float(condition_ranges.error_condition_score_range.median()),
                 "interpretation": "same available unit history; five error conditions supplied to three shared relative-strategy models"},
             "quote_error_condition_support": quote_condition_support,
             "negative_residual_space_hours": int(boundaries.real_time_space_mw.lt(0).sum()),
             "price_envelope_note": "observed historical range, not independent verification of market price limits",
             "segment_count_note": "5-10 configurable export approximation based on observed data; not independently verified market rule",
             "network_clearing_performed": False,
             "scenario_probability_note": "representative sensitivity levels; CDF locations do not imply equal-probability discrete scenarios",
             "quote_dependence_note": "all units share the low/medium/high rank; a pressure scenario, not a calibrated system joint probability sample",
             "boundary_constraint_note": "all five contrasts share each hour/component nonnegative shrinkage; their weighted center remains input DA; historical error bins are conditions and are not output-deviation constraints",
             "renewable_note": "renewable total only; no invented wind/solar split"}
    (destination / "validation.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    np.savez_compressed(destination / "scenario_arrays.npz", da=da, scenario=np.stack(realized),
                        boundary_weights=np.asarray(bundle["boundary_group_weights"]),
                        rt=np.stack(realized), rt_initial=np.stack(initial),
                        quote_grids=np.stack(selected_grids), units=units.unit_id.to_numpy(str))
    return {"boundaries": boundaries, "bids": bids, "scores": scores, "manifest": manifest,
            "hourly": hourly, "audit": audit, "rt": np.stack(realized), "rt_initial": np.stack(initial),
            "quote_grids": np.stack(selected_grids)}


def validate_scenarios(boundaries: pd.DataFrame, bids: pd.DataFrame, scores: pd.DataFrame,
                       manifest: pd.DataFrame, unit_count: int, selection: str) -> dict:
    """从最终待导出的表检查日级误差、联络线、报价范围、段连续和高低排序。"""
    expected_boundary_ids = {f"E{round(q * 100):02d}" for q in ERROR_QUANTILES}
    expected_scenarios = {f"{boundary}_{level}" for boundary in expected_boundary_ids for level, _, _ in QUOTE_LEVELS}
    checks = {"exactly_15_scenarios": len(manifest) == 15 and set(manifest.scenario_id) == expected_scenarios,
              "five_complete_boundaries": set(boundaries.boundary_id) == expected_boundary_ids
                  and boundaries.groupby("boundary_id").size().eq(24).all()
                  and all(set(group.hour) == set(range(1, 25)) for _, group in boundaries.groupby("boundary_id")),
              "full_unit_coverage": set(scores.scenario_id) == expected_scenarios
                  and len(scores) == 15 * unit_count
                  and not scores.duplicated(["scenario_id", "unit_id"]).any()
                  and scores.groupby("scenario_id").unit_id.nunique().eq(unit_count).all(),
              "nonnegative_generated_components": boundaries[[f"real_time_{c}_mw" for c in COMPONENTS[:3]]].ge(-1e-9).all().all(),
              "interconnector_identical": np.array_equal(boundaries.real_time_net_import_mw, boundaries.day_ahead_net_import_mw),
              "positive_segment_widths": (bids.step_end_mw > bids.step_start_mw).all(),
              "area_preserved": scores.area_score_error.max() < 1e-7,
              "finite_prices": np.isfinite(bids.step_price).all()}
    da_space = boundaries.day_ahead_load_mw - sum(boundaries[f"day_ahead_{c}_mw"] for c in COMPONENTS[1:])
    rt_space = boundaries.real_time_load_mw - sum(boundaries[f"real_time_{c}_mw"] for c in COMPONENTS[1:])
    checks["spaces_recomputed_from_components"] = np.allclose(da_space, boundaries.day_ahead_space_mw, rtol=0, atol=1e-7) and np.allclose(rt_space, boundaries.real_time_space_mw, rtol=0, atol=1e-7)
    checks["finite_boundary_components"] = np.isfinite(boundaries[[f"{kind}_{c}_mw" for kind in ("day_ahead", "real_time") for c in COMPONENTS]].to_numpy()).all()
    error_column = "generated_relative_error" if "generated_relative_error" in boundaries else "target_relative_error"
    checks["generated_error_recomputed"] = all(
        abs(group.real_time_space_mw.sum() / group.day_ahead_space_mw.sum() - 1 - group[error_column].iloc[0]) < 1e-9
        for _, group in boundaries.groupby("boundary_id"))
    centered = "boundary_output_mode" in boundaries and boundaries.boundary_output_mode.eq("day_ahead_centered").all()
    if "boundary_output_mode" in boundaries:
        checks["boundary_output_mode_consistent"] = centered
    if centered:
        grouped = boundaries.groupby("boundary_id", sort=True)
        weights = grouped.boundary_weight.first().to_numpy(float)
        values = np.stack([group.sort_values("hour")[[f"scenario_{c}_mw" for c in COMPONENTS]].to_numpy()
                           for _, group in grouped])
        reference = boundaries.loc[boundaries.boundary_id.eq("E05")].sort_values("hour")
        reference_values = reference[[f"day_ahead_{c}_mw" for c in COMPONENTS]].to_numpy()
        checks["historical_group_weights_valid"] = (
            np.isfinite(weights).all() and (weights > 0).all() and abs(weights.sum() - 1) < 1e-10
            and grouped.boundary_weight.nunique().eq(1).all())
        checks["weighted_scenario_center_equals_day_ahead"] = np.allclose(
            np.einsum("g,ghc->hc", weights, values), reference_values, rtol=0, atol=1e-7)
        checks["generated_and_legacy_boundary_aliases_match"] = all(
            np.allclose(boundaries[f"scenario_{c}_mw"], boundaries[f"real_time_{c}_mw"], rtol=0, atol=1e-9)
            for c in (*COMPONENTS, "space"))
        checks["same_day_ahead_input_for_all_groups"] = all(np.allclose(
            group.sort_values("hour")[[f"day_ahead_{c}_mw" for c in COMPONENTS]].to_numpy(),
            reference_values, rtol=0, atol=1e-9) for _, group in grouped)
        checks["historical_condition_representatives_in_intervals"] = all(
            (pd.isna(group.error_interval_lower.iloc[0]) or group.historical_quantile_error.iloc[0] >= group.error_interval_lower.iloc[0])
            and (pd.isna(group.error_interval_upper.iloc[0]) or group.historical_quantile_error.iloc[0] <= group.error_interval_upper.iloc[0])
            for _, group in grouped)
    elif "generated_relative_error" in boundaries:
        interval_checks = []
        for _, group in boundaries.groupby("boundary_id"):
            value = float(group.real_time_space_mw.sum() / group.day_ahead_space_mw.sum() - 1)
            lower, upper = group.error_interval_lower.iloc[0], group.error_interval_upper.iloc[0]
            interval_checks.append((pd.isna(lower) or value >= lower - 1e-9)
                                   and (pd.isna(upper) or value <= upper + 1e-9))
        checks["generated_error_in_assigned_interval"] = all(interval_checks)
    # 四张输出表必须指向同一个场景条件；只校验各表自身数值会漏掉错误关联。
    def matches_scenario_id(frame: pd.DataFrame) -> bool:
        required = {"scenario_id", "boundary_id", "quote_level"}
        return required.issubset(frame.columns) and bool(
            frame.scenario_id.eq(frame.boundary_id + "_" + frame.quote_level).all())
    checks["scenario_metadata_matches_ids"] = all(matches_scenario_id(frame) for frame in (manifest, bids, scores))
    boundary_groups = dict(tuple(boundaries.groupby("boundary_id", sort=False)))
    manifest_matches = []
    required_manifest = {"relative_error", "n_units", "weighted_system_offer_price", "da_space_mean_mw", "rt_space_mean_mw"}
    if required_manifest.issubset(manifest.columns):
        for row in manifest.itertuples(index=False):
            boundary = boundary_groups.get(row.boundary_id)
            quote = scores.loc[scores.scenario_id.eq(row.scenario_id)]
            if boundary is None or quote.empty:
                manifest_matches.append(False)
                continue
            widths = quote.qmax_mw.to_numpy() - quote.qmin_mw.to_numpy()
            system_price = np.average(quote.weighted_offer_price, weights=widths) if widths.sum() > 0 else np.nan
            manifest_matches.append(
                np.allclose(boundary[error_column], row.relative_error, rtol=0, atol=1e-10)
                and row.n_units == quote.unit_id.nunique()
                and abs(row.weighted_system_offer_price - system_price) < 1e-7
                and abs(row.da_space_mean_mw - boundary.day_ahead_space_mw.mean()) < 1e-7
                and abs(row.rt_space_mean_mw - boundary.real_time_space_mw.mean()) < 1e-7)
    checks["manifest_recomputed_from_boundary_and_quotes"] = len(manifest_matches) == 15 and all(manifest_matches)
    checks["segments_contiguous"] = all(np.allclose(group.step_start_mw.to_numpy()[1:], group.step_end_mw.to_numpy()[:-1], rtol=0, atol=1e-8)
                                         for _, group in bids.groupby(["scenario_id", "unit_id"], sort=False))
    checks["prices_nondecreasing"] = all((np.diff(group.step_price) >= -1e-8).all()
                                         for _, group in bids.groupby(["scenario_id", "unit_id"], sort=False))
    quote_groups = {key: group for key, group in bids.groupby(["scenario_id", "unit_id"], sort=False)}
    summary_keys = set(zip(scores.scenario_id, scores.unit_id))
    checks["bid_summary_coverage_matches"] = set(quote_groups) == summary_keys
    matches = []
    for row in scores.itertuples(index=False):
        group = quote_groups.get((row.scenario_id, row.unit_id))
        if group is None or group.empty:
            matches.append(False)
            continue
        widths = group.step_end_mw.to_numpy() - group.step_start_mw.to_numpy()
        integral_score = float(widths @ group.step_price.to_numpy() / (row.qmax_mw - row.qmin_mw))
        matches.append(abs(group.step_start_mw.iloc[0] - row.qmin_mw) < 1e-7
                       and abs(group.step_end_mw.iloc[-1] - row.qmax_mw) < 1e-7
                       and abs(integral_score - row.weighted_offer_price) < 1e-7
                       and len(group) == row.segment_count
                       and list(group.step_index) == list(range(1, len(group) + 1)))
    checks["exported_area_range_and_segment_count_match"] = all(matches)
    if "target_offer_price" in scores:
        checks["curve_mean_matches_strategy_target"] = bool(
            np.isfinite(scores.target_offer_price).all()
            and np.allclose(scores.weighted_offer_price, scores.target_offer_price,
                            rtol=0, atol=1e-7))
        checks["quote_strategy_labels_match"] = bool(scores.strategy_label.eq(scores.quote_level).all())
        lower, upper = scores.strategy_lower_threshold, scores.strategy_upper_threshold
        reference = scores.reference_offer_price
        price = scores.weighted_offer_price
        domain = ((scores.quote_level.eq("low") & price.le(lower + 1e-7))
                  | (scores.quote_level.eq("medium") & price.ge(lower - 1e-7) & price.le(upper + 1e-7))
                  | (scores.quote_level.eq("high") & price.ge(upper - 1e-7)))
        checks["quote_strategy_domain_membership_matches"] = bool(
            np.isfinite(scores[["reference_offer_price", "strategy_lower_threshold", "strategy_upper_threshold"]]).all().all()
            and lower.le(reference + 1e-7).all() and reference.le(upper + 1e-7).all()
            and domain.all()
            and np.allclose(scores.relative_deviation_price, price - reference, rtol=0, atol=1e-7))
        checks["quote_strategy_reference_shared_within_boundary_unit"] = bool(
            scores.groupby(["boundary_id", "unit_id"])[
                ["reference_offer_price", "strategy_lower_threshold", "strategy_upper_threshold"]]
            .agg(lambda s: s.max() - s.min()).le(1e-7).all().all())
        if "strategy_position" in scores:
            if "position_prior_policy" in scores:
                checks["quote_position_policy_consistent"] = bool(
                    scores.position_prior_policy.nunique(dropna=False) == 1
                    and scores.position_prior_policy.isin(POSITION_PRIOR_POLICIES).all())
            if "position_fusion_mode" in scores:
                checks["quote_position_fusion_mode_consistent"] = bool(
                    scores.position_fusion_mode.nunique(dropna=False) == 1
                    and scores.position_fusion_mode.isin(("hierarchical_fixed", "independent_mse", "correlated_mse",
                                                         "recent_correlated_mse", "recent_mae_grid")).all())
            position = scores.strategy_position
            domain_low, domain_high = scores.strategy_domain_lower, scores.strategy_domain_upper
            checks["quote_position_bounded_by_construction"] = bool(
                np.isfinite(scores[["strategy_position", "strategy_position_model", "strategy_position_prior",
                                    "strategy_domain_lower", "strategy_domain_upper"]]).all().all()
                and scores[["strategy_position", "strategy_position_model", "strategy_position_prior"]]
                .ge(-1e-10).all().all()
                and scores[["strategy_position", "strategy_position_model", "strategy_position_prior"]]
                .le(1. + 1e-10).all().all()
                and np.allclose(scores.target_offer_price,
                                domain_low + position * (domain_high - domain_low), rtol=0, atol=1e-7))
            position_weight = scores.get("position_model_weight", scores.strategy_support_weight)
            checks["quote_position_support_blend_matches"] = bool(
                np.isfinite(position_weight).all() and position_weight.between(0., 1.).all()
                and np.allclose(position, position_weight * scores.strategy_position_model
                + (1. - position_weight) * scores.strategy_position_prior, rtol=0, atol=1e-10))
            checks["quote_no_posthoc_class_clipping"] = bool(
                np.allclose(scores.raw_target_offer_price, scores.target_offer_price, rtol=0, atol=1e-10)
                and scores.class_target_adjustment_price.abs().le(1e-10).all())
            checks["quote_position_domains_match_class"] = bool(
                np.allclose(domain_low, np.where(scores.quote_level.eq("low"), scores.price_lower_bound,
                            np.where(scores.quote_level.eq("medium"), lower, upper)), rtol=0, atol=1e-7)
                and np.allclose(domain_high, np.where(scores.quote_level.eq("high"), scores.price_upper_bound,
                            np.where(scores.quote_level.eq("medium"), upper, lower)), rtol=0, atol=1e-7)
                and np.array_equal(scores.strategy_domain_degenerate.to_numpy(bool),
                                   (domain_high - domain_low).le(1e-8).to_numpy()))
            if "strategy_latest_compatible" in scores:
                compatible = scores.strategy_latest_compatible.astype(bool)
                latest = scores.latest_quote_offer_price
                latest_class = np.where(latest < lower - 1e-8, "low",
                                        np.where(latest > upper + 1e-8, "high", "medium"))
                # CSV rounding can move exact boundary equality by machine precision.
                eligible = (np.isfinite(latest) & scores.history_count.gt(0) & ~scores.cold_start.astype(bool)
                            & scores.quote_level.eq(latest_class) & (domain_high - domain_low).gt(1e-8))
                definitely_inside = latest.gt(domain_low + 1e-7) & latest.lt(domain_high - 1e-7)
                possibly_inside = latest.ge(domain_low - 1e-7) & latest.le(domain_high + 1e-7)
                checks["quote_recent_prior_compatibility_matches"] = bool(
                    (eligible & definitely_inside).le(compatible).all()
                    and compatible.le(eligible & possibly_inside).all()
                    and np.allclose(scores.loc[compatible, "strategy_latest_position"],
                                    ((latest - domain_low) / (domain_high - domain_low))[compatible],
                                    rtol=0, atol=1e-8)
                    and scores.loc[~compatible, "strategy_latest_position"].isna().all())
                expected_prior = np.where(compatible, scores.strategy_latest_position,
                                          scores.strategy_position_fitted_prior)
                expected_source = np.where(compatible, "compatible_latest_quote",
                                           scores.strategy_fitted_position_prior_source)
                adaptive = ("position_prior_policy" in scores
                            and scores.position_prior_policy.eq(ADAPTIVE_POSITION_PRIOR_POLICY).all())
                if adaptive:
                    checks["quote_hierarchical_prior_reconstructs"] = bool(np.allclose(
                        scores.strategy_position_prior,
                        scores.hierarchical_own_weight * scores.hierarchical_own_mean
                        + (1.-scores.hierarchical_own_weight) * scores.hierarchical_group_mean,
                        rtol=0, atol=1e-10))
                    if scores.position_fusion_mode.eq("hierarchical_fixed").all():
                        checks["quote_hierarchical_fixed_weight_matches"] = bool(np.allclose(
                            scores.position_model_weight, scores.strategy_support_weight, rtol=0, atol=1e-10))
                    if scores.position_fusion_mode.ne("hierarchical_fixed").any():
                        from adaptive_prior import fusion_weight
                        supported = scores.risk_ml_mse.notna() & scores.risk_prior_mse.notna()
                        valid = scores.loc[supported]
                        expected = fusion_weight(valid.risk_ml_mse, valid.risk_prior_mse, valid.risk_cross,
                                                 mode=str(valid.position_fusion_mode.iloc[0])) if len(valid) else []
                        checks["quote_risk_weight_reconstructs"] = bool(
                            np.allclose(valid.position_model_weight, expected, rtol=0, atol=1e-10)
                            and scores.loc[~supported, "position_model_weight"].eq(0.).all())
                else:
                    checks["quote_recent_prior_applied_without_clipping"] = bool(
                        np.isfinite(scores.strategy_position_fitted_prior).all()
                        and scores.strategy_position_fitted_prior.between(-1e-10, 1. + 1e-10).all()
                        and np.allclose(scores.strategy_position_prior, expected_prior, rtol=0, atol=1e-10)
                        and scores.strategy_position_prior_source.eq(expected_source).all())
                if ("position_prior_policy" in scores
                        and scores.position_prior_policy.eq(RECENT_ADAPTIVE_POSITION_PRIOR_POLICY).all()):
                    from adaptive_prior import fusion_weight
                    supported = scores.recent_risk_ml_mse.notna() & scores.recent_risk_prior_mse.notna()
                    valid = scores.loc[supported]
                    expected = valid.strategy_support_weight.to_numpy(float).copy()
                    if len(valid) and scores.position_fusion_mode.eq("recent_correlated_mse").all():
                        expected = fusion_weight(valid.recent_risk_ml_mse, valid.recent_risk_prior_mse,
                                                 valid.recent_risk_cross, mode="correlated_mse")
                    elif len(valid):
                        expected = _recent_mae_readback_weights(valid)
                    checks["quote_recent_risk_weight_reconstructs"] = bool(
                        np.allclose(valid.position_model_weight, expected, rtol=0, atol=1e-10)
                        and np.allclose(scores.loc[~supported, "position_model_weight"],
                                        scores.loc[~supported, "strategy_support_weight"], rtol=0, atol=1e-10))
                    risk_date = pd.to_datetime(valid.recent_risk_last_day, unit="D", origin="unix")
                    run_date = pd.to_datetime(valid.scenario_id.map(manifest.set_index("scenario_id").reference_date))
                    checks["quote_recent_risk_strictly_precedes_target"] = bool((risk_date < run_date).all())
        bounds_ok = []
        for row in scores.itertuples(index=False):
            group = quote_groups.get((row.scenario_id, row.unit_id))
            bounds_ok.append(group is not None and bool(
                group.step_price.between(row.price_lower_bound - 1e-8,
                                         row.price_upper_bound + 1e-8).all()))
        checks["quote_prices_within_trained_bounds"] = all(bounds_ok)
        history_available = scores.history_count.gt(0)
        history_dates = pd.to_datetime(scores.loc[history_available, "last_quote_date"], errors="coerce")
        reference_dates = manifest.set_index("scenario_id").reference_date
        targets = pd.to_datetime(scores.loc[history_available, "scenario_id"].map(reference_dates))
        checks["quote_history_strictly_precedes_reference_day"] = bool(
            history_dates.notna().all() and (history_dates < targets).all()
            and scores.loc[history_available, "history_age_days"].ge(1).all())
    if selection == "unit_levels" and checks["scenario_metadata_matches_ids"]:
        pivot = scores.pivot(index=["boundary_id", "unit_id"], columns="quote_level", values="weighted_offer_price")
        checks["unit_low_medium_high_ordered"] = ((pivot.low <= pivot.medium + 1e-8) & (pivot.medium <= pivot.high + 1e-8)).all()
    elif selection == "unit_levels":
        checks["unit_low_medium_high_ordered"] = False
    return {key: bool(value) for key, value in checks.items()}


def generate_independent_control(source_dir: Path, output_dir: Path) -> dict:
    """冻结同一报价器，仅以原始日前边界、误差0生成一次报价供五边界共用。

    这是检验边界—报价条件关联的独立组合对照，不替换正式条件场景。
    仅推理与分段，无训练、测试选型或目标日实际值读取。
    """
    import gc
    import hashlib
    import shutil
    import joblib
    from experiment_residual_low_rank import predict_residual_levels

    source, output = Path(source_dir).resolve(), Path(output_dir).resolve()
    if (output / 'generation_summary.json').exists():
        raise FileExistsError('Independent control already exists; preserve the completed evidence')
    task = Path(__file__).resolve().parents[1]

    def fingerprint(path):
        with Path(path).open('rb') as stream:
            return hashlib.file_digest(stream, 'sha256').hexdigest()

    selection = json.loads((source / 'selection.json').read_text(encoding='utf-8-sig'))
    production = json.loads((source / 'production_audit.json').read_text(encoding='utf-8-sig'))
    if selection['selected_method'] != production['selected_method']:
        raise ValueError('Selected method and scenario production metadata differ')
    mean_path = task / 'outputs/adaptive_revision/models/model_bundle.joblib'
    adapter_path = source / 'models/residual_adapter.joblib'
    if fingerprint(mean_path) != production['source_bundle_sha256']:
        raise ValueError('The frozen mean model has changed')
    boundary_path = source / 'scenarios/boundary_scenarios.csv'
    manifest_path = source / 'scenarios/scenario_manifest.csv'
    forecast_path = source / 'prepared/reference_day_ahead.csv'
    forecast = pd.read_csv(forecast_path, encoding='utf-8-sig').sort_values('hour')
    manifest = pd.read_csv(manifest_path, encoding='utf-8-sig')
    if len(forecast) != 24 or forecast.hour.tolist() != list(range(1, 25)) or manifest.reference_date.nunique() != 1:
        raise ValueError('Expected a single complete day and 15 existing scenario combinations')
    date = str(manifest.reference_date.iloc[0])
    if set(forecast.date.astype(str)) != {date}:
        raise ValueError('Day-ahead input date differs from scenario date')
    da = forecast[['da_load', 'da_hydro', 'da_renewable', 'da_net_import']].to_numpy(float)
    print('[独立组合] 读取冻结均价模型与秩8残差适配器', flush=True)
    bundle, adapter = joblib.load(mean_path), joblib.load(adapter_path)
    if adapter['source_bundle_sha256'] != fingerprint(mean_path):
        raise ValueError('Residual adapter and mean model do not match')
    prediction = predict_residual_levels(bundle, adapter, da, date, error=0., horizon=1)
    units = bundle['units'].copy()
    price_bounds = tuple(map(float, bundle['quote_price_bounds']))
    group = int(assign_error_intervals([0.], bundle['interval_edges'])[0])
    config = json.loads((source / 'effective_config.json').read_text(encoding='utf-8-sig'))
    del bundle, adapter
    gc.collect()
    curves = np.asarray(prediction['curves'], float)
    qmin, qmax = np.asarray(prediction['qmin'], float), np.asarray(prediction['qmax'], float)
    means = np.asarray(prediction['target_scores'], float)
    if curves.shape != (3, len(units), 64) or qmin.shape != (3, len(units)) or qmax.shape != qmin.shape:
        raise ValueError('Unexpected prediction shape')
    if (not np.isfinite(curves).all() or np.min(np.diff(curves, axis=2)) < -1e-8
            or not np.all(qmax > qmin) or np.min(curves) < price_bounds[0]-1e-7
            or np.max(curves) > price_bounds[1]+1e-7
            or not np.allclose(curves.mean(2), means, atol=1e-7, rtol=0)):
        raise ValueError('Frozen control curves violate shape, price or mean constraints')
    if not (np.all(means[0] <= means[1]+1e-7) and np.all(means[1] <= means[2]+1e-7)):
        raise ValueError('Requested low/medium/high means are not ordered')
    parts, summary = [], []
    segment_cache = {}
    for level_index, (level, _, _) in enumerate(QUOTE_LEVELS):
        for unit_index, unit in enumerate(units.itertuples(index=False)):
            segments, diagnostic = fit_segments(curves[level_index, unit_index], qmin[level_index, unit_index],
                qmax[level_index, unit_index], max_segments=int(config['max_segments']),
                min_segments=int(config['min_segments']), tolerance=float(config['segmentation_tolerance']))
            segment_cache[(level, str(unit.unit_id))] = (segments, diagnostic)
    for row in manifest.itertuples(index=False):
        level_index = next(i for i, level in enumerate(QUOTE_LEVELS) if level[0] == row.quote_level)
        for unit_index, unit in enumerate(units.itertuples(index=False)):
            segments, diagnostic = segment_cache[(row.quote_level, str(unit.unit_id))]
            for step, (start, end, price) in enumerate(segments, 1):
                parts.append(dict(scenario_id=row.scenario_id, boundary_id=row.boundary_id,
                    reference_date=date, quote_level=row.quote_level, unit_id=str(unit.unit_id),
                    unit_name=unit.unit_name, members_name=getattr(unit, 'members_name', ''), step_index=step,
                    step_start_mw=start, step_end_mw=end, step_price=price,
                    time_begin=f'{date} 00:00:00', time_end=f'{(pd.Timestamp(date)+pd.Timedelta(days=1)).date()} 00:00:00'))
            summary.append(dict(scenario_id=row.scenario_id, boundary_id=row.boundary_id, quote_level=row.quote_level,
                unit_id=str(unit.unit_id), unit_name=unit.unit_name, qmin_mw=float(qmin[level_index, unit_index]),
                qmax_mw=float(qmax[level_index, unit_index]), weighted_offer_price=float(means[level_index, unit_index]),
                quote_condition_error=0., quote_condition_error_group=group, **diagnostic))
    quotes, scores = pd.DataFrame(parts), pd.DataFrame(summary)
    # Independent means and endpoints are equal across all boundary conditions by construction.
    if scores.groupby(['unit_id', 'quote_level'])[['qmin_mw', 'qmax_mw', 'weighted_offer_price']].nunique().gt(1).any().any():
        raise AssertionError('Independent control varies with boundary conditions')
    destination = output / 'scenarios'
    destination.mkdir(parents=True, exist_ok=True)
    for name in ('unit_registry.csv', 'quote_history.csv', 'reference_day_ahead.csv'):
        (output / 'prepared').mkdir(exist_ok=True)
        shutil.copy2(source / 'prepared' / name, output / 'prepared' / name)
    shutil.copy2(boundary_path, destination / boundary_path.name)
    manifest['quote_boundary_input'] = 'original_day_ahead_fixed_across_five_boundaries'
    manifest['quote_condition_error'] = 0.
    manifest['quote_condition_error_group'] = group
    manifest['selected_method'] = selection['selected_method']
    manifest['control_design'] = 'independent_boundary_quote_combination'
    for index, row in manifest.iterrows():
        part = scores.loc[scores.scenario_id.eq(row.scenario_id)]
        width = part.qmax_mw-part.qmin_mw
        manifest.loc[index, 'weighted_system_offer_price'] = np.average(part.weighted_offer_price, weights=width)
        manifest.loc[index, 'offer_end_sum_mw'] = part.qmax_mw.sum()
        manifest.loc[index, 'segmentation_mean_rmse_price'] = part.grid_fit_rmse_price.mean()
    write_csv(quotes, destination / 'bid_scenarios.csv')
    write_csv(scores, destination / 'unit_quote_summary.csv')
    write_csv(manifest, destination / 'scenario_manifest.csv')
    np.savez_compressed(destination / 'fixed_quote_arrays.npz', curves=curves, qmin=qmin, qmax=qmax,
                        unit_id=units.unit_id.astype(str).to_numpy(dtype=str), levels=np.array(['low', 'medium', 'high']))
    saved = pd.read_csv(destination / 'bid_scenarios.csv', encoding='utf-8-sig', dtype={'unit_id': str})
    max_mean_error, identical = 0., True
    for (identifier, level), part in saved.groupby(['unit_id', 'quote_level'], sort=False):
        reference = None
        for _, group_rows in part.groupby('boundary_id', sort=False):
            array = group_rows.sort_values('step_index')[['step_start_mw', 'step_end_mw', 'step_price']].to_numpy(float)
            if reference is None:
                reference = array
            else:
                identical &= np.array_equal(reference, array)
            exported_mean = np.sum((array[:, 1]-array[:, 0])*array[:, 2])/(array[-1, 1]-array[0, 0])
            target = scores.loc[scores.unit_id.eq(identifier) & scores.quote_level.eq(level), 'weighted_offer_price'].iloc[0]
            max_mean_error = max(max_mean_error, abs(exported_mean-target))
    evidence = dict(selected_method=selection['selected_method'], control_design='independent_boundary_quote_combination',
        source_dir=str(source), n_scenarios=len(manifest), n_quote_rows=len(scores), reference_date=date,
        quote_condition_error=0., quote_condition_error_group=group, horizon=1,
        boundary_csv_identical_to_joint=fingerprint(boundary_path)==fingerprint(destination / boundary_path.name),
        quote_segments_identical_across_boundaries=bool(identical), max_export_mean_error_price=float(max_mean_error),
        source_bundle_sha256=fingerprint(mean_path), residual_adapter_sha256=fingerprint(adapter_path),
        source_inputs_sha256={str(p.relative_to(task)): fingerprint(p) for p in
            [boundary_path, manifest_path, forecast_path, source/'production_audit.json', source/'selection.json']},
        model_retrained=False, target_day_actual_used=False, joint_probabilities_assigned=False,
        isolation='Same generator and history; joint varies quote boundary and specified error, control fixes both at original DA and zero error')
    if not identical or max_mean_error > 1e-7 or len(scores) != 1170 or not evidence['boundary_csv_identical_to_joint']:
        raise AssertionError('Independent scenario readback failed')
    for name in ('generation_summary.json', 'production_audit.json'):
        (output / name).write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(evidence, ensure_ascii=False, indent=2), flush=True)
    return evidence


if __name__ == '__main__':
    import argparse
    cli = argparse.ArgumentParser(description='冻结条件报价器的独立组合对照；正式生成沿用run_pipeline入口')
    cli.add_argument('--independent-control', action='store_true', required=True)
    cli.add_argument('--source-dir', type=Path, default=Path(__file__).resolve().parents[1] / 'outputs/residual_low_rank_revision')
    cli.add_argument('--output-dir', type=Path, default=Path(__file__).resolve().parents[1] / 'outputs/residual_independent_control')
    arguments = cli.parse_args()
    generate_independent_control(arguments.source_dir, arguments.output_dir)


