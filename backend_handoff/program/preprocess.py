"""统一完成边界、运行日及机组报价预处理。

边界时间戳是小时结束时刻：次日 00:00 属于前一运行日的第 24 小时。
联络线采用原 CSV 口径（正值受入、负值外送），实时值按日前值处理。
所有数值结果默认写入 outputs/baseline/prepared，原始文件始终只读。
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd


COMPONENTS = ("load", "hydro", "renewable", "net_import")
DA_COLUMNS = (
    "day_ahead_load", "day_ahead_hydro", "day_ahead_renewable", "day_ahead_lines"
)
RT_COLUMNS = ("load", "real_time_hydro", "real_time_renewable", "day_ahead_lines")


def competitive_space(boundary: np.ndarray) -> np.ndarray:
    """计算火电竞价空间，末维为负荷、水电、新能源、净受入（MW）。"""
    return boundary[..., 0] - boundary[..., 1:].sum(axis=-1)


def _write_csv(frame: pd.DataFrame, path: Path) -> None:
    """UTF-8 BOM 便于 Windows/Excel 正确识别中文。"""
    frame.to_csv(path, index=False, encoding="utf-8-sig", float_format="%.15g")


def _read_boundary(path: Path, as_of: str, *, reference_date: str | None = None,
                   split_boundaries: dict | None = None,
                   allow_interpolation: bool = True) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """读取原始边界，仅在同一历史时间分区的真实相邻观测间插补。

    reference_date 当日及以后的实际数据不参与任何历史重建。
    split_boundaries 必须在缺失日剔除前按日历确定，不能随保留样本数改变。
    """
    frame = pd.read_csv(path, encoding="utf-8-sig")
    timestamp = pd.to_datetime(frame["datetime"], errors="raise")
    # 保留中国当地时钟；不先转 UTC，否则运行日会错移八小时。
    if timestamp.dt.tz is not None:
        timestamp = timestamp.dt.tz_localize(None)
    if timestamp.duplicated().any():
        raise ValueError("边界包含重复时间戳，须先确认重复记录的版本。")
    if (timestamp.dt.minute.ne(0) | timestamp.dt.second.ne(0)).any():
        raise ValueError("边界时间戳不是整点，不能直接构造 24 点运行日。")
    frame["timestamp"] = timestamp
    frame["date"] = (timestamp - pd.Timedelta(hours=1)).dt.strftime("%Y-%m-%d")
    frame["hour"] = ((timestamp.dt.hour - 1) % 24) + 1
    frame = frame.sort_values(["date", "hour"]).reset_index(drop=True)
    columns = list(dict.fromkeys(DA_COLUMNS + RT_COLUMNS))
    for col in columns:
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    # 全省负荷或水电为零是这批数据的缺测标记；新能源为零本身不违规。
    da_valid = np.isfinite(frame[list(DA_COLUMNS)]).all(axis=1)
    da_valid &= frame.day_ahead_load.gt(0) & frame.day_ahead_hydro.gt(0)
    da_valid &= frame.day_ahead_renewable.ge(0)
    rt_valid = np.isfinite(frame[list(RT_COLUMNS)]).all(axis=1)
    rt_valid &= frame.load.gt(0) & frame.real_time_hydro.gt(0)
    rt_valid &= frame.real_time_renewable.ge(0)
    frame["da_valid"] = da_valid
    available = frame.date.le(as_of)
    if reference_date is not None:
        available &= frame.date.lt(reference_date)
    frame["split"] = "history"
    if split_boundaries is not None:
        frame["split"] = "outside_history"
        for label, limits in split_boundaries.items():
            in_partition = frame.date.between(limits["start"], limits["end"])
            frame.loc[in_partition, "split"] = label
        available &= frame.split.ne("outside_history")
    frame["historical_rt_available"] = available
    frame["strict_joint_valid"] = da_valid & rt_valid & available
    # 系统性午夜单小时缺测采用两侧原始实测重建，以保留后期季节样本。
    # 禁止使用参考日/未来值、跨 train/validation/test 分区值或其他插补值。
    adjacent = frame.timestamp.diff().eq(pd.Timedelta(hours=1))
    adjacent &= frame.timestamp.diff(-1).eq(-pd.Timedelta(hours=1))
    same_partition = frame.split.eq(frame.split.shift(1)) & frame.split.eq(frame.split.shift(-1))
    reconstruction_allowed = adjacent & same_partition & available
    reconstruction_allowed &= available.shift(1, fill_value=False) & available.shift(-1, fill_value=False)
    imputed_columns = []
    forbidden_candidates = {}
    interpolation_methods = {}
    strict_day = frame.groupby("date").strict_joint_valid.transform("all")
    for source, name, da_source in zip(RT_COLUMNS[:3], COMPONENTS[:3], DA_COLUMNS[:3]):
        frame[f"raw_rt_{name}"] = frame[source]
        missing = ~np.isfinite(frame[source])
        missing |= frame[source].le(0) if name in ("load", "hydro") else frame[source].lt(0)
        frame[f"raw_missing_rt_{name}"] = missing
        raw_observed = frame[source].mask(missing)
        isolated_raw = missing & raw_observed.shift(1).notna() & raw_observed.shift(-1).notna() & adjacent
        forbidden_candidates[name] = int((isolated_raw & available & ~reconstruction_allowed).sum())
        observed = raw_observed.where(available)
        raw_prediction = (observed.shift(1) + observed.shift(-1)) / 2
        residual = observed - frame[da_source]
        anchored_prediction = frame[da_source] + (residual.shift(1) + residual.shift(-1)) / 2
        candidates = {"raw_linear": raw_prediction, "day_ahead_residual_linear": anchored_prediction}
        # 方法只由训练分区严格完整日的午夜遮挡误差确定，验证/测试不参与选择。
        training_mask = (frame.split.eq("train") & frame.hour.eq(24) & strict_day
                         & reconstruction_allowed & observed.notna()
                         & observed.shift(1).notna() & observed.shift(-1).notna())
        training_mask &= da_valid & da_valid.shift(1, fill_value=False) & da_valid.shift(-1, fill_value=False)
        count = int(training_mask.sum())
        scores = {key: float((prediction - observed).loc[training_mask].abs().mean())
                  for key, prediction in candidates.items()} if count else {}
        method = min(scores, key=scores.get) if count >= 20 else "raw_linear"
        interpolation_methods[name] = {"selected": method, "training_masked_days": count,
                                       "training_candidate_mae_mw": scores,
                                       "selection_uses_validation_or_test": False}
        prediction = candidates[method]
        isolated = isolated_raw & reconstruction_allowed & allow_interpolation
        if method == "day_ahead_residual_linear":
            isolated &= da_valid & da_valid.shift(1, fill_value=False) & da_valid.shift(-1, fill_value=False)
        isolated &= prediction.gt(0) if name in ("load", "hydro") else prediction.ge(0)
        frame[source] = observed
        frame.loc[isolated, source] = prediction.loc[isolated]
        flag = f"imputed_rt_{name}"
        frame[flag] = isolated
        frame[f"observed_rt_{name}"] = ~missing & available
        imputed_columns.append(flag)
    frame["imputed_hour"] = frame[imputed_columns].any(axis=1)
    frame["imputation_previous_timestamp"] = frame.timestamp.shift(1).where(frame.imputed_hour)
    frame["imputation_next_timestamp"] = frame.timestamp.shift(-1).where(frame.imputed_hour)
    frame["rt_valid"] = np.isfinite(frame[list(RT_COLUMNS)]).all(axis=1)
    frame["joint_valid"] = da_valid & frame.rt_valid
    daily = frame.groupby("date", sort=True).agg(
        hours=("hour", "size"),
        da_valid_hours=("da_valid", "sum"),
        rt_valid_hours=("rt_valid", "sum"),
        valid_hours=("joint_valid", "sum"),
        strict_valid_hours=("strict_joint_valid", "sum"),
        imputed_hours=("imputed_hour", "sum"),
    )
    daily["complete_da"] = daily.hours.eq(24) & daily.da_valid_hours.eq(24)
    daily["complete_strict"] = daily.hours.eq(24) & daily.strict_valid_hours.eq(24)
    daily["complete_joint"] = daily.hours.eq(24) & daily.valid_hours.eq(24) & daily.imputed_hours.le(1)
    daily["recovered_by_interpolation"] = daily.complete_joint & ~daily.complete_strict
    before = frame.date.le(as_of)
    balance = (
        frame.loc[before, "day_ahead_load"]
        - frame.loc[before, "day_ahead_lines"]
        - frame.loc[before, "day_ahead_total_generation"]
    ).dropna()
    audit = {
        "raw_hour_count": int(len(frame)),
        "raw_date_min": frame.date.min(),
        "raw_date_max": frame.date.max(),
        "hours_after_as_of_excluded": int((~before).sum()),
        "timestamp_convention": "hour ending; next-day 00:00 belongs to previous run day, hour 24",
        "net_import_convention": "positive import, negative export",
        "competitive_space_formula": "load - hydro - renewable - net_import",
        "realtime_interconnector_policy": "copy day-ahead net import exactly",
        "day_ahead_balance_comparable_hours": int(len(balance)),
        "day_ahead_balance_exact_hours": int(balance.abs().le(1e-6).sum()),
        "day_ahead_balance_mae_mw": float(balance.abs().mean()),
        "day_ahead_balance_max_abs_mw": float(balance.abs().max()),
        "missing_policy": "RT only: interpolate one isolated missing hour between two valid raw adjacent hours in the SAME fixed calendar train/validation/test partition, strictly before reference_date and within as_of_date; at most one affected hour per run day. DA must be complete. Missing targets are excluded from observed-only scoring.",
        "interpolation_enabled": bool(allow_interpolation),
        "interpolation_methods": interpolation_methods,
        "interpolation_method_selection": "Choose raw-level linear or day-ahead-anchored residual linear by TRAIN-only strictly observed midnight masking MAE; use raw linear when fewer than 20 training masked days. Freeze before validation/test. DA-anchored formula: DA_t + ((RT_{t-1}-DA_{t-1}) + (RT_{t+1}-DA_{t+1}))/2.",
        "reference_actual_cutoff_exclusive": reference_date,
        "blocked_cross_partition_or_cutoff_interpolations": forbidden_candidates,
        "imputation_audit": "raw values, original missing flags and per-field imputation flags retained; source CSV unmodified",
        "zero_policy": "nonpositive provincial load/hydro treated as missing; nonnegative renewable allowed",
        "component_scope": "renewable total; real-time wind/solar split unavailable",
        "other_fixed_generation": "no separate fixed/noncompetitive thermal series supplied; not subtracted",
    }
    return frame, daily, audit


def _calendar_split_boundaries(history_start: str, history_end: str) -> dict:
    """先固定完整日历窗口的 60/20/20 切分，再处理各分区缺失值。"""
    days = pd.date_range(history_start, history_end, freq="D")
    cut1, cut2 = int(len(days) * 0.6), int(len(days) * 0.8)
    if not 0 < cut1 < cut2 < len(days):
        raise ValueError("历史日历窗口太短，无法划分训练/验证/测试分区。")
    return {
        label: {"start": str(part[0].date()), "end": str(part[-1].date()),
                "calendar_days": int(len(part))}
        for label, part in zip(("train", "validation", "test"),
                               (days[:cut1], days[cut1:cut2], days[cut2:]))
    }


def _source_boundary_bias(boundary: pd.DataFrame, history_start: str,
                          history_end: str) -> pd.DataFrame:
    """只用历史原始实测，审计模型训练前就存在的月度/日内 DA–RT 偏差。"""
    history = boundary.loc[boundary.date.between(history_start, history_end)].copy()
    records = []
    for component, da_col in zip(COMPONENTS[:3], DA_COLUMNS[:3]):
        observed = history.loc[history.da_valid & ~history[f"raw_missing_rt_{component}"]].copy()
        observed["raw_rt"] = observed[f"raw_rt_{component}"]
        observed["deviation"] = observed.raw_rt - observed[da_col]
        for aggregation, labels in (("month", observed.date.str[:7]),
                                     ("hour", observed.hour.astype(str).str.zfill(2)),
                                     ("overall", pd.Series("all", index=observed.index))):
            for label, group in observed.groupby(labels, sort=True):
                da_mean = float(group[da_col].mean())
                bias = float(group.deviation.mean())
                records.append({
                    "aggregation": aggregation, "period": label, "component": component,
                    "observed_hours": int(len(group)), "da_mean_mw": da_mean,
                    "rt_mean_mw": float(group.raw_rt.mean()), "bias_mw": bias,
                    "mae_mw": float(group.deviation.abs().mean()),
                    "rmse_mw": float(np.sqrt(np.square(group.deviation).mean())),
                    "relative_mean_bias_pct": 100 * bias / da_mean if da_mean > 0 else np.nan,
                    "source": "original observed history; no interpolated targets",
                })
    return pd.DataFrame(records)


def _curve_to_grid(starts: np.ndarray, ends: np.ndarray, prices: np.ndarray,
                   grid_size: int) -> tuple[np.ndarray, float]:
    """每个等容量网格取区间平均价；精确保留曲线面积，不使用点采样。"""
    edges = np.linspace(starts[0], ends[-1], grid_size + 1)
    overlap = np.maximum(
        0.0,
        np.minimum(edges[1:, None], ends[None, :])
        - np.maximum(edges[:-1, None], starts[None, :]),
    )
    values = (overlap @ prices) / np.diff(edges)
    score = float(np.dot(ends - starts, prices) / (ends[-1] - starts[0]))
    if not np.isclose(values.mean(), score, rtol=1e-9, atol=1e-7):
        raise ValueError("报价等容量网格转换未通过曲线面积守恒检查。")
    return values, score


def _audit_midnight_imputation(boundary: pd.DataFrame, daily: pd.DataFrame,
                                methods: dict | None = None) -> dict:
    """遮挡严格完整日的第 24 小时，以真实相邻观测评估插补误差。

    三项实时分量同时遮挡；联络线继续采用日前值，不参与遮挡。
    这是单点重建诊断，不是生成模型的留出日预测精度。
    """
    strict_dates = daily.loc[~daily.is_imputed_day, "date"]
    midnight = boundary.date.isin(strict_dates) & boundary.hour.eq(24)
    adjacent = boundary.timestamp.diff().eq(pd.Timedelta(hours=1))
    adjacent &= boundary.timestamp.diff(-1).eq(-pd.Timedelta(hours=1))
    adjacent &= boundary.split.eq(boundary.split.shift(1)) & boundary.split.eq(boundary.split.shift(-1))
    available = boundary.historical_rt_available
    adjacent &= available & available.shift(1, fill_value=False) & available.shift(-1, fill_value=False)
    component_errors, component_statistics, partition_comparison = {}, {}, []
    for name, da_source in zip(COMPONENTS[:3], DA_COLUMNS[:3]):
        # 用 raw 数值及 raw 缺测标记，避免插补值成为验证的输入或真值。
        observed = boundary[f"raw_rt_{name}"].mask(boundary[f"raw_missing_rt_{name}"])
        eligible = midnight & adjacent & observed.notna()
        eligible &= observed.shift(1).notna() & observed.shift(-1).notna()
        value_prediction = (observed.shift(1) + observed.shift(-1)) / 2
        da_residual = observed - boundary[da_source]
        anchored_prediction = boundary[da_source] + (da_residual.shift(1) + da_residual.shift(-1)) / 2
        candidates = {"raw_linear": value_prediction, "day_ahead_residual_linear": anchored_prediction}
        method = (methods or {}).get(name, {}).get("selected", "raw_linear")
        residual = (candidates[method] - observed).loc[eligible]
        for split in ("train", "validation", "test"):
            for candidate, prediction in candidates.items():
                errors = (prediction - observed).loc[eligible & boundary.split.eq(split)]
                partition_comparison.append({
                    "split": split, "component": name, "method": candidate,
                    "selected_from_training": candidate == method, "n_valid": int(len(errors)),
                    "mae_mw": float(errors.abs().mean()) if len(errors) else None,
                    "rmse_mw": float(np.sqrt(np.square(errors).mean())) if len(errors) else None,
                    "bias_mw": float(errors.mean()) if len(errors) else None,
                })
        component_errors[name] = pd.Series(residual.to_numpy(), index=boundary.loc[eligible, "date"])
        component_statistics[name] = {
            "n_valid": int(len(residual)), "mae_mw": float(residual.abs().mean()),
            "rmse_mw": float(np.sqrt(np.square(residual).mean())),
            "bias_mw": float(residual.mean()), "max_abs_mw": float(residual.abs().max()),
        }
    joint = pd.DataFrame(component_errors).dropna()
    # 只改变一个小时，日均量误差须除以 24；相对误差分母仍为原日前日均空间。
    impact = (joint.load - joint.hydro - joint.renewable) / 24
    impact /= daily.set_index("date").da_space_mean.reindex(joint.index)
    return {
        "masked_components": list(COMPONENTS[:3]), "masked_hour": 24,
        "n_valid_joint_days": int(len(joint)), "component_statistics": component_statistics,
        "partition_method_comparison": partition_comparison,
        "selection_policy": "Methods selected on train masked days only, then frozen; validation/test rows are independent reconstruction diagnostics.",
        "daily_error_impact_mae_percentage_points": float(impact.abs().mean() * 100),
        "daily_error_impact_max_abs_percentage_points": float(impact.abs().max() * 100),
        "daily_error_impact_bias_percentage_points": float(impact.mean() * 100),
        "interpretation": "Withhold all three RT components at hour 24 on strictly observed days, interpolate only from adjacent raw observations within the same calendar split and historical availability cutoff. Diagnostic of reconstruction, not forecast accuracy. Quantile sensitivity also reflects seasonal sample coverage.",
    }


def _prepare_bids(task_dir: Path, info: pd.DataFrame, dates: np.ndarray,
                  grid_size: int, min_unit_days: int) -> tuple:
    """按机组日选择最终有效申报，验证整条曲线，再统一容量网格。"""
    info = info.loc[info.run_date.isin(dates)].copy()
    status_counts = info.bid_status.fillna("missing").value_counts().to_dict()
    status_only = info.groupby(["run_date", "unit_id"]).bid_status.apply(
        lambda values: not values.eq("2").any()
    )
    candidate = info.loc[info.bid_status.eq("2")].copy()
    candidate["bid_time_parsed"] = pd.to_datetime(candidate.bid_time, errors="coerce")
    candidate["update_time_parsed"] = pd.to_datetime(candidate.update_time, errors="coerce")
    run_dates = pd.to_datetime(candidate.run_date)
    valid_time = candidate.bid_time_parsed.notna() & candidate.bid_time_parsed.lt(run_dates)
    rejected = []
    for record in candidate.loc[~valid_time].itertuples():
        rejected.append({"date": record.run_date, "unit_id": record.unit_id,
                         "bid_id": record.bid_id, "reason": "missing_or_non_day_ahead_bid_timestamp"})
    candidate = candidate.loc[valid_time].copy()
    candidate["version_time"] = candidate.update_time_parsed.fillna(candidate.bid_time_parsed)
    candidate = candidate.sort_values(
        ["run_date", "unit_id", "bid_time_parsed", "version_time", "bid_id"]
    )
    selected = candidate.drop_duplicates(["run_date", "unit_id"], keep="last").copy()
    version_log = info[["run_date", "unit_id", "bid_id", "bid_status", "bid_time", "update_time"]].copy()
    version_log["selected_version"] = version_log.bid_id.isin(selected.bid_id)
    version_counts = candidate.groupby(["run_date", "unit_id"]).size()
    multiple_keys = version_counts[version_counts.gt(1)].index
    raw_version_counts = info.groupby(["run_date", "unit_id"]).size()
    audit_keys = raw_version_counts[raw_version_counts.gt(1)].index.union(status_only[status_only].index)
    version_log = version_log.set_index(["run_date", "unit_id"]).loc[
        lambda x: x.index.isin(audit_keys)
    ].reset_index()

    steps = pd.read_csv(
        task_dir / "spot_step_curve_data_202611041552.csv",
        encoding="utf-8-sig", dtype={"bid_data_id": str},
    )
    steps = steps.loc[steps.bid_data_id.isin(candidate.bid_id)].copy()
    for column in ["step_start", "step_end", "step_price_decode", "step_index"]:
        steps[column] = pd.to_numeric(steps[column], errors="coerce")
    steps = steps.sort_values(["bid_data_id", "step_index"])
    grouped_steps = {key: group for key, group in steps.groupby("bid_data_id", sort=False)}

    # 完全相同的最新申报时间若对应不同曲线，不能靠随机 UUID 决定有效版本。
    ambiguous = set()
    duplicates = candidate[candidate.duplicated(["run_date", "unit_id"], keep=False)]
    for key, group in duplicates.groupby(["run_date", "unit_id"], sort=False):
        last = group.iloc[-1]
        tied = group[(group.bid_time_parsed == last.bid_time_parsed)
                     & (group.version_time == last.version_time)]
        if len(tied) > 1:
            signatures = set()
            for bid_id in tied.bid_id:
                curve = grouped_steps.get(bid_id)
                if curve is not None:
                    signatures.add(tuple(curve[["step_start", "step_end", "step_price_decode"]].to_numpy().ravel()))
            if len(signatures) > 1:
                ambiguous.add(key)

    rows, curves = [], []
    for record in selected.itertuples():
        reason = None
        curve = grouped_steps.get(record.bid_id)
        if (record.run_date, record.unit_id) in ambiguous:
            reason = "ambiguous_latest_version"
        elif curve is None:
            reason = "missing_curve"
        else:
            values = curve[["step_start", "step_end", "step_price_decode", "step_index"]].to_numpy(float)
            starts, ends, prices, indices = values.T
            begin = pd.to_datetime(curve.time_begin, errors="coerce")
            end = pd.to_datetime(curve.time_end, errors="coerce")
            run_day = pd.Timestamp(record.run_date)
            if not np.isfinite(values).all():
                reason = "nonfinite_curve"
            elif np.any(ends <= starts) or starts[0] < 0:
                reason = "invalid_quantity_range"
            elif len(np.unique(indices)) != len(indices):
                reason = "duplicate_step_index"
            elif not np.array_equal(indices, np.arange(1, len(indices) + 1)):
                reason = "nonconsecutive_step_index"
            elif not np.allclose(starts[1:], ends[:-1], rtol=0, atol=1e-6):
                reason = "gap_or_overlap_between_steps"
            elif np.any(np.diff(prices) < -1e-8):
                reason = "decreasing_price"
            elif not (begin.eq(run_day).all() and end.eq(run_day + pd.Timedelta(days=1)).all()):
                reason = "curve_not_full_run_day"
        if reason is not None:
            rejected.append({"date": record.run_date, "unit_id": record.unit_id,
                             "bid_id": record.bid_id, "reason": reason})
            continue
        grid, score = _curve_to_grid(starts, ends, prices, grid_size)
        rows.append({"date": record.run_date, "unit_id": record.unit_id,
                     "unit_name": record.unit_name, "members_name": record.members_name,
                     "bid_id": record.bid_id,
                     "qmin": float(starts[0]), "qmax": float(ends[-1]),
                     "segment_count": len(curve), "score": score})
        curves.append(grid)
    bids = pd.DataFrame(rows)
    if bids.empty:
        raise ValueError("指定历史窗口内没有通过验证的火电报价。")
    counts = bids.groupby("unit_id").date.nunique()
    eligible = counts[counts >= min_unit_days].index
    keep = bids.unit_id.isin(eligible).to_numpy()
    dropped_units = counts[counts < min_unit_days]
    curves_array = np.asarray(curves, dtype=float)[keep]
    bids = bids.loc[keep].reset_index(drop=True)
    version_log["retained_training"] = version_log.bid_id.isin(bids.bid_id)
    units = bids.sort_values("date").groupby("unit_id", sort=True).agg(
        unit_name=("unit_name", "last"), members_name=("members_name", "last"),
        qmax=("qmax", "median"),
        observed_days=("date", "nunique"), qmin_min=("qmin", "min"),
        qmin_max=("qmin", "max"), segment_min=("segment_count", "min"),
        segment_max=("segment_count", "max"),
    ).reset_index()
    rejected_frame = pd.DataFrame(rejected, columns=["date", "unit_id", "bid_id", "reason"])
    audit = {
        "raw_thermal_records_on_clean_boundary_dates": len(info),
        "observed_bid_status_counts": status_counts,
        "status_policy": "retain status 2; status 1 appears superseded in version histories; semantic mapping inferred from records, no official dictionary supplied",
        "spot_type_policy": "spot_type 1; all observed thermal records use 1 and bids precede run_date",
        "version_policy": "latest bid_time then update_time among status 2; differing curves tied at latest times excluded",
        "unit_dates_without_status_2": int(status_only.sum()),
        "multiple_status_2_unit_dates": int(len(multiple_keys)),
        "ambiguous_latest_unit_dates": int(len(ambiguous)),
        "invalid_curve_or_timestamp_count": len(rejected),
        "rejected_reason_counts": rejected_frame.reason.value_counts().to_dict(),
        "retained_unit_count": len(units), "retained_bid_count": len(bids),
        "min_unit_days": min_unit_days,
        "units_excluded_for_short_history": {str(k): int(v) for k, v in dropped_units.items()},
        "units_with_variable_qmax": int(bids.groupby("unit_id").qmax.nunique().gt(1).sum()),
        "units_with_variable_qmin": int(bids.groupby("unit_id").qmin.nunique().gt(1).sum()),
        "units_with_variable_segment_count": int(bids.groupby("unit_id").segment_count.nunique().gt(1).sum()),
        "observed_segment_min": int(bids.segment_count.min()),
        "observed_segment_max": int(bids.segment_count.max()),
        "observed_price_min": float(curves_array.min()),
        "observed_price_max": float(curves_array.max()),
        "grid_size": grid_size,
        "grid_policy": "equal-width normalized capacity bins; exact interval-average prices preserve curve area",
        "price_score": "sum(segment_width * price) / (qmax - qmin), CNY/MWh; not settlement price",
        "grid_score_max_abs_error": float(np.max(np.abs(curves_array.mean(axis=1) - bids.score.to_numpy()))),
    }
    return bids, curves_array, units, audit, version_log, rejected_frame


def _partition_quote_history(history: pd.DataFrame, curves: np.ndarray,
                             paired_dates: np.ndarray, min_unit_days: int) -> tuple:
    """分开保存训练标签和报价历史，不因实际边界缺测丢失已知报价。

    机组准入仍按有完整边界的有效报价日数判断，避免新增历史改变训练机组集合。
    容量/段数范围取已入选机组的完整有效历史，observed_days 保持配对训练日数口径。
    """
    paired_mask = history.date.isin(paired_dates)
    counts = history.loc[paired_mask].groupby("unit_id").date.nunique()
    eligible = counts[counts.ge(min_unit_days)].index
    keep = history.unit_id.isin(eligible).to_numpy()
    history = history.loc[keep].reset_index(drop=True)
    curves = np.asarray(curves, dtype=float)[keep]
    if history.empty:
        raise ValueError("没有机组满足完整边界配对日的 min_unit_days 要求。")
    paired = history.date.isin(paired_dates).to_numpy()
    bids = history.loc[paired].reset_index(drop=True)
    units = history.sort_values("date").groupby("unit_id", sort=True).agg(
        unit_name=("unit_name", "last"), members_name=("members_name", "last"),
        qmax=("qmax", "median"), quote_history_days=("date", "nunique"),
        qmin_min=("qmin", "min"), qmin_max=("qmin", "max"),
        segment_min=("segment_count", "min"), segment_max=("segment_count", "max"),
    ).reset_index()
    units["observed_days"] = units.unit_id.map(counts).astype(int)
    return bids, curves[paired], history, curves, units


def prepare_data(task_dir: Path, config: dict) -> dict:
    """生成对齐的日级训练数组和可审计表，返回供后续两阶段模型使用的数据。

    config 支持 history_days、grid_size、reference_date、as_of_date、
    min_unit_days、output_dir。历史采用最近共同有效日向前的日历窗口，
    实时边界仅允许每天一个孤立缺测小时的线性插值，其余缺测日剔除；
    相邻观测必须位于同一预先固定的日历训练/验证/测试分区，且严格
    早于生成场景的 reference_date。原始观测掩码用于独立评价。
    """
    task_dir = Path(task_dir)
    out_dir = Path(config.get("output_dir", task_dir / "outputs" / "baseline")) / "prepared"
    out_dir.mkdir(parents=True, exist_ok=True)
    as_of = str(config.get("as_of_date", "2026-11-04"))
    history_days = int(config.get("history_days", 365))
    grid_size = int(config.get("grid_size", 64))
    min_unit_days = int(config.get("min_unit_days", 30))
    if history_days <= 0 or grid_size <= 0 or min_unit_days <= 0:
        raise ValueError("history_days、grid_size、min_unit_days 必须为正整数。")
    # 首轮只确定 DA 可用日及固定历史窗口，不在确定截止时间前插补。
    boundary, day_status, _ = _read_boundary(
        task_dir / "boundary_data.csv", as_of, allow_interpolation=False)
    info = pd.read_csv(
        task_dir / "spot_unit_bid_info_202611041451.csv",
        dtype=str, encoding="utf-8-sig",
    )
    info = info.loc[info.unit_type.eq("020000") & info.spot_type.eq("1")].copy()
    if info.bid_id.duplicated().any():
        raise ValueError("机组申报信息包含重复 bid_id，须先确认源数据版本。")

    valid_da_dates = day_status.index[day_status.complete_da & (day_status.index <= as_of)]
    if len(valid_da_dates) == 0:
        raise ValueError("截止 as_of_date 没有完整的日前边界日。")
    reference_date = str(config.get("reference_date") or valid_da_dates.max())
    if reference_date not in valid_da_dates:
        raise ValueError(f"参考日 {reference_date} 没有完整日前边界或晚于 as_of_date。")
    bid_dates = info.loc[info.bid_status.eq("2"), "run_date"].unique()
    # 连边界原始行都缺失的报价日仍是可用历史，窗口截止不能由边界表决定。
    quote_dates = pd.Index(bid_dates)
    eligible_end = quote_dates[(quote_dates < reference_date) & (quote_dates <= as_of)]
    if len(eligible_end) == 0:
        raise ValueError("参考日前没有 status 2 火电历史报价。")
    history_end = str(eligible_end.max())
    history_start = (pd.Timestamp(history_end) - pd.Timedelta(days=history_days - 1)).strftime("%Y-%m-%d")
    split_boundaries = _calendar_split_boundaries(history_start, history_end)
    boundary, day_status, boundary_audit = _read_boundary(
        task_dir / "boundary_data.csv", as_of, reference_date=reference_date,
        split_boundaries=split_boundaries)
    good_dates = day_status.index[
        day_status.complete_joint & (day_status.index < reference_date) & (day_status.index <= as_of)
    ]
    common = good_dates.intersection(bid_dates)
    if len(common) == 0:
        raise ValueError("没有同时具备完整日前/实时边界及火电报价的历史运行日。")
    selected_dates = common[(common >= history_start) & (common <= history_end)].to_numpy(dtype=str)
    selected = boundary.loc[boundary.date.isin(selected_dates)].sort_values(["date", "hour"]).copy()
    da = selected[list(DA_COLUMNS)].to_numpy(float).reshape(-1, 24, 4)
    rt = selected[list(RT_COLUMNS)].to_numpy(float).reshape(-1, 24, 4)
    da_space = competitive_space(da)
    rt_space = competitive_space(rt)
    denom = da_space.mean(axis=1)
    valid_denom = denom > 1e-6
    denominator_excluded = selected_dates[~valid_denom].tolist()
    selected_dates, da, rt = selected_dates[valid_denom], da[valid_denom], rt[valid_denom]
    selected = selected.loc[selected.date.isin(selected_dates)].reset_index(drop=True)
    da_space, rt_space = da_space[valid_denom], rt_space[valid_denom]
    errors = (rt_space.mean(axis=1) - da_space.mean(axis=1)) / da_space.mean(axis=1)
    reference_da = boundary.loc[boundary.date.eq(reference_date)].sort_values("hour")[list(DA_COLUMNS)].to_numpy(float)
    # 报价历史的可用性由报价自身决定，不依赖该日实际边界是否完整。
    history_dates = pd.date_range(history_start, history_end).strftime("%Y-%m-%d").to_numpy()
    history_dates = history_dates[(history_dates < reference_date) & (history_dates <= as_of)]
    all_bids, all_curves, _, bid_audit, version_log, rejected_bids = _prepare_bids(
        task_dir, info, history_dates, grid_size, min_unit_days=1
    )
    paired_counts = all_bids.loc[all_bids.date.isin(selected_dates)].groupby("unit_id").date.nunique()
    bids, bid_curves, quote_history, quote_history_curves, units = _partition_quote_history(
        all_bids, all_curves, selected_dates, min_unit_days)
    version_log["retained_training"] = version_log.bid_id.isin(bids.bid_id)
    version_log["retained_quote_history"] = version_log.bid_id.isin(quote_history.bid_id)
    bid_audit["raw_thermal_records_in_history_window"] = bid_audit.pop("raw_thermal_records_on_clean_boundary_dates")
    bid_audit.update(
        retained_unit_count=len(units), retained_bid_count=len(bids), min_unit_days=min_unit_days,
        unit_eligibility_policy="at least min_unit_days valid bids paired with complete boundary dates",
        units_excluded_for_short_history={str(unit): int(paired_counts.get(unit, 0))
            for unit in all_bids.unit_id.unique() if unit not in set(units.unit_id)},
    )

    hourly = pd.DataFrame({"date": np.repeat(selected_dates, 24), "hour": np.tile(np.arange(1, 25), len(selected_dates))})
    for idx, name in enumerate(COMPONENTS):
        hourly[f"da_{name}"] = da[:, :, idx].ravel()
        hourly[f"rt_{name}"] = rt[:, :, idx].ravel()
    hourly["da_space"] = da_space.ravel()
    hourly["rt_space"] = rt_space.ravel()
    daily = pd.DataFrame({
        "date": selected_dates,
        "da_space_mean": da_space.mean(axis=1),
        "rt_space_mean": rt_space.mean(axis=1),
        "relative_error": errors,
    })
    daily["bid_unit_count"] = daily.date.map(bids.groupby("date").unit_id.nunique()).fillna(0).astype(int)
    daily["imputed_hours"] = daily.date.map(day_status.imputed_hours).astype(int)
    daily["is_imputed_day"] = daily.imputed_hours.gt(0)
    daily["strict_observed_day"] = ~daily.is_imputed_day
    day_split = boundary.drop_duplicates("date").set_index("date").split
    daily["split"] = daily.date.map(day_split)
    source_timestamps = selected.timestamp.where(~selected.imputed_hour, selected.imputation_next_timestamp)
    source_by_day = source_timestamps.groupby(selected.date).max()
    daily["last_actual_source_timestamp"] = daily.date.map(source_by_day).dt.strftime("%Y-%m-%dT%H:%M:%S")
    hourly["split"] = selected.split.to_numpy()
    for name in COMPONENTS[:3]:
        for prefix in ("raw_rt_", "raw_missing_rt_", "imputed_rt_", "observed_rt_"):
            hourly[prefix + name] = selected[prefix + name].to_numpy()
    hourly["imputed_hour"] = selected.imputed_hour.to_numpy()
    for name in ("imputation_previous_timestamp", "imputation_next_timestamp"):
        hourly[name] = selected[name].to_numpy()
    rt_observed_mask = selected[[f"observed_rt_{name}" for name in COMPONENTS[:3]]].to_numpy(bool).reshape(-1, 24, 3)
    split_labels = daily.split.to_numpy(dtype=str)
    daily_strict = rt_observed_mask.all(axis=(1, 2))
    if not np.array_equal(daily_strict, ~daily.is_imputed_day.to_numpy()):
        raise ValueError("原始观测掩码与插补日标志不一致。")

    coverage = day_status.loc[day_status.index <= as_of].copy()
    coverage["month"] = coverage.index.str[:7]
    coverage["bid_unit_count"] = coverage.index.map(info.loc[info.bid_status.eq("2")].groupby("run_date").unit_id.nunique()).fillna(0)
    monthly = coverage.groupby("month").agg(
        days=("hours", "size"), complete_da_days=("complete_da", "sum"),
        complete_joint_days=("complete_joint", "sum"),
        strict_complete_days=("complete_strict", "sum"),
        recovered_days=("recovered_by_interpolation", "sum"),
        mean_bid_unit_count=("bid_unit_count", "mean"),
    ).reset_index()
    window_status = day_status.loc[(day_status.index >= history_start) & (day_status.index <= history_end)].copy()
    excluded = window_status.loc[~window_status.index.isin(selected_dates)].reset_index()
    excluded["reason"] = np.where(excluded.date.isin(denominator_excluded), "nonpositive_da_daily_space", "incomplete_boundary_or_no_valid_bid_date")
    audit = {
        "schema_version": 4, "as_of_date": as_of, "reference_date": reference_date,
        "history_start": history_start, "history_end": history_end,
        "history_calendar_days": history_days, "clean_history_days": len(selected_dates),
        "temporal_split_boundaries": split_boundaries,
        "temporal_split_last_actual_source_timestamp": daily.groupby("split").last_actual_source_timestamp.max().to_dict(),
        "temporal_split_policy": "60/20/20 of the fixed calendar window BEFORE filtering missing days; no imputation across partitions; all RT inputs strictly precede reference_date",
        "excluded_days_in_available_history_window": len(excluded),
        "history_end_policy": "latest status-2 thermal bid run date before reference_date and no later than as_of_date; independent of whether any boundary source rows exist on that date",
        "relative_error_formula": "(sum_t space_rt - sum_t space_da) / sum_t space_da; signed daily energy-relative error",
        "relative_error_scope": "ratio of daily sums, not average of hourly relative errors; CDF is over clean run days",
        "denominator_excluded_dates": denominator_excluded,
        "boundary": boundary_audit, "bids": bid_audit,
        "monthly_coverage": monthly.to_dict(orient="records"),
    }
    unpaired = ~quote_history.date.isin(selected_dates)
    audit["quote_history"] = {
        "policy": "all valid original quotes in the fixed historical window, strictly before reference_date and no later than as_of_date; only registered units; no requirement for complete actual boundary",
        "rows": int(len(quote_history)), "days": int(quote_history.date.nunique()),
        "date_min": str(quote_history.date.min()), "date_max": str(quote_history.date.max()),
        "paired_training_rows": int(len(bids)), "unpaired_rows_retained": int(unpaired.sum()),
        "unpaired_dates_retained": sorted(quote_history.loc[unpaired, "date"].unique().tolist()),
        "rows_on_2026_10_08": int(quote_history.date.eq("2026-10-08").sum()),
        "paired_rows_on_2026_10_08": int(bids.date.eq("2026-10-08").sum()),
    }
    quantiles = np.array([0.05, 0.25, 0.50, 0.75, 0.95])
    strict_errors = errors[~daily.is_imputed_day.to_numpy()]
    audit["strict_history_days"] = int(len(strict_errors))
    audit["recovered_history_days"] = int(daily.is_imputed_day.sum())
    audit["error_quantile_sensitivity"] = {
        "quantiles": quantiles.tolist(),
        "strict_only": np.quantile(strict_errors, quantiles).tolist() if len(strict_errors) else [],
        "including_isolated_imputations": np.quantile(errors, quantiles).tolist(),
        "interpretation": "Compare sensitivity; strict-only sample loses most later-summer/autumn days due to systematic midnight gaps.",
    }
    audit["midnight_imputation_validation"] = _audit_midnight_imputation(
        boundary, daily, boundary_audit["interpolation_methods"])
    audit["observed_target_mask"] = {
        "shape": list(rt_observed_mask.shape), "components": list(COMPONENTS[:3]),
        "observed_component_hours": int(rt_observed_mask.sum()),
        "imputed_component_hours": int((~rt_observed_mask).sum()),
        "scoring_policy": "Primary boundary scores exclude imputed component targets; daily error scores on complete strictly observed days are reported separately.",
        "split_counts": daily.groupby("split").size().to_dict(),
        "strict_days_by_split": daily.groupby("split").strict_observed_day.sum().astype(int).to_dict(),
    }
    source_bias = _source_boundary_bias(boundary, history_start, history_end)
    audit["source_boundary_bias"] = {
        "table": "source_boundary_bias.csv",
        "overall_observed": source_bias.loc[source_bias.aggregation.eq("overall")].to_dict(orient="records"),
        "interpretation": "Systematic DA/RT differences already exist in raw measured data, notably daytime load and renewable; the physical/reporting cause is unverified and must not be attributed entirely to the learned model.",
    }
    audit["supplemental_source_review"] = {
        "reviewed_file": "csv_xlsx_data/HB_merged_data_hourly_20240528_20260909.csv",
        "used_for_training": False,
        "reason": "Same-timestamp positive observations do not match task CSV: load median absolute difference 952.922 MW (P95 2842.485), hydro 400.069 MW (P95 2560.319), only 0.29% load and 0% hydro within 0.02 MW. Provenance/reporting scope unresolved; do not silently merge replacement values.",
    }
    _write_csv(hourly, out_dir / "boundary_hourly.csv")
    _write_csv(daily, out_dir / "daily_summary.csv")
    _write_csv(bids, out_dir / "bid_summary.csv")
    _write_csv(quote_history, out_dir / "quote_history.csv")
    _write_csv(units, out_dir / "unit_registry.csv")
    _write_csv(monthly, out_dir / "monthly_coverage.csv")
    _write_csv(excluded, out_dir / "excluded_boundary_days.csv")
    _write_csv(version_log, out_dir / "bid_version_audit.csv")
    _write_csv(rejected_bids, out_dir / "rejected_bids.csv")
    _write_csv(source_bias, out_dir / "source_boundary_bias.csv")
    reference = pd.DataFrame(reference_da, columns=[f"da_{name}" for name in COMPONENTS])
    reference.insert(0, "hour", np.arange(1, 25))
    reference.insert(0, "date", reference_date)
    _write_csv(reference, out_dir / "reference_day_ahead.csv")
    (out_dir / "audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    np.savez_compressed(
        out_dir / "prepared_arrays.npz", boundary_dates=selected_dates, da=da, rt=rt,
        errors=errors, bid_curves=bid_curves, bid_ids=bids.bid_id.to_numpy(dtype=str),
        quote_history_curves=quote_history_curves,
        quote_history_bid_ids=quote_history.bid_id.to_numpy(dtype=str),
        daily_imputed=daily.is_imputed_day.to_numpy(),
        daily_strict=daily_strict, rt_observed_mask=rt_observed_mask, split_labels=split_labels,
        daily_source_max_timestamps=daily.last_actual_source_timestamp.to_numpy(dtype=str),
        reference_date=np.asarray(reference_date), reference_da=reference_da,
    )
    return {
        "boundary_dates": selected_dates, "da": da, "rt": rt, "errors": errors,
        "bids": bids, "bid_curves": bid_curves, "units": units,
        "quote_history": quote_history, "quote_history_curves": quote_history_curves,
        "quote_history_bid_ids": quote_history.bid_id.to_numpy(dtype=str),
        "reference_date": reference_date, "reference_da": reference_da, "audit": audit,
        "daily_imputed": daily.is_imputed_day.to_numpy(),
        "daily_strict": daily_strict, "rt_observed_mask": rt_observed_mask,
        "split_labels": split_labels,
        "daily_source_max_timestamps": daily.last_actual_source_timestamp.to_numpy(dtype=str),
    }
