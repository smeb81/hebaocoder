"""按时间验证并训练边界、完整报价曲线模型。

本模块按五个互斥误差区间训练监督模型，并把跨组共同偏差从边界响应中移除。
五组边界以日前曲线为逐小时概率加权中心；历史误差区间只定义训练条件，
不要求新场景仍落在原历史误差区间。报价按同竞价空间相对策略分类，三个策略模型跨误差组共享。
"""
from __future__ import annotations

import gc
import hashlib
import copy
from typing import Any

import numpy as np
import pandas as pd
from sklearn.decomposition import PCA
from sklearn.ensemble import ExtraTreesRegressor, HistGradientBoostingRegressor
from sklearn.isotonic import isotonic_regression
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits


COMPONENTS = ("load", "hydro", "renewable", "net_import")


def compute_data_signature(data: dict) -> str:
    """校验预处理数组与模型的绑定关系，顺序变化也必须触发重新训练。"""
    digest = hashlib.sha256()
    def add_text(name: str, values: Any) -> None:
        digest.update(name.encode("utf-8") + b"\0")
        for value in values:
            encoded = str(value).encode("utf-8")
            digest.update(len(encoded).to_bytes(8, "little") + encoded)
    def add_numbers(name: str, values: Any) -> None:
        value = np.asarray(values, dtype="<f8", order="C")
        digest.update(name.encode("utf-8") + str(value.shape).encode("ascii") + value.tobytes())
    add_text("boundary_dates", data["boundary_dates"])
    for name in ("da", "rt", "errors", "bid_curves"):
        add_numbers(name, data[name])
    for field in ("bid_id", "date", "unit_id"):
        add_text("bids." + field, data["bids"][field])
    for field in ("qmin", "qmax"):
        add_numbers("bids." + field, data["bids"][field])
    add_text("units.unit_id", data["units"].unit_id)
    for field in ("qmax", "qmin_min", "qmin_max"):
        if field in data["units"]:
            add_numbers("units." + field, data["units"][field])
    add_text("reference_date", [data.get("reference_date", "")])
    add_numbers("reference_da", data.get("reference_da", []))
    add_numbers("daily_imputed", data.get("daily_imputed", []))
    add_numbers("rt_observed_mask", data.get("rt_observed_mask", []))
    add_text("split_labels", data.get("split_labels", []))
    add_text("daily_source_max_timestamps", data.get("daily_source_max_timestamps", []))
    if "quote_history" in data:
        history = data["quote_history"]
        for field in ("date", "unit_id"):
            add_text("quote_history." + field, history[field])
        for field in ("qmin", "qmax"):
            add_numbers("quote_history." + field, history[field])
        add_numbers("quote_history_curves", data["quote_history_curves"])
        add_text("quote_history_bid_ids", data.get("quote_history_bid_ids", []))
    return digest.hexdigest()


def feature_names() -> list[str]:
    """与 make_features 的列顺序保持一致，便于复现模型输入。"""
    names = [f"da_{name}_h{hour:02d}" for hour in range(24) for name in COMPONENTS]
    names += [f"da_{name}_{stat}" for name in COMPONENTS
              for stat in ("mean", "min", "max", "std")]
    names += [f"da_space_{stat}" for stat in ("mean", "min", "max", "std", "max_ramp")]
    return names + ["year_sin", "year_cos", "week_sin", "week_cos", "weekend"]


def make_features(da: np.ndarray, dates: Any) -> np.ndarray:
    """把日前24小时四项曲线、日内统计量和周期日历编码为数值特征。"""
    da = np.asarray(da, dtype=float)
    if da.ndim == 2:
        da = da[None, ...]
    if da.shape[1:] != (24, 4):
        raise ValueError(f"日前边界应为(N,24,4)，得到 {da.shape}")
    if isinstance(dates, (str, pd.Timestamp)):
        dates = [dates]
    dates = pd.DatetimeIndex(pd.to_datetime(dates))
    if len(dates) != len(da) or not np.isfinite(da).all():
        raise ValueError("日前日期数量不一致或含非有限数值")
    summaries = np.stack((da.mean(1), da.min(1), da.max(1), da.std(1)), axis=-1)
    space = da[:, :, 0] - da[:, :, 1:].sum(2)
    space_summary = np.column_stack((space.mean(1), space.min(1), space.max(1),
                                     space.std(1), np.abs(np.diff(space, axis=1)).max(1)))
    year_angle = 2 * np.pi * (dates.dayofyear.to_numpy() - 1) / 365.25
    week_angle = 2 * np.pi * dates.dayofweek.to_numpy() / 7
    calendar = np.column_stack((np.sin(year_angle), np.cos(year_angle),
                                 np.sin(week_angle), np.cos(week_angle),
                                 dates.dayofweek.to_numpy() >= 5))
    return np.column_stack((da.reshape(len(da), -1), summaries.reshape(len(da), -1),
                            space_summary, calendar)).astype(np.float32)


def _forest(settings: dict, leaf: int) -> ExtraTreesRegressor:
    return ExtraTreesRegressor(
        n_estimators=int(settings.get("n_estimators", 160)),
        min_samples_leaf=int(leaf), max_features=float(settings.get("max_features", 0.85)),
        max_leaf_nodes=settings.get("max_leaf_nodes"),
        random_state=int(settings.get("seed", 20261104)),
        n_jobs=int(settings.get("n_jobs", 4)),
    )


def _fit_boundary(x: np.ndarray, residual: np.ndarray, settings: dict, leaf: int) -> dict:
    scale = StandardScaler().fit(residual)
    model = _forest(settings, leaf).fit(x, scale.transform(residual))
    return {"model": model, "scale": scale}


def _boundary_residual(model: dict, x: np.ndarray) -> np.ndarray:
    return model["scale"].inverse_transform(model["model"].predict(x))


def _boundary_metrics(actual: np.ndarray, predicted: np.ndarray,
                      dates: np.ndarray, strict: np.ndarray) -> dict:
    def evaluate(mask: np.ndarray) -> dict:
        if not mask.any():
            return {"n_days": 0, "note": "无未插补的完整测试日"}
        difference = predicted[mask] - actual[mask]
        actual_space = actual[mask, :, 0] - actual[mask, :, 1:].sum(2)
        predicted_space = predicted[mask, :, 0] - predicted[mask, :, 1:].sum(2)
        return {"n_days": int(mask.sum()), "start": str(dates[mask][0]),
                "end": str(dates[mask][-1]),
                "component_mae_mw": dict(zip(COMPONENTS, map(float, np.abs(difference).mean((0, 1))))),
                "space_hourly_mae_mw": float(np.abs(predicted_space - actual_space).mean()),
                "space_daily_mean_mae_mw": float(np.abs(predicted_space.mean(1) - actual_space.mean(1)).mean())}
    return {"all_test": evaluate(np.ones(len(dates), bool)),
            "strict_nonimputed": evaluate(strict)}


def _fit_quotes(x: np.ndarray, curves: np.ndarray, qmin: np.ndarray, qmax: np.ndarray,
                refmax: np.ndarray, settings: dict, leaf: int) -> dict:
    # PCA与输出标准化均只在当次训练块拟合，验证、测试数据不参与拟合。
    n_components = max(1, min(int(settings.get("pca_components", 8)),
                               curves.shape[1], len(curves) - 1))
    pca = PCA(n_components=n_components, svd_solver="full").fit(curves)
    target = np.column_stack((pca.transform(curves), qmin / refmax, qmax / refmax))
    scale = StandardScaler().fit(target)
    model = _forest(settings, leaf).fit(x, scale.transform(target))
    return {"model": model, "pca": pca, "scale": scale,
            "pca_components": n_components,
            "pca_explained_variance": float(pca.explained_variance_ratio_.sum())}


def _quote_prediction(model: dict, x: np.ndarray, refmax: np.ndarray) -> tuple:
    target = model["scale"].inverse_transform(model["model"].predict(x))
    k = model["pca_components"]
    curves = model["pca"].inverse_transform(target[:, :k])
    qmin, qmax = target[:, k] * refmax, target[:, k + 1] * refmax
    # PCA重构可能引入很小的逆序；仅做单调投影，不在此臆定市场价格上下限。
    for index in range(len(curves)):
        curves[index] = isotonic_regression(curves[index], increasing=True)
    qmax = np.maximum(qmax, 1e-6)
    qmin = np.clip(qmin, 0, qmax * (1 - 1e-6))
    return curves, qmin, qmax


def _lag_states(bids: pd.DataFrame, curves: np.ndarray, units: pd.DataFrame,
                horizon: int = 1, targets: pd.DataFrame | None = None) -> tuple:
    """只检索目标日期减horizon之前的报价；返回状态特征、历史基准和实际陈旧天数。

    冷启动机组使用当时已经公开的全系统历史平均价格形状和申报比例，不读取当前
    或未来报价。horizon=26用于检查参考日前26天无法获得新报价时的可用性。
    """
    targets = bids if targets is None else targets
    target_days = pd.to_datetime(targets.date).to_numpy(dtype="datetime64[D]").astype(np.int64)
    source_days = pd.to_datetime(bids.date).to_numpy(dtype="datetime64[D]").astype(np.int64)
    capacities = dict(zip(units.unit_id.astype(str), units.qmax.astype(float)))
    target_caps = np.array([capacities[str(unit)] for unit in targets.unit_id])
    source_caps = np.array([capacities[str(unit)] for unit in bids.unit_id])
    qmin_src, qmax_src = bids.qmin.to_numpy(float), bids.qmax.to_numpy(float)
    order = np.argsort(source_days, kind="stable")
    prior_count = np.searchsorted(source_days[order], target_days - horizon, side="right")
    sums = np.vstack((np.zeros((1, curves.shape[1])), np.cumsum(curves[order], axis=0)))
    base_curves = sums[prior_count] / np.maximum(prior_count[:, None], 1)
    ratio_min = np.r_[0, np.cumsum((qmin_src / source_caps)[order])]
    ratio_max = np.r_[0, np.cumsum((qmax_src / source_caps)[order])]
    base_min = np.where(prior_count > 0, ratio_min[prior_count] / np.maximum(prior_count, 1), 0.3) * target_caps
    base_max = np.where(prior_count > 0, ratio_max[prior_count] / np.maximum(prior_count, 1), 1.0) * target_caps
    age, missing = np.full(len(targets), 3650.0), np.ones(len(targets), bool)
    target_unit_ids = targets.unit_id.astype(str).to_numpy()
    for unit, rows in bids.groupby("unit_id", sort=False).indices.items():
        destination = np.flatnonzero(target_unit_ids == str(unit))
        if len(destination) == 0:
            continue
        rows = np.asarray(rows)[np.argsort(source_days[rows])]
        index = np.searchsorted(source_days[rows], target_days[destination] - horizon, side="right") - 1
        good = index >= 0
        destination, source = destination[good], rows[index[good]]
        base_curves[destination], base_min[destination], base_max[destination] = curves[source], qmin_src[source], qmax_src[source]
        age[destination], missing[destination] = target_days[destination] - source_days[source], False
    features = np.column_stack((base_curves, base_min / target_caps, base_max / target_caps,
                                age, np.log1p(age), missing)).astype(np.float32)
    return features, (base_curves, base_min, base_max), age, missing


def _quote_metrics(actual: np.ndarray, prediction: tuple, bids: pd.DataFrame,
                   strict: np.ndarray) -> dict:
    curves, qmin, qmax = prediction
    def evaluate(mask: np.ndarray) -> dict:
        if not mask.any():
            return {"n_bids": 0, "n_days": 0, "note": "无未插补的完整测试日报价"}
        selected = bids.loc[mask]
        width = selected.qmax.to_numpy(float) - selected.qmin.to_numpy(float)
        difference = np.abs(curves[mask] - actual[mask])
        # 网格各点表示等宽区间的平均价，段宽加权平均正好等于网格均值。
        return {"n_bids": int(mask.sum()), "n_days": int(selected.date.nunique()),
                "n_units": int(selected.unit_id.nunique()),
                "curve_mw_weighted_mae_price": float(np.average(difference.mean(1), weights=width)),
                "curve_unweighted_mae_price": float(difference.mean()),
                "score_mae_price": float(np.abs(curves[mask].mean(1) - actual[mask].mean(1)).mean()),
                "qmin_mae_mw": float(np.abs(qmin[mask] - selected.qmin.to_numpy(float)).mean()),
                "qmax_mae_mw": float(np.abs(qmax[mask] - selected.qmax.to_numpy(float)).mean())}
    return {"all_test": evaluate(np.ones(len(bids), bool)), "strict_nonimputed": evaluate(strict)}


def _historical_mean_prediction(train_bids: pd.DataFrame, train_curves: np.ndarray,
                                target_units: np.ndarray) -> tuple:
    """仅使用训练块的逐机组历史均值，未知机组回退至训练总体均值。"""
    lookup = {}
    for unit in train_bids.unit_id.unique():
        mask = train_bids.unit_id.to_numpy() == unit
        lookup[unit] = (train_curves[mask].mean(0), float(train_bids.loc[mask, "qmin"].mean()),
                        float(train_bids.loc[mask, "qmax"].mean()))
    default = (train_curves.mean(0), float(train_bids.qmin.mean()), float(train_bids.qmax.mean()))
    values = [lookup.get(unit, default) for unit in target_units]
    return np.stack([v[0] for v in values]), np.array([v[1] for v in values]), np.array([v[2] for v in values])


# 代表标签是5%、25%、50%、75%、95%；它们不是要求强制达到的误差点。
# 相邻代表概率中点确定互斥区间，每个历史日恰好进入一个组。
INTERVAL_CDF_EDGES = np.array([0., .15, .375, .625, .85, 1.])
REPRESENTATIVE_QUANTILES = np.array([.05, .25, .50, .75, .95])
INTERVAL_IDS = ("E05", "E25", "E50", "E75", "E95")


def assign_error_intervals(errors: Any, edges: Any) -> np.ndarray:
    """半开区间[下界,上界)，正好等于阈值时归入右组；两端无界。"""
    values, thresholds = np.asarray(errors, float), np.asarray(edges, float)
    if thresholds.shape != (4,) or np.any(np.diff(thresholds) <= 0):
        raise ValueError("五组误差分布需要4个严格递增阈值；重复分位阈值不能构造五组")
    if not np.isfinite(values).all() or not np.isfinite(thresholds).all():
        raise ValueError("误差和分组阈值必须为有限数值")
    return np.searchsorted(thresholds, values, side="right")


def _interval_rows(errors: np.ndarray, edges: np.ndarray) -> list[dict]:
    groups = assign_error_intervals(errors, edges)
    representatives = np.quantile(errors, REPRESENTATIVE_QUANTILES)
    result = []
    for group, label in enumerate(INTERVAL_IDS):
        result.append({"boundary_id": label, "interval_index": group,
                       "cdf_lower": float(INTERVAL_CDF_EDGES[group]),
                       "cdf_upper": float(INTERVAL_CDF_EDGES[group + 1]),
                       "error_lower": None if group == 0 else float(edges[group - 1]),
                       "error_upper": None if group == 4 else float(edges[group]),
                       "representative_quantile": float(REPRESENTATIVE_QUANTILES[group]),
                       "representative_error": float(representatives[group]),
                       "n_days": int((groups == group).sum())})
    return result


def _space_mean(da: np.ndarray) -> np.ndarray:
    da = np.asarray(da, float)
    if da.ndim == 2:
        da = da[None]
    means = (da[:, :, 0] - da[:, :, 1:].sum(2)).mean(1)
    if np.any(means <= 1e-6):
        raise ValueError("竞价空间相对偏差要求日前空间日均大于0；不适用于零/负分母日期")
    return means


def _response_boundary_prediction(model: dict, x: np.ndarray, da: np.ndarray) -> np.ndarray:
    """历史实时响应对照：日前加原始MW残差，不按竞价空间缩放。"""
    result = np.asarray(da, float).copy()
    result[:, :, :3] += _boundary_residual(model, x).reshape(-1, 24, 3)
    result[:, :, 3] = da[:, :, 3]
    return result


def _center_boundary_responses(da: np.ndarray, responses: np.ndarray,
                               weights: np.ndarray, shrinkage: np.ndarray) -> tuple:
    """把(5,N,24,3)的MW残差转成以DA为中心的联合场景。

    非负约束对同一日/小时/分量的五组偏差共同乘beta，因此保留加权中心及
    组间偏差比例。beta不拟合历史误差点，也不修改日前输入。
    """
    da = np.asarray(da, float)
    if da.ndim == 2:
        da = da[None]
    responses, weights = np.asarray(responses, float), np.asarray(weights, float)
    shrinkage = np.asarray(shrinkage, float)
    if da.ndim != 3 or da.shape[1:] != (24, 4) or responses.shape != (5, len(da), 24, 3):
        raise ValueError("边界响应形状必须为(5,N,24,3)，日前为(N,24,4)")
    if not (np.isfinite(da).all() and np.isfinite(responses).all()) or (da[:, :, :3] < 0).any():
        raise ValueError("日前三项分量必须非负，边界响应必须有限")
    if (weights.shape != (5,) or not np.isfinite(weights).all() or (weights <= 0).any()
            or not np.isclose(weights.sum(), 1., rtol=0., atol=1e-10)):
        raise ValueError("五组概率权重必须正且和为1")
    if (shrinkage.shape != (3,) or not np.isfinite(shrinkage).all()
            or (shrinkage < 0).any() or (shrinkage > 1).any()):
        raise ValueError("三个分量的验证收缩系数必须位于[0,1]")
    common = np.einsum("g,gnhc->nhc", weights, responses)
    deviation = (responses - common[None]) * shrinkage[None, None, None, :]
    raw = np.broadcast_to(da, (5,) + da.shape).copy()
    raw[:, :, :, :3] += deviation
    ratios = np.full_like(deviation, np.inf)
    np.divide(da[None, :, :, :3], -deviation, out=ratios, where=deviation < 0.)
    beta = np.minimum(1., ratios.min(axis=0))
    beta = np.maximum(beta, 0.)
    beta[da[:, :, :3] == 0.] = 0.
    final = np.broadcast_to(da, (5,) + da.shape).copy()
    final[:, :, :, :3] += deviation * beta[None]
    # 仅清除浮点舍入产生的负零；中心偏差另作显式检验。
    if final[:, :, :, :3].min() < -1e-8:
        raise AssertionError("共同beta未满足非负约束")
    final[:, :, :, :3] = np.maximum(final[:, :, :, :3], 0.)
    return raw, final, common, beta


def _boundary_ensemble_for_models(models: list, x: np.ndarray, da: np.ndarray,
                                  weights: np.ndarray, shrinkage: np.ndarray) -> tuple:
    responses = np.stack([_boundary_residual(model, x).reshape(-1, 24, 3)
                          for model in models])
    raw, final, common, beta = _center_boundary_responses(da, responses, weights, shrinkage)
    return raw, final, responses, common, beta


def _centering_diagnostics(da: np.ndarray, raw: np.ndarray, final: np.ndarray,
                           weights: np.ndarray, beta: np.ndarray) -> dict:
    """不读取实测的中心、非负、偏差幅度及形态诊断；所有量为JSON标量。"""
    da, weights = np.asarray(da, float), np.asarray(weights, float)
    if da.ndim == 2:
        da = da[None]
    deviation = final - da[None]
    result = {
        "weighted_center_max_abs_mw": float(np.abs(np.einsum("g,gnhc->nhc", weights, final) - da).max()),
        "raw_weighted_center_max_abs_mw": float(np.abs(np.einsum("g,gnhc->nhc", weights, raw) - da).max()),
        "minimum_generated_component_mw": float(final[:, :, :, :3].min()),
        "n_negative_generated_values": int((final[:, :, :, :3] < 0.).sum()),
        "physical_beta_min": float(beta.min()),
        "physical_beta_limited_fraction": float((beta < 1. - 1e-12).mean()),
        "maximum_physical_change_mw": float(np.abs(final - raw).max()),
        "component_deviation": {}, "shape_and_ramp": {},
    }
    for component, name in enumerate(COMPONENTS[:3]):
        diff = deviation[:, :, :, component]
        values = final[:, :, :, component]
        base = da[:, :, component]
        positive = base > 1e-6
        ratios = np.zeros_like(diff)
        np.divide(np.abs(diff), base[None], out=ratios, where=positive[None])
        result["component_deviation"][name] = {
            "probability_weighted_mean_absolute_mw": float(np.einsum("g,gnh->nh", weights, np.abs(diff)).mean()),
            "maximum_absolute_mw": float(np.abs(diff).max()),
            "maximum_relative_deviation_at_positive_da": float(ratios.max()),
            "n_zero_da_hours": int((~positive).sum()),
        }
        ramp_difference = np.diff(values, axis=2) - np.diff(base, axis=1)[None]
        correlations = []
        for group in range(5):
            for day in range(len(da)):
                if base[day].std() > 1e-9 and values[group, day].std() > 1e-9:
                    correlations.append(float(np.corrcoef(base[day], values[group, day])[0, 1]))
        result["shape_and_ramp"][name] = {
            "probability_weighted_ramp_change_mae_mw": float(np.einsum("g,gnh->nh", weights, np.abs(ramp_difference)).mean()),
            "maximum_absolute_ramp_change_mw": float(np.abs(ramp_difference).max()),
            "minimum_daily_shape_correlation": min(correlations) if correlations else None,
            "mean_daily_shape_correlation": float(np.mean(correlations)) if correlations else None,
            "n_defined_shape_correlations": len(correlations),
        }
    return result


def _clip_boundary(raw: np.ndarray) -> np.ndarray:
    result = np.asarray(raw, float).copy()
    result[..., :3] = np.maximum(result[..., :3], 0.)
    return result


def _relative_errors(da: np.ndarray, rt: np.ndarray) -> np.ndarray:
    actual = (rt[:, :, 0] - rt[:, :, 1:].sum(2)).mean(1)
    forecast = _space_mean(da)
    return (actual - forecast) / forecast


def _boundary_score(actual: np.ndarray, predicted: np.ndarray, observed: np.ndarray) -> float:
    difference = np.abs(predicted[:, :, :3] - actual[:, :, :3])
    return float(difference[observed].mean()) if observed.any() else float("inf")


def _evaluate_boundary(actual: np.ndarray, predicted: np.ndarray, dates: np.ndarray,
                       imputed: np.ndarray, observed: np.ndarray) -> dict:
    result = _boundary_metrics(actual, predicted, dates, ~imputed)
    component = {}
    counts = {}
    for index, name in enumerate(COMPONENTS[:3]):
        mask = observed[:, :, index]
        counts[name] = int(mask.sum())
        component[name] = (float(np.abs(predicted[:, :, index] - actual[:, :, index])[mask].mean())
                           if mask.any() else None)
    component["net_import"] = 0.
    counts["net_import"] = int(len(dates) * 24)
    space_mask = observed.all(2)
    actual_space = actual[:, :, 0] - actual[:, :, 1:].sum(2)
    predicted_space = predicted[:, :, 0] - predicted[:, :, 1:].sum(2)
    strict = ~imputed
    result["observed_only_test"] = {
        "n_days": int(len(dates)), "component_mae_mw": component,
        "component_observed_hours": counts, "space_observed_hours": int(space_mask.sum()),
        "space_hourly_mae_mw": (float(np.abs(predicted_space - actual_space)[space_mask].mean())
                                 if space_mask.any() else None),
        "space_daily_mean_mae_mw": (float(np.abs(predicted_space[strict].mean(1) - actual_space[strict].mean(1)).mean())
                                     if strict.any() else None),
        "daily_observed_days": int(strict.sum()),
        "note": "分量仅按原始实测小时评分；空间需三项均实测；日均需整日无插补。联络线实时=日前是假设。"}
    return result


def _capacity_from_history(bids: pd.DataFrame, units: pd.DataFrame) -> np.ndarray:
    """验证/测试的容量归一化只用各次训练块；未知机组用训练块容量中位数。"""
    capacity = bids.groupby("unit_id").qmax.median()
    default = float(capacity.median())
    return np.array([max(float(capacity.get(str(unit), default)), 1.) for unit in units.unit_id])


def _quote_design(x_da: np.ndarray, day_indices: np.ndarray, unit_indices: np.ndarray,
                  units: pd.DataFrame, capacity: np.ndarray, bids: pd.DataFrame,
                  curves: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    refmax = capacity[unit_indices]
    plain = np.column_stack((x_da[day_indices], refmax, np.eye(len(units))[unit_indices])).astype(np.float32)
    reference_units = units.copy()
    reference_units["qmax"] = capacity
    lag = _lag_states(bids, curves, reference_units, 1)[0]
    augmented = np.column_stack((plain, lag)).astype(np.float32)
    return plain, augmented, refmax


QUOTE_QUANTILES = np.array([.25, .50, .75])
QUOTE_HISTORY_HORIZONS = (1, 2, 4, 8)


def _quote_history_state(history: pd.DataFrame, history_curves: np.ndarray,
                         targets: pd.DataFrame, capacities: np.ndarray,
                         horizon: int | None = 1) -> dict:
    """Causal own-unit baseline and multi-day state, independent of boundary completeness.

    A horizon of 1/2/4/8 withholds the most recent 0/1/3/7 run days.  Only
    source run dates <= target-horizon are eligible. The 7/30-day windows end
    at that availability cutoff (not at the target date). No-history states route
    to a separately trained branch; their zero curves are coordinates, not a
    fallback forecast.  Lifetime, 30/7-day means use only eligible observations.
    """
    grid = int(np.asarray(history_curves).shape[1])
    n = len(targets)
    capacity = np.asarray(capacities, float)
    if capacity.shape != (n,) or np.any(capacity <= 0):
        raise ValueError("目标容量必须为逐样本正数")
    if len(history) != len(history_curves):
        raise ValueError("完整报价历史与曲线长度不符")
    if horizon is not None and (int(horizon) != horizon or horizon < 1):
        raise ValueError("horizon必须为至少1天或None")
    if history.duplicated(["date", "unit_id"]).any():
        raise ValueError("完整报价历史含同机组同日多个版本，请先确定有效报价")
    base = np.zeros((n, grid), float)
    latest = np.zeros_like(base)
    mean7 = np.zeros_like(base)
    mean30 = np.zeros_like(base)
    long = np.zeros_like(base)
    previous = np.zeros_like(base)
    low, high = .3 * capacity, capacity.copy()
    latest_low, latest_high = low.copy(), high.copy()
    count = np.zeros(n, int)
    count7, count30 = np.zeros(n, int), np.zeros(n, int)
    age, previous_gap = np.full(n, 3650.), np.full(n, 3650.)
    score_std = np.zeros(n)
    last_date = np.full(n, "", dtype=object)
    destination_days = pd.to_datetime(targets.date).to_numpy(dtype="datetime64[D]").astype(np.int64)
    source_days = pd.to_datetime(history.date).to_numpy(dtype="datetime64[D]").astype(np.int64)
    source = np.asarray(history_curves, float)
    source_min, source_max = history.qmin.to_numpy(float), history.qmax.to_numpy(float)
    target_units = targets.unit_id.astype(str).to_numpy()
    if horizon is not None:
        for unit, rows in history.groupby("unit_id", sort=False).indices.items():
            dest = np.flatnonzero(target_units == str(unit))
            if not len(dest):
                continue
            rows = np.asarray(rows)[np.argsort(source_days[rows], kind="stable")]
            days, values = source_days[rows], source[rows]
            cutoff = destination_days[dest] - int(horizon)
            stop = np.searchsorted(days, cutoff, side="right")
            good = stop > 0
            dest, cutoff, stop = dest[good], cutoff[good], stop[good]
            if not len(dest):
                continue
            prefix = np.vstack((np.zeros((1, grid)), np.cumsum(values, axis=0)))
            sums_min = np.r_[0., np.cumsum(source_min[rows])]
            sums_max = np.r_[0., np.cumsum(source_max[rows])]
            scores = values.mean(1)
            sums_score = np.r_[0., np.cumsum(scores)]
            sums_sq = np.r_[0., np.cumsum(scores ** 2)]
            start3 = np.maximum(stop - 3, 0)
            real_start7 = np.minimum(np.searchsorted(days, cutoff - 6, side="left"), stop)
            real_start30 = np.minimum(np.searchsorted(days, cutoff - 29, side="left"), stop)
            # Empty windows borrow only the latest eligible curve for numeric
            # features, while true counts and missing flags stay zero/true.
            start7 = np.minimum(real_start7, stop - 1)
            start30 = np.minimum(real_start30, stop - 1)
            recent3 = (prefix[stop] - prefix[start3]) / (stop - start3)[:, None]
            mean7[dest] = (prefix[stop] - prefix[start7]) / (stop - start7)[:, None]
            mean30[dest] = (prefix[stop] - prefix[start30]) / (stop - start30)[:, None]
            long[dest] = prefix[stop] / stop[:, None]
            # Latest observed strategy is the anchor; older averages remain
            # explanatory features, never a fixed blend that delays a change.
            base[dest] = values[stop - 1]
            latest[dest] = values[stop - 1]
            previous[dest] = values[np.maximum(stop - 2, 0)]
            count[dest], count7[dest], count30[dest] = stop, stop - real_start7, stop - real_start30
            age[dest] = destination_days[dest] - days[stop - 1]
            previous_gap[dest] = days[stop - 1] - days[np.maximum(stop - 2, 0)]
            last_date[dest] = np.asarray(history.date)[rows[stop - 1]]
            latest_low[dest], latest_high[dest] = source_min[rows[stop - 1]], source_max[rows[stop - 1]]
            low[dest] = source_min[rows[stop - 1]]
            high[dest] = source_max[rows[stop - 1]]
            recent_mean = (sums_score[stop] - sums_score[start30]) / (stop - start30)
            score_std[dest] = np.sqrt(np.maximum(
                (sums_sq[stop] - sums_sq[start30]) / (stop - start30) - recent_mean ** 2, 0.))
    baseline_score = base.mean(1)
    features = np.column_stack((
        base, latest - base, mean7 - base, mean30 - base, long - base,
        latest.mean(1), mean7.mean(1), mean30.mean(1), long.mean(1),
        latest.mean(1) - previous.mean(1), latest.mean(1) - mean7.mean(1), score_std,
        low / capacity, high / capacity, latest_low / capacity, latest_high / capacity,
        age, np.log1p(age), previous_gap, np.log1p(count), count7, count30,
        count == 0, count7 == 0, count30 == 0)).astype(np.float32)
    diagnostics = pd.DataFrame({
        "unit_id": targets.unit_id.astype(str).to_numpy(),
        "target_date": targets.date.astype(str).to_numpy(),
        "history_age_days": age, "history_count": count, "history_count_7d": count7,
        "history_count_30d": count30, "baseline_score": baseline_score,
        "history_window_7d_missing": count7 == 0, "history_window_30d_missing": count30 == 0,
        "history_window_anchor": "target_minus_horizon",
        "baseline_source": np.where(count > 0, "causal_own_history", "fitted_unit_prior_pending"),
        "cold_start": count == 0, "last_quote_date": last_date,
        "history_horizon_days": np.nan if horizon is None else int(horizon)})
    return {"baseline_curves": base, "baseline_qmin": low, "baseline_qmax": high,
            "latest_curves": latest, "latest_qmin": latest_low, "latest_qmax": latest_high,
            "features": features, "diagnostics": diagnostics}


def _take_quote_state(state: dict, index: Any) -> dict:
    return {key: (value.iloc[index].reset_index(drop=True) if isinstance(value, pd.DataFrame)
                  else value[index]) for key, value in state.items()}


def _stack_quote_states(states: list[dict]) -> dict:
    return {key: (pd.concat([s[key] for s in states], ignore_index=True)
                  if isinstance(states[0][key], pd.DataFrame)
                  else np.concatenate([s[key] for s in states], axis=0)) for key in states[0]}


def _project_quote_curves(values: np.ndarray, target_scores: np.ndarray,
                          price_bounds: tuple[float, float]) -> tuple[np.ndarray, dict]:
    raw = np.asarray(values, float)
    scores = np.asarray(target_scores, float)
    low, high = map(float, price_bounds)
    if raw.ndim != 2 or scores.shape != (len(raw),) or not np.isfinite(raw).all():
        raise ValueError("曲线投影需要有限二维数组和逐曲线目标均价")
    if not np.isfinite(scores).all() or not np.isfinite([low, high]).all() or high < low:
        raise ValueError("目标均价和价格范围必须有效")
    if np.any(scores < low - 1e-8) or np.any(scores > high + 1e-8):
        raise ValueError("目标均价超出价格范围，不存在保均价可行曲线")
    mono = np.array([isotonic_regression(row, increasing=True) for row in raw])
    result = mono + (scores - mono.mean(1))[:, None]
    outside = (result.min(1) < low) | (result.max(1) > high)
    if outside.any():
        selected = mono[outside]
        lower = low - selected.max(1)
        upper = high - selected.min(1)
        wanted = scores[outside]
        for _ in range(52):
            shift = (lower + upper) / 2.
            means = np.clip(selected + shift[:, None], low, high).mean(1)
            lower = np.where(means < wanted, shift, lower)
            upper = np.where(means < wanted, upper, shift)
        result[outside] = np.clip(selected + ((lower + upper) / 2.)[:, None], low, high)
    adjustment = result - raw
    diagnostics = {"projection_mae_price": np.abs(adjustment).mean(1),
                   "projection_rmse_price": np.sqrt(np.mean(adjustment ** 2, axis=1)),
                   "score_consistency_error": np.abs(result.mean(1) - scores),
                   "price_bound_projection": outside}
    return result, diagnostics


def project_quote_curve(values: np.ndarray, target_score: float,
                         price_bounds: tuple[float, float]) -> tuple[np.ndarray, dict]:
    """Project one whole curve onto monotonicity, price limits and exact area score."""
    curves, diagnostics = _project_quote_curves(np.asarray(values, float)[None],
                                               np.array([target_score]), price_bounds)
    return curves[0], {key: value[0].item() for key, value in diagnostics.items()}


def _fit_unit_priors(curves: np.ndarray, qmin: np.ndarray, qmax: np.ndarray,
                     unit_indices: np.ndarray | None, n_units: int | None) -> dict:
    """Fixed model parameters fitted only from this estimator's training block."""
    pooled_curve = curves.mean(0)
    pooled_min, pooled_max = float(qmin.mean()), float(qmax.mean())
    count = int(n_units or 1)
    prior = np.repeat(pooled_curve[None], count, axis=0)
    lower, upper = np.full(count, pooled_min), np.full(count, pooled_max)
    observations = np.zeros(count, int)
    if unit_indices is not None:
        for unit in np.unique(unit_indices):
            selected = unit_indices == unit
            prior[int(unit)] = curves[selected].mean(0)
            lower[int(unit)], upper[int(unit)] = qmin[selected].mean(), qmax[selected].mean()
            observations[int(unit)] = int(selected.sum())
    else:
        observations[0] = len(curves)
    return {"curves": prior, "qmin": lower, "qmax": upper, "observations": observations,
            "identity_columns": int(n_units or 0), "pooled_curve": pooled_curve,
            "pooled_qmin": pooled_min, "pooled_qmax": pooled_max}


def _prior_for_plain(prior: dict, plain: np.ndarray) -> tuple:
    count = prior["identity_columns"]
    if count:
        identity = plain[:, -count:]
        baseline, low, high = identity @ prior["curves"], identity @ prior["qmin"], identity @ prior["qmax"]
        observations = identity @ prior["observations"]
        unknown = identity.sum(1) < .5
        baseline[unknown] = prior["pooled_curve"]
        low[unknown], high[unknown] = prior["pooled_qmin"], prior["pooled_qmax"]
    else:
        baseline = np.repeat(prior["pooled_curve"][None], len(plain), axis=0)
        low, high = np.full(len(plain), prior["pooled_qmin"]), np.full(len(plain), prior["pooled_qmax"])
        observations = np.full(len(plain), prior["observations"].sum())
    return baseline, low, high, observations


def _fit_level_branch(plain: np.ndarray, state: dict, curves: np.ndarray,
                      qmin: np.ndarray, qmax: np.ndarray, capacities: np.ndarray,
                      settings: dict, leaf: int, with_history: bool,
                      unit_prior: dict | None = None) -> dict:
    """Three independent pinball targets; all branch rows train every quantile."""
    if with_history:
        baseline = state["baseline_curves"]
        low_base, high_base = state["baseline_qmin"], state["baseline_qmax"]
        x = np.column_stack((plain, state["features"]))
    else:
        baseline, low_base, high_base, _ = _prior_for_plain(unit_prior, plain)
        x = np.column_stack((plain, baseline, low_base / capacities, high_base / capacities))
    base_score = baseline.mean(1)
    score = curves.mean(1)
    quantile_models = []
    with threadpool_limits(limits=int(settings.get("n_jobs", 4))):
        for quantile in QUOTE_QUANTILES:
            estimator = HistGradientBoostingRegressor(
                loss="quantile", quantile=float(quantile),
                max_iter=int(settings.get("quote_quantile_iterations", 80)),
                learning_rate=float(settings.get("quote_learning_rate", .07)),
                max_leaf_nodes=int(settings.get("quote_max_leaf_nodes", 15)),
                min_samples_leaf=max(8, int(leaf) * 2), l2_regularization=2.,
                early_stopping=False, random_state=int(settings.get("seed", 20261104)))
            quantile_models.append(estimator.fit(x, score - base_score))
    # Conditional shape learns observed shape given observed mean. Evaluation
    # always supplies a predicted mean through _predict_level_branch.
    shape_target = (curves - score[:, None]) - (baseline - base_score[:, None])
    components = max(1, min(int(settings.get("pca_components", 8)), curves.shape[1], len(curves)-1))
    pca = PCA(n_components=components, svd_solver="full").fit(shape_target)
    y = np.column_stack((pca.transform(shape_target),
                         (qmin - low_base) / capacities, (qmax - high_base) / capacities))
    scale = StandardScaler().fit(y)
    shape_x = np.column_stack((x, score, score - base_score))
    shape = _forest(settings, leaf).fit(shape_x, scale.transform(y))
    return {"quantile_models": quantile_models, "shape_model": shape, "pca": pca,
            "shape_scale": scale, "pca_components": components,
            "pca_explained_variance": float(np.nan_to_num(pca.explained_variance_ratio_).sum()),
            "with_history": with_history, "n_training_rows": int(len(curves)),
            "unit_prior": unit_prior,
            "feature_count": int(x.shape[1])}


def _predict_level_branch(model: dict, plain: np.ndarray, state: dict,
                          capacities: np.ndarray, bounds: tuple) -> dict:
    n, grid = state["baseline_curves"].shape
    with_history = model["with_history"]
    if with_history:
        x = np.column_stack((plain, state["features"]))
        baseline = state["baseline_curves"]
        low_base, high_base = state["baseline_qmin"], state["baseline_qmax"]
        prior_observations = state["diagnostics"].history_count.to_numpy()
    else:
        baseline, low_base, high_base, prior_observations = _prior_for_plain(model["unit_prior"], plain)
        x = np.column_stack((plain, baseline, low_base / capacities, high_base / capacities))
    base_score = baseline.mean(1)
    with threadpool_limits(limits=4):
        raw_scores = np.stack([m.predict(x) + base_score for m in model["quantile_models"]])
    # Scalar rearrangement only, never pointwise curve quantiles.
    target_scores = np.sort(np.clip(raw_scores, *bounds), axis=0)
    curves, low_values, high_values, project = [], [], [], []
    for score in target_scores:
        features = np.column_stack((x, score, score - base_score))
        prediction = model["shape_scale"].inverse_transform(model["shape_model"].predict(features))
        k = model["pca_components"]
        relative_shape = model["pca"].inverse_transform(prediction[:, :k])
        raw_curve = baseline - base_score[:, None] + relative_shape + score[:, None]
        curve, diagnostics = _project_quote_curves(raw_curve, score, bounds)
        high = np.clip(high_base + prediction[:, k+1] * capacities, capacities * .05, capacities)
        low = np.clip(low_base + prediction[:, k] * capacities, 0., high * (1-1e-6))
        curves.append(curve); low_values.append(low); high_values.append(high); project.append(diagnostics)
    return {"curves": np.stack(curves), "qmin": np.stack(low_values), "qmax": np.stack(high_values),
            "target_scores": target_scores, "raw_target_scores": raw_scores,
            "baseline_scores": base_score, "prior_observations": prior_observations,
            "quantile_rearrangement_price": np.abs(target_scores - raw_scores),
            "projection": {key: np.stack([p[key] for p in project]) for key in project[0]}}


def _predict_group_levels(model: dict, plain: np.ndarray, state: dict,
                          capacities: np.ndarray, force_no_history: bool = False) -> dict:
    cold = state["diagnostics"].cold_start.to_numpy(bool) | force_no_history
    n, grid = state["baseline_curves"].shape
    result = {"curves": np.empty((3, n, grid)), "qmin": np.empty((3, n)),
              "qmax": np.empty((3, n)), "target_scores": np.empty((3, n)),
              "raw_target_scores": np.empty((3, n)), "quantile_rearrangement_price": np.empty((3, n)),
              "projection": {}}
    baseline_scores, prior_counts = np.empty(n), np.empty(n)
    for selected, branch_name in ((~cold, "history_branch"), (cold, "no_history_branch")):
        if not selected.any():
            continue
        prediction = _predict_level_branch(model[branch_name], plain[selected],
                                           _take_quote_state(state, selected), capacities[selected], model["price_bounds"])
        baseline_scores[selected] = prediction["baseline_scores"]
        prior_counts[selected] = prediction["prior_observations"]
        for key in result:
            if key != "projection":
                result[key][:, selected] = prediction[key]
        for key, values in prediction["projection"].items():
            if key not in result["projection"]:
                result["projection"][key] = np.empty((3, n), dtype=values.dtype)
            result["projection"][key][:, selected] = values
    diagnostics = state["diagnostics"].copy()
    diagnostics["prediction_branch"] = np.where(cold, "no_history", "history")
    diagnostics["baseline_score"] = baseline_scores
    diagnostics["baseline_source"] = np.where(cold, "fitted_unit_prior", "causal_own_history")
    diagnostics["baseline_training_observations"] = prior_counts.astype(int)
    diagnostics["quantile_rearrangement_max_price"] = result["quantile_rearrangement_price"].max(0)
    for key, values in result["projection"].items():
        diagnostics[key] = values.max(0)
    result["diagnostics"] = diagnostics
    return result


def _fit_group_levels(plain: np.ndarray, states: dict, curves: np.ndarray,
                       qmin: np.ndarray, qmax: np.ndarray, capacities: np.ndarray,
                       settings: dict, leaf: int, unit_indices: np.ndarray | None = None,
                       n_units: int | None = None) -> dict:
    replicated_state = _stack_quote_states([states[h] for h in QUOTE_HISTORY_HORIZONS])
    count = len(QUOTE_HISTORY_HORIZONS)
    supported = ~replicated_state["diagnostics"].cold_start.to_numpy(bool)
    if not supported.any():
        raise ValueError("训练组完全无因果历史，无法训练近期状态分支")
    history_branch = _fit_level_branch(
        np.tile(plain, (count, 1))[supported], _take_quote_state(replicated_state, supported),
        np.tile(curves, (count, 1))[supported], np.tile(qmin, count)[supported],
        np.tile(qmax, count)[supported], np.tile(capacities, count)[supported], settings, leaf, True)
    # Truly separate no-history estimator sees boundary, identity and capacity,
    # and is trained on all original rows; no fabricated history is its input.
    prior = _fit_unit_priors(curves, qmin, qmax, unit_indices, n_units)
    no_history_branch = _fit_level_branch(plain, states[1], curves, qmin, qmax, capacities,
                                         settings, leaf, False, prior)
    return {"history_branch": history_branch, "no_history_branch": no_history_branch,
            "price_bounds": (float(curves.min()), float(curves.max())),
            "min_samples_leaf": int(leaf), "use_lag_features": True,
            "pca_components": history_branch["pca_components"],
            "pca_explained_variance": history_branch["pca_explained_variance"],
            "quantiles": QUOTE_QUANTILES.copy()}


def _level_metrics(actual: np.ndarray, prediction: dict, bids: pd.DataFrame) -> dict:
    score = actual.mean(1)
    predicted = prediction["target_scores"]
    residual = score[None] - predicted
    pinball = np.maximum(QUOTE_QUANTILES[:, None] * residual,
                         (QUOTE_QUANTILES[:, None]-1) * residual)
    curve_error = np.abs(prediction["curves"][1] - actual).mean(1)
    error = np.abs(predicted[1] - score)
    width = bids.qmax.to_numpy(float) - bids.qmin.to_numpy(float)
    if not len(score):
        return {"n_bids": 0, "n_days": 0}
    return {"n_bids": int(len(bids)), "n_days": int(bids.date.nunique()),
            "n_units": int(bids.unit_id.nunique()), "score_mae_price": float(error.mean()),
            "curve_mae_price": float(curve_error.mean()),
            "curve_mw_weighted_mae_price": float(np.average(curve_error, weights=width)),
            "score_error_p95_price": float(np.quantile(error, .95)),
            "score_error_p99_price": float(np.quantile(error, .99)),
            "score_error_max_price": float(error.max()), "pinball_mean": float(pinball.mean()),
            "pinball_25": float(pinball[0].mean()), "pinball_50": float(pinball[1].mean()),
            "pinball_75": float(pinball[2].mean()),
            "coverage_25_75": float(np.mean((score >= predicted[0]) & (score <= predicted[2]))),
            "below_low_rate": float(np.mean(score < predicted[0])),
            "above_high_rate": float(np.mean(score > predicted[2])),
            "mean_interval_width_price": float((predicted[2] - predicted[0]).mean()),
            "score_quantiles_ordered": bool((np.diff(predicted, axis=0) >= -1e-9).all()),
            "shape_score_consistency_max_error": float(np.abs(prediction["curves"].mean(2)-predicted).max())}


STRATEGY_NAMES = ("low", "medium", "high")
STRATEGY_REFERENCE_QUANTILES = (1. / 3., .5, 2. / 3.)
POSITION_PRIOR_POLICY = "latest_compatible_else_fitted_position"
ADAPTIVE_POSITION_PRIOR_POLICY = "confidence_adaptive_hierarchical_v1"
RECENT_ADAPTIVE_POSITION_PRIOR_POLICY = "state_preserving_adaptive_v2"
POSITION_PRIOR_POLICIES = (POSITION_PRIOR_POLICY, ADAPTIVE_POSITION_PRIOR_POLICY,
                           RECENT_ADAPTIVE_POSITION_PRIOR_POLICY)


def _space_reference_features(da: np.ndarray) -> np.ndarray:
    """Classification conditions: thermal space only, never recent bid history."""
    values = np.asarray(da, float)
    if values.ndim == 2:
        values = values[None]
    if values.ndim != 3 or values.shape[1:] != (24, 4) or not np.isfinite(values).all():
        raise ValueError("策略参考边界必须为有限(N,24,4)")
    space = values[:, :, 0] - values[:, :, 1:].sum(2)
    return np.column_stack((space, space.mean(1), space.min(1), space.max(1),
                             space.std(1), np.abs(np.diff(space, axis=1)).max(1))).astype(np.float32)


def _reference_design(model: dict, space: np.ndarray, unit_indices: np.ndarray,
                       capacities: np.ndarray) -> tuple:
    indices = np.asarray(unit_indices, int)
    known = (indices >= 0) & (indices < model["n_units"])
    safe = np.clip(indices, 0, model["n_units"] - 1)
    offset = np.where(known, model["unit_offset"][safe], model["pooled_offset"])
    count = np.where(known, model["unit_observations"][safe], 0)
    identity = np.eye(model["n_units"], dtype=np.float32)[safe]
    identity[~known] = 0.
    features = np.column_stack((space, capacities, offset, np.log1p(count), identity)).astype(np.float32)
    return features, offset, count


def _fit_strategy_reference(space: np.ndarray, unit_indices: np.ndarray,
                             capacities: np.ndarray, curves: np.ndarray,
                             n_units: int, settings: dict) -> dict:
    """Frozen own-unit level plus space-dependent conditional reference thresholds.

    The own-unit level is a parameter estimated from this fit block, not a
    rolling state. It is frozen throughout validation/test/deployment.
    """
    scores = np.asarray(curves, float).mean(1)
    unit_indices = np.asarray(unit_indices, int)
    pooled = float(np.median(scores))
    offset, counts = np.full(n_units, pooled), np.zeros(n_units, int)
    for unit in np.unique(unit_indices):
        if unit < 0 or unit >= n_units:
            continue
        selected = unit_indices == unit
        offset[unit] = np.median(scores[selected])
        counts[unit] = selected.sum()
    result = {"n_units": n_units, "unit_offset": offset, "unit_observations": counts,
              "pooled_offset": pooled,
              "price_bounds": (float(scores.min()), float(scores.max())),
              "quantiles": STRATEGY_REFERENCE_QUANTILES, "models": []}
    x, base, _ = _reference_design(result, space, unit_indices, capacities)
    with threadpool_limits(limits=int(settings.get("n_jobs", 4))):
        for quantile in STRATEGY_REFERENCE_QUANTILES:
            estimator = HistGradientBoostingRegressor(
                loss="quantile", quantile=quantile,
                max_iter=int(settings.get("quote_reference_iterations", 65)),
                learning_rate=.08, max_leaf_nodes=15,
                min_samples_leaf=max(5, int(settings.get("quote_reference_min_leaf", 15))),
                l2_regularization=3., early_stopping=False,
                random_state=int(settings.get("seed", 20261104)))
            result["models"].append(estimator.fit(x, scores - base))
    return result


def _predict_strategy_reference(model: dict, space: np.ndarray,
                                 unit_indices: np.ndarray, capacities: np.ndarray) -> dict:
    x, base, count = _reference_design(model, space, unit_indices, capacities)
    with threadpool_limits(limits=4):
        raw = np.stack([m.predict(x) + base for m in model["models"]])
    bounded = np.clip(raw, *model["price_bounds"])
    # Preserve the independently predicted central reference. No sorting can
    # replace it with a tail prediction, even when the raw heads cross.
    middle = bounded[1]
    lower, upper = np.minimum(bounded[0], middle), np.maximum(bounded[2], middle)
    ordered = np.stack((lower, middle, upper))
    return {"reference_score": middle, "lower_threshold": lower, "upper_threshold": upper,
            "raw_thresholds": raw, "threshold_adjustment": ordered - raw,
            "unit_observations": count, "unit_offset": base}


def _strategy_labels(scores: np.ndarray, reference: dict) -> np.ndarray:
    """Ties are medium; identical prices are never force-split into three bins."""
    score = np.asarray(scores, float)
    return np.where(score < reference["lower_threshold"] - 1e-8, 0,
                    np.where(score > reference["upper_threshold"] + 1e-8, 2, 1)).astype(int)


def _causal_strategy_labels(da: np.ndarray, dates: np.ndarray, bids: pd.DataFrame,
                            curves: np.ndarray, units: pd.DataFrame, settings: dict) -> dict:
    """Expanding-window OOF labels; all thresholds precede every labeled day."""
    dates = np.asarray(dates).astype(str)
    di = np.array([{str(d): i for i, d in enumerate(dates)}[str(d)] for d in bids.date])
    mapping = {str(u): i for i, u in enumerate(units.unit_id)}
    ui = np.array([mapping[str(u)] for u in bids.unit_id])
    space = _space_reference_features(da)
    warmup = int(settings.get("quote_reference_warmup_days", 30))
    block = int(settings.get("quote_reference_block_days", 45))
    if warmup < 5 or block < 1 or len(dates) <= warmup:
        raise ValueError("OOF策略标签需要至少5日预热及随后独立日期块")
    result = {"labels": np.full(len(bids), -1, int), "fold_rows": [],
              "reference_score": np.full(len(bids), np.nan),
              "lower_threshold": np.full(len(bids), np.nan),
              "upper_threshold": np.full(len(bids), np.nan),
              "reference_training_end": np.full(len(bids), "", dtype=object),
              "reference_unit_observations": np.zeros(len(bids), int)}
    for start in range(warmup, len(dates), block):
        stop = min(start + block, len(dates))
        train, target = di < start, (di >= start) & (di < stop)
        if not target.any():
            continue
        capacity = _capacity_from_history(bids.loc[train], units)
        reference = _fit_strategy_reference(space[di[train]], ui[train], capacity[ui[train]],
                                             curves[train], len(units), settings)
        predicted = _predict_strategy_reference(reference, space[di[target]], ui[target], capacity[ui[target]])
        result["labels"][target] = _strategy_labels(curves[target].mean(1), predicted)
        for field in ("reference_score", "lower_threshold", "upper_threshold"):
            result[field][target] = predicted[field]
        result["reference_unit_observations"][target] = predicted["unit_observations"]
        result["reference_training_end"][target] = dates[start - 1]
        result["fold_rows"].append({"train_start": str(dates[0]), "train_end": str(dates[start-1]),
            "label_start": str(dates[start]), "label_end": str(dates[stop-1]),
            "n_train_bids": int(train.sum()), "n_labeled_bids": int(target.sum()),
            "unknown_unit_bids": int((predicted["unit_observations"] == 0).sum()),
            "coincident_threshold_bids": int(np.isclose(predicted["lower_threshold"], predicted["upper_threshold"]).sum()),
            "class_counts": dict(zip(STRATEGY_NAMES, np.bincount(result["labels"][target], minlength=3).tolist()))})
        print(f"[策略标签] {dates[start]}..{dates[stop-1]}，参考仅训练至{dates[start-1]}", flush=True)
    result["warmup_bids"] = int((result["labels"] < 0).sum())
    result["warmup_days"] = warmup
    return result


def _shape_from_increments(increments: np.ndarray, target_scores: np.ndarray,
                            bounds: tuple) -> tuple[np.ndarray, dict]:
    """Nonnegative price increments, positive rescaling and a mean translation.

    No PCA reconstruction or isotonic pooling is used. A flat curve can only
    arise from flat learned increments or a mean exactly at a price limit.
    """
    increments = np.asarray(increments, float)
    target_scores = np.asarray(target_scores, float)
    if increments.ndim != 2 or target_scores.shape != (len(increments),) or not np.isfinite(increments).all():
        raise ValueError("价差必须为有限二维数组，均价必须逐曲线对应")
    low, high = map(float, bounds)
    if np.any(increments < -1e-7):
        raise ValueError("形状模型产生负价差，不能靠单调投影掩盖")
    if not np.isfinite(target_scores).all() or np.any(target_scores < low-1e-8) or np.any(target_scores > high+1e-8):
        raise ValueError("报价目标均价超出价格范围")
    cumulative = np.column_stack((np.zeros(len(increments)), np.cumsum(np.maximum(increments, 0.), axis=1)))
    shape = cumulative - cumulative.mean(1)[:, None]
    down, up = -shape[:, 0], shape[:, -1]
    scale = np.minimum(1., np.minimum(
        np.divide(target_scores-low, down, out=np.ones(len(shape)), where=down > 1e-12),
        np.divide(high-target_scores, up, out=np.ones(len(shape)), where=up > 1e-12)))
    scale = np.clip(scale, 0., 1.)
    raw = target_scores[:, None] + shape
    curves = target_scores[:, None] + scale[:, None] * shape
    adjustment = curves - raw
    return curves, {"projection_mae_price": np.abs(adjustment).mean(1),
        "projection_rmse_price": np.sqrt(np.mean(adjustment**2, axis=1)),
        "score_consistency_error": np.abs(curves.mean(1)-target_scores),
        "price_bound_projection": scale < 1.-1e-12, "shape_scale": scale,
        "raw_shape_span_price": cumulative[:, -1], "final_shape_span_price": np.ptp(curves, axis=1),
        "shape_min_increment": np.diff(curves, axis=1).min(1),
        "flat_curve": np.ptp(curves, axis=1) < 1e-8,
        "flat_due_to_price_bound": (scale < 1e-12) & (cumulative[:, -1] > 1e-8)}


def _strategy_branch_features(plain: np.ndarray, state: dict, capacities: np.ndarray,
                               prior: dict, with_history: bool) -> tuple:
    if with_history:
        baseline = state["latest_curves"]
        low, high = state["latest_qmin"], state["latest_qmax"]
        x = np.column_stack((plain, state["features"]))
        count = state["diagnostics"].history_count.to_numpy()
    else:
        baseline, low, high, count = _prior_for_plain(prior, plain)
        x = np.column_stack((plain, baseline, low/capacities, high/capacities))
    return x, baseline, low, high, count


def _strategy_domains(reference: dict, price_bounds: tuple) -> tuple[np.ndarray, np.ndarray]:
    """The three conditional mean domains, using a frozen fit-stage price range."""
    lower = np.asarray(reference["lower_threshold"], float)
    upper = np.asarray(reference["upper_threshold"], float)
    floor, ceiling = map(float, price_bounds)
    if (not np.isfinite(lower).all() or not np.isfinite(upper).all()
            or np.any(lower > upper + 1e-8)
            or np.any(lower < floor - 1e-8) or np.any(upper > ceiling + 1e-8)):
        raise ValueError("策略参考阈值必须有序且位于该训练阶段价格范围内")
    return (np.stack((np.full(len(lower), floor), lower, upper)),
            np.stack((lower, upper, np.full(len(lower), ceiling))))


def _strategy_position_targets(scores: np.ndarray, labels: np.ndarray,
                                reference: dict, price_bounds: tuple) -> dict:
    """Map each OOF-classified mean to its own interval; warmup stays missing."""
    scores, labels = np.asarray(scores, float), np.asarray(labels, int)
    valid = labels >= 0
    # Warmup reference rows are deliberately NaN. Do not manufacture thresholds
    # for them simply to get a complete numeric training matrix.
    lower = np.full(len(scores), np.nan)
    upper = np.full(len(scores), np.nan)
    position = np.full(len(scores), np.nan)
    degenerate = np.zeros(len(scores), bool)
    if valid.any():
        subset = {key: np.asarray(reference[key])[valid]
                  for key in ("lower_threshold", "upper_threshold")}
        lo, hi = _strategy_domains(subset, price_bounds)
        index = np.arange(valid.sum())
        lower[valid], upper[valid] = lo[labels[valid], index], hi[labels[valid], index]
        if np.any(scores[valid] < lower[valid]-1e-7) or np.any(scores[valid] > upper[valid]+1e-7):
            raise ValueError("OOF策略标签与条件域不一致，不能截断真实训练目标")
        width = upper[valid] - lower[valid]
        degenerate[valid] = width <= 1e-8
        u = np.divide(scores[valid] - lower[valid], width,
                      out=np.full(valid.sum(), .5), where=width > 1e-8)
        if np.any(u < -1e-7) or np.any(u > 1. + 1e-7):
            raise ValueError("OOF策略标签与条件域不一致，不能截断真实训练目标")
        position[valid] = np.clip(u, 0., 1.)  # floating-point tolerance only
    return {"domain_lower": lower, "domain_upper": upper,
            "position": position, "domain_degenerate": degenerate}


def _position_features(x: np.ndarray, baseline_score: np.ndarray,
                         lower: np.ndarray, upper: np.ndarray) -> np.ndarray:
    width = upper - lower
    # Recent price locates the prevailing state relative to the requested class;
    # it is an explanatory feature, never a target that must be hard-clipped.
    relative_baseline = (baseline_score - lower) / np.maximum(width, 1.)
    return np.column_stack((x, lower, upper, width, relative_baseline, width <= 1e-8))


def _fit_strategy_branch(plain: np.ndarray, state: dict, curves: np.ndarray,
                          qmin: np.ndarray, qmax: np.ndarray, capacities: np.ndarray,
                          prior: dict, settings: dict, leaf: int, with_history: bool,
                          positions: dict) -> dict:
    x, baseline, low, high, _ = _strategy_branch_features(plain, state, capacities, prior, with_history)
    score, base_score = curves.mean(1), baseline.mean(1)
    tree_settings = {**settings, "n_estimators": int(settings.get("quote_shape_estimators", 64)),
                     "max_leaf_nodes": int(settings.get("quote_shape_max_leaf_nodes", 256))}
    position_x = _position_features(x, base_score, positions["domain_lower"], positions["domain_upper"])
    identified = ~positions["domain_degenerate"]
    if not identified.any():
        identified = np.ones(len(curves), bool)
    increments = np.diff(curves, axis=1)
    if np.any(increments < -1e-7):
        raise ValueError("训练报价曲线逆序，请先修正输入来源")
    target = np.column_stack((np.maximum(increments, 0.), (qmin-low)/capacities, (qmax-high)/capacities))
    shape_x = np.column_stack((x, score, score-base_score))
    if settings.get("quote_backend") == "catboost":
        from catboost_quote import fit_catboost_heads
        heads = fit_catboost_heads(position_x[identified], positions["position"][identified], shape_x, target, settings)
    else:
        # ExtraTrees averages bounded targets. Other learners must provide an
        # explicit bounded position link rather than relying on this property.
        score_model = _forest(tree_settings, leaf).fit(position_x[identified], positions["position"][identified])
        scale = StandardScaler().fit(target)
        shape = _forest(tree_settings, leaf).fit(shape_x, scale.transform(target))
        heads = {"score_model": score_model, "shape_model": shape, "shape_scale": scale}
    return {**heads,
            "unit_prior": prior, "with_history": with_history, "n_training_rows": len(curves),
            "grid_size": curves.shape[1], "score_parameterization": "within_class_position",
            "n_identified_positions": int((~positions["domain_degenerate"]).sum())}


def _fit_strategy_models(plain: np.ndarray, states: dict, curves: np.ndarray,
                          qmin: np.ndarray, qmax: np.ndarray, capacities: np.ndarray,
                          labels: np.ndarray, unit_indices: np.ndarray, n_units: int,
                          settings: dict, leaf: int, reference: dict) -> dict:
    """Three strategy experts share all error groups; each has a no-history branch."""
    prior = _fit_unit_priors(curves, qmin, qmax, unit_indices, n_units)
    result = {"strategies": [], "unit_prior": prior,
              "price_bounds": (float(curves.min()), float(curves.max())),
              "unit_class_counts": np.zeros((n_units, 3), int), "n_units": n_units,
              "support_shrinkage_strength": float(settings.get("quote_support_shrinkage_strength", 16.)),
              "unit_position_prior": np.empty((n_units, 3)), "pooled_position_prior": np.empty(3),
              "unit_identified_position_counts": np.zeros((n_units, 3), int),
              "score_parameterization": "within_class_position",
              "position_prior_policy": POSITION_PRIOR_POLICY}
    positions = _strategy_position_targets(curves.mean(1), labels, reference, result["price_bounds"])
    result["n_degenerate_training_domains"] = int(positions["domain_degenerate"].sum())
    def take_positions(index: Any) -> dict:
        return {key: value[index] for key, value in positions.items()}
    for strategy, name in enumerate(STRATEGY_NAMES):
        selected = np.asarray(labels) == strategy
        if selected.sum() < 3:
            raise ValueError(f"相对{name}策略仅{selected.sum()}个OOF标签，无法训练独立模型")
        for unit in range(n_units):
            result["unit_class_counts"][unit, strategy] = int((selected & (unit_indices == unit)).sum())
        identified = selected & ~positions["domain_degenerate"]
        pooled = float(positions["position"][identified].mean()) if identified.any() else .5
        result["pooled_position_prior"][strategy] = pooled
        for unit in range(n_units):
            own = identified & (unit_indices == unit)
            result["unit_position_prior"][unit, strategy] = float(positions["position"][own].mean()) if own.any() else pooled
            result["unit_identified_position_counts"][unit, strategy] = own.sum()
        cold_state = _take_quote_state(states[1], selected)
        no_history = _fit_strategy_branch(plain[selected], cold_state, curves[selected], qmin[selected],
            qmax[selected], capacities[selected], prior, settings, leaf, False, take_positions(selected))
        indices, histories = [], []
        for horizon in QUOTE_HISTORY_HORIZONS:
            usable = selected & ~states[horizon]["diagnostics"].cold_start.to_numpy(bool)
            if usable.any():
                indices.append(np.flatnonzero(usable)); histories.append(_take_quote_state(states[horizon], usable))
        history_model = no_history
        if indices:
            index = np.concatenate(indices)
            history_model = _fit_strategy_branch(plain[index], _stack_quote_states(histories), curves[index],
                qmin[index], qmax[index], capacities[index], prior, settings, leaf, True, take_positions(index))
        result["strategies"].append({"strategy": name, "n_labeled_bids": int(selected.sum()),
            "history_branch": history_model, "no_history_branch": no_history})
    return result


def _predict_strategy_models(model: dict, plain: np.ndarray, state: dict,
                              capacities: np.ndarray, reference: dict,
                              force_no_history: bool = False,
                              *, position_weight_override: np.ndarray | None = None) -> dict:
    if model.get("position_prior_policy") not in POSITION_PRIOR_POLICIES:
        raise ValueError("旧类内位置模型未按兼容近期报价先验回测，请重新训练")
    n, grid = state["baseline_curves"].shape
    cold = state["diagnostics"].cold_start.to_numpy(bool) | force_no_history
    result = {field: np.empty((3, n, grid) if field == "curves" else (3, n))
              for field in ("curves", "qmin", "qmax", "target_scores", "raw_target_scores")}
    result["projection"] = {}
    bounds = model["price_bounds"]
    lower = np.asarray(reference["lower_threshold"], float)
    upper = np.asarray(reference["upper_threshold"], float)
    domain_low, domain_high = _strategy_domains(reference, bounds)
    identity = plain[:, -model["n_units"]:]
    support = identity @ model["unit_class_counts"]
    strength = model["support_shrinkage_strength"]
    support_weight = support / np.maximum(support + strength, 1e-12)
    fitted_position_prior = identity @ model["unit_position_prior"]
    unknown = identity.sum(1) < .5
    fitted_position_prior[unknown] = model["pooled_position_prior"]
    position_prior = fitted_position_prior.copy()
    latest_score = np.full(n, np.nan)
    latest_class = np.full(n, -1, int)
    available = ~cold
    # Do not even read the latest curves for the no-history/cold branch. A
    # historical quote influences a strategy prior only when it already belongs
    # to that frozen class; unrelated latest prices are never truncated into it.
    if available.any():
        latest_score[available] = state["latest_curves"][available].mean(1)
        latest_class[available] = _strategy_labels(latest_score[available], {
            "lower_threshold": lower[available], "upper_threshold": upper[available]})
    # Grid averaging may move an exactly equal threshold by a few ulps. This is
    # much tighter than the class-label tolerance, and cannot admit a materially
    # incompatible latest price. Record the resulting price-roundoff correction.
    roundoff_tolerance = 16.*np.finfo(float).eps*max(1., abs(bounds[0]), abs(bounds[1]))
    within_bounds = available & (latest_score >= bounds[0]-roundoff_tolerance) & (latest_score <= bounds[1]+roundoff_tolerance)
    latest_position = np.full((3, n), np.nan)
    latest_roundoff = np.full((3, n), np.nan)
    compatible = np.zeros((3, n), bool)
    for strategy in range(3):
        lo, hi = domain_low[strategy], domain_high[strategy]
        selected = (within_bounds & (latest_class == strategy) & (hi-lo > 1e-8)
                    & (latest_score >= lo-roundoff_tolerance) & (latest_score <= hi+roundoff_tolerance))
        compatible[strategy] = selected
        raw_latest_position = (latest_score[selected]-lo[selected])/(hi[selected]-lo[selected])
        latest_position[strategy, selected] = np.clip(raw_latest_position, 0., 1.)
        latest_roundoff[strategy, selected] = (lo[selected]+latest_position[strategy, selected]*(hi[selected]-lo[selected])
                                             - latest_score[selected])
        position_prior[selected, strategy] = latest_position[strategy, selected]
    position_weight = support_weight.copy()
    adaptive_diagnostics = None
    if model.get("position_prior_policy") == ADAPTIVE_POSITION_PRIOR_POLICY:
        from adaptive_prior import hierarchical_positions, reliability_weights
        if "position_bank" not in model or "reliability_bank" not in model:
            raise ValueError("自适应报价模型缺少历史位置银行或样本外可靠性校准")
        query = pd.DataFrame({"date": state["diagnostics"].target_date.astype(str),
            "unit_id": state["diagnostics"].unit_id.astype(str),
            "unit_index": np.where(unknown, -1, identity.argmax(1))})
        prior_result = hierarchical_positions(model["position_bank"], query, reference, state,
                                              force_no_history=force_no_history)
        position_prior = np.asarray(prior_result["prior"], float)
        # Retain the genuine legacy frozen parameter as an explicitly labeled
        # comparison. The current hierarchical prior can include a latest quote
        # and must never be relabeled as a frozen fitted parameter.
        adaptive_diagnostics = prior_result["diagnostics"].reset_index(drop=True)
        if model["fusion_mode"] != "hierarchical_fixed":
            horizons = state["diagnostics"].history_horizon_days.dropna().unique()
            horizon = None if force_no_history or not len(horizons) else int(horizons[0])
            if len(horizons) > 1:
                raise ValueError("每次可靠性预测仅接受一个历史可见间隔")
            confidence = reliability_weights(model["reliability_bank"], query, prior_result,
                horizon=horizon, mode=model["fusion_mode"])
            position_weight = np.asarray(confidence["model_weight"], float)
            adaptive_diagnostics = pd.concat((adaptive_diagnostics,
                confidence["diagnostics"].reset_index(drop=True)), axis=1)
            adaptive_diagnostics = adaptive_diagnostics.loc[:, ~adaptive_diagnostics.columns.duplicated(keep="last")]
        if (position_prior.shape != (n, 3) or position_weight.shape != (n, 3)
                or not np.isfinite(position_prior).all() or not np.isfinite(position_weight).all()
                or np.any((position_prior < 0) | (position_prior > 1))
                or np.any((position_weight < 0) | (position_weight > 1))):
            raise ValueError("自适应位置先验及融合权重必须有界且与三类报价一一对应")
    if model.get("position_prior_policy") == RECENT_ADAPTIVE_POSITION_PRIOR_POLICY:
        from adaptive_prior import recent_risk_weights
        if "recent_risk_bank" not in model:
            raise ValueError("近期状态自适应模型缺少前向误差校准库")
        query = pd.DataFrame({"date": state["diagnostics"].target_date.astype(str),
            "unit_id": state["diagnostics"].unit_id.astype(str),
            "unit_index": np.where(unknown, -1, identity.argmax(1))})
        horizons = state["diagnostics"].history_horizon_days.dropna().unique()
        if len(horizons) > 1:
            raise ValueError("每次可靠性预测仅接受一个历史可见间隔")
        horizon = None if force_no_history or not len(horizons) else int(horizons[0])
        confidence = recent_risk_weights(model["recent_risk_bank"], query,
            compatible.T, support_weight, horizon=horizon, mode=model["fusion_mode"])
        position_weight = confidence["model_weight"]
        adaptive_diagnostics = confidence["diagnostics"]
    fixed_fusion = model.get("position_fusion_override")
    if fixed_fusion is not None:
        if model["position_prior_policy"] != POSITION_PRIOR_POLICY:
            raise ValueError("固定位置融合只能用于原近期先验，不能覆盖自适应风险诊断")
        if fixed_fusion.get("kind") == "constant":
            position_weight = np.full((n, 3), float(fixed_fusion["value"]))
        elif fixed_fusion.get("kind") == "support_k":
            k = float(fixed_fusion["k"])
            if not np.isfinite(k) or k <= 0:
                raise ValueError("固定位置收缩强度必须有限且为正")
            position_weight = support/(support+k)
        else:
            raise ValueError("未知固定位置融合方法")
        if not np.isfinite(position_weight).all() or np.any((position_weight < 0) | (position_weight > 1)):
            raise ValueError("固定位置融合权重必须位于[0,1]")
    # Controlled ablations change only the mean-position blend. Shape/quantity
    # retain their original support weights; each candidate is fully decoded.
    if position_weight_override is not None:
        position_weight = np.asarray(position_weight_override, float)
        if (position_weight.shape != (n, 3) or not np.isfinite(position_weight).all()
                or np.any((position_weight < 0) | (position_weight > 1))):
            raise ValueError("Position ablation weights must be bounded n-by-3 values")
    result["strategy_position"] = np.empty((3, n))
    result["strategy_position_model"] = np.empty((3, n))
    result["strategy_position_prior"] = position_prior.T
    result["strategy_position_fitted_prior"] = fitted_position_prior.T
    result["strategy_latest_compatible"] = compatible
    result["strategy_latest_position"] = latest_position
    result["strategy_latest_position_roundoff_price"] = latest_roundoff
    result["position_prior_policy"] = model["position_prior_policy"]
    result["position_model_weight"] = position_weight.T
    result["strategy_domain_lower"], result["strategy_domain_upper"] = domain_low, domain_high
    result["strategy_domain_degenerate"] = domain_high-domain_low <= 1e-8
    baseline_score, prior_counts = np.empty(n), np.empty(n)
    for strategy, expert in enumerate(model["strategies"]):
        for selected, branch in ((~cold, "history_branch"), (cold, "no_history_branch")):
            if not selected.any():
                continue
            fitted = expert[branch]
            state_part = _take_quote_state(state, selected)
            x, base, low, high, counts = _strategy_branch_features(
                plain[selected], state_part, capacities[selected], fitted["unit_prior"], fitted["with_history"])
            base_score = base.mean(1)
            weight = support_weight[selected, strategy]
            lo, hi = domain_low[strategy, selected], domain_high[strategy, selected]
            position_x = _position_features(x, base_score, lo, hi)
            learned_position = fitted["score_model"].predict(position_x)
            if np.any(learned_position < -1e-10) or np.any(learned_position > 1.+1e-10):
                raise ValueError("类内位置模型必须内生有界，不能截断越界预测")
            learned_position = np.clip(learned_position, 0., 1.)  # machine precision only
            mean_weight = position_weight[selected, strategy]
            position = mean_weight*learned_position + (1.-mean_weight)*position_prior[selected, strategy]
            raw_score = lo + position*(hi-lo)
            score = raw_score.copy()
            result["strategy_position"][strategy, selected] = position
            result["strategy_position_model"][strategy, selected] = learned_position
            predicted = fitted["shape_scale"].inverse_transform(fitted["shape_model"].predict(
                np.column_stack((x, score, score-base_score))))
            if fitted.get("shape_link") == "log1p_nonnegative":
                from catboost_quote import decode_log_increments
                predicted[:, :grid-1] = decode_log_increments(predicted[:, :grid-1])
            learned_increments = predicted[:, :grid-1]
            own_increments = np.maximum(np.diff(base, axis=1), 0.)
            increments = weight[:, None] * learned_increments + (1.-weight[:, None]) * own_increments
            curve, projection = _shape_from_increments(increments, score, bounds)
            qmax = np.clip(high + weight * predicted[:, grid] * capacities[selected], .05*capacities[selected], capacities[selected])
            qmin = np.clip(low + weight * predicted[:, grid-1] * capacities[selected], 0., qmax*(1.-1e-6))
            for field, value in (("curves", curve), ("qmin", qmin), ("qmax", qmax),
                                  ("target_scores", score), ("raw_target_scores", raw_score)):
                result[field][strategy, selected] = value
            baseline_score[selected], prior_counts[selected] = base_score, counts
            for field, value in projection.items():
                if field not in result["projection"]:
                    result["projection"][field] = np.empty((3, n), dtype=value.dtype)
                result["projection"][field][strategy, selected] = value
    result["class_target_adjustment_price"] = result["target_scores"] - result["raw_target_scores"]
    # Retained numeric compatibility field; no quantile swapping is performed.
    result["quantile_rearrangement_price"] = np.zeros((3, n))
    diagnostics = state["diagnostics"].copy()
    diagnostics["prediction_branch"] = np.where(cold, "no_history", "history")
    diagnostics["baseline_score"] = baseline_score
    diagnostics["baseline_source"] = np.where(cold, "fitted_unit_prior", "latest_available_quote")
    diagnostics["baseline_training_observations"] = prior_counts.astype(int)
    diagnostics["reference_offer_price"] = reference["reference_score"]
    diagnostics["strategy_lower_threshold"], diagnostics["strategy_upper_threshold"] = lower, upper
    diagnostics["reference_unit_training_observations"] = reference["unit_observations"].astype(int)
    diagnostics["position_prior_policy"] = model["position_prior_policy"]
    diagnostics["latest_quote_offer_price"] = latest_score
    diagnostics["unit_training_observations"] = (identity @ model["unit_prior"]["observations"]).astype(int)
    for strategy, name in enumerate(STRATEGY_NAMES):
        diagnostics[f"unit_{name}_training_observations"] = support[:, strategy].astype(int)
        diagnostics[f"unit_{name}_support_weight"] = support_weight[:, strategy]
        diagnostics[f"{name}_position_model_weight"] = position_weight[:, strategy]
        diagnostics[f"{name}_strategy_position"] = result["strategy_position"][strategy]
        diagnostics[f"{name}_strategy_position_model"] = result["strategy_position_model"][strategy]
        diagnostics[f"{name}_strategy_position_prior"] = position_prior[:, strategy]
        diagnostics[f"{name}_strategy_position_fitted_prior"] = fitted_position_prior[:, strategy]
        diagnostics[f"{name}_latest_quote_compatible"] = compatible[strategy]
        diagnostics[f"{name}_latest_strategy_position"] = latest_position[strategy]
        diagnostics[f"{name}_latest_position_roundoff_price"] = latest_roundoff[strategy]
        diagnostics[f"{name}_strategy_domain_degenerate"] = result["strategy_domain_degenerate"][strategy]
        fitted_source = np.where(
            identity @ model["unit_identified_position_counts"][:, strategy] > 0,
            "fitted_unit_class_position", "fitted_pooled_class_position")
        diagnostics[f"{name}_fitted_position_prior_source"] = fitted_source
        diagnostics[f"{name}_position_prior_source"] = np.where(
            compatible[strategy], "compatible_latest_quote", fitted_source)
        if model["position_prior_policy"] == ADAPTIVE_POSITION_PRIOR_POLICY:
            diagnostics[f"{name}_fitted_position_prior_source"] = "legacy_fitted_position_comparison_only"
            diagnostics[f"{name}_position_prior_source"] = np.where(compatible[strategy],
                "hierarchical_history_with_compatible_latest", "hierarchical_fitted_bank")
    if adaptive_diagnostics is not None:
        adaptive_diagnostics = adaptive_diagnostics.drop(columns=[
            key for key in adaptive_diagnostics if key in diagnostics], errors="ignore")
        diagnostics = pd.concat((diagnostics.reset_index(drop=True), adaptive_diagnostics), axis=1)
    diagnostics["class_domain_adjustment_max_price"] = np.abs(result["class_target_adjustment_price"]).max(0)
    diagnostics["quantile_rearrangement_max_price"] = 0.
    diagnostics["shape_scale_min"] = result["projection"]["shape_scale"].min(0)
    diagnostics["flat_curve_count"] = result["projection"]["flat_curve"].sum(0)
    for field in ("projection_rmse_price", "projection_mae_price", "score_consistency_error"):
        diagnostics[field] = result["projection"][field].max(0)
    result["diagnostics"], result["reference"], result["support"] = diagnostics, reference, support.T
    result["support_weight"] = support_weight.T
    return result


def _strategy_metrics(actual: np.ndarray, prediction: dict, bids: pd.DataFrame,
                        actual_classes: np.ndarray) -> dict:
    point = _quote_metrics(actual, (prediction["curves"][1], prediction["qmin"][1], prediction["qmax"][1]),
                           bids.reset_index(drop=True), np.ones(len(bids), bool))["all_test"]
    scores, predicted = actual.mean(1), prediction["target_scores"]
    error = np.abs(predicted[1] - scores)
    rows = np.arange(len(actual))
    matched = (prediction["curves"][actual_classes, rows], prediction["qmin"][actual_classes, rows],
               prediction["qmax"][actual_classes, rows])
    match_metrics = _quote_metrics(actual, matched, bids.reset_index(drop=True), np.ones(len(bids), bool))["all_test"]
    parameterization = {}
    if "strategy_position" in prediction:
        position = prediction["strategy_position"]
        parameterization = {
            "class_domain_adjustment_max_price": float(np.abs(prediction["class_target_adjustment_price"]).max()),
            "position_min": float(position.min()), "position_max": float(position.max()),
            "position_mean": float(position.mean()), "position_std": float(position.std()),
            "position_endpoint_fraction": float(np.mean((position <= 1e-8) | (position >= 1.-1e-8))),
            "degenerate_domain_fraction": float(prediction["strategy_domain_degenerate"].mean()),
            "compatible_latest_prior_fraction": float(prediction["strategy_latest_compatible"].mean())}
    return {**point, **parameterization, "curve_mae_price": point["curve_unweighted_mae_price"],
        "score_mae_price": float(error.mean()), "score_error_p95_price": float(np.quantile(error, .95)),
        "score_error_p99_price": float(np.quantile(error, .99)), "score_error_max_price": float(error.max()),
        "matched_strategy_curve_mae_price": match_metrics["curve_unweighted_mae_price"],
        "matched_strategy_curve_mw_weighted_mae_price": match_metrics["curve_mw_weighted_mae_price"],
        "matched_strategy_score_mae_price": float(np.abs(predicted[actual_classes, rows]-scores).mean()),
        "actual_class_counts": dict(zip(STRATEGY_NAMES, np.bincount(actual_classes, minlength=3).tolist())),
        "scenario_span_coverage": float(np.mean((scores >= predicted[0]) & (scores <= predicted[2]))),
        "mean_interval_width_price": float((predicted[2]-predicted[0]).mean()),
        "score_levels_ordered": bool((np.diff(predicted, axis=0) >= -1e-9).all()),
        "shape_score_consistency_max_error": float(np.abs(prediction["curves"].mean(2)-predicted).max()),
        "pinball_mean": None, "coverage_25_75": None,
        "interpretation": "three relative strategy representatives, not conditional quantiles; matched class uses actual mean only for posthoc assessment"}


def _train_conditional_quotes(data: dict, dates: np.ndarray, x_da: np.ndarray,
                              split_labels: np.ndarray, evaluation_groups: np.ndarray,
                              production_groups: np.ndarray, settings: dict,
                              config: dict, metrics: dict, *, frozen_labels: dict | None = None,
                              reference_models: dict | None = None) -> dict:
    """Cross-error-group relative strategies; labels and selection are chronological."""
    bids, units = data["bids"].copy().reset_index(drop=True), data["units"].copy().reset_index(drop=True)
    curves = np.asarray(data["bid_curves"], float)
    history = data.get("quote_history", bids).copy().reset_index(drop=True)
    history_curves = np.asarray(data.get("quote_history_curves", curves), float)
    date_index, unit_index = {str(d): i for i, d in enumerate(dates)}, {str(u): i for i, u in enumerate(units.unit_id)}
    di, ui = np.array([date_index[str(d)] for d in bids.date]), np.array([unit_index[str(u)] for u in bids.unit_id])
    reference_date = str(data.get("reference_date", dates[-1]))
    if (history.date.astype(str) >= reference_date).any() or history.duplicated(["date", "unit_id"]).any():
        raise ValueError("报价历史必须唯一且严格早于仿真日")
    masks = {name: split_labels[di] == name for name in ("train", "validation", "test")}
    masks["trainvalid"], masks["final"] = masks["train"] | masks["validation"], np.ones(len(bids), bool)
    capacity = {stage: _capacity_from_history(bids.loc[masks[stage]], units) for stage in ("train", "trainvalid", "final")}
    space = _space_reference_features(data["da"])
    labels = frozen_labels if frozen_labels is not None else _causal_strategy_labels(data["da"], dates, bids, curves, units, settings)
    references = {}
    for stage in ("train", "trainvalid", "final"):
        selected = masks[stage]
        if reference_models is not None and stage in reference_models:
            references[stage] = reference_models[stage]
        else:
            references[stage] = _fit_strategy_reference(space[di[selected]], ui[selected], capacity[stage][ui[selected]],
                                                        curves[selected], len(units), settings)
    state_cache, position_stage_audits, position_stage_tables = {}, {}, {}
    backend = settings.get("quote_backend", "forest")
    training_log = []
    def design(mask: np.ndarray, stage: str) -> tuple:
        cap = capacity[stage][ui[mask]]
        groups = production_groups if stage == "final" else evaluation_groups
        plain = np.column_stack((x_da[di[mask]], np.asarray(data["errors"])[di[mask]],
            np.eye(5)[groups[di[mask]]], cap, np.eye(len(units))[ui[mask]])).astype(np.float32)
        target = bids.loc[mask, ["date", "unit_id"]].reset_index(drop=True)
        return plain, cap, target
    def fit(stage: str, leaf: int, parameters: dict | None = None) -> dict:
        from time import perf_counter
        started = perf_counter()
        mask = masks[stage]
        plain, cap, targets = design(mask, stage)
        if stage not in state_cache:
            state_cache[stage] = {h: _quote_history_state(history, history_curves, targets, cap, h)
                                  for h in QUOTE_HISTORY_HORIZONS}
        fit_settings = dict(settings)
        if backend == "catboost":
            fit_settings.update({"catboost_"+key: value for key, value in (parameters or {}).items()})
        def fit_estimators():
            return _fit_strategy_models(plain, state_cache[stage], curves[mask], bids.loc[mask, "qmin"].to_numpy(float),
                bids.loc[mask, "qmax"].to_numpy(float), cap, labels["labels"][mask], ui[mask], len(units), fit_settings, leaf,
                reference={key: labels[key][mask] for key in ("lower_threshold", "upper_threshold")})
        cache_hit = False
        if backend == "catboost":
            from catboost_quote import fit_stage_cached
            print(f"[CatBoost拟合] stage={stage}，{int(mask.sum())}条报价，参数={parameters}", flush=True)
            fitted, cache_hit = fit_stage_cached(stage, parameters, fit_estimators, config.get("_catboost_stage_cache"))
        else:
            fitted = fit_estimators()
        # Only the train stage repeats across validation candidates. Later
        # stages rebuild prediction histories independently, so retaining all
        # four augmented training states needlessly accumulates memory.
        if backend == "catboost" and stage != "train":
            state_cache.pop(stage, None)
        stage_targets = _strategy_position_targets(curves[mask].mean(1), labels["labels"][mask],
            {key: labels[key][mask] for key in ("lower_threshold", "upper_threshold")}, fitted["price_bounds"])
        table = bids.loc[mask, ["date", "unit_id"]].copy().reset_index(drop=True)
        table["training_stage"] = stage
        table["strategy_index"] = labels["labels"][mask]
        table["reference_training_end"] = labels["reference_training_end"][mask]
        table["actual_offer_price"] = curves[mask].mean(1)
        for key, value in stage_targets.items():
            table[key] = value
        position_stage_tables[stage] = table
        priors = []
        for unit, row in units.iterrows():
            for strategy, name in enumerate(STRATEGY_NAMES):
                priors.append({"unit_id": str(row.unit_id), "strategy": name,
                    "position_prior": float(fitted["unit_position_prior"][unit, strategy]),
                    "pooled_position_prior": float(fitted["pooled_position_prior"][strategy]),
                    "n_identified_positions": int(fitted["unit_identified_position_counts"][unit, strategy]),
                    "n_class_labels": int(fitted["unit_class_counts"][unit, strategy])})
        position_stage_audits[stage] = {"train_end": str(table.date.max()),
            "price_bounds": list(fitted["price_bounds"]),
            "n_degenerate_domains": fitted["n_degenerate_training_domains"], "position_priors": priors}
        if backend == "catboost":
            training_log.append({"stage": stage, "parameters": dict(parameters or {}),
                "elapsed_seconds": perf_counter()-started, "n_training_bids": int(mask.sum()), "cache_hit": cache_hit,
                "branches": [{"strategy": expert["strategy"], "branch": branch,
                    "n_training_rows": expert[branch]["n_training_rows"],
                    "constant_position": bool(getattr(expert[branch]["score_model"], "is_constant", False))}
                    for expert in fitted["strategies"] for branch in ("history_branch", "no_history_branch")]})
        return fitted
    def predict(model: dict, mask: np.ndarray, stage: str, horizon: int | None) -> tuple:
        plain, cap, targets = design(mask, stage)
        reference = _predict_strategy_reference(references[stage], space[di[mask]], ui[mask], cap)
        state = _quote_history_state(history, history_curves, targets, cap, horizon)
        return _predict_strategy_models(model, plain, state, cap, reference, horizon is None), _strategy_labels(curves[mask].mean(1), reference)
    quote_metrics = metrics["quotes"]
    quote_metrics.update({"generator": "space_relative_strategy_models", "selected_model": "interval_supervised",
        "method": "OOF same-unit/space relative labels; three bounded within-class position experts; nonnegative price increments",
        "n_matched_bids": len(bids), "n_complete_history_bids": len(history), "n_units": len(units),
        "strategy_definition": "same-unit same-space conditional thresholds q33/q67, ties medium; reference excludes all rolling quote history",
        "level_definition": "low/medium/high relative strategy classes, independently trained across all five error groups",
        "coverage_note": "scenario span is descriptive, not a probability interval or system joint probability",
        "selection_policy": "validation only, average class-matched curve MAE over gap0/gap3/no-history; test never selects parameters",
        "baseline_policy": "latest quote and 7/30/lifetime states are position features; latest shape/quantity remain anchors; mean is never latest plus residual then clipped",
        "score_parameterization": "u=(actual_mean-OOF_class_lower)/(OOF_class_upper-OOF_class_lower); forests average u in [0,1]; mean=L+u*(H-L), no class-domain clipping",
        "position_prior_policy": POSITION_PRIOR_POLICY,
        "position_prior_information": "latest eligible quote replaces the fitted position prior only in its frozen strict class, within both class and training price domains, with nondegenerate width; ties medium; no-history/cold never read latest; other classes retain fitted prior",
        "position_degenerate_policy": "width<=1e-8 has no identifiable position; set u=.5, exclude from score regression and priors when identifiable rows exist; report explicitly",
        "sparse_support_policy": "n/(n+16) blends predicted position with compatible latest-quote position when available, otherwise frozen unit-class mean position (class pool without identified own samples); increments/quantity still shrink to own latest/frozen prior; strength fixed before validation",
        "lag_information_policy": "complete valid history; source run date <= target-horizon; labels never use rolling history",
        "no_history_policy": "independent strategy position/shape branch with frozen own-unit training features; unseen units use train pool",
        "training_history_horizons": list(QUOTE_HISTORY_HORIZONS), "reference_quantiles": list(STRATEGY_REFERENCE_QUANTILES),
        "strategy_reference_audit": {"fold_rows": labels["fold_rows"], "warmup_days": labels["warmup_days"],
            "warmup_bids": labels["warmup_bids"], "warmup_policy": "excluded from strategy losses, retained for frozen reference/unit priors",
            "labeled_counts": dict(zip(STRATEGY_NAMES, np.bincount(labels["labels"][labels["labels"] >= 0], minlength=3).tolist())),
            "classification_features": "24 hourly thermal spaces + 5 space statistics + capacity + unit identity + frozen unit offset; no calendar or recent quote",
            "validation_reference_train_end": str(bids.loc[masks["train"], "date"].max()),
            "test_reference_train_end": str(bids.loc[masks["trainvalid"], "date"].max()), "test_reference_frozen": True},
        "interval_models": [], "per_bin_test": [], "history_horizon_metrics": [], "per_unit_test": []})
    candidates, best_leaf, best_parameters, best_value, best_model = [], None, None, np.inf, None
    parameter_candidates = config.get("catboost_candidates", []) if backend == "catboost" else [
        {"min_samples_leaf": int(leaf)} for leaf in config.get("quote_leaf_candidates", [3, 6])]
    for parameters in parameter_candidates:
        leaf = int(parameters.get("min_samples_leaf", 6))
        print(f"[报价{backend}] 三策略验证候选 {parameters}", flush=True)
        fitted = fit("train", leaf, parameters)
        measurements = []
        for horizon in (1, 4, None):
            if backend == "catboost":
                print(f"[CatBoost验证] {parameters}，history horizon={horizon}", flush=True)
            predicted, actual_classes = predict(fitted, masks["validation"], "train", horizon)
            measured = _strategy_metrics(curves[masks["validation"]], predicted, bids.loc[masks["validation"]], actual_classes)
            measurements.append({"horizon_days": horizon, **measured})
        value = float(np.mean([m["matched_strategy_curve_mae_price"] for m in measurements]))
        candidates.append({**parameters, "selection_score": value, "validation_cases": measurements})
        if value < best_value:
            best_leaf, best_parameters, best_value = leaf, dict(parameters), value
            # CatBoost is refitted at trainvalid after parameter selection;
            # only scores/configuration are needed from candidate estimators.
            if backend != "catboost":
                best_model = fitted
        del fitted
        gc.collect()
    if best_leaf is None:
        raise ValueError("缺少有效报价模型验证候选")
    if backend == "catboost":
        state_cache.pop("train", None)
        gc.collect()
    quote_metrics["strategy_model_selection"] = {"candidates": candidates,
        "chosen_min_samples_leaf": best_leaf if backend == "forest" else None,
        "chosen_parameters": best_parameters}
    del best_model
    print(f"[报价{backend}] 验证选择{best_parameters}，固定配置测试", flush=True)
    evaluated = fit("trainvalid", best_leaf, best_parameters)
    test_mask, test_bids = masks["test"], bids.loc[masks["test"]].reset_index(drop=True)
    actual = curves[test_mask]
    strict = ~np.asarray(data["daily_imputed"])[di[test_mask]]
    plain, cap, targets = design(test_mask, "trainvalid")
    prior = _prior_for_plain(evaluated["unit_prior"], plain)[:3]
    test_prediction_tables = []
    for horizon in (*QUOTE_HISTORY_HORIZONS, None):
        if backend == "catboost":
            print(f"[CatBoost测试] 固定参数，history horizon={horizon}", flush=True)
        predicted, actual_classes = predict(evaluated, test_mask, "trainvalid", horizon)
        measured = _strategy_metrics(actual, predicted, test_bids, actual_classes)
        if backend == "catboost":
            row = np.arange(len(actual))
            selected_curve = predicted["curves"][actual_classes, row]
            selected_score = predicted["target_scores"][actual_classes, row]
            lo, hi = predicted["strategy_domain_lower"][actual_classes, row], predicted["strategy_domain_upper"][actual_classes, row]
            target_u = np.divide(actual.mean(1)-lo, hi-lo, out=np.full(len(actual), np.nan), where=hi-lo > 1e-8)
            record = test_bids[["date", "unit_id"]].copy()
            record["horizon_days"], record["model_family"] = horizon, "catboost"
            record["actual_strategy_index"], record["strategy"] = actual_classes, np.asarray(STRATEGY_NAMES, object)[actual_classes]
            record["actual_width_mw"] = test_bids.qmax.to_numpy(float)-test_bids.qmin.to_numpy(float)
            record["matched_curve_mae_price"] = np.abs(selected_curve-actual).mean(1)
            record["matched_centered_shape_mae_price"] = np.abs((selected_curve-selected_curve.mean(1)[:, None])-(actual-actual.mean(1)[:, None])).mean(1)
            record["actual_offer_price"], record["predicted_offer_price"] = actual.mean(1), selected_score
            record["strategy_domain_lower"], record["strategy_domain_upper"] = lo, hi
            for field in ("reference_score", "lower_threshold", "upper_threshold"):
                record[field] = predicted["reference"][field]
            record["score_error"], record["signed_score_error"] = np.abs(selected_score-actual.mean(1)), selected_score-actual.mean(1)
            record["actual_position"], record["applied_position"] = target_u, predicted["strategy_position"][actual_classes, row]
            record["model_position"] = predicted["strategy_position_model"][actual_classes, row]
            record["prior_position"] = predicted["strategy_position_prior"][actual_classes, row]
            record["position_model_weight"] = predicted["position_model_weight"][actual_classes, row]
            record["position_error"] = np.abs(record.applied_position-record.actual_position)
            record["qmin_error_mw"] = np.abs(predicted["qmin"][actual_classes, row]-test_bids.qmin.to_numpy(float))
            record["qmax_error_mw"] = np.abs(predicted["qmax"][actual_classes, row]-test_bids.qmax.to_numpy(float))
            record["history_age_days"] = predicted["diagnostics"].history_age_days.to_numpy(float)
            record["reference_train_end"] = str(bids.loc[masks["trainvalid"], "date"].max())
            record["history_cutoff"] = "" if horizon is None else (pd.to_datetime(record.date)-pd.Timedelta(days=horizon)).dt.strftime("%Y-%m-%d")
            test_prediction_tables.append(record)
        fields = {"horizon_days": horizon, "missing_days": None if horizon is None else horizon-1,
            "mode": "no_history_strategy" if horizon is None else "relative_strategy",
            "start": str(test_bids.date.min()), "end": str(test_bids.date.max())}
        quote_metrics["history_horizon_metrics"].append({**fields, **measured})
        for uid, pos in test_bids.groupby("unit_id", sort=False).indices.items():
            part = {key: predicted[key][:, pos] for key in ("curves", "qmin", "qmax", "target_scores")}
            quote_metrics["per_unit_test"].append({**fields, "unit_id": str(uid),
                "unit_name": str(units.loc[units.unit_id.astype(str).eq(str(uid)), "unit_name"].iloc[0]),
                **_strategy_metrics(actual[pos], part, test_bids.iloc[pos], actual_classes[pos])})
        state = _quote_history_state(history, history_curves, targets, cap, horizon)
        latest = tuple(value.copy() for value in (state["latest_curves"], state["latest_qmin"], state["latest_qmax"]))
        cold = state["diagnostics"].cold_start.to_numpy(bool)
        for field in range(3):
            latest[field][cold] = prior[field][cold]
        baseline = _quote_metrics(actual, latest, test_bids, strict)
        score_error = np.abs(latest[0].mean(1)-actual.mean(1))
        baseline_fields = {**fields, "mode": "fitted_unit_prior_baseline" if horizon is None else "latest_known_quote_baseline"}
        quote_metrics["history_horizon_metrics"].append({**baseline_fields, **baseline["all_test"],
            "curve_mae_price": baseline["all_test"]["curve_unweighted_mae_price"],
            "score_error_p95_price": float(np.quantile(score_error, .95)), "score_error_p99_price": float(np.quantile(score_error, .99)),
            "score_error_max_price": float(score_error.max()), "pinball_mean": None, "coverage_25_75": None,
            "mean_interval_width_price": None, "cold_start_bids": int(cold.sum())})
        for uid, pos in test_bids.groupby("unit_id", sort=False).indices.items():
            unit_metric = _quote_metrics(actual[pos], tuple(v[pos] for v in latest), test_bids.iloc[pos].reset_index(drop=True), strict[pos])["all_test"]
            quote_metrics["per_unit_test"].append({**baseline_fields, "unit_id": str(uid),
                "unit_name": str(units.loc[units.unit_id.astype(str).eq(str(uid)), "unit_name"].iloc[0]),
                **unit_metric, "curve_mae_price": unit_metric["curve_unweighted_mae_price"],
                "score_error_p95_price": float(np.quantile(score_error[pos], .95)), "pinball_mean": None, "coverage_25_75": None})
        if horizon == 1:
            point = (predicted["curves"][1], predicted["qmin"][1], predicted["qmax"][1])
            quote_metrics["error_conditional"] = _quote_metrics(actual, point, test_bids, strict)
            quote_metrics["interval_supervised"] = quote_metrics["error_conditional"]
            quote_metrics["conditional_levels"] = measured
            quote_metrics["strategy_conditioned_test"] = measured
            quote_metrics["latest_known_quote_gap_1d"] = {"test": baseline, "policy": "complete latest valid history, frozen unit prior on cold start"}
            for group, name in enumerate(INTERVAL_IDS):
                selected = evaluation_groups[di[test_mask]] == group
                if not selected.any():
                    continue
                result = _quote_metrics(actual[selected], tuple(v[selected] for v in point), test_bids.loc[selected].reset_index(drop=True), strict[selected])
                quote_metrics["per_bin_test"].append({"boundary_id": name, **result})
                quote_metrics["interval_models"].append({"boundary_id": name, "shared_strategy_model": True,
                    "chosen_min_samples_leaf": best_leaf if backend == "forest" else None,
                    "chosen_parameters": best_parameters, "use_lag_features": True, "test_result": result,
                    "has_independent_no_history_branch": True})
    del evaluated
    gc.collect()
    historical = _historical_mean_prediction(bids.loc[masks["trainvalid"]].reset_index(drop=True), curves[masks["trainvalid"]], test_bids.unit_id.to_numpy())
    quote_metrics["per_unit_historical_mean"] = _quote_metrics(actual, historical, test_bids, strict)
    print(f"[报价{backend}] 三类策略跨组全历史重拟合{best_parameters}", flush=True)
    production = fit("final", best_leaf, best_parameters)
    support = []
    for unit, row in units.iterrows():
        for strategy, name in enumerate(STRATEGY_NAMES):
            support.append({"unit_id": str(row.unit_id), "unit_name": str(row.unit_name), "strategy": name,
                "n_training_bids": int(production["unit_class_counts"][unit, strategy]),
                "n_unit_training_bids": int(production["unit_prior"]["observations"][unit]),
                "support_weight": float(production["unit_class_counts"][unit, strategy] / (production["unit_class_counts"][unit, strategy] + production["support_shrinkage_strength"])),
                "position_prior": float(production["unit_position_prior"][unit, strategy]),
                "n_identified_positions": int(production["unit_identified_position_counts"][unit, strategy]),
                "position_prior_source": "fitted_unit_class_position" if production["unit_identified_position_counts"][unit, strategy] else "fitted_pooled_class_position",
                "scope": "all_five_error_groups",
                "zero_support_shape_uses_own_anchor": bool(production["unit_class_counts"][unit, strategy] == 0),
                "zero_support_mean_uses_applied_position_prior": bool(production["unit_class_counts"][unit, strategy] == 0)})
    quote_metrics["strategy_support"] = support
    state = _quote_history_state(history, history_curves,
        pd.DataFrame({"date": [reference_date]*len(units), "unit_id": units.unit_id}), capacity["final"], 1)
    diagnostic = state["diagnostics"]
    quote_metrics["reference_history_age"] = {"reference_date": reference_date, "latest_source_date": str(history.date.max()),
        "minimum_days": float(diagnostic.history_age_days.min()), "median_days": float(diagnostic.history_age_days.median()),
        "maximum_days": float(diagnostic.history_age_days.max()), "cold_start_units": int(diagnostic.cold_start.sum())}
    metrics["quote_residual"] = {"method": "retired: relative strategy experts", "n_oos_days": 0}
    metrics["quote_error_conditioning"] = {"method": "five error groups are features in shared relative-strategy models",
        "independent_test": [{"boundary_id": "all", **quote_metrics["conditional_levels"]}],
        "independent_test_note": "class-conditioned posthoc evaluation; scenario spread is not probabilistic"}
    monthly = bids.assign(month=bids.date.astype(str).str[:7], score=curves.mean(1)).groupby("month").agg(
        n_bids=("score", "size"), score_mean=("score", "mean"), score_median=("score", "median"))
    metrics["source_regime_shift_audit"] = {"monthly": monthly.reset_index().to_dict(orient="records"),
        "break_date": "2026-07-25", "interpretation": "historical strategy/data shift is retained; source alone cannot establish its cause"}
    label_table = bids[["date", "unit_id"]].copy()
    label_table["strategy_index"] = labels["labels"]
    label_table["strategy"] = np.array(["warmup", *STRATEGY_NAMES], dtype=object)[labels["labels"]+1]
    for key in ("reference_score", "lower_threshold", "upper_threshold", "reference_training_end", "reference_unit_observations"):
        label_table[key] = labels[key]
    label_table["actual_offer_price"] = curves.mean(1)
    position_targets = _strategy_position_targets(curves.mean(1), labels["labels"], labels, production["price_bounds"])
    for key, values in position_targets.items():
        label_table[key] = values
    quote_metrics["strategy_reference_audit"]["n_degenerate_training_domains"] = production["n_degenerate_training_domains"]
    quote_metrics["strategy_reference_audit"]["position_price_bounds"] = list(production["price_bounds"])
    quote_metrics["strategy_reference_audit"]["position_bounds_policy"] = "fixed segment-price range of each training stage; OOF conditional thresholds remain strictly historical; test/inference use the frozen corresponding-stage range"
    quote_metrics["strategy_position_stages"] = position_stage_audits
    additional = {}
    if backend == "catboost":
        quote_metrics["backend_training_log"] = training_log
        additional["quote_catboost_test_predictions"] = pd.concat(test_prediction_tables, ignore_index=True)
    return {**additional, "quote_generator": "space_relative_strategy_models", "quote_strategy_model": production,
        "quote_position_prior_policy": POSITION_PRIOR_POLICY,
        "quote_reference_model": references["final"], "quote_strategy_labels": label_table,
        "quote_strategy_position_targets": pd.concat(position_stage_tables.values(), ignore_index=True),
        "units": units, "quote_capacity": capacity["final"], "quote_price_bounds": production["price_bounds"],
        "quote_history": history, "quote_history_curves": history_curves,
        "quote_history_bid_ids": np.asarray(data.get("quote_history_bid_ids", [])),
        "quote_strategy_names": STRATEGY_NAMES, "quote_reference_quantiles": STRATEGY_REFERENCE_QUANTILES,
        "grid_size": curves.shape[1], "quote_history_policy": quote_metrics["lag_information_policy"],
        "quote_feature_columns": feature_names() + ["relative_space_error"] + [f"error_group_{i}" for i in range(5)]
                                 + ["unit_capacity_mw"] + [f"unit_{u}" for u in units.unit_id]}


def train_adaptive_quotes(data: dict, base_bundle: dict, config: dict | None = None) -> dict:
    """Calibrate hierarchical priors with forward errors; keep final experts fixed.

    The existing forest is the control. Its raw position/shape estimators and
    all boundary estimators are reused in the final bundle. Temporary prefix
    estimators supply strictly forward calibration errors and fair outer
    validation/test comparisons. Only validation selects the fusion mode.
    """
    from adaptive_prior import DEFAULTS, fit_position_bank, hierarchical_positions, fit_reliability_bank

    config = dict(config or {})
    if base_bundle.get("prepared_signature") != compute_data_signature(data):
        raise ValueError("自适应先验比较要求与基线完全相同的prepared数据")
    if (base_bundle.get("quote_model_family") not in (None, "forest")
            or base_bundle.get("quote_strategy_model", {}).get("position_prior_policy") != POSITION_PRIOR_POLICY):
        raise ValueError("自适应先验需要原始森林及兼容近期报价先验作为冻结对照")
    settings = dict(base_bundle.get("settings", {}))
    for key, value in DEFAULTS.items():
        settings["adaptive_" + key] = float(config.get("adaptive_" + key, value))
    warmup = int(config.get("adaptive_oof_warmup_days", 90))
    block = int(config.get("adaptive_oof_block_days", 60))
    leaf = 6  # Precommitted; no new test- or validation-driven tree search.
    horizons = (*QUOTE_HISTORY_HORIZONS, None)
    modes = ("legacy_fixed", "hierarchical_fixed", "independent_mse", "correlated_mse")
    dates = np.asarray(data["boundary_dates"]).astype(str)
    split = np.asarray(data["split_labels"]).astype(str)
    if len(dates) != len(split) or np.any(dates[1:] <= dates[:-1]):
        raise ValueError("自适应训练需要有序日期与固定时间分区")
    days = {name: np.flatnonzero(split == name) for name in ("train", "validation", "test")}
    if any(not len(index) for index in days.values()) or not (days["train"].max() < days["validation"].min() < days["test"].min()
                                                              and days["validation"].max() < days["test"].min()):
        raise ValueError("自适应训练的train/validation/test必须按时间隔离")
    train_stop, valid_stop = int(days["train"].max()+1), int(days["validation"].max()+1)
    if warmup < 5 or warmup >= train_stop or block < 1:
        raise ValueError("OOF预热必须早于训练集结束，且块长度至少一日")
    bids, units = data["bids"].copy().reset_index(drop=True), data["units"].copy().reset_index(drop=True)
    curves = np.asarray(data["bid_curves"], float)
    history = data.get("quote_history", bids).copy().reset_index(drop=True)
    history_curves = np.asarray(data.get("quote_history_curves", curves), float)
    date_lookup, unit_lookup = {d: i for i, d in enumerate(dates)}, {str(u): i for i, u in enumerate(units.unit_id)}
    di = np.array([date_lookup[str(d)] for d in bids.date])
    ui = np.array([unit_lookup[str(u)] for u in bids.unit_id])
    errors, da = np.asarray(data["errors"], float), np.asarray(data["da"], float)
    complete_days = ~np.asarray(data.get("daily_imputed", np.zeros(len(dates), bool)), bool)
    source_times = pd.to_datetime(data["daily_source_max_timestamps"]) if "daily_source_max_timestamps" in data else None
    x_da, space = make_features(da, dates), _space_reference_features(da)
    label_source = base_bundle["quote_strategy_labels"].copy()
    label_source["date"], label_source["unit_id"] = label_source.date.astype(str), label_source.unit_id.astype(str)
    label_source = label_source.set_index(["date", "unit_id"])
    label_table = label_source.loc[list(zip(bids.date.astype(str), bids.unit_id.astype(str)))].reset_index()
    labels = {"labels": label_table.strategy_index.to_numpy(int)}
    for key in ("lower_threshold", "upper_threshold", "reference_training_end"):
        labels[key] = label_table[key].to_numpy()
    labeled = labels["labels"] >= 0
    if np.any(pd.to_datetime(labels["reference_training_end"][labeled]).to_numpy() >= pd.to_datetime(bids.loc[labeled, "date"]).to_numpy()):
        raise ValueError("复用的策略标签含非历史reference")
    evaluation_edges = np.asarray(base_bundle["evaluation_interval_edges"], float)
    checkpoint_path, checkpoint = None, {"folds": {}}
    if config.get("output_dir"):
        import joblib
        from pathlib import Path
        checkpoint_path = Path(config["output_dir"]) / "models" / "adaptive_oof_checkpoint.joblib"
        source_root = Path(__file__).resolve().parent
        cache_key = joblib.hash({"prepared_signature": base_bundle["prepared_signature"], "settings": settings,
            "labels": label_table, "warmup": warmup, "block": block, "leaf": leaf,
            "modeling_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "prior_sha256": hashlib.sha256((source_root / "adaptive_prior.py").read_bytes()).hexdigest()})
        checkpoint["cache_key"] = cache_key
        if checkpoint_path.is_file():
            previous = joblib.load(checkpoint_path)
            if previous.get("cache_key") == cache_key:
                checkpoint = previous
                print(f"[自适应恢复] 已校验数据/标签/参数/源码哈希，可复用{len(checkpoint['folds'])}个OOF折", flush=True)

    def design(mask: np.ndarray, capacity: np.ndarray, edges: np.ndarray) -> tuple:
        cap = capacity[ui[mask]]
        groups = assign_error_intervals(errors[di[mask]], edges)
        plain = np.column_stack((x_da[di[mask]], errors[di[mask]], np.eye(5)[groups], cap,
                                 np.eye(len(units))[ui[mask]])).astype(np.float32)
        target = bids.loc[mask, ["date", "unit_id"]].reset_index(drop=True)
        target["unit_index"] = ui[mask]
        return plain, cap, target

    def fit_prefix(stop: int, *, outer: bool = False) -> dict:
        day_mask = np.arange(len(dates)) < stop
        if not outer:
            # RT interpolation rules were selected on the original outer train
            # window. Excluding all imputed prefix days prevents that selection
            # from looking ahead inside the newly introduced calibration folds.
            day_mask &= complete_days
        if not day_mask.any():
            raise ValueError("OOF前缀没有严格完整边界日")
        cutoff = pd.Timestamp(str(dates[stop]))
        if source_times is not None and source_times[day_mask].max() > cutoff:
            raise ValueError("前缀来源时间超过待预测日期；前日hour24等于首日00:00允许")
        mask = day_mask[di]
        capacity = _capacity_from_history(bids.loc[mask], units)
        # Outer comparisons reproduce the original estimator's frozen train
        # bins; additional OOF folds compute their bins from their own prefix.
        edges = evaluation_edges if outer else np.quantile(errors[day_mask], INTERVAL_CDF_EDGES[1:-1])
        plain, cap, targets = design(mask, capacity, edges)
        states = {h: _quote_history_state(history, history_curves, targets, cap, h) for h in QUOTE_HISTORY_HORIZONS}
        prefix_labels = {key: value[mask] for key, value in labels.items()}
        with threadpool_limits(limits=int(settings.get("n_jobs", 4))):
            expert = _fit_strategy_models(plain, states, curves[mask], bids.loc[mask, "qmin"].to_numpy(float),
                bids.loc[mask, "qmax"].to_numpy(float), cap, labels["labels"][mask], ui[mask], len(units), settings, leaf,
                reference={key: prefix_labels[key] for key in ("lower_threshold", "upper_threshold")})
            reference = _fit_strategy_reference(space[di[mask]], ui[mask], cap, curves[mask], len(units), settings)
        bank = fit_position_bank(bids.loc[mask].reset_index(drop=True), curves[mask], prefix_labels,
                                 expert["price_bounds"], ui[mask], capacity, settings)
        return {"expert": expert, "reference": reference, "capacity": capacity, "edges": edges,
                "position_bank": bank, "train_end": str(dates[np.flatnonzero(day_mask)[-1]]),
                "prefix_cut_date": str(dates[stop]), "n_train_bids": int(mask.sum()), "n_train_days": int(day_mask.sum()),
                "excluded_prefix_imputed_dates": dates[(np.arange(len(dates)) < stop) & ~complete_days].tolist() if not outer else [],
                "maximum_source_timestamp": str(source_times[day_mask].max()) if source_times is not None else None}

    # No OOF block crosses an outer split boundary. Each target appears in
    # exactly one fold, and each horizon is kept in a separate error layer.
    cuts = sorted(set([*range(warmup, len(dates), block), train_stop, valid_stop, len(dates)]))
    cuts = [cut for cut in cuts if cut >= warmup]
    oof_parts, fold_audit = [], []
    for fold_id, (start, stop) in enumerate(zip(cuts[:-1], cuts[1:])):
        full_target_mask = (di >= start) & (di < stop)
        target_mask = full_target_mask & complete_days[di]
        if not target_mask.any():
            fold_audit.append({"fold_id": fold_id, "status": "skipped_no_complete_target_day",
                "prefix_cut_date": str(dates[start]), "target_start": str(dates[start]), "target_end": str(dates[stop-1]),
                "n_target_bids_before_filter": int(full_target_mask.sum()), "n_target_bids": 0,
                "excluded_target_imputed_dates": dates[np.arange(start, stop)[~complete_days[start:stop]]].tolist()})
            print(f"[自适应OOF {fold_id+1}/{len(cuts)-1}] {dates[start]}..{dates[stop-1]}无未插补目标日，跳过风险拟合", flush=True)
            continue
        if fold_id in checkpoint["folds"]:
            cached = checkpoint["folds"][fold_id]
            oof_parts.append(cached["rows"])
            fold_audit.append(cached["audit"])
            print(f"[自适应OOF {fold_id+1}/{len(cuts)-1}] 复用已核验折{dates[start]}..{dates[stop-1]}", flush=True)
            continue
        print(f"[自适应OOF {fold_id+1}/{len(cuts)-1}] 拟合至{dates[start-1]}，预测{dates[start]}..{dates[stop-1]}", flush=True)
        fitted = fit_prefix(start)
        plain, cap, targets = design(target_mask, fitted["capacity"], fitted["edges"])
        reference = _predict_strategy_reference(fitted["reference"], space[di[target_mask]], ui[target_mask], cap)
        classes = _strategy_labels(curves[target_mask].mean(1), reference)
        low, high = _strategy_domains(reference, fitted["expert"]["price_bounds"])
        row = np.arange(len(targets))
        lo, hi = low[classes, row], high[classes, row]
        identified = hi-lo > 1e-8
        actual_position = np.divide(curves[target_mask].mean(1)-lo, hi-lo,
                                    out=np.full(len(targets), np.nan), where=identified)
        fold_record = {"fold_id": fold_id, "status": "complete", "train_start": str(dates[0]), "train_end": fitted["train_end"],
            "prefix_cut_date": str(dates[start]), "maximum_source_timestamp": fitted["maximum_source_timestamp"],
            "n_train_days": fitted["n_train_days"], "excluded_prefix_imputed_dates": fitted["excluded_prefix_imputed_dates"],
            "excluded_target_imputed_dates": dates[np.arange(start, stop)[~complete_days[start:stop]]].tolist(),
            "target_start": str(dates[start]), "target_end": str(dates[stop-1]), "n_train_bids": fitted["n_train_bids"],
            "n_target_bids_before_filter": int(full_target_mask.sum()),
            "n_target_bids": int(target_mask.sum()), "n_identified_target_bids": int(identified.sum()),
            "n_degenerate_target_bids": int((~identified).sum()),
            "n_actual_positions_outside_unit_interval": int(((actual_position < 0) | (actual_position > 1)).sum()),
            "prefix_error_edges": fitted["edges"].tolist(), "prefix_price_bounds": list(fitted["expert"]["price_bounds"]),
            "prefix_capacities": fitted["capacity"].tolist(), "prefix_capacity_groups": fitted["position_bank"]["capacity_groups"].tolist(),
            "target_split": str(split[start]), "reference_frozen": True}
        fold_audit.append(fold_record)
        fold_parts = []
        for horizon in horizons:
            state = _quote_history_state(history, history_curves, targets, cap, horizon)
            raw = _predict_strategy_models(fitted["expert"], plain, state, cap, reference, horizon is None)
            prior = hierarchical_positions(fitted["position_bank"], targets, reference, state, horizon is None)
            ml_position = raw["strategy_position_model"][classes, row]
            prior_position = prior["prior"][row, classes]
            part = targets.loc[identified].copy().reset_index(drop=True)
            part["strategy"], part["horizon"], part["fold_id"] = classes[identified], "none" if horizon is None else horizon, fold_id
            part["train_end"], part["reference_end"] = fitted["train_end"], fitted["train_end"]
            part["history_cutoff"] = "" if horizon is None else (pd.to_datetime(part.date)-pd.Timedelta(days=horizon)).dt.strftime("%Y-%m-%d")
            for key, values in {"actual_position": actual_position, "model_position": ml_position, "prior_position": prior_position,
                                "domain_lower": lo, "domain_upper": hi, "e_ml": ml_position-actual_position,
                                "e_prior": prior_position-actual_position}.items():
                part[key] = values[identified]
            fold_parts.append(part)
        fold_rows = pd.concat(fold_parts, ignore_index=True)
        oof_parts.append(fold_rows)
        if checkpoint_path is not None:
            checkpoint["folds"][fold_id] = {"audit": fold_record, "rows": fold_rows}
            checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = checkpoint_path.with_suffix(".tmp")
            joblib.dump(checkpoint, temporary)
            temporary.replace(checkpoint_path)
        del fitted, raw, prior
        gc.collect()
    if not oof_parts:
        raise ValueError("没有可用于可靠性校准的严格前向OOF记录")
    oof_rows = pd.concat(oof_parts, ignore_index=True)

    bundle = dict(base_bundle)
    metrics = copy.deepcopy(base_bundle["metrics"])
    bundle["metrics"], bundle["settings"] = metrics, {**settings, "adaptive_oof_warmup_days": warmup,
                                                       "adaptive_oof_block_days": block, "adaptive_expert_leaf": leaf}
    bundle["quote_model_family"], bundle["quote_prior_family"] = "forest", "adaptive"
    metrics["quote_model_family"] = "forest"
    quote = metrics["quotes"]
    quote.update({"quote_model_family": "forest", "selected_model": "adaptive_hierarchical_strategy",
        "method": "frozen three-strategy forest experts with time-decayed hierarchical class-position priors and forward-OOF error-risk fusion",
        "position_prior_policy": ADAPTIVE_POSITION_PRIOR_POLICY,
        "position_prior_information": "frozen OOF historical positions plus at most one compatible latest replacement; one unit/date never counted twice; other historical quotes are not relabeled",
        "baseline_policy": "latest curve and quantity remain existing shape/quantity anchors; mean prior uses decayed own evidence plus equal-unit capacity peers, excluding own unit from peers",
        "sparse_support_policy": "mean weight selected among hierarchical_fixed/independent_mse/correlated_mse on validation; shape and quantity retain original n/(n+16)",
        "selection_policy": "fixed raw forest leaf6; choose only adaptive fusion mode by validation horizon1/4/None mean matched curve MAE; test not used for mode or parameters",
        "no_history_policy": "original no-history expert; latest is never read; decayed frozen OOF position bank and stage-frozen reliability parameters remain available",
        "history_horizon_metrics": [], "per_unit_test": [], "per_bin_test": [], "interval_models": []})
    adaptive = {"policy": ADAPTIVE_POSITION_PRIOR_POLICY, "selected_fusion_mode": None,
        "settings": {**DEFAULTS, **{k: settings["adaptive_"+k] for k in DEFAULTS}, "oof_warmup_days": warmup,
                     "oof_block_days": block, "expert_min_samples_leaf": leaf, "capacity_edges_mw": [150., 450., 800.]},
        "oof_audit": fold_audit, "methods_comparison": [], "validation_selection": [], "risk_diagnostics": [],
        "scope": "position prior/mean fusion only; original nonnegative shape estimators, quantity estimators, support shrinkage and all boundary models retained",
        "oof_preprocessing_policy": "OOF expert prefixes and risk targets exclude every daily_imputed date; raw DA was never imputed, so inherited DA/quote-only reference labels remain valid; outer validation/test retain original prepared-data convention for paired comparisons",
        "risk_target": "true-class u only; out-of-prefix-price-range observed u is retained without clipping; zero-width domains excluded",
        "risk_measure": "weighted raw second moments E[e^2], including squared bias; covariance/correlation also exported",
        "group_policy": "prefix capacity proxy only; equal-unit means, own excluded; peer-unit count/(count+3) toward other-unit strategy pool",
        "freshness_policy": "Kish ESS does not decay under uniform aging; effective information=Kish ESS*maximum age weight",
        "baseline_directory": str(config.get("baseline_model_directory", "")), "oof_rows": len(oof_rows)}
    quote["adaptive_prior"] = adaptive
    quote["strategy_model_selection"] = {"chosen_min_samples_leaf": leaf, "policy": "precommitted existing expert; no new leaf search"}
    stage_records, test_predictions = {}, []
    selected_mode = None

    def with_mode(stage: dict, mode: str) -> dict:
        model = dict(stage["expert"])
        if mode != "legacy_fixed":
            model.update(position_prior_policy=ADAPTIVE_POSITION_PRIOR_POLICY, position_bank=stage["position_bank"],
                         reliability_bank=stage["reliability_bank"], fusion_mode=mode)
        return model

    for stage_name, stop, target_name in (("train", train_stop, "validation"), ("trainvalid", valid_stop, "test")):
        print(f"[自适应{stage_name}] 固定leaf={leaf}重拟合专家，独立{target_name}四模式对照", flush=True)
        stage = fit_prefix(stop, outer=True)
        risk_rows = oof_rows.loc[oof_rows.date.astype(str) <= stage["train_end"]].copy()
        stage["reliability_bank"] = fit_reliability_bank(risk_rows, stage["capacity"], settings)
        stage_records[stage_name] = {"fit_end": stage["train_end"], "n_position_records": len(stage["position_bank"]["records"]),
            "n_risk_rows": len(risk_rows), "risk_target_max_date": str(risk_rows.date.max()),
            "maximum_source_timestamp": stage["maximum_source_timestamp"], "prefix_cut_date": stage["prefix_cut_date"],
            "price_bounds": list(stage["expert"]["price_bounds"]), "capacity_groups": stage["position_bank"]["capacity_groups"].tolist()}
        target_mask = split[di] == target_name
        actual, target_bids = curves[target_mask], bids.loc[target_mask].reset_index(drop=True)
        plain, cap, targets = design(target_mask, stage["capacity"], evaluation_edges)
        reference = _predict_strategy_reference(stage["reference"], space[di[target_mask]], ui[target_mask], cap)
        actual_classes = _strategy_labels(actual.mean(1), reference)
        strict = ~np.asarray(data.get("daily_imputed", np.zeros(len(dates), bool)))[di[target_mask]]
        for horizon in horizons:
            state = _quote_history_state(history, history_curves, targets, cap, horizon)
            for mode in modes:
                prediction = _predict_strategy_models(with_mode(stage, mode), plain, state, cap, reference, horizon is None)
                measured = _strategy_metrics(actual, prediction, target_bids, actual_classes)
                adaptive["methods_comparison"].append({"split": target_name, "mode": mode, "horizon_days": horizon, **measured})
                if target_name == "test":
                    indices = np.arange(len(targets))
                    matched_score = prediction["target_scores"][actual_classes, indices]
                    matched_curve = prediction["curves"][actual_classes, indices]
                    lo = prediction["strategy_domain_lower"][actual_classes, indices]
                    hi = prediction["strategy_domain_upper"][actual_classes, indices]
                    actual_u = np.divide(actual.mean(1)-lo, hi-lo, out=np.full(len(actual), np.nan), where=hi-lo > 1e-8)
                    applied_u = prediction["strategy_position"][actual_classes, indices]
                    table = targets.copy()
                    table["mode"], table["horizon_days"] = mode, horizon
                    table["actual_strategy_index"] = actual_classes
                    table["strategy"] = np.asarray(STRATEGY_NAMES, object)[actual_classes]
                    table["actual_width_mw"] = target_bids.qmax.to_numpy(float)-target_bids.qmin.to_numpy(float)
                    table["matched_curve_mae_price"] = np.abs(matched_curve-actual).mean(1)
                    table["actual_offer_price"], table["predicted_offer_price"] = actual.mean(1), matched_score
                    table["score_error"], table["signed_score_error"] = np.abs(matched_score-actual.mean(1)), matched_score-actual.mean(1)
                    table["actual_position"], table["applied_position"] = actual_u, applied_u
                    table["position_error"] = np.abs(applied_u-actual_u)
                    table["model_position"] = prediction["strategy_position_model"][actual_classes, indices]
                    table["prior_position"] = prediction["strategy_position_prior"][actual_classes, indices]
                    table["position_model_weight"] = prediction["position_model_weight"][actual_classes, indices]
                    diagnostic = prediction["diagnostics"]
                    table["history_age_days"] = diagnostic.history_age_days.to_numpy(float)
                    for output_field, suffix in (("risk_ml_mse", "risk_ml_mse"), ("risk_prior_mse", "risk_prior_mse"),
                                                 ("risk_cross", "risk_cross"), ("own_information", "own_information"),
                                                 ("own_count", "own_count")):
                        values = np.full(len(targets), np.nan)
                        for strategy, name in enumerate(STRATEGY_NAMES):
                            field = f"{name}_{suffix}"
                            selected_class = actual_classes == strategy
                            if field in diagnostic:
                                values[selected_class] = diagnostic[field].to_numpy(float)[selected_class]
                        table[output_field] = values
                    table["domain_lower"], table["domain_upper"] = lo, hi
                    table["qmin_error_mw"] = np.abs(prediction["qmin"][actual_classes, indices]-target_bids.qmin.to_numpy(float))
                    table["qmax_error_mw"] = np.abs(prediction["qmax"][actual_classes, indices]-target_bids.qmax.to_numpy(float))
                    table["reference_train_end"] = stage["train_end"]
                    table["history_cutoff"] = "" if horizon is None else (pd.to_datetime(table.date)-pd.Timedelta(days=horizon)).dt.strftime("%Y-%m-%d")
                    test_predictions.append(table)
                if target_name != "test" or mode != selected_mode:
                    continue
                fields = {"horizon_days": horizon, "missing_days": None if horizon is None else horizon-1,
                          "mode": "no_history_strategy" if horizon is None else "relative_strategy",
                          "start": str(target_bids.date.min()), "end": str(target_bids.date.max())}
                quote["history_horizon_metrics"].append({**fields, **measured})
                diagnostic = prediction["diagnostics"].copy()
                for strategy, name in enumerate(STRATEGY_NAMES):
                    selected_class = actual_classes == strategy
                    adaptive["risk_diagnostics"].append({"split": "test", "horizon_days": horizon, "strategy": name,
                        "n_actual_class": int(selected_class.sum()),
                        "mean_position_model_weight": float(prediction["position_model_weight"][strategy].mean()),
                        "mean_actual_class_position_model_weight": float(prediction["position_model_weight"][strategy, selected_class].mean()) if selected_class.any() else None,
                        "mean_own_information": float(diagnostic[f"{name}_own_information"].mean()),
                        "mean_own_weight": float(diagnostic[f"{name}_own_weight"].mean())})
                for uid, pos in target_bids.groupby("unit_id", sort=False).indices.items():
                    part = {key: prediction[key][:, pos] for key in ("curves", "qmin", "qmax", "target_scores")}
                    quote["per_unit_test"].append({**fields, "unit_id": str(uid),
                        "unit_name": str(units.loc[units.unit_id.astype(str).eq(str(uid)), "unit_name"].iloc[0]),
                        **_strategy_metrics(actual[pos], part, target_bids.iloc[pos], actual_classes[pos])})
                frozen = _prior_for_plain(stage["expert"]["unit_prior"], plain)[:3]
                latest = tuple(value.copy() for value in (state["latest_curves"], state["latest_qmin"], state["latest_qmax"]))
                cold = state["diagnostics"].cold_start.to_numpy(bool)
                for key in range(3):
                    latest[key][cold] = frozen[key][cold]
                baseline = _quote_metrics(actual, latest, target_bids, strict)
                score_error = np.abs(latest[0].mean(1)-actual.mean(1))
                baseline_fields = {**fields, "mode": "fitted_unit_prior_baseline" if horizon is None else "latest_known_quote_baseline"}
                quote["history_horizon_metrics"].append({**baseline_fields, **baseline["all_test"],
                    "curve_mae_price": baseline["all_test"]["curve_unweighted_mae_price"],
                    "score_error_p95_price": float(np.quantile(score_error, .95)), "score_error_p99_price": float(np.quantile(score_error, .99)),
                    "score_error_max_price": float(score_error.max()), "pinball_mean": None, "coverage_25_75": None,
                    "mean_interval_width_price": None, "cold_start_bids": int(cold.sum())})
                for uid, pos in target_bids.groupby("unit_id", sort=False).indices.items():
                    unit_metric = _quote_metrics(actual[pos], tuple(v[pos] for v in latest), target_bids.iloc[pos].reset_index(drop=True), strict[pos])["all_test"]
                    quote["per_unit_test"].append({**baseline_fields, "unit_id": str(uid),
                        "unit_name": str(units.loc[units.unit_id.astype(str).eq(str(uid)), "unit_name"].iloc[0]),
                        **unit_metric, "curve_mae_price": unit_metric["curve_unweighted_mae_price"],
                        "score_error_p95_price": float(np.quantile(score_error[pos], .95)), "pinball_mean": None, "coverage_25_75": None})
                if horizon == 1:
                    point = tuple(prediction[key][1] for key in ("curves", "qmin", "qmax"))
                    quote["error_conditional"] = _quote_metrics(actual, point, target_bids, strict)
                    quote["interval_supervised"] = quote["error_conditional"]
                    quote["conditional_levels"], quote["strategy_conditioned_test"] = measured, measured
                    quote["latest_known_quote_gap_1d"] = {"test": baseline, "policy": "unchanged causal latest quote, stage-frozen unit prior on cold start"}
                    target_groups = assign_error_intervals(errors[di[target_mask]], evaluation_edges)
                    for group, name in enumerate(INTERVAL_IDS):
                        selected = target_groups == group
                        if selected.any():
                            result = _quote_metrics(actual[selected], tuple(v[selected] for v in point), target_bids.loc[selected].reset_index(drop=True), strict[selected])
                            quote["per_bin_test"].append({"boundary_id": name, **result})
                            quote["interval_models"].append({"boundary_id": name, "shared_strategy_model": True,
                                "chosen_min_samples_leaf": leaf, "use_lag_features": True, "test_result": result,
                                "has_independent_no_history_branch": True})
            del prediction
        if target_name == "validation":
            for mode in modes[1:]:
                rows = [r for r in adaptive["methods_comparison"] if r["split"] == "validation" and r["mode"] == mode and r["horizon_days"] in (1, 4, None)]
                adaptive["validation_selection"].append({"mode": mode, "selection_score": float(np.mean([r["matched_strategy_curve_mae_price"] for r in rows]))})
            selected_mode = min(adaptive["validation_selection"], key=lambda row: row["selection_score"])["mode"]
            adaptive["selected_fusion_mode"] = selected_mode
            print(f"[自适应选择] 仅validation选定{selected_mode}，随后test保持冻结", flush=True)
        del stage
        gc.collect()

    # The production learner is the exact baseline raw expert; only metadata,
    # historical evidence and the independently calibrated fusion policy change.
    final = dict(base_bundle["quote_strategy_model"])
    capacity = np.asarray(base_bundle["quote_capacity"], float)
    final_bank = fit_position_bank(bids, curves, labels, final["price_bounds"], ui, capacity, settings)
    final_risk = fit_reliability_bank(oof_rows, capacity, settings)
    final.update(position_prior_policy=ADAPTIVE_POSITION_PRIOR_POLICY, position_bank=final_bank,
                 reliability_bank=final_risk, fusion_mode=selected_mode)
    bundle.update(quote_strategy_model=final, quote_position_prior_policy=ADAPTIVE_POSITION_PRIOR_POLICY,
                  quote_adaptive_oof=oof_rows, quote_adaptive_selected_fusion_mode=selected_mode,
                  quote_adaptive_test_predictions=pd.concat(test_predictions, ignore_index=True))
    stage_records["final"] = {"fit_end": str(bids.date.max()), "n_position_records": len(final_bank["records"]),
        "n_risk_rows": len(oof_rows), "risk_target_max_date": str(oof_rows.date.max()),
        "price_bounds": list(final["price_bounds"]), "capacity_groups": final_bank["capacity_groups"].tolist(),
        "raw_expert_reused": True, "boundary_models_reused": True}
    adaptive["stages"] = stage_records
    metrics["quote_error_conditioning"] = {"method": "unchanged five error-group features; hierarchical prior and OOF-calibrated mean fusion",
        "independent_test": [{"boundary_id": "all", **quote["conditional_levels"]}],
        "independent_test_note": "class-conditioned posthoc comparison; adaptive mode selected only on validation"}
    bundle["quote_history_policy"] = "causal latest shape/quantity plus historical OOF class-position bank; date-horizon cutoff, no duplicate latest, no-history never reads latest"
    print(f"[自适应完成] {len(fold_audit)}个前向折、{len(oof_rows)}条分horizon风险记录，生产模式{selected_mode}", flush=True)
    return bundle


def train_models(data: dict, config: dict | None = None) -> dict:
    """按时间验证五个互斥误差区间的监督模型，然后用全部可用历史重拟合。

    区间阈值、标准化、PCA、容量尺度均仅从当次训练信息获得。测试阶段先固定
    验证选出的配置，再用训练+验证拟合；测试数据只评分。生产模型最后重训。
    """
    config = dict(config or {})
    settings = dict(config.get("model", {}))
    for key in ("seed", "n_jobs", "n_estimators", "max_features", "pca_components", "residual_rank", "min_samples_leaf",
                "quote_quantile_iterations", "quote_learning_rate", "quote_max_leaf_nodes",
                "quote_reference_iterations", "quote_reference_warmup_days", "quote_reference_block_days",
                "quote_shape_estimators", "quote_shape_max_leaf_nodes", "quote_support_shrinkage_strength"):
        if key in config:
            settings[key] = config[key]
    settings.setdefault("seed", 20261104)
    settings.setdefault("n_estimators", 96)
    settings.setdefault("max_features", .85)
    dates = np.asarray(data["boundary_dates"]).astype(str)
    da, rt = np.asarray(data["da"], float), np.asarray(data["rt"], float)
    errors = np.asarray(data["errors"], float)
    n = len(dates)
    if n < 50 or np.any(dates[1:] <= dates[:-1]):
        raise ValueError("五区间模型至少需要50个按日期严格递增的完整历史日")
    if not (np.isfinite(da).all() and np.isfinite(rt).all() and np.isfinite(errors).all()):
        raise ValueError("模型输入有非有限值，请先完成预处理")
    if "split_labels" not in data:
        raise ValueError("缺少预先固定的日历split_labels，请重新运行新版预处理")
    split_labels = np.asarray(data["split_labels"]).astype(str)
    if split_labels.shape != (n,) or set(split_labels) != {"train", "validation", "test"}:
        raise ValueError("时间分区标签不完整")
    train = np.flatnonzero(split_labels == "train")
    valid = np.flatnonzero(split_labels == "validation")
    test = np.flatnonzero(split_labels == "test")
    if not (train.max() < valid.min() and valid.max() < test.min()):
        raise ValueError("时间分区顺序错误，不能进行时间回测")
    trainvalid = np.r_[train, valid]
    imputed = np.asarray(data.get("daily_imputed", np.zeros(n, bool)), bool)
    observed = np.asarray(data.get("rt_observed_mask", np.ones((n, 24, 3), bool)), bool)
    if observed.shape != (n, 24, 3):
        raise ValueError("rt_observed_mask必须为(N,24,3)")
    evaluation_edges = np.quantile(errors[train], INTERVAL_CDF_EDGES[1:-1])
    evaluation_groups = assign_error_intervals(errors, evaluation_edges)
    production_edges = np.quantile(errors, INTERVAL_CDF_EDGES[1:-1])
    production_groups = assign_error_intervals(errors, production_edges)
    x_da = make_features(da, dates)
    residual = (rt[:, :, :3] - da[:, :, :3]).reshape(n, -1)
    label_errors = _relative_errors(da, rt)
    if not np.allclose(label_errors, errors, rtol=1e-8, atol=1e-8):
        raise ValueError("误差标签与历史边界不一致；检查联络线实时=日前口径")
    leaves = list(config.get("leaf_candidates", [1, 3, 6]))
    if "min_samples_leaf" in settings:
        leaves = [int(settings["min_samples_leaf"])]
    metrics = {
        "schema_version": 5,
        "interpretation": "边界是日前中心化条件压力场景；误差区间只定义历史训练组，输出不追原历史区间或分位点。与真实RT的误差仅作对照，不是当前场景目标。",
        "split": {}, "boundary": {}, "quotes": {},
        "interval_group_counts": [],
        "temporal_policy": "使用预处理按日历预先固定的train/validation/test，缺测剔除后不重排；插值不得跨分区。"}
    if "daily_source_max_timestamps" in data:
        source_times = pd.to_datetime(data["daily_source_max_timestamps"])
        metrics["temporal_source_cutoffs"] = {}
        for name, index in (("train", train), ("validation", valid), ("test", test)):
            metrics["temporal_source_cutoffs"][name] = str(source_times[index].max())
        # 以运行日结束时刻为可得性界限，不能仅拿保留日期字符串作模型信息截止。
        if source_times[train].max() > pd.Timestamp(str(dates[valid[0]])):
            raise ValueError("训练标签的插补来源晚于首个验证日，拒绝带未来信息训练")
        if source_times[trainvalid].max() > pd.Timestamp(str(dates[test[0]])):
            raise ValueError("训练+验证标签插补来源晚于首个测试日，拒绝带未来信息回测")
    for name, index in (("train", train), ("validation", valid), ("test", test)):
        metrics["split"][name] = {"n_days": int(len(index)), "start": str(dates[index[0]]),
                                  "end": str(dates[index[-1]]), "n_imputed_days": int(imputed[index].sum())}
    for group, label in enumerate(INTERVAL_IDS):
        metrics["interval_group_counts"].append({
            "boundary_id": label, "train": int((evaluation_groups[train] == group).sum()),
            "validation": int((evaluation_groups[valid] == group).sum()),
            "test": int((evaluation_groups[test] == group).sum()),
            "production": int((production_groups == group).sum()),
            "production_imputed": int(imputed[production_groups == group].sum())})
    metrics["boundary"].update({
        "error_intervals": _interval_rows(errors, production_edges),
        "evaluation_error_intervals": _interval_rows(errors[train], evaluation_edges),
        "method": "five independent ExtraTrees of RT-DA in MW; remove probability-weighted common response; validation shrinkage; common nonnegative beta",
        "constraint_note": "每小时五组加权中心等于DA；分量偏差不按竞价空间缩放。历史误差区间仅定义训练组，不限制生成误差。",
        "interval_models": [], "per_bin_test": []})
    print(f"[模型] {n}日、五个历史误差区间；原始MW响应与日前中心化场景", flush=True)
    boundary_choices, boundary_models = [], []
    boundary_validation_models, boundary_test_models = [], []
    train_weights = np.bincount(evaluation_groups[train], minlength=5).astype(float) / len(train)
    test_weights = np.bincount(evaluation_groups[trainvalid], minlength=5).astype(float) / len(trainvalid)
    production_weights = np.bincount(production_groups, minlength=5).astype(float) / n
    for group, label in enumerate(INTERVAL_IDS):
        tr = train[evaluation_groups[train] == group]
        va = valid[evaluation_groups[valid] == group]
        tv = trainvalid[evaluation_groups[trainvalid] == group]
        if len(tr) < 5 or len(va) < 2:
            raise ValueError(f"{label}训练/验证日仅{len(tr)}/{len(va)}，不能完成独立局部模型选择")
        validation = []
        for leaf in leaves:
            model = _fit_boundary(x_da[tr], residual[tr], settings, int(leaf))
            raw = _response_boundary_prediction(model, x_da[va], da[va])
            predicted = _clip_boundary(raw)
            validation.append({"min_samples_leaf": int(leaf), "n_train_days": int(len(tr)),
                               "n_validation_days": int(len(va)),
                               "validation_mae_mw": _boundary_score(rt[va], predicted, observed[va]),
                               "selection_target": "historical_RT_response_before_DA_centering",
                               "raw_error_min": float(_relative_errors(da[va], raw).min()),
                               "raw_error_max": float(_relative_errors(da[va], raw).max())})
        choice = min(validation, key=lambda row: row["validation_mae_mw"])["min_samples_leaf"]
        boundary_choices.append(choice)
        boundary_validation_models.append(_fit_boundary(x_da[tr], residual[tr], settings, choice))
        boundary_test_models.append(_fit_boundary(x_da[tv], residual[tv], settings, choice))
        metrics["boundary"]["interval_models"].append({
            "boundary_id": label, "chosen_min_samples_leaf": choice, "validation": validation})
        final = np.flatnonzero(production_groups == group)
        boundary_models.append(_fit_boundary(x_da[final], residual[final], settings, choice))

    # 验证阶段只使用纯训练块拟合的模型；alpha从验证实测小时估计并冻结。
    # 目标是去除同一组模型共同偏差后的历史响应，不是把DA本身当真实RT。
    validation_responses = np.stack([_boundary_residual(model, x_da[valid]).reshape(-1, 24, 3)
                                    for model in boundary_validation_models])
    validation_common = np.einsum("g,gnhc->nhc", train_weights, validation_responses)
    validation_selected = validation_responses[evaluation_groups[valid], np.arange(len(valid))]
    validation_contrast = validation_selected - validation_common
    validation_target = rt[valid, :, :3] - da[valid, :, :3] - validation_common
    shrinkage = np.zeros(3)
    shrinkage_rows = []
    for component, name in enumerate(COMPONENTS[:3]):
        mask = observed[valid, :, component]
        prediction = validation_contrast[:, :, component][mask]
        target = validation_target[:, :, component][mask]
        denominator = float(prediction @ prediction)
        unrestricted = float(prediction @ target / denominator) if denominator > 1e-12 else 0.
        shrinkage[component] = np.clip(unrestricted, 0., 1.)
        shrinkage_rows.append({
            "component": name, "alpha": float(shrinkage[component]),
            "unrestricted_alpha": unrestricted, "n_observed_validation_elements": int(mask.sum()),
            "prediction_squared_sum": denominator,
            "target_rmse_without_group_deviation_mw": float(np.sqrt(np.mean(target ** 2))) if len(target) else None,
            "target_rmse_before_shrinkage_mw": float(np.sqrt(np.mean((prediction - target) ** 2))) if len(target) else None,
            "target_rmse_after_shrinkage_mw": float(np.sqrt(np.mean((shrinkage[component] * prediction - target) ** 2))) if len(target) else None,
        })
    validation_raw, validation_final, _, validation_beta = _center_boundary_responses(
        da[valid], validation_responses, train_weights, shrinkage)
    test_raw_all, test_final_all, test_responses, test_common, test_beta = _boundary_ensemble_for_models(
        boundary_test_models, x_da[test], da[test], test_weights, shrinkage)
    test_group = evaluation_groups[test]
    raw_test = test_raw_all[test_group, np.arange(len(test))]
    clipped_test = test_final_all[test_group, np.arange(len(test))]
    response_test = da[test].copy()
    response_test[:, :, :3] += test_responses[test_group, np.arange(len(test))]
    validation_response_prediction = da[valid].copy()
    validation_response_prediction[:, :, :3] += validation_selected
    for group, label in enumerate(INTERVAL_IDS):
        vm = evaluation_groups[valid] == group
        tm = test_group == group
        entry = metrics["boundary"]["interval_models"][group]
        entry["validation_result"] = _evaluate_boundary(
            rt[valid][vm], validation_final[group, vm], dates[valid][vm], imputed[valid][vm], observed[valid][vm])
        entry["response_validation_result"] = _evaluate_boundary(
            rt[valid][vm], _clip_boundary(validation_response_prediction[vm]), dates[valid][vm], imputed[valid][vm], observed[valid][vm])
        if tm.any():
            entry["test_result"] = _evaluate_boundary(rt[test][tm], clipped_test[tm], dates[test][tm], imputed[test][tm], observed[test][tm])
            entry["raw_test_result"] = _evaluate_boundary(rt[test][tm], raw_test[tm], dates[test][tm], imputed[test][tm], observed[test][tm])
            entry["response_test_result"] = _evaluate_boundary(rt[test][tm], _clip_boundary(response_test[tm]), dates[test][tm], imputed[test][tm], observed[test][tm])
        else:
            for key in ("test_result", "raw_test_result", "response_test_result"):
                entry[key] = {"all_test": {"n_days": 0, "note": "该区间测试期无样本"}}
        metrics["boundary"]["per_bin_test"].append({"boundary_id": label, **entry["test_result"]})
    metrics["boundary"]["error_conditional"] = _evaluate_boundary(rt[test], clipped_test, dates[test], imputed[test], observed[test])
    metrics["boundary"]["error_conditional"]["interpretation"] = "日前中心化压力场景与原始RT的对照；原始RT并非该场景目标，不能当作日前预测精度。"
    metrics["boundary"]["raw_interval_prediction"] = _evaluate_boundary(rt[test], raw_test, dates[test], imputed[test], observed[test])
    metrics["boundary"]["raw_response_prediction"] = _evaluate_boundary(rt[test], response_test, dates[test], imputed[test], observed[test])
    metrics["boundary"]["response_fit"] = _evaluate_boundary(rt[test], _clip_boundary(response_test), dates[test], imputed[test], observed[test])
    metrics["boundary"]["persistence_rt_equals_da"] = _evaluate_boundary(rt[test], da[test], dates[test], imputed[test], observed[test])
    centered_target = rt[test].copy()
    centered_target[:, :, :3] -= test_common
    metrics["boundary"]["centered_response_fit"] = _evaluate_boundary(
        centered_target, clipped_test, dates[test], imputed[test], observed[test])
    metrics["boundary"]["centered_response_fit"]["interpretation"] = "目标=历史RT减训练模型的共同响应；检验条件差异，不是原始RT预测误差。"
    metrics["boundary"]["day_ahead_centering"] = {
        "mode": "day_ahead_centered",
        "target_definition": "RT_g_scenario=DA+beta*alpha*(d_g-sum(p*d)); d_g fits historical RT-DA in MW",
        "historical_interval_role": "只选择训练样本组；生成误差无需落在原历史区间，不追历史分位点",
        "weights": {"validation_from_train": train_weights.tolist(),
                    "test_from_train_validation": test_weights.tolist(), "production_from_all_history": production_weights.tolist()},
        "shrinkage": shrinkage_rows,
        "shrinkage_information": {"response_fit_start": str(dates[train[0]]), "response_fit_end": str(dates[train[-1]]),
                                  "calibration_start": str(dates[valid[0]]), "calibration_end": str(dates[valid[-1]]),
                                  "used_test_targets": False, "frozen_for_test_and_production": True,
                                  "selection_note": "验证集同时选叶大小与alpha，验证指标非独立测试；alpha=clip(sum(delta*z)/sum(delta^2),0,1)，仅用原始观测元素"},
        "validation": _centering_diagnostics(da[valid], validation_raw, validation_final, train_weights, validation_beta),
        "test": _centering_diagnostics(da[test], test_raw_all, test_final_all, test_weights, test_beta),
        "removed_common_response_test_mean_mw": dict(zip(COMPONENTS[:3], map(float, test_common.mean((0, 1))))),
        "removed_common_response_test_max_abs_mw": dict(zip(COMPONENTS[:3], map(float, np.abs(test_common).max((0, 1))))),
    }
    predicted_raw_errors = _relative_errors(da[test], raw_test)
    predicted_errors = _relative_errors(da[test], clipped_test)
    metrics["boundary"]["test_interval_consistency"] = {
        "n_test_days": int(len(test)),
        "interpretation": "仅记录生成误差与旧历史训练区间的关系；区间命中不再是通过条件",
        "raw_inside_fraction": float(np.mean(assign_error_intervals(predicted_raw_errors, evaluation_edges) == evaluation_groups[test])),
        "after_nonnegative_inside_fraction": float(np.mean(assign_error_intervals(predicted_errors, evaluation_edges) == evaluation_groups[test])),
        "nonnegative_clip_rmse_mw": float(np.sqrt(np.mean((raw_test[:, :, :3] - clipped_test[:, :, :3]) ** 2))),
        "maximum_error_shift_due_to_clip": float(np.max(np.abs(predicted_raw_errors - predicted_errors)))}
    # DA-only对照也是完整监督学习，保持同一时间信息边界，不混入区间标签。
    validation = []
    for leaf in leaves:
        model = _fit_boundary(x_da[train], residual[train], settings, int(leaf))
        predicted = da[valid].copy()
        predicted[:, :, :3] += _boundary_residual(model, x_da[valid]).reshape(-1, 24, 3)
        validation.append({"min_samples_leaf": int(leaf),
                           "validation_mae_mw": _boundary_score(rt[valid], _clip_boundary(predicted), observed[valid])})
    choice = min(validation, key=lambda row: row["validation_mae_mw"])["min_samples_leaf"]
    model = _fit_boundary(x_da[trainvalid], residual[trainvalid], settings, choice)
    predicted = da[test].copy()
    predicted[:, :, :3] += _boundary_residual(model, x_da[test]).reshape(-1, 24, 3)
    metrics["boundary"]["da_only"] = {"validation": validation, "chosen_min_samples_leaf": choice,
        **_evaluate_boundary(rt[test], _clip_boundary(predicted), dates[test], imputed[test], observed[test])}
    del model, boundary_validation_models, boundary_test_models
    gc.collect()

    quote_parts = _train_conditional_quotes(
        data, dates, x_da, split_labels, evaluation_groups, production_groups,
        settings, config, metrics)
    bundle = {
        "schema_version": 5, "boundary_models": boundary_models,
        "boundary_output_mode": "day_ahead_centered",
        "boundary_group_weights": production_weights,
        "boundary_shrinkage": shrinkage,
        "interval_edges": production_edges, "evaluation_interval_edges": evaluation_edges,
        "interval_cdf_edges": INTERVAL_CDF_EDGES.copy(),
        "interval_representative_quantiles": REPRESENTATIVE_QUANTILES.copy(),
        "interval_representative_errors": np.quantile(errors, REPRESENTATIVE_QUANTILES),
        "feature_columns": feature_names(), "boundary_feature_columns": feature_names(),
        "metrics": metrics, "split": metrics["split"], "settings": settings,
        "training_dates": dates, "prepared_signature": compute_data_signature(data),
        "training_error_range": (float(errors.min()), float(errors.max())),
        "refit_note": "Production models refit all pre-reference history; independent test never selects hyperparameters or partitions.",
        **quote_parts}
    if "reference_da" in data:
        reference_date = str(data["reference_date"])
        predictions = np.stack([predict_quotes(bundle, data["reference_da"], reference_date, error)[0]
                                for error in bundle["interval_representative_errors"]])
        metrics["quote_error_conditioning"]["reference_point_max_curve_difference_price"] = float(np.ptp(predictions, axis=0).max())
        _, _, reference_diagnostics = predict_boundary_ensemble(bundle, data["reference_da"], reference_date)
        metrics["boundary"]["day_ahead_centering"]["reference"] = reference_diagnostics["centering"]
    return bundle


def predict_boundary_ensemble(bundle: dict, da: np.ndarray, date: str) -> tuple[np.ndarray, np.ndarray, dict]:
    """同时生成五组(raw, physical_final)，各为(5,24,4)，附纯JSON诊断。

    raw已经移除共同偏差并乘验证alpha，尚未应用物理非负beta。历史原始
    响应另存raw_response_mw，不能把它当作当前场景或其初值。
    """
    da = np.asarray(da, float)
    if da.shape != (24, 4) or not np.isfinite(da).all() or (da[:, :3] < 0).any():
        raise ValueError("日前边界必须是有限(24,4)数组，前三项分量非负")
    if int(bundle.get("schema_version", 0)) not in (3, 4, 5) or bundle.get("boundary_output_mode") != "day_ahead_centered":
        raise ValueError("请先训练schema_version=3/4/5的日前中心化五区间模型")
    weights = np.asarray(bundle["boundary_group_weights"], float)
    shrinkage = np.asarray(bundle["boundary_shrinkage"], float)
    raw, final, responses, common, beta = _boundary_ensemble_for_models(
        bundle["boundary_models"], make_features(da, [date]), da[None], weights, shrinkage)
    center_diagnostics = _centering_diagnostics(da[None], raw, final, weights, beta)
    if center_diagnostics["weighted_center_max_abs_mw"] > 1e-7:
        raise AssertionError("五组场景的概率加权中心偏离日前")
    raw, final = raw[:, 0], final[:, 0]
    responses, common, beta = responses[:, 0], common[0], beta[0]
    response_prediction = np.broadcast_to(da, (5, 24, 4)).copy()
    response_prediction[:, :, :3] += responses
    diagnostics = []
    for group, label in enumerate(INTERVAL_IDS):
        lower = None if group == 0 else float(bundle["interval_edges"][group - 1])
        upper = None if group == 4 else float(bundle["interval_edges"][group])
        initial_error = float(_relative_errors(da[None], raw[group:group + 1])[0])
        generated_error = float(_relative_errors(da[None], final[group:group + 1])[0])
        change = final[group, :, :3] - raw[group, :, :3]
        response_error = float(_relative_errors(da[None], response_prediction[group:group + 1])[0])
        diagnostics.append({
            "interval_index": group, "interval_id": label, "interval_lower": lower, "interval_upper": upper,
            "initial_relative_error": initial_error, "generated_relative_error": generated_error,
            "nonnegative_clip_rmse_mw": float(np.sqrt(np.mean(change ** 2))),
            "nonnegative_clip_max_abs_mw": float(np.abs(change).max()),
            "generated_error_in_interval": bool((lower is None or generated_error >= lower - 1e-10)
                                                 and (upper is None or generated_error <= upper + 1e-10)),
            "n_negative_raw_values": int((raw[group, :, :3] < 0).sum()),
            "representative_error_used_as_target": False,
            "historical_interval_enforced": False,
            "mode": "day_ahead_centered", "scenario_weight": float(weights[group]),
            "weighted_center_max_abs_mw": center_diagnostics["weighted_center_max_abs_mw"],
            "raw_weighted_center_max_abs_mw": center_diagnostics["raw_weighted_center_max_abs_mw"],
            "boundary_shrinkage": shrinkage.tolist(),
            "physical_beta_min": float(beta.min()),
            "physical_beta_limited_fraction": float((beta < 1. - 1e-12).mean()),
            "raw_response_relative_error": response_error,
            "raw_response_mw": response_prediction[group].tolist(),
            "raw_response_residual_mw": responses[group].tolist(),
            "removed_common_bias_mw": common.tolist(),
            "removed_common_bias_mean_mw": dict(zip(COMPONENTS[:3], map(float, common.mean(axis=0)))),
            "removed_common_bias_max_abs_mw": dict(zip(COMPONENTS[:3], map(float, np.abs(common).max(axis=0)))),
            "note": "以日前为五组加权中心，移除共同历史偏差；alpha由验证集学习，beta只保证非负。历史误差区间不约束生成结果。",
        })
    details = {
        "mode": "day_ahead_centered", "group_weights": weights.tolist(), "shrinkage": shrinkage.tolist(),
        "raw_response_mw": response_prediction.tolist(), "raw_response_residual_mw": responses.tolist(),
        "removed_common_bias_mw": common.tolist(), "physical_beta": beta.tolist(),
        "centering": center_diagnostics, "diagnostics": diagnostics,
    }
    return raw, final, details


def predict_boundary_diagnostics(bundle: dict, da: np.ndarray, date: str,
                                  error: float) -> tuple[np.ndarray, np.ndarray, dict]:
    """error只选择历史训练组；联合生成保证五组加权中心等于日前。"""
    group = int(assign_error_intervals([error], bundle["interval_edges"])[0])
    raw, final, details = predict_boundary_ensemble(bundle, da, date)
    return raw[group], final[group], details["diagnostics"][group]


def predict_boundary(bundle: dict, da: np.ndarray, date: str, error: float) -> np.ndarray:
    """按历史误差组选择日前中心化边界，不精确匹配原历史误差。"""
    return predict_boundary_diagnostics(bundle, da, date, error)[1]


def predict_quote_reference(bundle: dict, da: np.ndarray, date: str) -> pd.DataFrame:
    """Frozen classification reference for a supplied boundary; no quote history."""
    if bundle.get("quote_generator") != "space_relative_strategy_models":
        raise ValueError("策略参考要求schema5同竞价空间模型")
    units = bundle["units"]
    capacity = np.asarray(bundle["quote_capacity"], float)
    space = np.repeat(_space_reference_features(da), len(units), axis=0)
    reference = _predict_strategy_reference(bundle["quote_reference_model"], space, np.arange(len(units)), capacity)
    return pd.DataFrame({"unit_id": units.unit_id.astype(str).to_numpy(), "unit_name": units.unit_name.to_numpy(),
        "reference_date": str(date), "reference_offer_price": reference["reference_score"],
        "strategy_lower_threshold": reference["lower_threshold"], "strategy_upper_threshold": reference["upper_threshold"],
        "reference_unit_training_observations": reference["unit_observations"].astype(int),
        "reference_unit_offset": reference["unit_offset"],
        "reference_threshold_adjustment_max_price": np.abs(reference["threshold_adjustment"]).max(0)})


def predict_quote_levels(bundle: dict, da: np.ndarray, date: str, error: float,
                         horizon: int | None = 1, history: Any = None) -> dict:
    """Predict three space-relative strategies and their complete monotone curves.

    ``history`` may supply quote_history/quote_history_curves. ``False`` or
    horizon=None explicitly selects the separately fitted no-history branch.
    Actual target-day bids or target-day mean prices are never inputs.
    """
    if bundle.get("quote_model_family") == "transformer":
        from transformer_quote import predict_transformer_quote_levels
        return predict_transformer_quote_levels(bundle, da, date, error, horizon=horizon, history=history)
    version5 = int(bundle.get("schema_version", 0)) >= 5 and bundle.get("quote_generator") == "space_relative_strategy_models"
    version4 = int(bundle.get("schema_version", 0)) == 4 and bundle.get("quote_generator") == "unit_baseline_conditional_quantiles"
    if not (version4 or version5):
        raise ValueError("报价生成要求schema4/5已训练模型")
    units = bundle["units"]
    group = int(assign_error_intervals([error], bundle["interval_edges"])[0])
    capacity = np.asarray(bundle["quote_capacity"], float)
    base = make_features(da, [date])
    if version5:
        model = bundle["quote_strategy_model"]
        if model.get("score_parameterization") != "within_class_position":
            raise ValueError("旧schema5使用报价裁剪，请重新训练类内位置参数化模型后再生成")
        if model.get("position_prior_policy") not in POSITION_PRIOR_POLICIES:
            raise ValueError("旧schema5尚未用兼容近期报价先验完成验证，请重新训练")
        plain = np.column_stack((np.repeat(base, len(units), axis=0), np.full(len(units), float(error)),
            np.repeat(np.eye(5)[group:group+1], len(units), axis=0), capacity, np.eye(len(units)))).astype(np.float32)
    else:
        model = bundle["quote_models"][group]
        plain = np.column_stack((np.repeat(base, len(units), axis=0), capacity, np.eye(len(units)))).astype(np.float32)
    targets = pd.DataFrame({"date": [str(date)] * len(units), "unit_id": units.unit_id.astype(str)})
    force_no_history = history is False or horizon is None
    source = bundle if history is None or history is False else history
    if not isinstance(source, dict) or "quote_history" not in source or "quote_history_curves" not in source:
        raise ValueError("history需为含quote_history/quote_history_curves的字典或False")
    state = _quote_history_state(source["quote_history"], source["quote_history_curves"],
                                 targets, capacity, None if force_no_history else horizon)
    if version5:
        reference = _predict_strategy_reference(bundle["quote_reference_model"],
            np.repeat(_space_reference_features(da), len(units), axis=0), np.arange(len(units)), capacity)
        result = _predict_strategy_models(model, plain, state, capacity, reference, force_no_history)
        result["strategy_names"] = STRATEGY_NAMES
    else:
        result = _predict_group_levels(model, plain, state, capacity, force_no_history)
    result["projection_rmse_price"] = result["projection"]["projection_rmse_price"]
    result["projection_mae_price"] = result["projection"]["projection_mae_price"]
    result["diagnostics"]["unit_name"] = units.unit_name.to_numpy()
    result["diagnostics"]["interval_index"] = group
    if version4:
        result["quantiles"] = QUOTE_QUANTILES.copy()
    return result


def predict_quotes(bundle: dict, da: np.ndarray, date: str, error: float) -> tuple:
    """Compatibility point API: schema4 returns the predicted median whole curve."""
    if int(bundle.get("schema_version", 0)) >= 4:
        result = predict_quote_levels(bundle, da, date, error)
        return result["curves"][1], result["qmin"][1], result["qmax"][1]
    units = bundle["units"]
    group = int(assign_error_intervals([error], bundle["interval_edges"])[0])
    model = bundle["quote_models"][group]
    capacity = np.asarray(bundle["quote_capacity"], float)
    features = np.column_stack((np.repeat(make_features(da, [date]), len(units), axis=0), capacity, np.eye(len(units))))
    if model["use_lag_features"]:
        targets = pd.DataFrame({"date": [str(date)] * len(units), "unit_id": units.unit_id})
        reference_units = units.copy(); reference_units["qmax"] = capacity
        state = _lag_states(bundle["quote_history"], bundle["quote_history_curves"], reference_units, 1, targets)
        features = np.column_stack((features, state[0]))
    return _quote_prediction(model, features, capacity)


